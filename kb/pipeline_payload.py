# -*- coding: utf-8 -*-
"""一轮运行的终态记录长什么样(`run_payload`),和「这一轮的类型计划带不带」那道核对。

落盘的、按 id 留的、并进批次汇总的是同一份契约,唯一入口是
`pipeline_state.run_payload()`。这里的函数一律不碰 `_state`,要哪一份传哪一份进来。
"""
from __future__ import annotations

from copy import deepcopy

from kb import pipeline_results as _results


def run_payload(state: dict) -> dict:
    """一轮运行的终态记录。落盘的那份和按 id 留的那份必须是同一份(缺字段的记录会在
    合并时被滤掉)。"""
    return {
        "started_at": state["started_at"],
        "finished_at": state["finished_at"],
        "stopped": state.get("stopped", False),
        "run_kind": state.get("run_kind", ""),
        "planned_stages": state.get("planned_stages"),
        "stages": deepcopy(state["stages"]),
        "crawl_filter": deepcopy(state["crawl_filter"]),
        # 导出范围单独落一份:下一次重试要从它恢复,不是从收窄后的抓取范围
        "export_filter": deepcopy(state.get("export_filter") or {}),
        # run_id 跟名单一起落盘:retry_notes 要拿它认"这份名单是不是这一轮的"
        "run_id": state.get("run_id", ""),
        # 完成序号 + 发号世代:恢复时靠它们分先后(`pipeline_persist._seq_of`)。
        # 合并出来的那份也要带,否则重启之后被判成比子轮更旧。
        "run_seq": state.get("run_seq", 0),
        "seq_gen": state.get("seq_gen"),
        "crawl_retry": deepcopy(state.get("crawl_retry") or {}),
        # 结果账:逐来源的结论和实际覆盖的范围(`kb/pipeline_results.py`),当日账本
        # 折的就是它,必须跟着这份契约落盘。
        "results": _results.snapshot(),
        # 这一轮按类型排的那条线。也跟着这份契约走(不能只进历史那一份,见
        # `docs/decisions/sync-flow.md`)。
        **own_flow(state),
        # 这一批的结果发布到第几版(`own_revision`)。合并那一份才有,子轮自己没有。
        **own_revision(state),
        "log": list(state["log"]),
    }


def own_flow(state: dict) -> dict:
    """这一轮自己的类型计划(`{"flow": ...}`),不是它的就是 `{}`。只认身份对得上的
    那一份(进程内那一格可能是上一轮或别人的;前端同口径:`pipeFlowTrusted`)。"""
    told = state.get("flow")
    if isinstance(told, dict) and told.get("run") and told.get("run") == state.get("run_id"):
        return {"flow": deepcopy(told)}
    return {}


def own_revision(state: dict) -> dict:
    """这一轮结果的业务修订号(`{"revision": {"run", "n"}}`),不是它的就是 `{}`。

    批次每发布一次进一版(出报的结论在最后一个子轮收尾之后才发布,光凭 run id 分不
    出「同一轮、结论更新了」)。只认身份对得上的那一份,口径同 `own_flow`。
    """
    rev = state.get("revision")
    if not isinstance(rev, dict) or not rev.get("run") or rev.get("run") != state.get("run_id"):
        return {}
    n = rev.get("n")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        return {}
    return {"revision": {"run": rev["run"], "n": n}}
