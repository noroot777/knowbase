# -*- coding: utf-8 -*-
"""重试失败项:按上次运行的失败状态编排 回填空正文 → 重建索引 → 重跑提取。

硬约束见 `docs/decisions/retry-scope.md` 第一节,改这块之前先读。

面板上那个全局「重试失败项」按钮的后端。计划由 retry_failed_plan 推导,
执行复用 kb.pipeline_stages 里的阶段函数。
"""

from __future__ import annotations

import os
import subprocess
import threading
from copy import deepcopy
from pathlib import Path

from kb import pipeline_daybook as daybook
from kb import run_trigger
from kb.collectors import active_collector, channel_labels, retry_narrower
from kb.pipeline_state import (
    _SEQ_GEN,
    STAGES,
    _end_run,
    _latest_locked,
    _lock,
    _log,
    _now,
    _stage,
    _state,
    last_result,
    mark_open,
    new_run_id,
    restore_gap,
    same_round,
    retry_notes,
)
from kb.pipeline_stages import (
    crawl_channels,
    _run_crawl,
    _run_export,
    _run_extract,
    _run_index,
    _run_projects,
    _run_wiki,
)
# 「算失败」「算执行过」两份判据住在 `kb.pipeline_verdict`,这里原样再导出。
from kb.pipeline_verdict import stage_failed, stage_ran  # noqa: F401

# 正文回填脚本是可选外挂(仓库里不带):配了 KB_REFILL_SCRIPT 就用,没配整段不做。
_REFILL_ENV = "KB_REFILL_SCRIPT"


def refill_script() -> Path | None:
    """配置好的回填脚本路径(绝对路径);没配返回 None。永不抛:解析失败就把原字符串
    交回去,由 `_run_refill` 的 `is_file()` 去报 —— 抛出去会冒到 HTTP 层,带走同一轮的
    index / extract。

    现读环境变量。必须在这里变成绝对路径(跑它时 `cwd` 是脚本所在目录,检查和执行要
    共用一个路径);只用字符串层面的 `abspath`,不用 `resolve()`(符号链接成环会抛)。
    """
    raw = os.environ.get(_REFILL_ENV, "").strip()
    if not raw:
        return None
    try:
        return Path(os.path.abspath(Path(raw).expanduser()))
    except (OSError, RuntimeError, ValueError):
        return Path(raw)


def _run_refill() -> None:
    """子进程跑回填脚本(重抓 dr-gzh 树里正文为空的 md),占用 export 卡片展示进度。

    脚本逐行输出 `OK <相对路径>` / `FAIL <说明>`,没有空正文时打印「没有找到空正文文件」。
    回填成功的文档重置 extracted_at,跟着这次的 extract 重提。"""
    script = refill_script()
    if script is None:   # 正常形态:没配这个外挂,这一步不存在
        _stage("export", "skipped", f"未配置正文回填脚本({_REFILL_ENV}),跳过回填")
        return
    # 配了却指不到文件是配置错了:说清楚、跳过。`is_file()` 对名字太长(ENAMETOOLONG)
    # 照抛,抛出去会打断 `_run_retry_failed` 的循环,后面的 index / extract 都不跑。
    try:
        usable = script.is_file()
    except (OSError, ValueError):
        usable = False
    if not usable:
        _stage("export", "skipped", f"{_REFILL_ENV} 指不到脚本文件:{script}")
        return
    _stage("export", "running", "回填空正文(重抓原文)")
    try:
        proc = subprocess.run(
            ["python3", str(script)],
            cwd=script.parent, capture_output=True, text=True,
            timeout=30 * 60,
        )
    except subprocess.TimeoutExpired:
        _stage("export", "error", "回填超时")
        return
    out = proc.stdout or ""
    fixed_rel, fail_items = [], []
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("OK"):
            fixed_rel.append(s.split(None, 1)[1])
        elif s.startswith("FAIL"):
            fail_items.append({"title": s[4:].strip()[:80], "reason": "回填失败"})
            _log(f"export: 回填 {s}")
    failed = len(fail_items)
    if not fixed_rel and failed == 0:
        if "没有找到空正文文件" in out:
            _stage("export", "ok", "没有空正文文件,直接重跑提取")
        else:
            _stage("export", "error",
                   f"回填脚本异常: {(proc.stderr or out)[-200:]}")
        return
    if fixed_rel:
        from kb import store
        conn = store.connect()
        try:
            for rel in fixed_rel:
                conn.execute(
                    "UPDATE documents SET extracted_at=NULL, summary='' "
                    "WHERE path=?", (f"source/dr-gzh/{rel}",))
            conn.commit()
        finally:
            conn.close()
    _stage("export", "ok" if failed == 0 else "error",
           f"回填 {len(fixed_rel)} 篇"
           + (f",{failed} 篇回填失败" if failed else ""),
           failures=fail_items)


def unfinished_today() -> dict:
    """今天还欠的那些事,摆成一轮运行的样子(降级说明丢掉,要它的走 `daybook.unfinished`)。"""
    return daybook.unfinished(last_result())[0]


def owed_now(pending: dict) -> tuple[list[str], list[dict]]:
    """今天还欠、而且现在真补得到的那几步,外加抓取这一次的范围。

    状态端和起跑端都读这一份,不许各判一遍(否则页面说「还欠一步」而点下去「没有可补」)。
    只摘得掉抓取那一步,且不改账本。问范围要读来源自己的订阅库,所以只在抓取真欠着时
    问;读不出来照抛,由调用方决定降级。
    """
    stages = pending.get("stages") or {}
    owed = [name for name in STAGES if stage_failed(stages.get(name))]
    if "crawl" not in owed:
        return owed, []
    scopes = retry_crawl_scopes(pending)
    if scopes:
        return owed, scopes
    # 抓取的目标都不用重抓了(后来成功过、停用、删掉):它不再算今天欠的一步。
    return [name for name in owed if name != "crawl"], []


def today_failed() -> list[str]:
    """今天还欠着、而且现在真补得到的那几步(面板拿它决定按钮露不露脸)。

    看今天的账本,不许只看最近一次运行(早些时候的红会被后来一轮全绿顶掉)。
    合成那一步炸了只退回存量行为,不许把 `/api/pipeline/status` 带成 500。
    """
    return list(today_owed())


def today_owed() -> dict[str, list[str]]:
    """`today_failed` 那几步,外加每一步欠在哪几个来源上(步骤 → 来源键,按步骤顺序)。

    和按钮同一次派生(`owed_now`)。抓取给真会重抓的那几个来源,别的几步给账本记着红
    的那几格;说不出来源就给空列表。空串 = 不挂在具名来源上的那一格。
    """
    latest = last_result()
    try:
        pending, _ = daybook.unfinished(latest)
    except Exception:                              # noqa: BLE001 - 见 today_failed
        pending = latest
    known = pending.get('owed_sources') or {}
    try:
        owed, scopes = owed_now(pending)
    except Exception:                              # noqa: BLE001 - 见 today_failed
        # 范围问不出来就退回只按账本答:宁可多显示一次,点下去照旧按真实范围跑。
        stages = pending.get('stages') or {}
        return {name: [] for name in STAGES if stage_failed(stages.get(name))}
    crawl = list(dict.fromkeys(scope.get('channel') or '' for scope in scopes))
    return {name: crawl if name == 'crawl' else list(known.get(name) or []) for name in owed}


def retry_failed_plan(nothing_to_crawl: bool = False, run: dict | None = None) -> list[str]:
    """按今天还欠的那些编排重试链(面板全局"重试失败项"按钮的后端)。

    `nothing_to_crawl`:失败的那几个目标现在都不用重抓了(见 `retry_crawl_scopes`)。这时
    不能把 crawl 排进计划:范围是空的,`crawl_channels` 会回落到默认采集器、抓另一个来源。

    `run`:起跑端传进来的那份快照,计划和范围必须出自同一份。缺省读「今天还欠什么」
    (`pipeline_daybook`),不是「最近一次运行」。

    「算失败」的判定必须和面板按钮同一套规则(`stage_failed`),否则按钮亮着而这里返回
    空计划,用户点下去只收到 409。
    """
    pending = unfinished_today() if run is None else run
    if run is None and not nothing_to_crawl:
        # 单独问一句的人要得到那颗按钮真会给的答案:按 `owed_now` 把补不到的抓取摘掉。
        # 问不出来就退回只按账本答(多排一步顶多白跑一次)。
        try:
            owed, _ = owed_now(pending)
        except Exception:                          # noqa: BLE001 - 见上
            owed = None
        nothing_to_crawl = (owed is not None and "crawl" not in owed
                            and stage_failed((pending.get("stages") or {}).get("crawl")))
    prev = (pending.get("stages") or {})

    def _detail(name: str) -> str:
        return (prev.get(name) or {}).get("detail") or ""

    def _failed(name: str) -> bool:
        return stage_failed(prev.get(name))

    # projects 的"入库失败"卡在最后的 chunk 入库/编码那步,大模型调用已经成功;
    # 交给 index 重建就够(它扫整个 vault),不必重跑条目化。
    projects_ingest_only = (_failed("projects")
                            and _detail("projects").startswith("入库失败"))

    plan: list[str] = []
    if _failed("crawl") and not nothing_to_crawl:
        plan.append("crawl")
    if _failed("export") or "crawl" in plan:
        plan.append("export")
    # 没配回填脚本时这一步不进计划。「正文空」是和
    # pipeline_stages._finish_extract_stage 约好的暗号,只有回填救得了的那一档才写它;
    # 「无正文 N」(整篇是一张图)不能进来:重抓回来还是同一张图。
    if "正文空" in _detail("extract") and refill_script() is not None:
        plan.append("refill")
    if plan or _failed("index") or projects_ingest_only:
        plan.append("index")
    if _failed("extract") or "index" in plan:
        plan.append("extract")
    if _failed("projects") and not projects_ingest_only:
        plan.append("projects")
    if _failed("wiki"):
        plan.append("wiki")
    if not plan:
        # 上次没记录失败,但可能还有提取积压(如手动往 vault 放过文档)
        from kb import store
        from kb.extract import pending_docs
        conn = store.connect()
        try:
            if pending_docs(conn, limit=1):
                plan = ["extract"]
        except Exception:
            # 积压要跨库问订阅的提取开关,问不到时照样排进 extract:诊断归 `_extract_pass`,
            # 在这里吞掉用户只会收到 409「没有失败项」。
            plan = ["extract"]
        finally:
            conn.close()
    return plan


def _run_retry_failed(plan: list[str], crawl_filter: dict | None = None,
                      export_filter: dict | None = None) -> None:
    """crawl 走收窄过的范围,export 走上一轮原来那几个来源。两份不能合一:crawl 成功、
    export 失败的来源会被收窄摘掉,而它还得重导出。"""
    try:
        runners = {"crawl": lambda: _run_crawl(crawl_filter),
                   "export": lambda: _run_export(export_filter
                                                 if export_filter is not None
                                                 else crawl_filter),
                   "refill": _run_refill, "index": _run_index,
                   "extract": _run_extract, "projects": _run_projects, "wiki": _run_wiki}
        for stage in plan:
            if _state.get("stop_requested"):
                break
            runners[stage]()
    finally:
        _end_run()


# 失败的那几条都已经不用重抓时的文案:要说清为什么是空的、真想再抓一次该走哪个入口。
RETRY_NOTHING = ("上一轮失败的那几个来源，今天都已经成功抓过了（或者后来单独同步过、"
                 "已删除、已停用），这颗按钮没有要补的；想再取一次新内容，请在"
                 "「我的订阅」里单独同步它，或者跑一次完整同步")


def retry_crawl_scopes(prev: dict) -> list[dict]:
    """这一轮重试要抓哪几个来源、各抓哪几个目标([] = 一个都不用抓)。

    继承上一轮的来源,范围按各来源自己留下的失败名单逐个收窄(见
    `pipeline_segments.note_retry_targets`)。每项的 `retry`:`targets` = 收窄到了失败的
    那几个,`all` = 没法收窄、按原范围重跑。逐来源判,不能用一个全局开关:整批失败的
    来源没留下名单,收窄成空集就一条也不抓。
    """
    notes = retry_notes(prev)
    scopes: list[dict] = []
    for scope in crawl_channels(prev.get("crawl_filter")):
        targets = None
        if (note := notes.get(scope["channel"])) is not None:
            try:
                narrower = retry_narrower(active_collector(scope["channel"]))
                targets = narrower.retry_targets(note) if narrower else None
            except Exception:
                # 认名字、问名单(要读这个来源自己的订阅库)都可能炸:故障只圈在这
                # 一个来源里,按原范围重跑,不许抛到 HTTP 层带走同一轮的 index/extract。
                targets = None
        if targets is None:
            # 没留下名单(整批失败),或报不出账号级名单(公众号的失败是文章级的):
            # 按原范围重跑,不许收窄成空集。
            scopes.append({**scope, "retry": "all"})
        elif targets:
            scopes.append({"channel": scope["channel"], "accounts": list(targets),
                           "retry": "targets"})
        # 名单是空的:这个来源这一轮没有要重抓的,整个不进这一轮。
    return scopes


# 一个来源都抓不动时拒绝起跑,不让它原地红一遍:拒绝不改任何状态;真跑完,这份一模
# 一样的失败会成为「最近一次运行」,顶掉手上那份诊断(计划和范围都从它派生)。
_BLOCKED_PREFIX = '现在一个来源都抓不动，而这一次只有抓取要补，先把这件事处理掉再重试：'
# 抓不动、但这一轮还有别的事要做时,抓取卡片上写这句话。status 是 skipped,不写成
# 失败(失败会被面板和下一次的计划当成这一轮新产生的红);该补的来源留在当日账本里。
_BLOCKED_SKIPPED = '现在抓不动，这一步留着下次补：'


def crawl_blocked(scopes: list[dict]) -> str:
    """这一轮要重抓的来源是不是一个都抓不动;有一个抓得动就当场返回空串。

    - 判据是采集器自己那份 `status()`(`online and ready`),这里不另写一份。
    - 问的是这一次要抓的那几个:范围收窄时把名单交给 `status(targets=...)`,否则别的
      订阅能抓会被当成这几条能抓。`retry: "all"` 没有名单,问整条通道。
    - 问不出来、或范围里一条启用着的订阅都没对上,一律放行:漏拦只是白抓一轮,错拦会
      把同一轮的 index / extract 一起扣下。
    """
    reasons: list[str] = []
    labels = channel_labels()
    for scope in scopes:
        channel = scope.get('channel') or ''
        wanted = tuple(scope.get('accounts') or ())
        try:
            st = active_collector(channel).status(targets=wanted)
            if st.online and st.ready:
                return ''
            # 范围给了、却一条启用着的订阅都没对上:它答的是"这一轮没有来源",放行。
            if wanted and not st.targets:
                return ''
            why = (st.message or '').strip()
            hint = (st.hint or '').strip()
        except Exception:
            return ''
        reasons.append(f"{labels.get(channel) or channel or '来源'}：{why or '现在抓不动'}"
                       + (f"（{hint}）" if hint else ''))
    return '；'.join(reasons)


# 各档各自说清为什么这会儿不能重试:用户要据此决定下一步。
_GAP_REFUSED = {
    'scope': ('重启时只从历史记录恢复到最新那一轮，这一轮的重试范围没能留档。'
              '跑一次完整同步之后再重试'),
    'unknown': ('重启时有一份留档读不出来，核对不了哪一轮是最新的。'
                '跑一次完整同步之后再重试'),
    'order': ('磁盘上两份留档各记着不同的一轮，先后分不出来。'
              '跑一次完整同步之后再重试'),
    'broken': ('最新那一轮的留档损坏，读不出它的结果和范围，页面显示的是更早一轮。'
               '跑一次完整同步之后再重试'),
    'lost': ('上一轮同步的结果一个字都没能留档，页面显示的是更早一轮、已经过期。'
             '跑一次完整同步之后再重试'),
}


def start_retry_failed() -> tuple[bool, str]:
    """一键重试所有失败项。返回 (started, msg);无失败项或已在跑时 False。"""
    # 整次重试只取一份快照,下面的计划、范围、导出范围全从它派生。
    prev = last_result()
    # 欠账要在「有没有失败项」之前问:恢复得不完整时这份快照不该拿来派生计划,
    # 否则拒绝理由会说成「没有失败项」。锁内那一道照旧保留,这里只是早一道。
    gap = restore_gap()
    if gap:
        return False, _GAP_REFUSED.get(gap, _GAP_REFUSED['order'])
    # 计划和范围从「今天还欠什么」派生(`pipeline_daybook`),不从「最近一次运行」。
    # 身份核对照旧认 `prev`:合成快照没有可信身份。
    pending, degraded = daybook.unfinished(prev)
    # 「还欠什么」和「现在补得到什么」只派生一次(`owed_now`),面板读的是同一份。
    owed, scopes = owed_now(pending)
    # crawl 失败过、可目标都不用重抓了:摘出计划(见 `retry_failed_plan`)。
    crawl_resolved = ("crawl" not in owed
                      and stage_failed((pending.get("stages") or {}).get("crawl")))
    plan = retry_failed_plan(nothing_to_crawl=crawl_resolved, run=pending)
    # 拦路的东西还拦着就别起跑。这道闸要在一切状态改动之前(见 `_BLOCKED_PREFIX`),只是
    # 早一道、不是互斥。一个来源都抓不动时只摘掉抓取那一段,别的步骤照跑;只剩抓取可做
    # 才拒绝。摘掉是 skipped、不是成功:该补的来源留在当日账本里(`daybook.fold` 不碰
    # 没列进计划的那几格),下一次重试照旧派生得出来。
    blocked_note = ''
    if scopes and (blocked := crawl_blocked(scopes)):
        rest = retry_failed_plan(nothing_to_crawl=True, run=pending)
        if not rest:
            return False, _BLOCKED_PREFIX + blocked
        plan, scopes, blocked_note = rest, [], _BLOCKED_SKIPPED + blocked
    # 导出范围从上一轮的导出范围恢复,不从抓取范围派生:抓取范围是收窄过的,从它派生
    # 会把仍然导出失败的来源摘掉。回落到 `crawl_filter` 只给没有这个字段的旧记录用。
    export_filter = deepcopy(pending.get("export_filter")
                             or pending.get("crawl_filter") or {})
    crawl_filter = deepcopy(pending.get("crawl_filter") or {})
    # 手动重试必须跳过失败留下的退避(见 `sync._save_failure`),否则唯一该抓的那条
    # 被记成 `deferred` 跳过。「是不是人按的」判据只有 `kb.run_trigger` 一份。
    crawl_filter = run_trigger.apply_force(crawl_filter, run_trigger.MANUAL)
    if scopes:
        crawl_filter["channels"] = scopes
        crawl_filter["channel"] = scopes[0]["channel"]
    if not plan:
        return False, RETRY_NOTHING if crawl_resolved else "上次运行没有失败项,也没有提取积压"
    with _lock:
        if _state["running"]:
            return False, "管道已在运行中"
        # 取快照到现在可能又跑完了一轮:手上这份不是「可信的最新且完整」时一律拒绝起跑,
        # 不许默认旧那一份可信(否则按上一轮的范围去抓、去导出)。
        gap = restore_gap()
        if gap:
            return False, _GAP_REFUSED.get(gap, _GAP_REFUSED['order'])
        # 核对无条件做,判据是 `same_round`:不比展示版本(不保证一轮唯一),也不是
        # `same_event`(两边同源时必须判成真);没有身份的旧记录降级比内容,不许放行。
        # 另一边走 `_latest_locked()` 而不直读 `_state`,和 `prev` 同一份口径:否则
        # 「恢复还没成功」时两边岔开,每次重试都被误拒。
        if not same_round(prev, _latest_locked()):
            return False, "这期间又跑完了一轮，请重新点一次「重试失败项」"
        # 按 STAGES 生成,加新阶段也不会漏 key。refill 不是独立卡片,占用 export 那张。
        card = {s: s in plan for s in STAGES}
        card["export"] = card["export"] or "refill" in plan
        detail = {s: "" if card[s] else "本次无需重试" for s in STAGES}
        if crawl_resolved:
            detail["crawl"] = RETRY_NOTHING
        elif blocked_note:
            detail["crawl"] = blocked_note
        # 这也是一次新的运行:发新身份,不复用上一轮的 id(日报只停自己那一轮靠它)。
        # 先占住持久化边界,占不住就什么都不改(见 `pipeline_state.mark_open`)。
        begun = {"run_id": new_run_id(), "seq_gen": _SEQ_GEN,
                 "started_at": _now(), "run_kind": "retry"}
        planned = [s for s in STAGES if card[s]]
        # 标记那一笔只带这一轮运行自己的身份(理由在 `pipeline_open.mark`)。
        err = mark_open(begun)
        if err:
            return False, err
        _state.update({
            **begun,
            "running": True, "current_stage": "", "log": [],
            "stop_requested": False, "stopped": False,
            "finished_at": "",
            "crawl_filter": crawl_filter,
            # 导出范围单独存一份,下一次重试从它恢复(见上面那段)
            "export_filter": export_filter,
            # 重试是独立的一轮,不属于任何业务批次。`run_kind` 已经在 `begun` 里。
            "batch": "",
            "planned_stages": planned,
            "stages": {s: {"status": "pending" if card[s] else "skipped",
                           "detail": detail[s]}
                       for s in STAGES},
            # 上一轮的结果账不许跨到这一轮,口径同 `pipeline.start_pipeline`(两个起跑
            # 入口清同一样东西)。眼下是冗余带,别删。
            "results": {},
        })
    # 账本降级、抓取被摘掉这两档要跟着起跑消息说出去,而且要进运行日志:起跑那句话
    # 是一次性的,日志跟着这一轮落盘、也进历史记录。
    notes = [n for n in (blocked_note, degraded) if n]
    line = " → ".join(plan) + (f"（{'；'.join(notes)}）" if notes else "")
    _log("重试失败项: " + line)
    threading.Thread(target=_run_retry_failed,
                     args=(plan, crawl_filter, export_filter), daemon=True).start()
    return True, line
