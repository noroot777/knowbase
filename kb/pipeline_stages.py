# -*- coding: utf-8 -*-
"""管道各阶段的实现:抓取 → 导出 → 索引 → 提取 → 条目化 → wiki。

- 抓取/导出: 委托给来源采集器(kb.collectors),本模块不知道来源是什么
- 索引: 进程内(复用已加载的 embedding 模型)
- 提取: 进程内并发调 LLM,tag 自动回写 obs frontmatter
- 条目化: 子进程跑 scripts/*_projects_export.py,产物回灌 pre_tagged 来源
- wiki: 子进程跑 scripts/wiki/wiki_daily.py

编排(谁先谁后、并发存量提取)在 kb.pipeline。
"""

from __future__ import annotations

from kb.collectors import FetchScope, active_collector, document_failure
from kb.pipeline_batch import round_key
from kb import pipeline_results as results
from kb.pipeline_segments import stage_segment
from kb.pipeline_state import _log, _now, _stage, _state


# ── 采集:抓取 + 导出,两阶段都只跟采集器契约打交道 ────────────────────────────

def _scope_entries(crawl_filter: dict | str | None) -> list[dict]:
    """一份范围里那几段来源,原样;`channels` 列表和单个 `channel` + `accounts` 两种
    写法在这里收口。`retry` / `expect` 这类字段从这里读,别去扩 `crawl_channels`。"""
    if isinstance(crawl_filter, str) or crawl_filter is None:
        crawl_filter = {"channel": crawl_filter or ""}
    # 单来源写法整份原样递出去,别重拼字典:形状要和前端那一份对齐。
    return [s for s in (crawl_filter.get("channels") or [crawl_filter])
            if isinstance(s, dict)]


def crawl_channels(crawl_filter: dict | str | None = None) -> list[dict]:
    """把一次同步的来源摊平成 [{"channel", "accounts"}]。这是递给执行器的真范围:
    只许这两个键,多一个就会跟着跑进执行和付费边界。"""
    return [{"channel": s.get("channel") or "",
             "accounts": [n for n in (s.get("accounts") or [])]}
            for s in _scope_entries(crawl_filter)]


#: 按来源跑的那两步各读自己那一份范围;余下几步扫全库,不在这里。
_STAGE_FILTERS = (("crawl", "crawl_filter"), ("export", "export_filter"))


def _stage_scopes(run: dict, key: str) -> list[dict]:
    """这一步作用在哪几个来源上,带上那一段的 `retry`。没有导出范围的旧记录回落到
    `crawl_filter`(口径同 `pipeline_daybook._owners`)。"""
    raw = run.get(key) or run.get("crawl_filter")
    marks = {s.get("channel") or "": s.get("retry") or "" for s in _scope_entries(raw)}
    return [{**scope, "retry": marks.get(scope["channel"], "")}
            for scope in crawl_channels(raw)]


def run_scopes(run: dict | None) -> list[dict]:
    """这一轮实际作用在哪几个来源上;既没抓取也没导出时是 `[]`。

    - 是「按来源执行的那几步各自范围的并集」,不是抓取范围的别名,也不许写成
      `crawl_filter || export_filter`:只导出的那一轮会被漏掉或认错,订阅写保护失效。
    - 判据是计划里有没有那一步,不是 filter 里写着谁(`start_pipeline` 一律往 filter
      里盖默认采集器名);纯全库那几步一个来源都不附加。
    - 两步都有的来源,`accounts` / `retry` 取抓取那一份,导出只补抓取没碰到的。
    - 记录自带 `scopes` 就念它;`planned_stages` 读不到(存量记录)时只摊平抓取范围,
      不许判成「不按来源」。前端同口径:`pipe_channels.js` 的 `pipeRunScopes`。

    见 `docs/decisions/retry-scope.md`、`pipeline-history.md`。
    """
    run = run or {}
    told = run.get("scopes")
    if isinstance(told, list):
        return [{"channel": s.get("channel") or "",
                 "accounts": [n for n in (s.get("accounts") or [])],
                 "retry": s.get("retry") or ""}
                for s in told if isinstance(s, dict)]
    planned = run.get("planned_stages")
    if not isinstance(planned, list):
        return _stage_scopes(run, "crawl_filter")
    merged: list[dict] = []
    for stage, key in _STAGE_FILTERS:
        if stage not in planned:
            continue
        for scope in _stage_scopes(run, key):
            if not any(s["channel"] == scope["channel"] for s in merged):
                merged.append(scope)
    return merged


def _channel_label(collector) -> str:
    return getattr(collector, "channel_label", collector.label)


def _scope_label(scope: dict) -> str:
    """连采集器都没取到时这个来源那一段挂什么名。不许在这里再问 `active_collector`。"""
    return scope.get("channel") or "未知来源"


def _one_channel(stage: str, scope: dict, run, collector) -> None:
    """一个来源跑一遍这个阶段:建它自己那一格结果账,然后跑。

    `run` 交回来的覆盖范围原样递进账里(请求的范围不是执行的范围,口径在
    `kb.collectors.Coverage`);报不出来按计划范围记。采集器由调用方取好传进来,
    整条路上每个来源只许取一次。
    """
    with results.channel_run(stage, scope["channel"], collector, scope["accounts"]):
        results.cover(stage, run(collector, scope))


def _per_channel(stage: str, crawl_filter: dict | str | None, run) -> None:
    """让每个选中的来源各跑一遍这个阶段,多来源时各记一段(stage_segment)。

    隔离要包住每个来源的准备、执行和汇报:哪一步露在 try 外面炸了,后面的来源就
    一次都不跑。
    """
    scopes = crawl_channels(crawl_filter)
    for scope in scopes:
        # 停止这一道在建账之前:建了账等于说「这个来源这一步有结论」,而它没起跑。
        if len(scopes) > 1 and _state.get("stop_requested"):
            break            # 停止是对整次同步说的,别再起下一个来源
        if len(scopes) == 1:
            # 只有一个来源:异常照旧穿出去,由 `_run_pipeline` 记成这一步失败。
            _one_channel(stage, scope, run, active_collector(scope["channel"]))
            continue
        try:
            collector = active_collector(scope["channel"])
            with stage_segment(stage, _channel_label(collector)):
                try:
                    _one_channel(stage, scope, run, collector)
                except Exception as e:
                    _stage(stage, "error", f"{type(e).__name__}: {e}")
        except Exception as e:
            # 准备或汇报自己炸了:补一段,否则落成「整步 error」染红别的来源。
            with stage_segment(stage, _scope_label(scope)):
                _stage(stage, "error", f"{type(e).__name__}: {e}")


def source_status(channel: str | None = None) -> dict:
    """当前来源的健康状况,给状态面板用。"""
    collector = active_collector(channel)
    payload = collector.status().as_dict()
    payload["label"] = collector.label
    payload["range_hint"] = getattr(collector, "range_hint", "")
    payload["channel"] = collector.name
    payload["channel_label"] = getattr(collector, "channel_label", collector.label)
    return payload


def source_targets(channel: str | None = None) -> list[str]:
    """来源里可筛选的子集(公众号名等),给面板的筛选下拉用。"""
    from kb.collectors import target_manager

    collector = active_collector(channel)
    manager = target_manager(collector)
    if manager:
        return [t.name for t in manager.list_targets() if t.enabled]
    return list(collector.status().targets)


def source_pending(channel: str | None = None) -> int | None:
    """采集器那边已有、但还没落进 vault 的条数。算不出返回 None。"""
    return active_collector(channel).pending()


def gate_refused(stage: str, exc: Exception) -> None:
    """当日账本那道闸拦住了这一步(登记不上,见 `fetch_rounds.open_round` / `note_begin`)。

    调用方照抛(不能让后面的导出往 vault 落文章),但原因要先写进阶段卡片:`_end_run`
    只改 pending/running 的卡片,不会盖掉这张 error。
    """
    _stage(stage, "error", str(exc))
    _log(f"{'抓取' if stage == 'crawl' else '导出'}没有起跑:{exc}")


def _run_crawl(crawl_filter: dict | None = None) -> None:
    """让采集器把远端内容拉到它本地。

    crawl_filter 为 None 走增量;否则是 {"accounts", "since_date", "until_date"} 的
    区间补抓,accounts 为空 = 全部订阅目标,多来源时记在各自的 channels 项里。

    进来就在当日账本上开一轮(`fetch_rounds.open_round`):抓取次数由抓取自己登记,
    并交上「后面跑不跑物化」和子轮 `seg`(见 `pipeline_batch.round_key`)。
    """
    from kb import fetch_rounds

    filters = crawl_filter or {}
    planned = _state.get("planned_stages")
    key, seg = round_key()
    # 开轮的闸抛了要照抛:吞掉的话后面的导出照样往 vault 落文章。
    fetch_rounds.open_round(
        key, seg=seg,
        materializes="export" in planned if isinstance(planned, list) else True)

    # `expect`(人确认时各目标的样子)要交到执行器手里:只在入口核一次有窗口。
    expects = {s.get("channel") or "": dict(s.get("expect") or {})
               for s in _scope_entries(crawl_filter)}

    def _fetch(collector, scope: dict):
        """采集器报的覆盖范围要原样交上去(见 `_one_channel`)。"""
        _log(f"采集通道: {_channel_label(collector)}")
        return collector.fetch(FetchScope(
            targets=tuple(scope["accounts"]),
            since=filters.get("since_date", ""),
            until=filters.get("until_date", ""),
            force=bool(filters.get("force")),
            expect=tuple(sorted(
                (str(k), str(v)) for k, v in expects.get(scope["channel"], {}).items())),
        ))

    _per_channel("crawl", crawl_filter, _fetch)


def _run_export(crawl_filter: dict | str | None = None) -> None:
    """让采集器把它本地的内容落成 obs md。

    「这一轮抓到了多少」只认采集器 `materialize()` 交回来的清单,每个来源各记一次
    (见 `docs/decisions/daily.md`)。「交完了」是所有来源走完之后单独记的一行
    (`note_end`,记在自己这个子轮名下),不是某个来源的回执。
    """
    from kb import fetch_rounds

    key, seg = round_key()
    # 往 vault 落东西之前先报到(盘上留一行「这次运行还没交完」)。闸抛了要照抛:
    # 留不下这一行还照样导,落下去的文章就可能永远不进账。
    fetch_rounds.note_begin(key, seg)
    _per_channel("export", crawl_filter,
                 lambda collector, scope: fetch_rounds.note(key, collector.materialize))
    fetch_rounds.note_end(key, seg)


class _StopWhileWaiting(Exception):
    """等维护锁的时候用户按了停止。"""


def _lock_waiter(stage: str):
    """给一个阶段配一套等维护锁的回调,返回 `(等过没有, on_poll, on_wait)`。

    `on_wait` 低频出声,`on_poll` 每轮查「停止」,不能合一。等过锁的话拿到手之后
    调用方还要再认一次停止(落在两次轮询之间的那一下轮询不到);没等过就不认。
    """
    waited = {"on": False}

    def on_poll(_sec: float) -> None:
        waited["on"] = True
        if _state.get("stop_requested"):
            raise _StopWhileWaiting()

    def on_wait(sec: float) -> None:
        _stage(stage, "running",
               f"等维护锁:另一个 kb.db 维护任务正在跑(已等 {int(sec)} 秒)")

    return waited, on_poll, on_wait


def _run_index() -> None:
    """扫 vault → 增量 upsert → 收掉已删的 → 补向量,整趟在维护锁里(见
    `kb.maintenance`)。等不到锁就不做这一轮,下一轮全量比对自己补上。"""
    from kb.maintenance import LockBusy, maintenance_lock

    _stage("index", "running", "扫描 vault")
    waited, on_poll, on_wait = _lock_waiter("index")
    try:
        with maintenance_lock(on_wait=on_wait, on_poll=on_poll):
            if waited["on"] and _state.get("stop_requested"):
                raise _StopWhileWaiting()
            _index_pass()
    except _StopWhileWaiting:
        _stage("index", "stopped", "已请求停止:等维护锁时放弃了这一轮索引")
    except LockBusy as e:
        _stage("index", "error", f"索引没做: {e}")
    except Exception as e:
        _stage("index", "error", f"索引失败: {e}")


def _index_pass() -> None:
    from kb import store
    from kb.chunker import split_chunks
    from kb.extract import parse_pretagged, save_extraction
    from kb.scanner import ScanReport, scan_all

    conn = store.connect()
    try:
        now = _now()
        report = ScanReport()
        new = scanned = 0
        for doc in scan_all(report=report):
            scanned += 1
            if scanned % 5000 == 0:
                _stage("index", "running", f"已比对 {scanned} 篇")
            if store.observed_document_is_current(conn, doc):
                continue
            store.upsert_document(conn, doc, split_chunks(doc.body), now)
            pre = parse_pretagged(doc)
            if pre is not None:
                save_extraction(conn, doc.path, pre)
            new += 1
            if new % 25 == 0:
                conn.commit()
                _stage("index", "running", f"已索引 {new} 篇")
        _stage("index", "running", f"比对完 {scanned} 篇,核对已删除的文档")
        removed = store.remove_missing_documents(conn, report)
        conn.commit()
        # 这里不替抓取记账:「今天抓了多少」是物化那一步的产出,记在 `_run_export`。

        def _report(done: int, total: int) -> None:
            _stage("index", "running",
                   f"编码 {total} 个新 chunk" if done == 0 else f"编码 {done}/{total}")

        # 向量编码也在锁里(`chunk_vec` 没有外键级联,见 `kb.maintenance`)。
        from kb.embedder import embed_pending_chunks
        n = embed_pending_chunks(conn, _report)
        _stage("index", "error" if report.errors else "ok",
               f"新增/更新 {new},移除 {removed},新向量 {n}{report.warning}")
    finally:
        conn.close()


def _run_extract() -> None:
    """单独跑提取阶段(管道编排里 crawl+extract 同选时走 _extract_pass 的并行路径)。"""
    stats = _new_extract_stats()
    _extract_pass("", stats)
    _finish_extract_stage(stats)


def _new_extract_stats() -> dict:
    # failed/empty 按路径记 set(两轮会重试同一篇,计数要去重);failures 只留最终仍
    # 失败的;stale = 正文在调用期间被换掉(不算失败);no_text = 没有字可提(不判红、
    # 不回填);blocked = 队列没读出来,必须单记:其余计数全 0 的含义是「没有待提取」。
    return {"ok": 0, "promo": 0, "failed_paths": set(), "empty_paths": set(),
            "no_text_paths": set(), "stale_paths": set(), "failures": {},
            "blocked": ""}


def _extract_touched(stats: dict) -> int:
    """这一遍经手过几篇。0 的含义是「没有待提取的文档」,口径只有这一份;
    队列没读出来(`blocked`)不在这里答。"""
    return (stats["ok"] + len(stats["failed_paths"]) + len(stats["empty_paths"])
            + len(stats["no_text_paths"]) + len(stats["stale_paths"]))


def extract_told(stats: dict) -> bool:
    """这一遍有没有留下事实:队列没读出来,或者真经手过文档。编排层据此决定被跳过
    的这一步结论还收不收(`pipeline._skip_step`),否则读队列失败的红会被盖掉。"""
    return bool(stats.get("blocked")) or _extract_touched(stats) > 0


def _finish_extract_stage(stats: dict) -> None:
    # 排在所有计数之前:队列没读出来时计数全 0,会被念成「没有待提取的文档」。
    if stats.get("blocked"):
        _stage("extract", "error", stats["blocked"],
               failures=[{"title": "提取队列", "reason": stats["blocked"]}])
        return
    ok = stats["ok"]
    failed = len(stats["failed_paths"])
    empty = len(stats["empty_paths"])
    no_text = len(stats["no_text_paths"])
    stale = len(stats["stale_paths"])
    if _extract_touched(stats) == 0:
        _stage("extract", "ok", "没有待提取的文档")
        return
    detail = f"成功 {ok},失败 {failed}"
    if stats.get("promo"):
        detail += f",软广 {stats['promo']}(已排除出条目化)"
    if empty:
        detail += f",跳过 {empty}(正文空,需回填)"
    if no_text:
        # 措辞里不许出现「正文空」:pipeline_retry 按这三个字决定跑不跑回填。
        detail += f",无正文 {no_text}(仅图片等,已记录不再提示)"
    if stale:
        detail += f",跳过 {stale}(正文已更新,下轮重提)"
    _stage("extract", "ok" if failed == 0 and empty == 0 else "error", detail,
           failures=list(stats["failures"].values()))


# 提取并发数。约束是中转站的并发/速率限制与按 token 计费,不是本机资源。
EXTRACT_WORKERS = 6


def _extract_one(path: str) -> tuple[dict | None, str, str, str]:
    """工作线程:读模型输入(独立连接)→ 调 LLM。不碰共享连接,写库留在主线程。

    返回 (判定结果, 空档位, content_hash 版本, 输入指纹)。正文为空时不调 LLM,空档位
    由 extract.body_gap 给(`empty` 可回填,`no_text` 由主线程落终态)。四样输入都取自
    `extract.model_input` 的同一个快照;版本号带到 `mark_no_body`、指纹带到
    `commit_extraction`,各防一种「期间被换版」。
    """
    from kb import store
    from kb.extract import body_gap, extract_with_llm, model_input

    conn = store.connect()
    try:
        snap = model_input(conn, path)
    finally:
        conn.close()
    gap = body_gap(path, snap["body"])
    if gap:
        return None, gap, snap["version"], ""
    return (extract_with_llm(snap["title"], snap["body"],
                             account=snap["account"]), "",
            snap["version"], snap["seen"])


def _extract_pass(label: str, stats: dict) -> None:
    """跑一轮提取,结果累加进 stats。label 用于进度展示("存量"/"增量")。

    LLM 调用在线程池里并发,DB 写全部留在本线程串行,避免多写者竞争。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from kb import store
    from kb.extract import (NO_BODY_NO_TEXT, StaleBody, commit_extraction,
                            mark_no_body, pending_docs)

    conn = store.connect()
    try:
        try:
            todo = pending_docs(conn)
        except Exception as e:
            # 读不到队列:不能当成「没有待提取」,也不让异常冒出去。必须记进 stats,
            # 否则收尾按「计数全 0」把这里落的红刷成绿。
            stats["blocked"] = f"读不到订阅的提取开关:{e}"
            _stage("extract", "error", stats["blocked"])
            return
        # 读到了就清掉上一轮的 blocked(两轮共用 stats);必须排在空队列 return 之前。
        stats["blocked"] = ""
        if not todo:
            if label:
                _log(f"extract: {label}无待提取文档")
            return
        _stage("extract", "running", f"{label}提取 0/{len(todo)}")
        done = 0
        with ThreadPoolExecutor(max_workers=EXTRACT_WORKERS) as pool:
            # 只传 path:标题和账号由工作线程从同一个快照里取(这份名单会比正文旧)。
            futs = {pool.submit(_extract_one, row["path"]): row
                    for row in todo}
            for fut in as_completed(futs):
                row = futs[fut]
                done += 1
                try:
                    data, gap, version, seen = fut.result()
                    if gap == NO_BODY_NO_TEXT:
                        # 终态:不进 failures、不判红;标记跟 content_hash 走。
                        marked = mark_no_body(conn, row["path"], version)
                        conn.commit()
                        if marked:
                            stats["no_text_paths"].add(row["path"])
                            stats["empty_paths"].discard(row["path"])
                            # 落了终态:旧失败计数一起清掉,否则收尾按它判红
                            stats["failed_paths"].discard(row["path"])
                            stats["failures"].pop(row["path"], None)
                            _log("extract: 无正文可提取(仅图片等) "
                                 f"{row['title'][:24]}")
                        else:
                            # 判定期间换版了:什么都不记,下一轮按新版重判
                            _log("extract: 正文在判定期间更新,留待下一轮 "
                                 f"{row['title'][:24]}")
                    elif data is None:
                        stats["empty_paths"].add(row["path"])
                        stats["failures"][row["path"]] = document_failure(row, "正文为空,需回填")
                        _log(f"extract: SKIP 正文为空 {row['title'][:24]}")
                    else:
                        # 校验、落库、回写整段在锁里,见 extract.commit_extraction。
                        commit_extraction(conn, row["path"], data, seen)
                        promo = data.get("promo") or {}
                        if promo.get("level") == "hard":
                            stats["promo"] += 1
                            _log(f"extract: 软广 {row['title'][:24]} — "
                                 f"{promo.get('reason', '')[:40]}")
                        stats["ok"] += 1
                        # 存量轮失败、增量轮成功:清掉旧失败记录,计数才是最终状态
                        stats["failed_paths"].discard(row["path"])
                        stats["empty_paths"].discard(row["path"])
                        stats["no_text_paths"].discard(row["path"])
                        stats["stale_paths"].discard(row["path"])
                        stats["failures"].pop(row["path"], None)
                except StaleBody:
                    # 不是故障:正文被换过,下一轮重提;不记失败。
                    stats["stale_paths"].add(row["path"])
                    stats["failed_paths"].discard(row["path"])
                    stats["failures"].pop(row["path"], None)
                    _log(f"extract: SKIP 正文已更新 {row['title'][:24]}")
                except Exception as e:
                    stats["failed_paths"].add(row["path"])
                    stats["failures"][row["path"]] = document_failure(row, str(e)[:160])
                    _log(f"extract: FAIL {row['title'][:24]}: {e}")
                _stage("extract", "running",
                       f"{label}提取 {done}/{len(todo)} — {row['title'][:24]}")
    finally:
        conn.close()


# ── wiki 层与条目化两段在 `kb/pipeline_wiki_stages.py` ──
# 按旧位置再导出:`pipeline.py` / `pipeline_retry.py` 按这里取,别删。
from kb.pipeline_wiki_stages import (        # noqa: E402 - 再导出,见上
    WIKI_DAILY as WIKI_DAILY,
    _fail_wiki as _fail_wiki,
    _ingest_pass as _ingest_pass,
    _ingest_pretagged_sources as _ingest_pretagged_sources,
    _run_export_script as _run_export_script,
    _run_projects as _run_projects,
    _run_wiki as _run_wiki,
)
