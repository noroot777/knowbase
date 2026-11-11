# -*- coding: utf-8 -*-
"""日报出完报之后那一段:条目化(图鉴条目)和 wiki 层(双链、汇总页、三张图谱)。

- 这一段必须跑在日报那一轮的业务批次里:批次外的一轮收尾会把自己写成「最近一次运行」,
  这一批的抓取失败和失败名单就从主视图消失(见 `docs/decisions/pipeline-history.md`)。
  所以 `daily_run` 把 `close_batch()` 推迟到调用本模块之后。
- 要在出报之后:它一轮几十分钟,而日报不读它的产物。
- 要在 `finally` 里:出报失败照样要跑。它消费的是已经入库的内容,和日报的成败无关。

依赖方向:本模块 → `daily_state`;`daily_run` 反过来 import 本模块。跑一轮要用的
`_sync_round` 由调用方传进来(它属于编排,住在 `kb.daily_sync`)。
"""
from __future__ import annotations

import os
import time

from kb.config import ScheduleUnreadable
from kb.daily_state import _lock, _log, _state, library_progress

# 挂在日报尾巴上,不新开一条定时:管道是单例,两份定时到点撞在一起,先到的会把后到的
# 挤成「跳过」。要天天跑:条目化和 wiki 都带滑动窗口(`--since 今天-3天`、
# `--recent-days 2`),窗口滑过去的那几天再同步也补不回来。
LIBRARY_STAGES = ['projects', 'wiki']
LIBRARY_LABEL = '整理工具与 Wiki'
# 出报之后那一段的预算。给得宽:wiki 子进程自己的超时就是 45 分钟,条目化那四步各
# 20~90 分钟。超了也不影响已经交付的东西,下一轮接着补。
LIBRARY_BUDGET = int(os.environ.get('KB_DAILY_LIBRARY_BUDGET', str(90 * 60)))
def amend_done(extra: str) -> None:
    """往已经写好的收尾文案后面补一句。只补、不改 phase。

    「发布成没成」比收尾文案晚一步才知道(批次要罩住出报之后那一段)。不补的话日报这边
    是一句干净的「日报已生成」,而同步中心那边看不到这一轮的失败。

    phase 不是 `done` 时什么都不做:失败/停止那两档自己那句话已经说明问题了。
    """
    with _lock:
        if _state['phase'] != 'done':
            return
        _state['detail'] += extra
    _log(_state['detail'])
def library_round(batch: str, sync_round) -> None:
    """出报之后那一段:条目化(图鉴条目)和 wiki 层(双链、汇总页、三张图谱)。

    跳过的三档各有各的理由,都不是「出报失败了就别跑」:
    · 这一轮压根没同步(`sync=False`,手点「直接生成」):没有批次可进,用户要的就是只出报;
    · 用户按了停止:停止是对整轮说的(口径同入库那一段);
    · 设置里关掉了:它烧额度,得让人关得掉。
    超预算不算:超预算的本意是「别再抓了」,而这一段不抓,消费的是已经入库的内容。

    红了就红在它自己这一项上(`_sync_issues` 会把它列进「N 项未完成」),不牵连任何一个
    来源:`channel` 留空只有 label。
    """
    if not batch:
        return
    if _state['stop_requested']:
        _state['channels'].append(
            {'channel': '', 'label': LIBRARY_LABEL, 'status': 'skipped',
             'detail': '已停止,未整理'})
        library_progress('skipped', f'{LIBRARY_LABEL}:已停止,未整理')
        return
    try:
        from kb.daily_run import load_settings
        if not load_settings()['library']:
            return
    except ScheduleUnreadable as e:
        # 读不出设置就不跑:这一段烧额度,「读不出来」证明不了用户开着它。
        # 但这一档要进「N 项未完成」(`_sync_issues` 读 `channels`):本来要整理而没做成。
        # 上面「用户自己关掉了」那一档不进这份名单,那是不做。
        _state['channels'].append(
            {'channel': '', 'label': LIBRARY_LABEL, 'status': 'skipped',
             'detail': f'读不出定时设置({e}),这一轮没整理'})
        library_progress('skipped', f'{LIBRARY_LABEL}:读不出定时设置({e}),这一轮跳过')
        return
    # 用户在同步中心那条线上点了「本次跳过」:这一批不整理,如实记一项。
    from kb import pipeline_flow as flow
    if not flow.enter(batch, 'tidy'):
        _state['channels'].append(
            {'channel': '', 'label': LIBRARY_LABEL, 'status': 'skipped',
             'detail': '本次跳过'})
        library_progress('skipped', f'{LIBRARY_LABEL}:本次跳过')
        return
    try:
        _library_run(batch, sync_round)
    finally:
        flow.leave(batch, 'tidy')


def _library_run(batch: str, sync_round) -> None:
    # 进度写自己那一格(`progress=library_progress`),不写日报的 phase/detail:写同一格会把
    # 已经确定的 done/failed 改写成「同步中」,没出来的日报被报成「日报已生成」。
    entry = sync_round(
        LIBRARY_STAGES, None, LIBRARY_LABEL,
        time.monotonic() + LIBRARY_BUDGET,
        halted=lambda: bool(_state['stop_requested']), batch=batch,
        progress=library_progress)
    _state['channels'].append(entry)
    # 终态落回自己那一格,否则它永远停在「同步中」(`quiet`:收尾那句已经进过日志了)。
    library_progress('failed' if entry['status'] == 'error' else 'done',
                     f'{LIBRARY_LABEL}:{entry["detail"]}', quiet=True)


def library_tail(batch: str, sync_round, verdict: str) -> None:
    """出报之后那一段的完整收尾:结论记进同步中心 → 跑整理 → 关批次。

    这里面每一步炸了都不许挡住后面的步骤:后面压着 `close_batch`(不关的话下一轮管道运行
    被算进一个早就结束的批次)和调用方的 `_release_round`(唯一把日报的 `running` 放回
    False 的地方)。整理红了就红在它自己那一项上,不牵连任何一个来源。

    `verdict` 是日报这一轮的结论(那句收尾文案),要在同步中心也看得见(见
    `docs/decisions/sync-schedule.md`):按我们自己这一批的身份记进批次账本、记完立刻发布
    (理由在 `pipeline_batch.batch_note`)。记不上就在日报自己的日志里说一句,不许静默丢掉。
    """
    from kb import pipeline as pl
    try:
        if not pl.batch_note(verdict, batch) and batch:
            _log('这一轮的结论没能记进同步中心:这一批已经不在了')
        library_round(batch, sync_round)
    except Exception as e:                       # noqa: BLE001 - 理由见 docstring
        _state['channels'].append(
            {'channel': '', 'label': LIBRARY_LABEL, 'status': 'error',
             'detail': f'整理中断:{e}'[:400]})
        library_progress('failed', f'{LIBRARY_LABEL}:整理中断({e})')
    finally:
        # 发布不成不是日报的失败,但不许咽下去(见 `amend_done`)。
        if issue := pl.close_batch():
            _log(f'同步结果未发布:{issue}')
            amend_done(f'；{issue}')
