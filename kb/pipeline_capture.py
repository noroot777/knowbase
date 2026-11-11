# -*- coding: utf-8 -*-
"""同步面板失败明细按条目现状改写:「从浏览器采集」标不标、人已经补好的那条还显不显示。

出口那一刻做,不写进运行记录:明细是一轮运行的事实,落了盘就不再变,而「这一条现在还
能不能从浏览器补正文」是条目此刻的状态。

位置同 `kb.pipeline_failures.strip`:回包拼完了、送出去之前,按每条明细自带的身份
(`drop` 里的 `channel` / `id`)问一次 `intake_diag.lanes.capturable`(和「问题与待办」
那颗按钮同一份判据),问得到就标 `capture`(那一条真实的 `feed_items.key`),问不到就
摘掉。只认 `drop` 带来的身份,不按标题猜(`docs/decisions/failure-drop.md`)。
"""
from __future__ import annotations

import json


def _entries(run):
    """一份运行结果里所有带明细的格子:阶段卡片,和结果账里逐来源那几格。"""
    if not isinstance(run, dict):
        return
    stages = run.get("stages")
    for stage in stages.values() if isinstance(stages, dict) else []:
        if isinstance(stage, dict):
            yield stage
    results = run.get("results")
    for owned in results.values() if isinstance(results, dict) else []:
        for cell in owned.values() if isinstance(owned, dict) else []:
            if isinstance(cell, dict):
                yield cell


def _failures(runs):
    for run in runs:
        for entry in _entries(run):
            items = entry.get("failures")
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict):
                    yield item


def _ref(item) -> tuple[str, str] | None:
    drop = item.get("drop")
    if not isinstance(drop, dict):
        return None
    channel, key = drop.get("channel"), drop.get("id")
    if isinstance(channel, str) and isinstance(key, str) and channel and key:
        return channel, key
    return None


#: 「这份正文是人补进来的」那几条路写进 `body_provenance` 的 `method`:采集抽屉
#: (`browser_capture.save` 记 `browser_<取法>`)、收录时改用这一页的正文
#: (`grab` 记 `browser_grab`)、手动粘贴(`browser_capture.save_pasted`)。
def _by_hand(provenance: str) -> bool:
    try:
        method = json.loads(provenance or "").get("method") or ""
    except (ValueError, TypeError, AttributeError):
        return False
    return isinstance(method, str) and (method == "manual_paste"
                                        or method.startswith("browser_"))


def _hand_filled(refs) -> dict[tuple[str, str], int]:
    """这几条里此刻那份正文是人补进来的那几条,各自此刻的 `content_rev`。纯读。"""
    keys = sorted({key for _kind, key in refs})
    if not keys:
        return {}
    from kb.feeds import registry as reg
    slots = ",".join("?" for _ in keys)
    with reg.read_db() as c:
        rows = c.execute(f"SELECT key, kind, content_rev, body_provenance FROM feed_items"
                         f" WHERE key IN ({slots})", keys).fetchall()
    return {(row["kind"], row["key"]): int(row["content_rev"] or 0) for row in rows
            if (row["kind"], row["key"]) in refs and _by_hand(row["body_provenance"])}


def _superseded(item, hand) -> bool:
    """这条正文补抓失败说的那一版,后来被人亲手补的正文换掉了。

    只认补抓那一步自己留下的证据:`body_rev`(`fulltext._failure` 记下的那一版)。翻译、
    导出那几类失败不算(补正文不替它们把事办完)。没记版本的旧记录分不出是哪一步,
    一律不拿掉(`mark` 只摘「不再抓取」),否则会把一条还没写进知识库的导出失败藏掉。
    """
    rev = item.get("body_rev")
    ref = _ref(item)
    return (ref in hand and isinstance(rev, int) and not isinstance(rev, bool)
            and hand[ref] > rev)


def mark(runs) -> None:
    """按条目现状改写这几份运行结果里的明细(就地改)。库各只问一次。

    ① 补抓失败说的那一版正文、后来被人亲手补的正文取代了的,那一条从明细里拿掉。判据是
       版本(`content_rev` 比失败时记下的新),不是时刻。没记版本的旧记录不拿掉
       (见 `_superseded`),落到③。阶段的结论和那句「本轮 N 条失败」是那一轮的事实,不改。
    ② 剩下的按 `lanes.capturable` 标上 / 摘掉 `capture`。
    ③ 此刻正文是人补的,剩下那几条(导出、翻译失败,旧记录)照旧显示、原因照旧在,只是
       不给「不再抓取」(摘掉 `drop`):不该在人刚补好的文章旁边摆一颗永久删除它的按钮。
    """
    runs = [run for run in runs if isinstance(run, dict)]
    refs = {ref for item in _failures(runs) if (ref := _ref(item))}
    hand = _hand_filled(refs) if refs else {}
    if hand:
        from kb.pipeline_failures import remove_where
        for run in runs:
            for entry in _entries(run):
                remove_where(entry, lambda f: _superseded(f, hand))
    items = list(_failures(runs))
    refs = {ref for item in items if (ref := _ref(item))}
    if refs:
        from kb.intake_diag.lanes import capturable
        able = capturable(refs)
    else:
        able = set()
    for item in items:
        ref = _ref(item)
        # 整对比,不只比 key:另一个来源的档案 ID 撞上这条 key 不许借走按钮。
        if ref and ref in able:
            item["capture"] = ref[1]
        else:
            item.pop("capture", None)
        if ref and ref in hand:
            item.pop("drop", None)


def mark_state(state) -> None:
    """`/api/pipeline/status` 的回包:当前这一轮和 `last_run` 两处(口径同 `strip_state`)。"""
    if isinstance(state, dict):
        mark([state, state.get("last_run")])


def mark_runs(runs) -> None:
    """历史清单整份过一遍。"""
    mark(runs or [])
