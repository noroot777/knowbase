# -*- coding: utf-8 -*-
"""数据管道编排:抓取 → 导出 → 索引 → 提取 → 条目化 → wiki,一键串行跑。

本模块只管「谁先谁后」与对外门面:运行状态在 `kb.pipeline_state`,各阶段的实现在
`kb.pipeline_stages`,失败项重试链在 `kb.pipeline_retry`。Web 层统一
`from kb import pipeline as pl`,所以对外要用的名字都在这里重新导出。
"""

from __future__ import annotations

import json
import threading
import time
from copy import deepcopy

from kb import config
from kb.config import announce_config_issue
from kb.fetch_rounds import NoEvidence
from kb.collectors import active_collector
from kb.pipeline_retry import retry_failed_plan, start_retry_failed, today_failed, today_owed
from kb import pipeline_flow as flow
from kb.pipeline_history import history_rev
from kb import pipeline_lanes as lanes
from kb.pipeline_sources import run_sources
from kb.pipeline_stages import (
    _extract_pass,
    _finish_extract_stage,
    _new_extract_stats,
    _run_crawl,
    _run_export,
    _run_extract,
    _run_index,
    _run_projects,
    _run_wiki,
    crawl_channels,
    extract_told,
    run_scopes,
    source_pending,
    source_status,
    source_targets,
)
from kb.pipeline_state import (
    _SEQ_GEN,
    STAGES,
    _end_run,
    _lock,
    _log,
    _now,
    _stage,
    _state,
    get_state,
    history_keep_days,
    load_history,
    last_result,
    load_last_run,
    persist_error,
    restore_gap,
    row_key,
    same_round,
    valid_round,
    result_version,
    mark_open,
    new_run_id,
    request_stop,
    run_result,
)

# 批次层:同一个业务轮里的几轮管道合并着发布(`pipeline_batch`)。
# `kb.daily_run` 只认本模块这几个名字。
from kb.pipeline_batch import PublishRefused, batch_live, batch_note, close_batch, open_batch
# 历史清单标「这一行就是此刻屏幕上那份结果」过的是它(只认可信身份,不比内容)。
from kb.pipeline_persist import same_event

# 失败明细里「用户已经处理掉」的那几条(`pipeline_failures`):真正的删除在采集器
# 那边,这一份只管它从此不再出现在面板上。Web 层照旧只认本模块的名字。
from kb.pipeline_failures import (
    remember as drop_failure,
    strip_runs as strip_failure_runs,
    strip_state as strip_failure_state,
)

# 对外门面:Web 层只 import 本模块。
__all__ = [
    "STAGES",
    "crawl_channels",
    "drop_failure",
    "get_state",
    "close_batch",
    "history_keep_days",
    "load_history",
    "history_rev",
    "last_result",
    "load_last_run",
    "batch_note",
    "batch_live",
    "open_batch",
    "persist_error",
    "restore_gap",
    "row_key",
    "same_round",
    "same_event",
    "valid_round",
    "result_version",
    "PublishRefused",
    "pending_counts",
    "request_stop",
    "retry_failed_plan",
    "today_failed",
    "today_owed",
    "run_result",
    "run_scopes",
    "source_status",
    "source_targets",
    "start_pipeline",
    "start_retry_failed",
    "start_scheduler",
    "strip_failure_runs",
    "strip_failure_state",
]


# ── 编排 ────────────────────────────────────────────────────────────────────────

_RUNNERS = {"crawl": _run_crawl, "export": _run_export,
            "index": _run_index, "extract": _run_extract,
            "projects": _run_projects, "wiki": _run_wiki}


#: 跳过 / 提前结束一类时,它那几步卡片上写的话。
SKIPPED = "本次跳过"
CUT_REST = "这一类提前结束，这一步没跑"
CUT_EXPORT = "本类型提前结束，这次没导出"


def _sources(stages: list[str], crawl_filter: dict | None, owner: str):
    """抓取 + 导出,按来源那一层(类型节点)跑。

    多来源各来源同时跑(`pipeline_sources`),返回那一组(编排层在全库那几步之前
    `wait_gate`、收尾之前 `join`)。只有一个来源时返回 None:`_run_crawl` / `_run_export`
    各调一次,两步之间多问一句「这一类跳过/提前结束了没有」。
    """
    scopes = crawl_channels(crawl_filter)
    if len(scopes) > 1:
        return run_sources(stages, crawl_filter, owner)
    node = flow.source_key(scopes[0]["channel"]) if scopes else ""
    if not flow.enter(owner, node):
        for s in flow.SOURCE_STEPS:
            if s in stages:
                _settle_skipped(s, SKIPPED)
        return None
    # 只有这一路,在管道主线程上跑;照样绑上它的通道(日志按来源打标,口径同多来源那一档)
    with lanes.bind(scopes[0]["channel"] if scopes else ""):
        _one_source_inline(stages, crawl_filter, owner, node)
    return None


def _one_source_inline(stages: list[str], crawl_filter: dict | None, owner: str,
                       node: str) -> None:
    try:
        if "crawl" in stages and not flow.advance(owner, node, "crawl"):
            _settle_skipped("crawl", CUT_REST)
        elif "crawl" in stages:
            try:
                _run_crawl(crawl_filter)
            except NoEvidence as exc:
                # 抓取那道闸拦住了(这一轮在账本上登记不上,见
                # `fetch_rounds.open_round`)。照抛(不能让后面的导出往 vault 落文章),
                # 但原因要先写进阶段卡片:`_end_run` 只改 pending/running 的卡片,
                # 不会盖掉这张 error。
                _stage("crawl", "error", str(exc))
                _log(f"抓取没有起跑:{exc}")
                raise
        if "export" in stages and not _state.get("stop_requested"):
            if flow.advance(owner, node, "export"):
                _run_export(crawl_filter)
            else:
                _settle_skipped("export", CUT_EXPORT)
    finally:
        flow.leave(owner, node)


def _run_pipeline(stages: list[str], crawl_filter: dict | None = None,
                  owner: str = "") -> None:
    """按类型往下跑。`owner` 是这一轮带着的那份类型计划(`pipeline_flow.begin`),
    空串 = 没有计划,一律照常跑。"""
    pre_thread = None
    sources, gated, group = None, False, None
    failed: BaseException | None = None
    try:
        # 抓取被反爬间隔限速(页间/号间随机 sleep),期间 CPU 和网络全闲着:
        # 先并行开跑一轮"存量"提取,消化上一轮已索引但没提取的积压。
        # 安全边界:提取只写 kb.db(WAL)和 obs frontmatter,与抓取(采集器进程外)、
        # 导出(幂等,已存在的文件跳过、不覆盖)互不冲突;索引前 join,保持库的单写者。
        ex_stats = _new_extract_stats()
        if "extract" in stages and "crawl" in stages and not _state.get("stop_requested"):
            def _pre_extract():
                try:
                    _extract_pass("存量", ex_stats)
                    # 管道还没走到 extract 阶段:别让卡片停在"running"误导人
                    if _pre_worked(ex_stats):
                        _state["stages"]["extract"] = {
                            "status": "pending",
                            "detail": f"存量已提取 {ex_stats['ok']} 篇,等索引后做增量"}
                except Exception as e:
                    _log(f"extract(存量): {e}")
            pre_thread = threading.Thread(target=_pre_extract, daemon=True)
            pre_thread.start()

        sources_ran = False
        # group:(节点 key, 跳过了没有)
        for s in STAGES:
            if _state.get("stop_requested"):
                break
            if s not in stages:
                _state["stages"][s] = {"status": "skipped", "detail": "未选择"}
                continue
            if s in flow.SOURCE_STEPS:
                if not sources_ran:
                    sources_ran = True
                    sources = _sources(stages, crawl_filter, owner)
                continue
            if sources is not None and not gated:
                # 全库那几步之前那道门:等各来源跑完(或者用户点了「不等了」)
                gated = True
                sources.wait_gate()
                if _state.get("stop_requested"):
                    break
            key = _group_of(s)
            if group is None or group[0] != key:
                if group is not None:
                    flow.leave(owner, group[0])
                group = (key, not flow.enter(owner, key))
            if group[1]:
                _skip_step(s, pre_thread, ex_stats, SKIPPED)
                continue
            if not flow.advance(owner, key, s):
                _skip_step(s, pre_thread, ex_stats, CUT_REST)
                continue
            if s == "index":
                if pre_thread and pre_thread.is_alive():
                    _stage("index", "running", "等存量提取收尾(避免并发写库)")
                    pre_thread.join()
                    if _state.get("stop_requested"):
                        break
                _run_index()
            elif s == "extract":
                if pre_thread:
                    pre_thread.join()
                    if _state.get("stop_requested"):
                        break
                    _extract_pass("增量", ex_stats)
                    _finish_extract_stage(ex_stats)
                else:
                    _run_extract()
            else:
                _RUNNERS[s]()
    except BaseException as exc:
        failed = exc
        raise
    finally:
        # 各来源那几路和存量提取都还可能在写库:全都跑完才许宣布空闲,停止和意外异常
        # 也一样。全库最后那一组先收尾:日报等的是「入库处理走完了」,不是没等的那
        # 几路也跑完(它们的导出在 `Lanes.join` 这一刻才开始)。
        if failed is not None:
            _settle_broken(failed)
        if group is not None:
            flow.leave(owner, group[0])
        if sources is not None:
            sources.join()
        if pre_thread:
            pre_thread.join()
        flow.leave_running(owner)
        _keep_flow(owner)
        # 手动同步那份计划随这一轮收尾作废;日报那一份由日报那一批自己收(owner 是
        # 批次),除非这一批是等这一轮收尾才关的(`close_batch`):那就由这一轮收。
        # 判据在收尾之前取:收尾那一刻起下一轮就可以起跑、换掉 run id。
        mine = bool(owner) and owner == _state.get("run_id")
        batch = bool(owner) and owner == _state.get("batch")
        _end_run()
        if mine or (batch and not batch_live(owner)):
            flow.end(owner)


def _settle_broken(exc: BaseException) -> None:
    """全库那几步半路抛了:离开那一组之前把还没落定的几步记成中断。

    离开那一组 = 计划里记「走完了」,日报据此交卷;而 `_end_run` 把 pending / running
    补成 error 要等慢来源 `join` 之后。不先落下的话,日报读到「提取 pending」会评成
    「同步完成」。来源那几步不碰:它们还在各自的线程上跑。
    """
    why = f"流程中断，未完成 · {type(exc).__name__}: {exc}"
    for name in STAGES:
        stage = _state["stages"].get(name) or {}
        if name not in flow.SOURCE_STEPS and stage.get("status") in ("pending", "running"):
            _stage(name, "error", why[:300])


def _pre_worked(stats: dict) -> bool:
    """存量那一遍有没有真做过事(提取成了、失败了、或者判出了空正文)。

    只答「做过几篇活」,专给「存量已提取 N 篇,等索引后做增量」那句进度用:队列没读
    出来(`blocked`)时必须判 False,否则这句 pending 会盖掉 `_extract_pass` 已经发布
    的 error。「有没有已经发生的事实」问 `extract_told`,两者不许混用。
    """
    return stats["ok"] + len(stats["failed_paths"]) + len(stats["empty_paths"]) \
        + len(stats["no_text_paths"]) > 0


def _group_of(stage: str) -> str:
    return next(key for key, _, steps in flow.GROUPS if stage in steps)


def _skip_step(stage: str, pre_thread, ex_stats: dict, why: str) -> None:
    """这一类被跳过 / 提前结束了,它的这一步不跑。

    提取那一步例外:存量那一遍在抓取期间已经跑过,它留下的结论要照实收进卡片
    (`_finish_extract_stage`),跳过只是不再做增量那一遍。判据是 `extract_told`
    (「留下过什么」)而不是 `_pre_worked`:队列没读出来那一档一篇都没经手、却已经红了。
    """
    if stage == "extract" and pre_thread:
        pre_thread.join()
        if extract_told(ex_stats):
            _finish_extract_stage(ex_stats)
            return
    _settle_skipped(stage, why)


def _settle_skipped(stage: str, why: str) -> None:
    """这一步没跑,照实写一句「跳过」—— 但已经发布过的红不许被它盖掉。

    跳过 / 提前结束是意图,只管还没做的那部分;已经发生的失败是事实。这道守卫是整个
    编排层的兜底,不只给提取那一步:阶段卡片每轮起跑时重置,这里看到的红只会是这
    一轮的。
    """
    if (_state["stages"].get(stage) or {}).get("status") == "error":
        return
    _stage(stage, "skipped", why)


def _keep_flow(owner: str) -> None:
    """把这一轮的类型计划抄进 `_state`,随这一轮一起落盘(面板翻历史时还看得到)。

    带上这一轮的 run id:前端只认 `flow.run == run_id` 的那一份。这一步不许抛 ——
    它只是展示,收尾那一笔才要紧。
    """
    try:
        told = flow.record(owner)
        _state["flow"] = {"run": _state.get("run_id", ""), **told} if told else None
    except Exception as e:                            # noqa: BLE001 - 见上
        _log(f"类型计划没能留档:{e}")


def start_pipeline(stages: list[str] | None = None,
                   crawl_filter: dict | None = None, batch: str = "",
                   refused: list[str] | None = None) -> str:
    """启动管道线程。返回这一轮的 run id(让调用方原子地拿到「我起的是哪一轮」,事后再读
    状态读回来的可能是别人的);没起跑返回空串。

    - `crawl_filter`:限定来源目标 + 时间段的范围抓取(见 `_run_crawl`);同时抓几个来源时
      来源列表在 channels 里(见 `crawl_channels`)。
    - `batch`:`pipeline_batch.open_batch()` 发的身份,带着它的几轮算同一个业务批次。起跑
      时就设进 `_state`,不事后再标(一轮运行可能比调用方的下一跳还快)。
    - `refused`:没起跑有两种(管道已在跑,或这一轮的持久化边界落不下来,见 `mark_open`),
      要把原因说给用户听就传一个列表进来收 —— 不放模块变量。
    """
    wanted = [s for s in (stages or list(STAGES)) if s in STAGES]
    crawl_filter = deepcopy(crawl_filter or {})
    crawl_filter["channel"] = active_collector(crawl_filter.get("channel")).name
    # 每个来源都按注册表认一遍名字:认不出来在这里就抛,别等跑到一半才发现
    for scope in crawl_filter.get("channels") or []:
        scope["channel"] = active_collector(scope.get("channel")).name

    def no(why: str) -> str:
        if refused is not None:
            refused.append(why)
        return ""
    with _lock:
        if _state["running"]:
            return no("管道已在运行中")
        # 先占住这一轮的持久化边界,占不住就什么都不改(理由在 `pipeline_open`)。
        # 顺序是「先落边界、再认这一轮」:反过来的话拒绝起跑得把下面那堆字段挨个
        # 撤回去,撤漏一个就是下一轮带着上一轮的范围。
        begun = {"run_id": new_run_id(), "seq_gen": _SEQ_GEN,
                 "started_at": _now(), "run_kind": "sync"}
        planned = [s for s in STAGES if s in wanted]
        # 标记那一笔只带这一轮运行自己的身份(理由在 `pipeline_open.mark`)。
        err = mark_open(begun)
        if err:
            return no(err)
        run_id = begun["run_id"]
        _state.update({
            **begun,
            "running": True, "current_stage": "", "log": [],
            "stop_requested": False, "stopped": False,
            "finished_at": "",
            "crawl_filter": crawl_filter,
            # 常规同步的导出范围就是抓取范围。显式写一份、不靠「没设过」兜底:
            # 上一轮如果是重试,这里躺着的是那一轮的导出范围,下一次重试会按它导出。
            "export_filter": deepcopy(crawl_filter),
            # 这一轮属于哪个业务批次(`run_kind` 在上面那个 `begun` 里,`mark_open`
            # 要带着它)。
            "batch": batch,
            "planned_stages": planned,
            "stages": {s: {"status": "pending" if s in wanted else "skipped",
                           "detail": ""} for s in STAGES},
            # 上一轮的结果账不许跨到这一轮(`_end_run` 收尾时往 `_state` 存了一份):
            # 显式清空,留着就是拿上一轮的成功去抵这一轮的欠账。
            "results": {},
            # 类型计划那份留档同理(`_keep_flow` 收尾时才写)。
            "flow": None,
        })
    # 类型计划在锁外建(要问一次采集器注册表拿名字)。日报那一批的几轮共用一份。
    # 建不出来也照常起跑:`running` 已经占上了,在这里抛出去就没有谁去收尾,管道
    # 从此一直「运行中」。没有计划只是少了跳过 / 提前结束那几颗按钮。
    try:
        owner = flow.begin(run_id, batch, planned, crawl_filter)
    except Exception as e:                            # noqa: BLE001 - 见上
        owner = ""
        _log(f"这一轮没有类型计划(跳过 / 提前结束不可用):{type(e).__name__}: {e}")
    threading.Thread(target=_run_pipeline, args=(wanted, crawl_filter),
                     kwargs={"owner": owner}, daemon=True).start()
    return run_id


# ── 定时同步 ────────────────────────────────────────────────────────────────────
# 只有一条:日报那一份(`kb.daily_run.tick`,设置存 `data/daily_report.json`)。
# 调度线程跟随 kb-web 进程存活;kb-web 不在跑时到点不会触发(无守护进程)。
#
# 别再往回加别的定时(见 `docs/decisions/sync-schedule.md`):管道是单例,几份各自
# 到点的定时撞在一起,先到的把后到的挤成「跳过」,而面板上两边都显示正常。
# `data/pipeline_schedule.json` 是纯存量,没有任何地方读它。

_sched_started = False


def _scheduler_tick() -> None:
    from kb import daily_run
    # 日报自己会依次占用管道跑每个通道,一轮要几十分钟。这道守卫挡的是「上一轮还在
    # 跑,30 秒后这一跳又把 `tick` 叫进去」;`tick` 自己也判,这里是冗余带,别删。
    if daily_run.is_running():
        return
    _isolated('日报定时', daily_run.tick)


def _isolated(what: str, task) -> bool:
    """跑一条定时任务,它的异常留在这一跳里,并留下可诊断的原因;没预料到的异常一律按
    「这一跳失败」处理,说一句、返回 False(没起跑)。

    不许把这一层摘掉:外面 `_scheduler_loop` 只有一个 `except Exception: pass`,异常从
    这里抛出去就一句话都不留,定时从此不再触发而面板上一切正常。
    """
    try:
        return bool(task())
    except Exception as e:                            # noqa: BLE001 - 见上
        announce_config_issue(what, f'{what}这一跳出错({type(e).__name__}: {e});'
                                    '这一跳跳过,下一跳照常')
        return False


def _scheduler_loop() -> None:
    while True:
        time.sleep(30)
        try:
            _scheduler_tick()
        except Exception:
            pass          # 调度线程绝不能死


def start_scheduler() -> None:
    global _sched_started
    if _sched_started:
        return
    _sched_started = True
    threading.Thread(target=_scheduler_loop, daemon=True).start()


# ── 待处理数(空闲时给面板显示)────────────────────────────────────────────────

def pending_counts(channel: str | None = None) -> dict:
    """各阶段待处理数。管道运行中不要调(跑着时文件一直在变,数出来也没意义)。"""
    out: dict = {}
    # 导出待处理:采集器那边已有、但还没落进 vault 的条数(采集器自己算)
    out["export"] = source_pending(channel)
    # 索引/提取待处理
    try:
        from kb import store
        from kb.vault_census import census
        conn = store.connect()
        # 不扫全库:没变过的文件用上一次读出来的指纹(见 `vault_census`)
        out["index"] = sum(
            1 for d in census()
            if store.doc_needs_reindex(conn, d.path, d.content_hash)
        )
        from kb.extract import pending_docs
        out["extract"] = len(pending_docs(conn))
        conn.close()
    except Exception:
        out["index"] = out["extract"] = None
    # 条目化待处理:gate 通过但还没拆条目的(含存量积压,手动分批消化)
    try:
        st = json.loads((config.data_dir() / "gzh_projects_state.json")
                        .read_text(encoding="utf-8"))
        out["projects"] = sum(
            1 for r in st.get("docs", {}).values()
            if r.get("gate", {}).get("project_article")
            and not r.get("transcribed_at"))
    except Exception:
        out["projects"] = None
    return out
