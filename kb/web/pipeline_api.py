# -*- coding: utf-8 -*-
"""数据管道 API:状态、手动触发、失败重试。

真正的阶段实现在 kb.pipeline;这里只是它的 HTTP 外壳。定时同步的配置不在这里
(只有日报那一条 `/api/daily/settings`,见 `docs/decisions/sync-schedule.md`)。
"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from kb import pipeline as pl
from kb import pipeline_flow as flow
from kb import run_trigger
from kb.collectors import (
    CollectorError,
    CollectorTimeout,
    DropIncomplete,
    active_collector,
    channel_labels,
    collection_channels,
    item_aliases,
    item_dropper,
    retired_channels,
    target_typing,
)

router = APIRouter()


def _channel(value: str | None) -> str:
    try:
        return active_collector(value).name
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@router.get("/api/pipeline/channels")
def pipeline_channels():
    """可勾选的来源。`labels` 含已退役的通道名(历史运行记录里可能写着);`aliases` 给浏览器
    localStorage 里存着的选择用。"""
    return {"channels": collection_channels(), "default": active_collector().name,
            "labels": channel_labels(), "aliases": retired_channels()}


@router.get("/api/pipeline/status")
def pipeline_status(pending: bool = False, source: bool = True, channel: str | None = None):
    state = dict(pl.get_state())
    state["stop_supported"] = True
    # 来源状态要起采集器 CLI 并触网探测,可能几十秒。只想知道管道在不在跑的调用方
    # (kb.sh 的停机保护)带 source=false 跳过它。
    if source:
        selected = channel or (state.get("crawl_filter") or {}).get("channel")
        state["source"] = pl.source_status(_channel(selected))
    # `last_result()` 而不是 `load_last_run()`:磁盘那份在状态写失败的那一轮会落后一轮,
    # 面板会显示上一轮的结论。
    latest = pl.last_result() or None
    state["last_run"] = latest
    # 这份回包自证它对应哪一轮终态,前端拿它当「待处理数 / 历史清单是不是这一轮的」的凭据
    # (空串分不清「还不知道」和「已经追平」)。跑着的时候报的是正在跑这一轮的版本。
    state["result_version"] = pl.result_version(state if state["running"] else (latest or {}))
    # 历史清单整份的版本(`history_rev`):非首行被原位改过时上面那个版本不动,前端靠它
    # 知道那份缓存该重取。
    state["history_rev"] = pl.history_rev()
    # 历史清单要对齐的那一轮:最新那一轮已经收尾的终态(`last_result`,跑着时是上一轮)。
    # `result_version` 跑着时报的是还不在历史里的那一轮,不能拿它当历史的目标。
    state["settled_version"] = pl.result_version(latest or {})
    # 今天还欠着的那几步(当日账本的口径,见 `pipeline_retry.today_failed`),「重试失败项」
    # 按它露面,不只看最近一轮有没有红。跑着的时候不算:按钮本来藏着,而这一问要读账本文件。
    # `today_owed` 是每一步欠在哪几个来源上(和 `today_failed` 同一次派生),面板念来源名用。
    owed = {} if state["running"] else pl.today_owed()
    state["today_failed"] = list(owed)
    state["today_owed"] = owed
    # 非空 = 这个进程启动时只从历史恢复到最新那一轮,它的重试范围没留下。面板据此
    # 把「重试失败项」按不下去并如实说一句(后端那道闸在 `start_retry_failed`)。
    state["restore_gap"] = pl.restore_gap()
    # 待处理数要扫文件,只有显式要求且空闲时才算
    if pending and not state["running"]:
        state["pending"] = pl.pending_counts(_channel(channel)) if channel else pl.pending_counts()
    # 此刻那份「按类型排的计划」。读不出来就不给:卡片会退回只读节点,不该把整个状态接口带挂。
    try:
        live = flow.live(state)
        if live:
            # 日报那一批的停止记在日报那一侧,管道那一格读不到(两轮之间管道空着)
            live["stopping"] = flow.stopping(live["owner"], live["kind"])
        state["flow_live"] = live
    except Exception:                                  # noqa: BLE001 - 见上
        state["flow_live"] = None
    # 跑着的时候 `results` 是开跑时清零的那一格(收尾才写回),每个来源的成败给此刻的
    # 逐来源结果账。只读,读不出来就算了。
    if state["running"]:
        try:
            from kb import pipeline_results
            state["results"] = pipeline_results.snapshot()
        except Exception:                              # noqa: BLE001 - 见上
            pass
    # 用户已经在明细里处理掉的那几条不再送出去(见 `kb.pipeline_failures`)。过滤只待在出口
    # 这一处,运行记录(内存、整批汇总、两份落盘)一个字节都不动;而且要等回包拼完才过滤,
    # 否则后挂上去的实时结果账会把刚处理掉的那几条带回来。
    pl.strip_failure_state(state)
    # 「从浏览器采集」按条目此刻的状态标(见 `kb.pipeline_capture`)。排在过滤之后;
    # 旁路,读不出来就不标。
    try:
        from kb import pipeline_capture
        pipeline_capture.mark_state(state)
    except Exception:                                  # noqa: BLE001 - 见上
        pass
    return state


@router.get("/api/pipeline/runs")
def pipeline_runs():
    """最近几轮同步的终态,最新在前(当前状态只留最后一轮,历史单独落一份)。形状和
    `/api/pipeline/status` 里的 `last_run` 一致。"""
    # `error` 如实带上最近一次留档失败的异常类型:留档是旁路,失败不声张成同步失败,
    # 但也不许静默(否则「历史里没有这一轮」和「这一轮没跑过」分不出来)。
    # 清单的指纹(`history_rev`)在读清单之前取:间隙里又写了一次的话回包带的是旧指纹,
    # 前端下次轮询会再取;读完再取可能拿新指纹给一份旧清单盖章。
    rev = pl.history_rev()
    runs = pl.load_history()
    # 每条记录附的几个字段是各自独立的契约,不许共用:
    # `version`:完成版本,前端拿首条判「清单是不是最新那一轮的」,口径同状态端点,空清单也有值。
    # `key`:逐行唯一的选择键。不能用 `run_id`(老记录没有),也不能用完成版本(会撞)。
    # `invalid`:这一行算不算一轮运行,判据过恢复那边同一个 `valid_round`。
    # `is_current`:这一行是不是此刻屏幕上那份结果,由后端按 `same_event`(只认可信身份)证明,
    #   不许前端拿「排第一」当证据(留档失败的那一轮不在历史里);证明不了就不标。
    current = pl.last_result() or {}
    taken: set[str] = set()
    for run in runs:
        run["version"] = pl.result_version(run)
        run["key"] = pl.row_key(run, taken)
        run["invalid"] = not pl.valid_round(run)
        run["is_current"] = pl.same_event(run, current)
    # 清单的版本和状态端点同一个口径(空清单也有值,见 `result_version`)。取第一个有效行:
    # 拿无效首行算出来是 `none`,和状态端点永远对不上,面板会一直提示「历史还没追平」。
    first = next((r for r in runs if not r["invalid"]), {})
    # 口径同状态端点:处理掉的那几条在任何一轮里都不再出现。
    pl.strip_failure_runs(runs)
    try:
        from kb import pipeline_capture
        pipeline_capture.mark_runs(runs)
    except Exception:                                  # noqa: BLE001 - 口径同状态端点
        pass
    # `keep_days`:保留口径由后端说,前端不自己写死天数。
    return {"runs": runs, "error": pl.persist_error(),
            "version": pl.result_version(first), "history_rev": rev,
            "keep_days": pl.history_keep_days()}


class ChannelScope(BaseModel):
    """一次同步里的一个来源:抓它的哪些订阅。三个名单是三种身份写法,三个都空 = 全部订阅。

    - `names`:面板名单上勾的显示名。名单按名字去重过,一行代表同名的那几条,勾它就是都跑。
    - `ids`:入口点名的订阅编号(每行那颗「同步」)。
    - `accounts`:无类型字符串,只有旧页面和脚本直调还在发,按「编号或名字都认」解
      (`kb/feeds/targets.py` 的第三档)。新页面不发它(见 `_targets`)。
    """

    channel: str
    names: list[str] | None = None
    ids: list[str] | None = None
    accounts: list[str] | None = None


class PipelineRunRequest(BaseModel):
    stages: list[str] | None = None  # None = 全部
    # 以下几个用于范围抓取(只影响 crawl 阶段):
    # 填了日期区间则按 [since_date, until_date] 补抓;accounts 空/None = 来源的全部目标
    #: 单来源的无类型名单(口径同 `ChannelScope.accounts`);新页面发的是 `channels`。
    accounts: list[str] | None = None
    since_date: str | None = None   # "YYYY-MM-DD"
    until_date: str | None = None   # "YYYY-MM-DD"
    channel: str | None = None
    # 多来源一起抓:每个来源各带自己的订阅。给了它就不看上面的 channel/accounts
    channels: list[ChannelScope] | None = None
    #: 这一轮是人按的还是定时自己跑的。判和盖都在 `kb.run_trigger`,这里只是声明。
    #: 默认手动:这个端点只有人会调(定时走进程内的 `daily_run.tick`,不经过 HTTP);
    #: 自动调用方得自己声明 `schedule`。
    trigger: str = run_trigger.MANUAL


def _scopes(body: PipelineRunRequest | None) -> list[dict]:
    """把请求里的来源整理成 [{"channel", "accounts"}],顺序就是抓取顺序。"""
    if body and body.channels is not None:
        if not body.channels:
            raise HTTPException(400, "请至少选择一个来源")
        scopes, seen = [], set()
        for item in body.channels:
            name = _channel(item.channel)
            if name in seen:
                raise HTTPException(400, "同一个来源只能选一次")
            seen.add(name)
            scopes.append({"channel": name,
                           "accounts": _targets(name, item.names, item.ids,
                                                item.accounts)})
        return scopes
    name = _channel(body.channel if body else None)
    return [{"channel": name,
             "accounts": _targets(name, None, None,
                                  body.accounts if body else None)}]


def _accounts(names: list[str] | None) -> list[str]:
    if names and any(not name.strip() for name in names):
        raise HTTPException(400, "订阅名称不能为空")
    return list(names or [])


def _targets(channel: str, names, ids, legacy) -> list[str]:
    """把请求里那几个目标整理成带类型的身份(`ChannelScope` 那三个字段)。

    类型由字段位置决定,不由字符串长相决定(靠猜会把用户没选的另一条订阅也抓上)。打前缀交给
    采集器(`TargetTyping`);没有这个能力的来源(公众号:目标原样就是账号名)不许打前缀。
    """
    typing = target_typing(active_collector(channel))
    named, numbered, old = _accounts(names), _accounts(ids), _accounts(legacy)
    if typing is None:
        # 按编号点名要拒,不许静默当成名字:这条来源没有编号,当名字发下去一个号都不抓,
        # 而面板上说「同步已开始」。
        if numbered:
            raise HTTPException(400, "这个来源不按编号点名，请按名称选择")
        return named + old
    return typing.id_targets(numbered) + typing.name_targets(named) + old


#: 按来源跑的那几步。口径只有一份:`pipeline_stages.run_scopes` 判的是同一件事,
#: 前端那一份是 `kb/static/js/pipe_stages.js` 的 `PIPE_SOURCE_STAGES`。
_SOURCE_STAGES = frozenset({"crawl", "export"})


@router.post("/api/pipeline/run")
def pipeline_run(body: PipelineRunRequest | None = None):
    stages = body.stages if body else None
    # 显式点名了来源敏感的步骤、却一个来源都没给:拒,不许替他挑一个。`_scopes` 的兜底
    # (默认采集器)只对「什么都没点名」的整库同步成立;静默跑错来源救不回来。
    if (isinstance(stages, list) and _SOURCE_STAGES & set(stages)
            and not (body and (body.channels is not None or body.channel))):
        raise HTTPException(400, "这一次要跑抓取或导出，请至少选择一个来源")
    scopes = _scopes(body)
    # 人按的那一轮跳过来源退避。判据不在这儿(`kb.run_trigger`:四个入口一份口径)
    crawl_filter: dict = run_trigger.apply_force(
        {"channel": scopes[0]["channel"]}, body.trigger if body else None)
    # 只有一个来源时仍写成老样子的 channel + accounts:存量状态文件、重试记录
    # 和还没升级的读取方因此一行都不用改
    if len(scopes) > 1:
        crawl_filter["channels"] = scopes
    if body and (body.since_date or body.until_date):
        if not (body.since_date and body.until_date):
            raise HTTPException(400, "起始和结束日期必须同时提供")
        try:
            dates = [date.fromisoformat(d) for d in (body.since_date, body.until_date)]
            if dates[0] > dates[1] or [d.isoformat() for d in dates] != [body.since_date, body.until_date]:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "日期须为 YYYY-MM-DD，且起始日期不能晚于结束日期") from None
    # 只限定目标、不限定时间也要成立:给了 accounts 没给日期时不许退回 crawl_filter=None,
    # 否则筛选被静默忽略、全部订阅照抓。
    if body and (body.since_date or body.until_date
                 or any(scope["accounts"] for scope in scopes)):
        crawl_filter.update({
            "accounts": scopes[0]["accounts"],
            "since_date": body.since_date or "",
            "until_date": body.until_date or "",
        })
    # 收下真实原因再报:没起跑除了「已在运行中」,还可能是这一轮的持久化边界落不下来
    # (数据目录写不进去),那是要动手的故障。
    why: list[str] = []
    if not pl.start_pipeline(stages, crawl_filter=crawl_filter, refused=why):
        raise HTTPException(409, why[0] if why else "管道已在运行中")
    return {"ok": True}


class StopRequest(BaseModel):
    """`run_id` = 点停止那一刻页面上那一轮。空串 = 停此刻在跑的那一轮(不带请求体的老调用)。"""

    run_id: str = ""


@router.post("/api/pipeline/stop")
def pipeline_stop(body: StopRequest | None = None):
    """停的是页面上确认过的那一轮:确认框开着的时候那一轮可能已经收尾、下一轮接上了,
    带着身份来的就在停止那把锁里核一遍(`pipeline_state.request_stop`),对不上不停。"""
    run_id = body.run_id if body else ""
    if not pl.request_stop(run_id):
        if run_id and pl.get_state().get("running"):
            raise HTTPException(409, flow.STALE)
        raise HTTPException(409, "当前没有正在执行的同步")
    return {"ok": True, "detail": "当前执行中的阶段结束后停止，已完成的结果会保留"}


class FlowRequest(BaseModel):
    """同步中心类型节点上的那颗按钮。`owner` 原样回传 `flow_live.owner`。"""

    owner: str
    node: str
    action: str


@router.post("/api/pipeline/flow")
def pipeline_flow_request(body: FlowRequest):
    """本次跳过 / 撤回跳过 / 结束本类型 / 不等了继续(`go`)。不受理就 409 带原因(面板原样 toast)。

    owner 对不上就不受理:页面开着的那份可能是上一轮的计划,点下去不能落到这一轮头上。
    """
    ok, why = flow.request(body.owner, body.node, body.action)
    if not ok:
        raise HTTPException(409, why)
    return {"ok": True, "flow": flow.record(body.owner) or None}


@router.post("/api/pipeline/retry-failed")
def pipeline_retry_failed():
    """一键重试所有失败项:按上次各阶段的失败状态自动编排
    抓取/导出/回填空正文/索引/提取的重试链。"""
    ok, msg = pl.start_retry_failed()
    if not ok:
        raise HTTPException(409, msg)
    return {"ok": True, "plan": msg}


class FailureDropRequest(BaseModel):
    """面板上那条失败明细的 `drop` 字段,原样回传。"""

    channel: str
    id: str
    account: str | None = None
    #: 原文链接。采集器拿它算链接身份 —— 库里已经没有那一行时,只有这个键
    #: 挡得住换个通道再次发现同一篇(见 `cli._drop_missing`)。
    link: str | None = None


@router.post("/api/pipeline/failures/drop")
def pipeline_drop_failure(body: FailureDropRequest):
    """明细里这一条内容:以后不再采集它。

    两步,顺序不许反:先让采集器真正删掉并拉黑(不可逆),成了之后才记进「别再显示」的账本。
    反过来的话采集器那一步失败时这条已经从面板消失,一个还在被重试的待处理项就静默丢了。
    """
    name = _channel(body.channel)
    dropper = item_dropper(active_collector(name))
    if dropper is None:
        raise HTTPException(400, f"{active_collector(name).label}不支持移除单条内容")
    item_id = (body.id or "").strip()
    if not item_id:
        raise HTTPException(400, "这一条没有可用的标识，无法移除")
    ref = {"id": item_id, "account": body.account or "", "link": (body.link or "").strip()}
    try:
        detail = dropper.drop_item(ref)
    except DropIncomplete as e:
        raise HTTPException(409, str(e)) from None
    except CollectorTimeout as e:
        raise HTTPException(504, str(e)) from None
    except CollectorError as e:
        raise HTTPException(400, str(e)) from None
    # 账本写不上不许把整件事报成失败:不可逆的那一步已经成了,报红会让用户反复重试。
    # 在文案里如实说一句。
    try:
        for identity in item_aliases(dropper, ref):
            pl.drop_failure(name, identity)
    except Exception as e:  # noqa: BLE001 - 理由就在上面
        detail += f"（面板记录没写成：{type(e).__name__}，这一条下次同步后不再出现）"
    return {"ok": True, "detail": detail}


@router.get("/api/pipeline/accounts")
def pipeline_accounts(channel: str | None = None):
    """来源里可筛选的目标列表(公众号名等),给管道面板的筛选下拉用。"""
    try:
        return {"accounts": pl.source_targets(_channel(channel))}
    except CollectorError as e:
        raise HTTPException(400, str(e)) from None
