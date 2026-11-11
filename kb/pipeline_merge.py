# -*- coding: utf-8 -*-
"""一次业务轮里的几轮管道,合并成一份结果。纯合并:不判资格、不写盘,没有可变状态。

依赖方向单向:`pipeline_batch` → 本模块 → `pipeline_state`。不要在这里开「事后聚合」的
公开出口,原因见 `_merge_runs`。
"""

from __future__ import annotations

from copy import deepcopy

from kb.pipeline_results import merge as results_merge
from kb.pipeline_state import STAGES, _cap_failures, _now, new_run_id

# 日报那一轮不是一次管道运行(同步一轮 + 出报之后整理一轮),而「最近一次运行」只有
# 一份,后跑的会把先跑的盖掉,失败明细和「重试失败项」一起消失。所以收尾时把这一批
# 合并成一份发布,让查看和重试面对的是整个业务轮。

# 合并时谁盖谁。只在各自计划里有这个阶段的记录之间比:没计划过的那一档是
# `skipped/未选择`,让它参与比较会把另一轮真实的 ok 盖成「跳过」。
_MERGE_RANK = {"error": 4, "stopped": 3, "skipped": 2, "pending": 1, "running": 1, "ok": 0}


def _merge_stage(owned: list[tuple[str, dict]]) -> dict:
    """同一个阶段在几轮里的结果,合成不丢东西的一份。`owned` 是 (这一轮的来源名, 那一轮
    这个阶段的结果),按时间顺序。

    status 取最重的那一档,但 detail 和 failures 每一轮的都留(只挑最重的那个对象等于把
    另一个来源的原因和失败名单扔掉)。按来源挂名,不按文本去重:两个来源的 detail 可以
    一模一样,显示用的标题也不是身份。`failures` 一条都不并,原样按轮次接起来;上限跟
    `_stage` 一致(见 `_cap_failures`)。
    """
    worst = max((stage for _, stage in owned), key=_merge_rank)
    merged = {k: v for k, v in deepcopy(worst).items()
              if k not in ("detail", "failures", "failures_total")}
    details, failures = [], []
    for scope, stage in owned:
        text = (stage.get("detail") or "").strip()
        if text:
            details.append(f"{scope}：{text}" if scope else text)
        failures.extend(deepcopy(item) for item in stage.get("failures") or [])
    if details:
        merged["detail"] = "；".join(details)[:400]
    if failures:
        _cap_failures(merged, failures)
        total = sum(stage.get("failures_total") or len(stage.get("failures") or [])
                    for _, stage in owned)
        if total > len(merged["failures"]):
            merged["failures_total"] = total
    return merged


def _merge_rank(stage: dict) -> int:
    from kb.pipeline_retry import stage_failed
    # status=ok 但 detail 里写着「失败 3 个」也是失败。判据只有
    # `pipeline_retry.stage_failed` 一份(面板那边同口径在 `pipe_view.js` 的
    # `pipeHasFailure`):岔开一次就是按钮亮着而计划是空的。
    if stage_failed(stage):
        return _MERGE_RANK["error"]
    return _MERGE_RANK.get(stage.get("status") or "", 0)


def _scope_name(run: dict) -> str:
    """这一轮作用在哪几个来源上,写成人话。全库那一轮回空串(它不属于谁)。"""
    from kb.collectors import channel_labels     # 延迟:它反过来 import 本模块
    from kb.pipeline_stages import run_scopes
    labels = channel_labels()
    return " + ".join(labels.get(s["channel"], s["channel"]) for s in run_scopes(run))


def _merge_scopes(records: list[dict], key: str) -> dict:
    """把几轮的来源范围并起来。同一个来源出现多次时按先到的那份算。"""
    from kb.pipeline_stages import crawl_channels   # 延迟:它反过来 import 本模块
    merged: list[dict] = []
    for run in records:
        planned = run.get("planned_stages") or []
        if not ({"crawl", "export"} & set(planned)):
            continue              # 全库那一轮没有来源范围可言,见 `run_scopes`
        for scope in crawl_channels(run.get(key) or run.get("crawl_filter")):
            if scope["channel"] and not any(s["channel"] == scope["channel"] for s in merged):
                merged.append(scope)
    return scope_payload(merged)


def scope_payload(scopes: list[dict]) -> dict:
    """几个来源范围写成一份 `crawl_filter`。`{}` = 没有来源范围可言。

    这一份形状的口径只有这里(当日账本合成快照也过它,见 `pipeline_daybook`):一个
    来源时写回老样子的 `channel` + `accounts`,多个来源才摊成 `channels`。少写
    `channel` 那一格,`crawl_channels` 会回落到「没指定来源」、抓的是默认采集器。
    """
    scopes = [{'channel': s['channel'], 'accounts': list(s.get('accounts') or [])}
              for s in scopes if s.get('channel')]
    if not scopes:
        return {}
    if len(scopes) == 1:
        return {"channel": scopes[0]["channel"], "accounts": scopes[0]["accounts"]}
    return {"channel": scopes[0]["channel"], "channels": scopes}


def _merge_runs(records: list[dict], events: list[str] | None = None,
                kind: str = "") -> dict:
    """把一个业务批次里跑过的几轮合成不丢东西的一份。纯合并:不判资格、不写盘。

    唯一的调用方是 `pipeline_batch._publish_in_batch`。不要再开「事后聚合」的公开出口:
    合并要么发生在子轮收尾的同一步里,要么不发生 —— 否则子轮先写一份丢了前序失败的局部
    结果,中间进程一死那几条红就没了。

    - `events`:这一批自己的事件(已带时间戳),接在合并后的日志末尾。别改名叫 notes:
      函数里已经有一个 `notes`(失败名单),同名会遮住参数。
    - `kind`:这一批自己的身份,缺省回落成 `"sync"`;历史清单靠它分出这一轮是谁起的。
    - 来源范围、失败名单(`crawl_retry`)按来源并起来,「重试失败项」才拿得到那一轮的
      目标和原导出范围。
    - 合并后的身份沿用这一批最后那一轮的 run_id,不另发:另发等于把早先的批次伪装成刚
      产生的最新结果。
    """
    run_id = records[-1].get("run_id") or new_run_id()
    scopes = [_scope_name(r) for r in records]
    stages: dict[str, dict] = {}
    for name in STAGES:
        owned = [(scopes[i], r["stages"][name]) for i, r in enumerate(records)
                 if name in (r.get("planned_stages") or []) and (r.get("stages") or {}).get(name)]
        stages[name] = (_merge_stage(owned) if owned
                        else {"status": "skipped", "detail": "未选择"})
    planned = [s for s in STAGES
               if any(s in (r.get("planned_stages") or []) for r in records)]
    notes: dict = {}
    for run in records:
        note = run.get("crawl_retry") or {}
        if note.get("run") == (run.get("run_id") or ""):
            notes.update(note.get("channels") or {})
    started = [r.get("started_at") for r in records if r.get("started_at")]
    finished = [r.get("finished_at") for r in records if r.get("finished_at")]
    merged = {
        "started_at": min(started) if started else "",
        "finished_at": max(finished) if finished else _now(),
        "stopped": any(r.get("stopped") for r in records),
        "run_kind": kind or "sync",
        "planned_stages": planned,
        "stages": stages,
        "crawl_filter": _merge_scopes(records, "crawl_filter"),
        "export_filter": _merge_scopes(records, "export_filter"),
        # 结果账按 `(步骤, 来源)` 并起来,后面那一轮说了算(口径在
        # `pipeline_results.merge`)。不并的话折账只能把整批那张合并卡片摊到每个
        # 来源上。
        "results": results_merge(records),
        "run_id": run_id,
        # 顺序凭据沿用最后那一轮的(身份也是它的):恢复要靠这两格分出谁更新(见
        # `pipeline_persist._seq_of`),缺了它们整批那一份会被判成比子轮更旧。
        "run_seq": records[-1].get("run_seq", 0),
        "seq_gen": records[-1].get("seq_gen"),
        "crawl_retry": {"run": run_id, "channels": notes} if notes else {},
        "log": _merge_log(records, events),
    }
    return merged


def _merge_log(records: list[dict], events: list[str] | None) -> list[str]:
    """子轮日志接起来 + 这一批自己的事件。批次事件不许被各类的行数上限挤掉;接起来之后
    按类各留一份(`pipeline_lanes.trim`,口径同运行中那一份),刷得最快的那一路不许把别的
    来源仅有的那几行挤出去。"""
    from kb.pipeline_lanes import trim
    kept = list(events or [])[-20:]
    lines = [line for r in records for line in (r.get("log") or [])]
    return trim(lines) + kept
