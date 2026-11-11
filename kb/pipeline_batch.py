# -*- coding: utf-8 -*-
"""业务批次:一轮日报 = 几次管道运行(同步一轮 + 出报之后整理一轮),而「最近一次运行」只有一个位子。

把几轮管道运行归成一个业务结果:内存权威、批次账本、发布资格。

依赖方向只有一个:本模块 → `pipeline_state` / `pipeline_merge`(那边只延迟 import 反过来
的方向)。公开名(`open_batch` / `close_batch` / `PublishRefused`)直接从本模块取,不许在
`pipeline_state` 再导出一次 —— 那会引回模块级互相 import。

锁只有 `ps._lock` 那一把,不许在这边另开:`_end_run` 进锁之后才调 `_publish_in_batch`,
「写哪一份、内存权威换成谁」必须和这一轮的终态在同一个临界区里。

硬约束见 `docs/decisions/sync-schedule.md` 的第一节:这边写错多半是静默把一整批的失败
显示成成功,重试救不回来。
"""
from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy

from kb import pipeline_flow as flow
from kb import pipeline_state as ps
from kb.pipeline_merge import _merge_runs


# 「最新那一轮」的权威在内存里,磁盘只是重启之后的后路(主口径在 `last_result()` /
# `_latest_locked()`)。这里补批次那一档:几轮合并出来的汇总不是任何一个 `_state`,
# 而它才是这一刻的最新。落盘失败不影响它当权威。
_aggregate: dict | None = None
# 汇总属于某一个状态文件:`_state_file()` 指向别处(切数据目录)时一律作废。
_aggregate_file = None
# 这一份权威实际合并了哪几轮,在发布那一刻记下。「权威位上有东西」证明不了「它覆盖了
# 整批」:单轮写失败时躺在这儿的是那一轮自己的快照(见 `_save_own`)。
_covered: frozenset[str] = frozenset()


def _remember_aggregate(payload: dict | None, covers: Iterable[str] = ()) -> None:
    """记下(或清掉)这一批的汇总,连同它实际合并了哪几轮(`covers`)。

    独立的一轮收尾时要清:否则它比 `_state` 旧却还当着权威。
    `covers` 缺省空集是安全方向:历史那边据此顶掉行,多顶是删掉别人唯一的副本。
    """
    global _aggregate, _aggregate_file, _covered
    _aggregate = deepcopy(payload) if payload else None
    _aggregate_file = ps._state_file()
    _covered = frozenset(covers) if payload else frozenset()


def _batch_round_ids() -> set[str]:
    """这一批里已经各自落过盘的那几轮的身份(含正在收尾这一轮);发布资格和 `covers` 共用。"""
    return {r.get("run_id") for r in _batch_runs if r.get("run_id")}


def _batch_aggregate() -> dict | None:
    return _aggregate if _aggregate_file == ps._state_file() else None


def _aggregate_covers() -> frozenset[str]:
    """内存里那份权威实际合并了哪几轮。空集 = 它只代表自己那一轮(独立的一轮、发布被拒
    之后的局部结果都没合并过任何人)。`_state_file()` 指向别处时作废。"""
    return _covered if _aggregate_file == ps._state_file() else frozenset()


# 本进程上一轮收尾的身份。在 `_end_run` 的收尾处记,所以 `_publish_in_batch` 读到的
# 是我们这一轮之前那一轮 —— 批次资格判据要的正是它(见 `_publish_right`)。
_last_settled = ""
_last_settled_file = None


def _remember_settled(run_id: str) -> None:
    global _last_settled, _last_settled_file
    _last_settled, _last_settled_file = run_id, ps._state_file()


def latest_run_id() -> str:
    """本进程上一轮收尾的身份。空串 = 这个进程还没见过任何一轮收尾(或者换库了)。"""
    return _last_settled if _last_settled_file == ps._state_file() else ""


def _with_persist_issue(payload: dict, issue: str) -> dict:
    """把"这份结果没写进磁盘"记进它自己:`persist_issue` 一格(面板直接显示)+ 一行日志。"""
    from kb.pipeline_lanes import trim
    payload = {**payload, "persist_issue": issue,
               "log": trim([*(payload.get("log") or []), ps._stamp(issue)])}
    ps._log(issue)
    return payload


# ── 业务批次账本 ──────────────────────────────────────────────────────────
# 子轮一收尾就把整批的汇总写进去,不许先写它自己、等日报那边稍后补回:进程在这中间
# 退出的话,前几轮的失败和「重试失败项」就没了。账本由 `_end_run` 喂。
_batch_id = ""              # 开着的批次身份,空串 = 没有批次
_batch_runs: list[dict] = []        # 这一批里已经收尾的子轮终态,按时间顺序
_batch_issue = ""           # 这一批**当前**没能发布出去的原因,空串 = 一切正常
# 这一批自己的事件(落盘失败/恢复),必须跟子轮的日志分开存:每一轮的合并都从子轮账本
# 重新拼日志,只追加到当轮合并结果里的话下一轮发布之后就没了。
_batch_notes: list[str] = []
# 这一批是谁起的(`open_batch(kind=...)`),合并时写进 `run_kind`。空串 = 一次普通同步。
# 只在 `open_batch` 里设、`close_batch` 里清,否则下一批会继承上一批的身份。
_batch_kind = ""
# 这一批发布到第几版(`_publish_merged` 每进一次加一):身份不变而结论变了时,前端靠它
# 知道该重取(`pipeline_payload.own_revision`)。同样只在 `open_batch` / `close_batch` 里清。
_batch_rev = 0
# 日报那边已经关过这一批,可这一批还有一轮在跑。这时不能当场关(账本一清,那一轮收尾时
# 会按一次普通同步落盘),只记下「关了」,由那一轮自己在收尾时关(`_publish_in_batch`)。
_batch_closing = False
# 等最后一轮收尾的那几批,按批次身份各存一本账:开新批时把还在等的旧批挪到这里,
# 由它那一轮收尾时取出来发布(`_publish_in_batch`)。
_parked: dict[str, dict] = {}
_BOOK = ("_batch_id", "_batch_runs", "_batch_issue", "_batch_notes", "_batch_kind",
         "_batch_rev", "_batch_closing")


def _book() -> dict:
    return {name: globals()[name] for name in _BOOK}


def _load(book: dict) -> None:
    globals().update(book)


def _remember_batch_note(note: str) -> None:
    """把一条保存事件记进批次账本(正在收尾的这一轮属于当前批次才记)。
    两个写出口(普通保存、汇总保存)都要记:合并是从子轮账本重新拼日志的。"""
    if _batch_id and ps._state.get("batch") == _batch_id:
        _batch_notes.append(ps._stamp(note))


_batch_seq = 0


def batch_note(note: str, batch: str) -> bool:
    """往这一批的日志里记一行人话,并且立刻发布一次。返回「记上了没有」。永不抛。

    给的是「这一批里发生了、但不属于任何一个阶段」的事(日报没出来、库整理被跳过)。
    - 身份认调用方手里那个 `batch`,不认全局管道当前那一批(出报期间可能被别人换掉)。
    - 记完就发布、历史副本一起写(`archive=True`):后面可能没有子轮来捎带。
    - 发布成没成不改返回值:原因进 `_batch_issue`,由 `close_batch` 的调用方说出来。
    - 不许抛:它在 `_run` 的 `finally` 里跑。
    """
    with ps._lock:
        if not batch or batch != _batch_id:
            return False
        _batch_notes.append(ps._stamp(note))
        # 一轮子轮都还没收尾时没有可发布的汇总:这行字留在账本里,有子轮收尾时一起出去。
        if _batch_runs:
            _publish_merged(archive=True)
        return True


def open_batch(kind: str = "") -> str:
    """开一个业务批次,返回它的身份 —— 交给 `start_pipeline(batch=...)`。

    `kind` 原样写进合并结果的 `run_kind`(日报传 `"daily"`)。
    和 `close_batch()` 成对,调用方放在 try/finally 里:不关的话下一轮管道运行会被
    算进一个早就结束的批次。
    身份跨进程唯一(带 `ps._RUN_EPOCH`):它还是当日抓取账本里「一次业务抓取」的键,
    那份账本跨重启留着,进程内自增会撞号。
    """
    global _batch_id, _batch_runs, _batch_issue, _batch_notes, _batch_seq
    global _batch_kind, _batch_rev, _batch_closing
    with ps._lock:
        if _batch_id and _batch_closing:
            _parked[_batch_id] = _book()       # 还在等它最后那一轮收尾,别清
        _batch_seq += 1
        _batch_id, _batch_runs = f"batch-{ps._RUN_EPOCH}-{_batch_seq}", []
        _batch_issue, _batch_notes, _batch_kind, _batch_rev = "", [], kind, 0
        _batch_closing = False
        return _batch_id


def close_batch() -> str:
    """关掉批次,返回它没能发布出去的原因(空串 = 发布正常)。这里不写盘。

    这一批还有一轮在跑时不当场关(`_batch_closing`):由那一轮收尾时合并发布一次再关
    (「在跑」和「收尾」在同一把锁里判、做)。推迟关的那一刻先把交卷时的样子写进历史
    (`_archive_provisional`):结论不许只活在内存里。
    """
    global _batch_closing
    with ps._lock:
        if _batch_id and ps._state.get("running") and ps._state.get("batch") == _batch_id:
            _batch_closing = True
            _archive_provisional()
            return _batch_issue
        issue = _batch_issue
        _close_locked()
        return issue


def _close_locked() -> None:
    global _batch_id, _batch_runs, _batch_issue, _batch_notes, _batch_kind, _batch_rev
    global _batch_closing
    _batch_id, _batch_runs = "", []
    _batch_issue, _batch_notes, _batch_kind, _batch_rev = "", [], "", 0
    _batch_closing = False


def batch_live(batch: str) -> bool:
    """`batch` 还开着(含「日报关过了、还有一轮在跑」那一档)。它的类型计划要活到这时候。"""
    with ps._lock:
        return bool(batch) and (batch == _batch_id or batch in _parked)


#: 交卷那一刻还没落定的那几步,临时记录上写的话。
PROVISIONAL = "日报交卷时这一步还在后台跑；这一条是交卷那一刻的记录，跑完会换成最终结论"


def _archive_provisional() -> None:
    """日报交卷、这一批还有一轮在跑:当场把这一批连同日报的结论写进历史。已持 `ps._lock`。永不抛。

    那一轮收尾时整批会再发布一次,身份相同,原位顶掉这一条。
    只写历史,不写状态文件:状态那一份喂「重试失败项」的派生,没跑完的记录不许当成
    「最近一次运行」。还没落定的那几步记成 `stopped`、结果账里不带,不带完成序号
    (恢复不拿它当顺序凭据)。写不上的原因并进 `_batch_issue`。
    """
    global _batch_issue
    try:
        from kb.pipeline_persist import run_record   # 延迟:同 `_archive_refused`
        snap = deepcopy(ps.run_payload())
        snap.update(run_seq=0, seq_gen=None, finished_at="")
        for stage in snap["stages"].values():
            if stage.get("status") in ("running", "pending"):
                stage.update(status="stopped", detail="；".join(
                    x for x in (PROVISIONAL, stage.get("detail")) if x))
        snap["results"] = {step: {ch: cell for ch, cell in cells.items()
                                  if cell.get("status") not in ("running", "pending")}
                           for step, cells in (snap.get("results") or {}).items()}
        merged = _merge_runs([*_batch_runs, snap], _batch_notes, _batch_kind)
        told = flow.record(_batch_id)
        if told:
            merged["flow"] = {"run": merged.get("run_id", ""), **told}
        ps._save_history(run_record(merged))
    except Exception as e:                         # noqa: BLE001 - 见 docstring
        why = (f'日报交卷时这一批还有一轮在跑，交卷那一刻的结论没能写进同步历史({e})；'
               '那一轮收尾之前重启的话，历史里看不到这一次日报')
        _batch_issue = f'{_batch_issue};{why}' if _batch_issue else why


def round_key() -> tuple[str, str]:
    """这一刻属于哪一次业务抓取(当日抓取账本的键),外加它的哪个子轮。

    有批次身份就用它(N 次管道运行算一次抓取),没有批次的独立运行用自己的 run id;
    子轮身份一律是这次运行自己的 `run_id`。两样身份必须在同一处算出来。

    「在跑」要由 `running` 证明,不能只看 `batch` / `run_id` 还在不在:那两个字段收尾后
    故意留着,空闲时是上一轮的身份。盖错批次号救不回来(下游是首次说了算),拿不准就
    返回空串(「说不清」)。
    """
    if not ps._state.get("running"):
        return ("", "")
    batch, run_id = ps._state.get("batch"), ps._state.get("run_id")
    return (str(batch or run_id or ""), str(run_id or ""))


def _save_own() -> None:
    """只写这一轮自己那份:独立的一轮,以及一批的头一轮(那时它自己就是整批)。

    - 先重设内存权威:否则上一批的汇总还当着最新。
    - 写失败原样抛给 `_end_run`(它据此诊断两份留档),这里不许吞。抛之前把这一轮自己
      的快照连同 `persist_issue` 记成权威;它一轮都没合并,所以 `covers` 留空。
    - 要不要记进批次账本只由 `_remember_batch_note` 判,不在调用处再判一遍。
    """
    _remember_aggregate(None)
    try:
        ps._save_last_run()
    except Exception as e:                         # noqa: BLE001 - 原样抛给 _end_run
        note = (f'这一轮的结果没能写进磁盘({e});本进程内照常可查,'
                '重启后会退回上一次写成功的那一份')
        _remember_batch_note(note)
        _remember_aggregate(_with_persist_issue(ps.run_payload(), note))
        raise


def _publish_in_batch() -> None:
    """子轮收尾时写状态文件那一份。只在 `_end_run` 里调(已持 `_lock`)。

    不属于任何批次、或者这一批的头一轮:走 `_save_own`。往后每一轮都把整批合并着写。
    写失败一律抛给 `_end_run`;不许退回去写当前子轮那一份局部结果。
    """
    batch = ps._state.get("batch")
    if batch and batch in _parked:
        # 日报交卷之后又开了新的一批:这一轮属于挪到一边的那一批,用它自己那本账发布,
        # 发完它就关了(不再放回);当前那一批原样换回来
        current = _book()
        _load(_parked.pop(batch))
        try:
            _publish_round()
        finally:
            _load(current)
        return
    if not _batch_id or batch != _batch_id:
        _save_own()
        return
    try:
        _publish_round()
    finally:
        if _batch_closing:
            # 日报那边已经关过这一批了(见 `close_batch`):这一轮是它最后一个写入者
            _close_locked()


def _publish_round() -> None:
    _batch_runs.append(ps.run_payload())
    # 头一轮自己就是整批 —— 除非日报已经交卷:那一刻这一批的结论(`batch_note`)只在
    # 账本里,这一轮又是最后一轮,只写自己那份就把它连同「日报」这个身份一起丢了
    first = len(_batch_runs) < 2
    if first and not _batch_closing:
        _save_own()
        return
    # 资格冲突和 I/O 故障分开判:I/O 那一档不许按「别人更新了」退回去写局部结果,
    # 那会把整批的失败连同重试名单抹掉。
    # `archive=False`:历史那一份紧接着由 `_end_run` 自己写。
    err = _publish_merged(archive=False, first=first)
    if isinstance(err, PublishRefused):
        # 没资格:期间有更新的一轮独立运行收尾。退回只写自己那一份(这一轮确实是此刻
        # 最新的;把前几轮合进去等于拿更早的结果盖掉它)。
        _save_own()
        return
    if err is not None:
        raise err                                  # 写盘炸了:原样抛给 `_end_run`


def _publish_merged(*, archive: bool, first: bool = False) -> Exception | None:
    """把整批(已收尾的子轮 + 批次事件)合并着发布一次。已持 `ps._lock`。

    返回 None = 发布成功;`PublishRefused` = 没资格;其它异常 = 写盘炸了。原因已经记进
    `_batch_issue`,调用方只决定自己那一步还要不要做。
    `archive`:历史那一份副本要不要这里写。故意没有缺省值:子轮收尾传 False(`_end_run`
    紧接着会写),批次事件传 True(它后面没有子轮)。
    `first`:正在收尾的是这一批的头一轮,不问资格。
    发布资格、合成什么、谁当权威、覆盖了哪几轮,口径只有这一份。
    """
    global _batch_issue, _batch_rev
    # 每一次发布都是新的一版,被拒、写盘炸了也一样(那两档照样会改历史或内存汇总)。
    _batch_rev += 1
    try:
        if not first:
            _publish_right(_batch_round_ids())
    except PublishRefused as e:
        _batch_issue = e.reason
        # 没资格当「最近一次运行」不等于没资格补全自己那条历史(`ps.update_history_round`)。
        if archive:
            _archive_refused()
        return e
    merged = _merged()
    try:
        ps._write_state(merged)
    except Exception as e:                         # noqa: BLE001 - 见 docstring
        # 不退回去写局部结果:盘上那份是这一批上一轮的汇总,原样留着就是最好的后路。
        _batch_issue = f'这一批的同步结果没能写进磁盘({e})'
        note = (f'{_batch_issue};本进程内照常可查,'
                '重启后会退回上一次写成功的那一份')
        # 直接追加,不走 `_remember_batch_note`:全局管道已被别人接替时那份判据会丢掉这行。
        _batch_notes.append(ps._stamp(note))
        _remember_aggregate(_with_persist_issue(merged, note),
                            covers=_batch_round_ids())
        # 状态那一份写不进去不代表历史也写不进去:两份分别尝试。
        if archive:
            _archive_merged()
        return e
    # 发布成功就解除之前那句警告(原因留在运行日志里)。
    _batch_issue = ""
    _remember_aggregate(merged, covers=_batch_round_ids())
    if archive:
        _archive_merged()
    return None


def _merged() -> dict:
    """整批合并那一份(`_merge_runs`),外加这一批的类型计划(`pipeline_flow`)和修订号。

    计划取活的那一份,不取子轮收尾时的快照;计划已经收掉了就不带。计划和修订号的身份
    都写成合并结果的 run id(消费方只认对得上的那一份)。
    """
    merged = _merge_runs(_batch_runs, _batch_notes, _batch_kind)
    told = flow.record(_batch_id)
    if told:
        merged["flow"] = {"run": merged.get("run_id", ""), **told}
    if _batch_rev:
        merged["revision"] = {"run": merged.get("run_id", ""), "n": _batch_rev}
    return merged


def _archive_refused() -> None:
    """发布被拒那一档:把这次的结论原位补进这一批自己那条历史。永不抛。

    走 `ps.update_history_round`(按身份原位替换,没有那一条就什么都不做),不能用
    `ps._save_history()`:它会把记录插到倒序清单的最前面。
    记录就地合一份,不走 `_run_record()`:被拒时内存里那格权威汇总没动过。
    没有那一条时不新增,原因并进 `_batch_issue`。
    """
    global _batch_issue
    try:
        from kb.pipeline_persist import run_record   # 延迟:同 `_run_record` 那条
        if ps.update_history_round(run_record(_merged())):
            return
        why = ('这一批在同步历史里还没有自己那一条,这次的结论没能补进去')
    except Exception as e:                         # noqa: BLE001 - 见 docstring
        why = (f'这一批的结论没能补进同步历史({e}),'
               '翻那一轮的历史记录看不到这一次的结论')
    _batch_issue = f'{_batch_issue};{why}' if _batch_issue else why


def _archive_merged() -> None:
    """把刚记下的那一版也写进历史副本。已持 `ps._lock`。永不抛。

    `ps._save_history()` 读的是内存里那份汇总,所以必须排在 `_remember_aggregate` 之后。
    按 run id 幂等。没资格发布那一档不走这里,走 `_archive_refused`(要原位更新、不插队)。
    写不上的原因并进 `_batch_issue`。
    """
    global _batch_issue
    try:
        ps._save_history()
    except Exception as e:                         # noqa: BLE001 - 见 docstring
        why = (f'这一批的同步结果没能写进历史({e}),'
               '同步中心那张历史清单上这一轮还是上一次写成功的样子')
        _batch_issue = f'{_batch_issue};{why}' if _batch_issue else why


class PublishRefused(Exception):
    """这一批没能发布出去。`reason` 是人话原因,调用方要把它说出来。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _publish_right(ours: set[str]) -> None:
    """这一批有没有资格替换「最近一次运行」。没资格就抛 `PublishRefused`。

    只管资格,不合并、不写磁盘。只有当「最近一次运行」仍是这一批里的某一轮时才有
    资格:期间收尾的另一轮独立运行比我们新,替换掉它会把它的失败和重试名单抹掉。
    """
    # 判据是内存里那份权威身份,不是磁盘:磁盘写会失败,盘上那份可能落后。
    latest = latest_run_id()
    if latest:
        if latest not in ours:
            raise PublishRefused(_taken_over(latest))
        return
    # 本进程还没见过任何一轮收尾:只能问磁盘,读不出来或形状不对都失败关闭
    # (口径同恢复那边的 `_saved_round_strict`)。
    try:
        current = ps._saved_round_strict() or {}
    except Exception as e:                         # noqa: BLE001 - 失败关闭,见上
        raise PublishRefused(
            f'读不出当前的「最近一次运行」({e}),不确定期间有没有更新的'
            '一轮收尾,这一批没有替换它') from e
    if current.get("run_id") and current["run_id"] not in ours:
        raise PublishRefused(_taken_over(current["run_id"]))


def _taken_over(other: str) -> str:
    """"被更新的一轮接替了"那句话。只说已经发生的事:不说同步中心显示的是哪一轮
    (那由最后收尾的那一轮决定)。"""
    return (f'期间已经有更新的一轮同步收尾({other}),这一轮日报的几段同步结果'
            '没有合并成一份发布;「最近一次运行」显示的是最后收尾的那一轮')
