# -*- coding: utf-8 -*-
"""一个阶段被几个来源各跑一遍时的汇报(分段合并),和各来源自己留下的失败名单。

「重试失败项」那份名单的硬约束在 `docs/decisions/retry-scope.md`。

依赖方向只有一个:本模块 → `pipeline_state`(那边只延迟 import 反过来的方向)。公开名
(`stage_segment` / `clear_segments` / `note_retry_targets`)直接从本模块取,不许在
`pipeline_state` 再导出一次 —— 那会引回模块级互相 import。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager

from kb import pipeline_state as ps


# ── 多来源分段汇报 ──────────────────────────────────────────────────────────────
# crawl / export 两个阶段是每个来源各跑一遍的。各自直接写 _state["stages"][name] 的话
# 后一个来源的结论会把前一个整个盖掉,所以按来源分段记、合并后再发布。
_segments: dict[str, list[dict]] = {}
# 每条线程自己开着的那一段({阶段: 那一段})。几个来源同时跑时「最后追加的那一段」
# 不等于「我这一段」(`pipeline_lanes`)。
_mine = threading.local()
# 「改一段 → 合并 → 发布那张合并卡片」是一个整体,要在这把锁里做完:否则先合并的那条
# 线程会拿旧快照盖掉后发布的,合并卡片停在 running。两个发布口(`stage_segment` 收尾、
# `fold` → `pipeline_state._stage`)共用这一把;锁内只动内存,不碰网络和磁盘。
# 锁序:`pipeline_state._lock` 在外(`_end_run` 持着它调 `_stage`),这把在里。
publish_lock = threading.RLock()

# 合并后的状态取"最要紧"的那一档:有一个红就是红,还有没跑完的就是执行中,
# 剩下全跳过才算跳过。
_MERGE_ORDER = ("error", "running", "pending", "stopped", "skipped", "ok")


def _merge_segments(segments: list[dict]) -> dict:
    status = next((s for s in _MERGE_ORDER
                   if any(seg["status"] == s for seg in segments)), "ok")
    entry: dict = {
        "status": status,
        "detail": "；".join(f"{seg['label']}：{seg['detail']}"
                            for seg in segments if seg.get("detail")),
    }
    failures = [item for seg in segments for item in seg.get("failures", [])]
    if failures:
        # 各段自己已经可能截过:总数取"各段记下的总数之和",而不是截完之后的长度
        ps._cap_failures(entry, failures)
        total = sum(seg.get("failures_total") or len(seg.get("failures") or [])
                    for seg in segments)
        if total > len(entry["failures"]):
            entry["failures_total"] = total
    return entry


@contextmanager
def stage_segment(name: str, label: str):
    """把这一段时间里对 name 阶段的汇报记成"label 这个来源的那一段"。"""
    current = {"label": label, "status": "running", "detail": ""}
    with publish_lock:
        segments = _segments.setdefault(name, [])
        segments.append(current)
    own = _open()
    outer = own.get(name)
    own[name] = current
    try:
        yield
    finally:
        own[name] = outer
        with publish_lock:
            if current["status"] == "running":
                # 采集器连一次最终状态都没报(异常穿出去了):不替它编一个成功
                current.update({"status": "error",
                                "detail": current["detail"] or "没有返回结果"})
            ps._state["stages"][name] = _merge_segments(segments)


def clear_segments() -> None:
    with publish_lock:
        _segments.clear()


def _open() -> dict:
    own = getattr(_mine, "segs", None)
    if own is None:
        own = _mine.segs = {}
    return own


def _current(name: str, segments: list[dict]) -> dict:
    """`_stage` 这一句该并进哪一段:这条线程自己开着的那一段。

    没开过段的线程(采集器自己的工作线程)只在只有一段还开着时算它的;几段同时开着就
    退回最后那一段(见 `pipeline_lanes`)。
    """
    own = _open().get(name)
    if own is not None and any(seg is own for seg in segments):
        return own
    running = [seg for seg in segments if seg["status"] == "running"]
    return running[0] if len(running) == 1 else segments[-1]


# ── 「重试失败项」要重试谁 ─────────────────────────────────────────────────────
# 报得出「这一轮哪几个目标失败了」的采集器在这里留一份稳定身份的名单(订阅是它的 id),
# 「重试失败项」据此把下一轮的抓取范围收到失败项上。
#
# - 名单必须在失败那一刻记下来,不能事后从订阅行的 `last_error` 反推:改址时的 reset
#   会清掉它,那不是「抓成功了」的证据。
# - 必须按来源各记一份,判据是「这个来源留下名单了吗」:没留下(整批失败、或者它报不出
#   名单)一律按原范围重跑,不许被别的来源的失败项收窄成空集。
# - 名单带着这一轮的 run id:身份对不上的陈旧名单不作数,不必在每条启动路径上各清一次。


def note_retry_targets(channel: str, targets, at: str) -> None:
    """记下「这个来源这一轮有哪几个目标失败了」。

    `targets` 是稳定身份(订阅 id 这类),不是显示名 —— 显示名会被改。

    `at` 是这份名单的时刻,用来回答「这个目标后来有没有成功同步过」。必填,而且要用
    采集器自己那套时间格式(订阅那边是 `reg.now()` 的 UTC ISO,不是这里 `_now()` 的
    本地空格格式):两种格式直接比字符串是错的,ISO 那个恒大于空格那个,整份名单会被
    摘空。所以不给默认值、也不回落到 `_now()`。空串 = 不设时间判定,保守多抓一次。
    """
    run = ps._state.get("run_id") or ""
    # 整段在锁里:几路同时头一次记名单时,各自新建一份再整张换上去会互相盖掉
    with publish_lock:
        note = ps._state.get("crawl_retry") or {}
        if note.get("run") != run:
            note = {"run": run, "channels": {}}
            ps._state["crawl_retry"] = note
        note["channels"][channel] = {"targets": [str(t) for t in targets], "at": at}


def fold(name: str, entry: dict, detail: str) -> tuple[dict, str] | None:
    """这一阶段正被几个来源各跑一遍时,把 `entry` 并进当前这一段。

    返回 `(对外的那条结论, 带来源前缀的 detail)`;这一阶段没在分段就返回 `None`
    (「没在分段」和「分段合成出来是空」是两件事)。合并判据只有 `_merge_segments` 一处。
    调用方要持着 `publish_lock`,一直持到把结论发布出去。
    """
    segments = _segments.get(name)
    if not segments:
        return None
    seg = _current(name, segments)
    seg.update(entry)
    return (_merge_segments(segments),
            f"{seg['label']}：{detail}" if detail else detail)
