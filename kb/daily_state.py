# -*- coding: utf-8 -*-
"""日报这一轮的运行状态:进程里那份 `_state`、它的日志、以及「上次那一轮」的落盘。

这里只放状态本身和读它的那几个纯函数;起跑、停止、同步编排、定时在 `daily_run`。

`_lock` 也在这里:设置回写、定时账本、运行状态三处共用同一把可重入锁(一把锁就没有
锁序可反)。

硬约束见 `docs/decisions/sync-schedule.md`。
"""

from __future__ import annotations

import json
import threading
from copy import deepcopy
from datetime import datetime

from kb import config
from kb.config import write_config_file


def state_file():
    return config.data_dir() / 'daily_last_run.json'


_lock = threading.RLock()


#: 日报这一轮的结论:出报要么成了、要么没成、要么被停了。
#: 这三个 phase 一落下就是终态,此后 `_set` 不再改写任何东西(见那边)。
SETTLED = ('done', 'failed', 'stopped')

_state: dict = {
    'running': False, 'phase': '', 'detail': '', 'date': '',
    'since': '', 'until': '', 'sync': False, 'run_id': '',
    'trigger': '', 'started_at': '', 'finished_at': '', 'error': '',
    #: 结论落下的时刻。和 `finished_at` 是两件事:后者是整轮(含出报之后那段库整理)收尾的
    #: 时刻;出报一完成页面就该刷新阅读区,前端认的是这一格。
    'settled_at': '',
    #: 出报之后那一段(整理图鉴与 Wiki)自己的进度。不和日报共用 phase/detail:共用会把
    #: 已经确定的 done/failed 改写成 sync(见 `docs/decisions/sync-schedule.md`)。
    'library': {'phase': '', 'detail': ''},
    'stop_requested': False, 'over_budget': False, 'sched_day': '',
    # 我们自己起的那一轮管道的 run id(没起就是空串)。日报在别人的管道跑着时排队等,这时
    # 用户按「停止」只该结束我们的等待。记 id 而不是布尔:布尔答不了「现在跑的还是不是
    # 我那一轮」,停止会落到紧接着起跑的别人头上。
    'pipeline_run': '',
    #: 这一轮开的那个业务批次(同步中心那份计划的 owner,停止按它核对是不是这一批)。
    'batch': '',
    'channels': [], 'result': None, 'log': [],
}


# ── 运行状态 ────────────────────────────────────────────────────────────────────

def _log(msg: str) -> None:
    _state['log'].append(f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] {msg}")
    del _state['log'][:-60]


def _set(phase: str, detail: str = '', *, quiet: bool = False) -> None:
    """写这一轮的 phase / detail。结论落下之后这个函数一个字都不再改。

    守卫放在这里而不是各调用点:出报之后的库整理复用同一个 `_sync_round`,它一路
    `_set('sync', …)`,拦不住就把已确定的 done/failed 改写成 sync(没出来的日报被报成已生成)。
    新的一轮由 `start()` 直接重设 `_state`,不过这个函数。

    `quiet=True` 给两秒一跳的轮询进度:只换 detail,不进日志。
    """
    if _state['phase'] in SETTLED:
        return
    _state['phase'] = phase
    if phase in SETTLED and not _state['settled_at']:
        _state['settled_at'] = datetime.now().isoformat(timespec='seconds')
    if detail:
        _state['detail'] = detail
        if not quiet:
            _log(detail)


def library_progress(phase: str, detail: str = '', *, quiet: bool = False) -> None:
    """出报之后那一段自己的进度。只写 `_state['library']`,碰不到日报的结论。

    签名和 `_set` 对齐(`_sync_round` 的 `progress` 认的就是这个形状)。
    """
    _state['library'] = {'phase': phase, 'detail': detail}
    if detail and not quiet:
        _log(detail)


def fresh_round() -> dict:
    """一轮开跑时要归零的那几格,口径只有这一份(新一轮不走 `_set`,归零只能发生在这里)。

    不过它的话,上一轮留下的 `done` 会把这一轮整轮冻住。`running` / `run_id` / 窗口那几格
    是这一轮自己的身份,由 `start()` 按参数填。
    """
    return {'phase': 'starting', 'detail': '', 'error': '', 'log': [],
            'settled_at': '', 'library': {'phase': '', 'detail': ''},
            'stop_requested': False, 'over_budget': False, 'batch': '',
            'channels': [], 'result': None, 'finished_at': ''}


def is_running() -> bool:
    return bool(_state['running'])


def get_state() -> dict:
    out = deepcopy(_state)
    if not out['running'] and not out['started_at']:
        out['last_run'] = _load_last_run()
    return out


def _save_last_run() -> None:
    # 写失败不许把上一次那份截成空文件(所以走原子替换)。这一份只供面板显示「上次那一轮」,
    # 写不进去照旧只是吞掉。
    try:
        write_config_file(state_file(), {
            k: _state[k] for k in ('date', 'since', 'until', 'sync', 'trigger', 'started_at',
                                   'finished_at', 'settled_at', 'error', 'channels',
                                   'result', 'log')})
    except OSError:
        pass


def _load_last_run() -> dict | None:
    try:
        return json.loads(state_file().read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None


def _halting() -> bool:
    """还要不要继续同步下一个通道。两个原因分开记:用户按的停止会连生成一起
    取消,时间预算耗尽只是不再同步、照样拿已有内容出日报。"""
    return bool(_state['stop_requested'] or _state['over_budget'])


def _sync_issues() -> list[dict]:
    """这一轮没跑成功的那几项(error / unknown / 被跳过的都算)。面板横幅、完成提示、日报文件都读它。

    不止是来源:入库那一段(索引与提取)自己占一项,`channel` 是空串、文案读 `label`
    (不许把全库那一段的红记到某个来源头上)。
    """
    return [{'channel': c['channel'], 'label': c['label'],
             'status': c['status'], 'detail': c['detail']}
            for c in _state['channels'] if c['status'] != 'ok']
