# -*- coding: utf-8 -*-
"""管道运行状态:阶段进度、日志、最近一次结果的持久化。

单进程单管道,状态是一个模块级 dict,前端轮询 /api/pipeline/status 展示。
单独成模块,stages / retry / 编排三方才能都依赖它而不成环。
"""

from __future__ import annotations

import secrets
import threading
import time
from copy import deepcopy
from datetime import datetime

from kb import pipeline_lanes as _lanes
from kb import pipeline_open as _open
from kb import config
# 再导出:面板那句「保留最近 N 天」的公开入口(留档口径在 `pipeline_retention`)。
from kb.pipeline_retention import history_keep_days as history_keep_days
# 再导出,不许删:调用方按 `pipeline_state.xxx` 认这几个名字,`_end_run` 的收尾循环
# 读的也是本模块的全局。
from kb.pipeline_history import (
    _history_file as _history_file,
    _history_rounds_strict as _history_rounds_strict,
    _run_record as _run_record,
    _save_history as _save_history,
    load_history as load_history,
    update_history_round as update_history_round,
)
from kb import pipeline_results as _results
from kb.pipeline_payload import run_payload as _payload
from kb.pipeline_persist import (
    _SEQ_GEN,
    _dump_bytes,
    _load_json,
    _state_shape_ok,
    _load_json_strict,
    _newest_round,
    _seq_of,
    _write_atomic,
    result_version as _version_of,
    retry_notes as retry_notes,  # 失败名单那本账的读法:判据层一份,这里只是过一道
    row_key as row_key,          # 面板那条历史清单的公开入口,这里只是过一道
    valid_round as valid_round,  # 同上:历史端点标「这一行有效吗」过的也是它
    same_round as same_round,    # 同上:起跑核对问「这两份是不是同一轮」也过它
)


def _state_file():
    return config.data_dir() / "pipeline_state.json"


# 历史记录单独一个文件,不和 `_state_file()` 合并:状态文件喂「重试失败项」的范围派生,读错
# 一个字段就是静默不抓(docs/decisions/retry-scope.md),不为一个只读展示去动它的形状。
def _open_file():
    """开工标记,路径从 `_state_file()` 派生。"""
    return _state_file().with_name(f"{_state_file().stem}_open{_state_file().suffix}")


def mark_open(run: dict) -> str:
    """占住这一轮的持久化边界。空串 = 占住了;非空 = 这一轮不许起跑的理由。

    起跑入口都过这里,且在 `_lock` 里、`_state` 认下这一轮之前调(占不住就不用回滚)。
    """
    err = _open.mark(_open_file(), run)
    if err:
        _log(f'{err}没能落盘，这一轮没有起跑')
    return _open.NO_BOUNDARY.format(err=err) if err else ''

STAGES = ("crawl", "export", "index", "extract", "projects", "wiki")

_state: dict = {
    "running": False,
    "stop_requested": False,
    "stopped": False,
    # 这一轮运行的身份,永不复用:`running` 认不出跑的是哪一轮,「停/等我自己那一轮」靠它。
    "run_id": "",
    # 完成序号,跨进程单调:两份落盘可能记着不同轮次,恢复时靠它分谁更新(`_now()` 只到秒)。
    # 收尾时发(`_next_seq`),和终态一起落进两份。
    "run_seq": 0,
    # 发号世代,内存这份终态也要带:不带的话起跑核对只剩「内容逐字相同」那级兜底。
    "seq_gen": _SEQ_GEN,
    "current_stage": "",
    "started_at": "",
    "finished_at": "",
    "crawl_filter": {},
    # 导出阶段自己的来源范围,必须单独存:重试时 crawl 收窄到失败目标、export 照旧走原来的
    # 来源。只存收窄后的 crawl_filter,下一次重试会把仍然导出失败的来源摘掉。
    "export_filter": {},
    # 「重试失败项」要重试谁:{"run": 这一轮的身份, "channels": {来源: 失败名单}}。
    # 带着 run id,不必在每条启动路径上各清一次(`pipeline_segments.note_retry_targets`)。
    "crawl_retry": {},
    "run_kind": "",
    # 所属业务批次(`pipeline_batch.open_batch` 发的身份),空串 = 不属于任何批次。每条启动
    # 路径都要显式写一遍:`_state` 进程内常驻,不写就把上一轮的批次身份漏进下一轮。
    "batch": "",
    "planned_stages": None,
    # 每阶段: {status: pending/running/ok/skipped/error/stopped, detail: str}
    "stages": {s: {"status": "", "detail": ""} for s in STAGES},
    "log": [],          # 最近若干条进度行
}
_lock = threading.Lock()

# 进程自己那一截身份:历史落盘按 run id 去重,只用进程内序号的话重启后会顶掉上个进程的
# 同号记录。取「启动秒 + 随机两字节」而不是 pid(pid 会被复用)。
_RUN_EPOCH = f'{int(time.time()):x}{secrets.token_hex(2)}'
# 只为 run id 在进程内不重复;跟 `_state["run_seq"]`(跨进程单调的完成序号)不是一回事。
_id_seq = 0
# 本进程发出去的最大完成序号(磁盘上的最大值不一定盖得住它,见 `_next_seq`)。
_seq_hwm = 0

# 最近一次留档失败的异常类型,空串 = 成功。留档失败不算同步失败,但不许静默(面板要说一句)。
_persist_error = ''

# 已收尾的那几轮的终态,按 run id 存:等一轮同步的人(日报)在自己那一轮被接替之后只能
# 从这里拿结果,拿不到不许猜成「成功」。
_finished: dict[str, dict] = {}
# 只为「等的那一轮刚被接替」的窄窗口;跟历史的 `_HISTORY_DAYS`(按天留)不是一回事,不统一。
_FINISHED_KEEP = 8


def new_run_id() -> str:
    """给新一轮发一个身份。只在 `_lock` 里调。跨进程唯一:它也是历史落盘的去重键。"""
    global _id_seq
    _id_seq += 1
    return f'run-{_RUN_EPOCH}-{_id_seq}'


def run_result(run_id: str) -> dict | None:
    """那一轮运行的终态(还在跑、或已被挤出记录时回 None)。形状同 `get_state()` 的相关字段。"""
    with _lock:
        got = _finished.get(run_id)
        return deepcopy(got) if got else None


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# 几个来源同时跑时日志是几条线程一起写的:「追加 + 按类裁剪」要整段互斥。
_log_lock = threading.Lock()


def _log(msg: str) -> None:
    """记一行进度。来源线程说的打上它的标记,按类各留最近若干行(`pipeline_lanes`)。"""
    with _log_lock:
        _state["log"].append(_stamp(_lanes.tag(msg)))
        _state["log"][:] = _lanes.trim(_state["log"])


def _stamp(msg: str) -> str:
    # 带日期:日志跨天不清,只打时分秒会看不出是哪天跑的
    return f"[{datetime.now().strftime('%m-%d %H:%M:%S')}] {msg}"


#: 失败明细带进状态体的条数上限(历史积压场景可能一次几百篇)。
_FAILURES_KEEP = 50


def _cap_failures(entry: dict, failures: list[dict]) -> dict:
    """把失败明细放进阶段结果,截断了就把总数一起留下(否则面板把截断后的条数当全部)。

    重试名单另存(`crawl_retry`),不从这个数组反推。
    """
    entry["failures"] = failures[:_FAILURES_KEEP]
    if len(failures) > _FAILURES_KEEP:
        entry["failures_total"] = len(failures)
    return entry


def _stage(name: str, status: str, detail: str = "",
           failures: list[dict] | None = None) -> None:
    """failures: [{"title", "reason"}] 失败明细,面板卡片可展开查看。"""
    entry: dict = {"status": status, "detail": detail}
    if failures:
        _cap_failures(entry, failures)
    # 依赖方向单向(`pipeline_segments` → 本模块),所以只能在函数里 import。
    # 没在分段时 `fold` 返回 None,照原样写;合成对外结论的判据全在那边,这里不许再判一次。
    from kb.pipeline_results import note
    from kb.pipeline_segments import fold, publish_lock
    # 两份账:分段那份答「卡片怎么写」(各段合并,不带来源归属),结果账答「哪个来源这一步
    # 什么结论」(当日欠账按它算)。结果账记的必须是合并之前这一条。
    note(name, entry)
    # 并进自己那一段和发布合并卡片在同一把锁里(理由在 `publish_lock` 上)
    with publish_lock:
        folded = fold(name, entry, detail)
        if folded:
            entry, detail = folded
        _state["stages"][name] = entry
    # 来源几路并行:全库那几步开跑之后,后台还在跑的来源不许把「当前阶段」抢回抓取 / 导出。
    if status == "running" and not (_lanes.current() and _state.get("current_stage")
                                    not in ("", "crawl", "export")):
        _state["current_stage"] = name
    if detail:
        _log(f"{name}: {detail}")


def _next_seq() -> int:
    """给这一轮发一个完成序号,比磁盘上记着的任何一轮都大;证明不了就发 0。

    读不出来一律发 0,不许从 1 重新开始:0 表示「没有顺序凭据」(`_seq_of`),而一个看着
    合法的小整数会被恢复层当成「谁更晚」的证明,把更旧的一轮判成最新。
    `_seq_hwm` 是冗余带,别删:兜的是磁盘上的最大值比本进程发过的还小(截断、清理脚本)。
    """
    global _seq_hwm
    try:
        seen = [_seq_of(_saved_round_strict() or {})]
        seen += [_seq_of(r) for r in _history_rounds_strict()]
    except Exception:  # noqa: BLE001 - 理由就在上面那段:失证发 0
        return 0
    nxt = max(seen + [_seq_hwm]) + 1
    _seq_hwm = nxt
    return nxt


def _saved_round_strict() -> dict | None:
    """状态文件里那一轮的严格版:读不出来、形状不对都抛。发号和恢复共用它。"""
    raw = _load_json_strict(_state_file())
    if not _state_shape_ok(raw):
        raise ValueError(f'状态文件形状不对：{type(raw).__name__}')
    return raw


def run_payload() -> dict:
    """一轮运行的终态记录,落盘和按 id 留的是同一份(字段契约在 `pipeline_payload.run_payload`)。"""
    return _payload(_state)


def _write_state(payload: dict) -> None:
    """把一份结果落到状态文件:原子替换,不就地改写。普通一轮和批次汇总都过这里。"""
    _write_atomic(_state_file(), _dump_bytes(payload))



def _save_last_run() -> None:
    """持久化最近一次结果(`run_payload()`),重启 kb-web 后仍能看到。

    异常不在这里吞:由 `_end_run()` 统一兜住并记诊断(`persist_error()`)。
    """
    _write_state(run_payload())



# 三份留档的人话名字(给用户看的那句日志用)。取时带兜底(`.get`):漏加一行只是名字难看,
# 不许让 KeyError 从收尾里逃出去。
_SAVE_LABEL = {'_publish_in_batch': '同步结果', '_save_daybook': '当日账本',
               '_save_history': '历史记录'}


def _save_daybook() -> None:
    """把这一轮折进今天那份账本(「重试失败项」的计划和范围从它派生)。

    折的是这一轮自己的终态,不是整批合并那一份(理由在 `pipeline_daybook` 模块头)。
    延迟 import:账本层在模块级 import 本模块。
    """
    from kb.pipeline_daybook import fold
    fold(run_payload())


def persist_error() -> str:
    """最近一次留档失败的异常类型,空串 = 没失败。"""
    return _persist_error


def load_last_run() -> dict | None:
    """上一轮的终态,磁盘那一份;读不出来一律 `None`。活着的进程里用 `last_result()`。"""
    raw = _load_json(_state_file())
    return raw if isinstance(raw, dict) else None


# 恢复的结果:'' = 还没恢复成功(含这次读不通,下一次再试),'ok' = 已恢复完或确认从没跑过。
# 懒做,不在模块级做(数据目录调用时才解析)。
_restored = ''

# 恢复得不完整时记一笔,空串 = 完整(取值见 `restore_gap`)。
_restore_gap = ''

# 从历史恢复那一轮时它记录里的来源摘要:`(run_id, scopes)`,None = 没有。故意不进 `_state`
# (否则每条起跑路径都要清一次);只在展示口径上附回、认 id。
_restored_scopes: tuple[str, list] | None = None


def restore_gap() -> str:
    """手上这一份终态可信到什么程度。空串 = 可信的最新且完整;跑完一轮就清空。

    五档非空值都意味着「重试失败项」不能起跑(闸在 `pipeline_retry.start_retry_failed`):
    - `'scope'`   挑中的是历史那一份:展示是对的,但没有导出范围和失败名单
    - `'unknown'` 有一份读不出来,核对不了哪一轮更新;展示的那一份可能是旧的
    - `'order'`   两份各记着不同的一轮,先后证明不了
    - `'lost'`    有一轮开工过,而磁盘上最新那一份不是它(它的终态没落下来)
    - `'broken'`  最新那一轮的留档渲染不了,展示退回到读得出来的更早那一份
    """
    return _restore_gap


def _restore_once() -> None:
    """把磁盘终态恢复进 `_state`(`last_result()` 和起跑核对都建在它上面)。一律在 `_lock` 外面调。

    两份落盘都要核对,不能只信状态文件:最新那一轮可能只在历史里。历史那份没有重试派生
    字段,取它时记 `_restore_gap` 让重试拒绝起跑,不许静默退回上一轮的范围
    (docs/decisions/retry-scope.md)。
    """
    global _restored, _restore_gap, _seq_hwm, _restored_scopes
    if _restored:
        return
    with _lock:
        # 已经跑过(或正在跑)就不是「刚启动」,磁盘那份不该盖掉内存里的。
        if _state["running"] or _state.get("finished_at"):
            _restored = 'ok'
            return
        try:
            # 形状不对和读不出来同一档:当成「这份副本没有」就静默认可了另一份,而它可能是旧的。
            saved = _saved_round_strict()
            runs = _history_rounds_strict()
        except Exception:  # noqa: BLE001 - 理由在 `_load_json_strict` 的 docstring
            # 读不通不许固化成「从没跑过」(下一次读状态时再试);这一刻手上那一份不可信
            # (另一份核对不了),要报出来并拦住重试。
            _restore_gap = 'unknown'
            return
        pick, gap = _newest_round(runs, saved)
        # 现存的候选不等于发生过的全部运行:两份终态都没写上时磁盘上没有这一轮,
        # 靠开工标记补上这一句(见 `pipeline_open`)。
        og = _open.gap(_open_file(), [saved, *runs])
        if og == 'unknown':
            # 读不出来不是「不存在」,同样不许固化:下一次读状态时再试。
            _restore_gap = 'unknown'
            return
        if og:
            gap = og
        if not isinstance(pick, dict) or not pick.get("finished_at"):
            # 「挑不出来」不等于「从没跑过」(留档可能坏到渲染不了):欠账原样记下,否则重试会按
            # 磁盘上的旧范围抓。坏正文不会自己变好,所以算恢复做完、不再试。
            _restore_gap = gap
            _restored = 'ok'
            return
        for key in ("started_at", "finished_at", "run_kind", "planned_stages",
                    "run_id", "run_seq", "log"):
            if key in pick:
                _state[key] = deepcopy(pick[key])
        # 出处跟着那一轮走,不许沿用内存里的默认值:恢复回来的可能是旧格式记录(没有这个
        # 字段),不覆盖它就冒充成当前世代。
        _state["seq_gen"] = pick.get("seq_gen")
        # 恢复来的那一轮同时抬高水位(冗余带:发号读的是磁盘不是内存)。
        _seq_hwm = max(_seq_hwm, _seq_of(pick))
        _state["stopped"] = bool(pick.get("stopped", False))
        # 结果账(`results`)、类型计划(`flow`)、修订号(`revision`)也要恢复:丢了结果账,
        # 降级规划会把已经成功的来源也算成欠着;丢了修订号,状态的版本对不齐历史那一行。
        for key in ("stages", "crawl_filter", "export_filter", "crawl_retry",
                    "results", "flow", "revision"):
            got = pick.get(key)
            # 历史那份没有 `export_filter` / `crawl_retry`:留空,不沿用上一轮的(错一个就是
            # 静默不抓)。没有 `results` 的存量记录同理,空账折账时退回保守档。
            _state[key] = deepcopy(got) if isinstance(got, dict) else {}
        # 历史记录里的来源摘要要接着带上:历史不存 `export_filter`,「只补导出」那一轮的来源
        # 从恢复回来的内存里派生不出来(docs/decisions/pipeline-history.md)。
        told = pick.get("scopes")
        _restored_scopes = ((_state.get("run_id", ""), deepcopy(told))
                            if isinstance(told, list) and told else None)
        _restore_gap = gap
        _restored = 'ok'


def _with_restored_scopes(run: dict) -> dict:
    """给恢复那一轮附回它历史记录里的来源摘要。只认同一轮:run_id 对不上不附(否则是冒充)。"""
    if not _restored_scopes or run.get("scopes") is not None:
        return run
    run_id, scopes = _restored_scopes
    if run.get("run_id", "") == run_id:
        run["scopes"] = deepcopy(scopes)
    return run


def result_version(run: dict | None = None) -> str:
    """「现在这一屏是哪个版本」。判据在 `pipeline_persist`,这一层只负责缺省拿当前运行状态。"""
    return _version_of(_state if run is None else run)


def last_result() -> dict:
    """「最新那一轮的终态」只有这一份口径,展示和重试都从这里取。

    优先内存(收尾后 `_state` 就是终态;磁盘那份只给重启恢复,它写失败不改变谁是最新)。
    `running` 时回退磁盘:内存里是正在跑的这一轮,这一档要的是「上一轮」。
    """
    _restore_once()
    with _lock:
        return _latest_locked()


def _latest_locked() -> dict:
    """同一件事,调用方已持有 `_lock` 的版本:起跑的并发核对和展示必须走同一份口径。"""
    # 判据是收尾时间,不是身份:恢复进来的旧格式记录没有 `run_id`,一样是已收尾的终态。
    if not _state["running"] and _state.get("finished_at"):
        # 一轮日报的几次管道运行合并出来的汇总才是这一刻的最新(`_state` 只剩最后那个子轮)。
        # 独立的一轮收尾时它已经被清掉(`pipeline_batch._remember_aggregate`)。
        from kb.pipeline_batch import _batch_aggregate    # 延迟 import,同上
        batch = _batch_aggregate()
        if batch is not None:
            return deepcopy(batch)
        # 来源摘要附在副本上,`_state` 自己一格都不多。
        return _with_restored_scopes(deepcopy(_state))
    # 回落到磁盘那份时要过同一道形状判据(`valid_round`):`load_last_run()` 是宽口径的,
    # 不加这道,被恢复拒掉的记录会从这里原路进来。宁可报「尚无运行记录」。
    disk = load_last_run()
    return disk if valid_round(disk) else {}


def get_state() -> dict:
    _restore_once()
    return deepcopy(_state)


def request_stop(run_id: str = "") -> bool:
    """请求停止:当前执行中的阶段结束后,不再启动后续阶段。

    `run_id` 非空时只停这一轮(对不上 = 自己那一轮已结束,不许停别人起的);空串 = 停当前这一轮。
    """
    with _lock:
        if not _state["running"]:
            return False
        if run_id and _state.get("run_id") != run_id:
            return False
        if not _state.get("stop_requested"):
            _state["stop_requested"] = True
            _log("已请求停止：当前执行中的阶段结束后，不再启动后续阶段")
        return True


def _end_run() -> None:
    # 延迟 import:批次层和分段账本都在模块级 import 本模块。
    from kb.pipeline_batch import _publish_in_batch, _remember_settled
    from kb.pipeline_segments import clear_segments
    with _lock:
        # 分段账本收尾时一定要清:留着的话下一轮的第一条汇报会被并进上一轮的段里。
        clear_segments()
        stopped = bool(_state.get("stop_requested"))
        _state["stopped"] = stopped
        for name, stage in _state["stages"].items():
            if stage["status"] in ("pending", "running"):
                _stage(name, "stopped" if stopped else "error",
                       ("已停止，未继续执行" if stopped else "流程中断，未完成")
                       + (" · " + stage["detail"] if stage.get("detail") else ""),
                       failures=stage.get("failures"))
        _state["current_stage"] = ""
        _state["finished_at"] = _now()
        # 落盘之前发完成序号,两份都带上它。出处(`seq_gen`)在定稿时署名:恢复会把它改成
        # 被恢复那一轮的出处(可能是 None),不盖回来内存这份终态就一直失证。
        # 起跑入口署的是开工时的出处,这里署的是定稿时的,两件事,别删。
        _state["seq_gen"] = _SEQ_GEN
        _state["run_seq"] = _next_seq()
        # 结果账搬进 `_state` 要在三份留档之前:`last_result()` 在活进程里返回的是 `_state`,
        # 历史那一份读的也是它(`run_record(ps._state)`,不走 `run_payload()`)。
        # 晚一步,历史存进去的就是空账,恢复回来已经抓成的来源又被算成欠着。
        _state["results"] = _results.snapshot()
        _log("同步已停止，已完成的结果保留" if stopped else "管道结束")
        # 留档失败不许把一轮做完的工作变成「永远进行中」:三份落盘都是旁路,收尾那几件事
        # 钉在下面的 `finally` 上,不靠枚举异常类型。
        global _persist_error, _restore_gap
        # 这一轮在本进程里跑完,内存终态带着完整的重试派生字段:恢复欠账到此为止。
        _restore_gap = ''
        try:
            # 三份分别尝试、分别诊断,不许串在一个 try 里(一份写失败不许带着跳过另一份)。
            # 顺序按承重排:状态和当日账本喂「重试失败项」的派生,历史只给人翻。
            errs = []
            # 状态那一份走批次层:批次的第 2 轮起写的是整批合并那一份(`_publish_in_batch`)。
            for save in (_publish_in_batch, _save_daybook, _save_history):
                try:
                    save()
                except Exception as exc:  # noqa: BLE001 - 理由就在上面那段
                    errs.append(type(exc).__name__)
                    _log(f'结果没能留档（{type(exc).__name__}）：'
                         f'{_SAVE_LABEL.get(save.__name__, save.__name__)}'
                         '这一份没写上，同步结论不受影响')
            _persist_error = ' / '.join(errs)
            # 都写上了才清开工标记:任一份失败就留着,下一次启动据它报失证
            # (误报顶多多跑一轮完整同步,漏报是那一轮查不出来)。
            if not errs:
                _open.clear(_open_file())
        finally:
            # 收尾状态按 run id 留一份,再把 running 放下:等这一轮的人晚一步来取也拿得到。
            run_id = _state.get("run_id") or ""
            if run_id:
                # 跟落盘那份同一个契约(`run_payload`):少一个字段,按 id 取的调用方就合并不进去。
                _finished[run_id] = run_payload()
                for old_id in list(_finished)[:-_FINISHED_KEEP]:
                    del _finished[old_id]
            # 结果账清在三份留档和按 id 那一份都取完之后(它们靠 `run_payload()` 把它带出去);
            # 也不许不清:下一轮会拿上一轮的结论清欠账。
            _results.clear()
            # 「上一轮收尾是谁」在这里记(批次资格判据读它):所以上面 `_publish_in_batch`
            # 读到的是这一轮之前那一轮。
            _remember_settled(run_id)
            _state["running"] = False
