# -*- coding: utf-8 -*-
"""勾了好几个来源时,各来源同时跑:每个来源一条线程,各自 抓取 → 导出。
只有一个来源时走 `pipeline._run_pipeline` 那条老路。

- 全库那几步前面有一道门(`Lanes.wait_gate`):入库要等所有来源跑完。用户点「不等了」
  之后,没跑完的几路照常跑完、照常记账,但导出挪到全库那几步之后(`Lanes.hold`,
  免得抢维护锁)。整轮收尾之前必须等所有来源跑完(`Lanes.join`):管道是单例,不许
  在还有一路写库时宣布空闲。
- 归属按线程认(`pipeline_lanes`):每条来源线程进门时绑上自己的通道。
- 账本的先后(`fetch_rounds`):登记(开轮,或者不抓取时报到「要开始导出了」)→ 各来源
  回执 → 所有来源走完才记「交完了」。登记在主线程上做,登记不上这一轮不起跑。
- 没跑的那一段也要建账,但不交覆盖范围(`_settle`):记成 `skipped` / `stopped`,旧
  欠账原样留着。一格都不建的话折账退回整步那张合并卡片,旧失败会被它结清。

硬约束在 `docs/decisions/sync-flow.md` 第一节。
"""
from __future__ import annotations

import threading
import time

from kb import pipeline_flow as flow
from kb import pipeline_lanes as lanes
from kb import pipeline_results as results
from kb.collectors import FetchScope, active_collector
from kb.pipeline_batch import round_key
from kb.pipeline_segments import stage_segment
from kb.pipeline_stages import (
    _channel_label, _one_channel, _scope_label, crawl_channels, gate_refused,
)
from kb.pipeline_state import _log, _stage, _state

SKIPPED = "本次跳过"
STOPPED = "已停止，未继续执行"
CUT = "本类型提前结束，这次没导出"
CUT_REST = "这一类提前结束，这一步没跑"


def _settle(stage: str, scope: dict, collector, status: str, detail: str) -> None:
    """这个来源这一步没跑:记它自己那一段,建一格账,不交覆盖范围。建账读不出计划
    范围时只记那一段。"""
    label = _channel_label(collector) if collector is not None else _scope_label(scope)
    with stage_segment(stage, label):
        if collector is not None:
            try:
                with results.channel_run(stage, scope["channel"], collector,
                                         scope["accounts"]):
                    _stage(stage, status, detail)
                return
            except Exception:                          # noqa: BLE001 - 见上
                pass
        _stage(stage, status, detail)


def _collector(scope: dict):
    """取这个来源的采集器,整条路上每个来源只取一次(理由在 `pipeline_stages._one_channel`)。"""
    try:
        return active_collector(scope["channel"]), None
    except Exception as e:                             # noqa: BLE001 - 记成它自己那一段
        return None, f"{type(e).__name__}: {e}"


def _broken(stage: str, scope: dict, label: str, detail: str) -> None:
    """这个来源这一步没起得来:合并卡片上记它那一段,结果账上也要记它自己那一格。"""
    with stage_segment(stage, label):
        _stage(stage, "error", detail)
    results.failed(stage, scope["channel"], scope.get("accounts"), detail)


def _guarded(stage: str, scope: dict, collector, run) -> None:
    """跑这个来源的这一步;炸了记成它自己那一段的失败,不带走后面的来源。隔离范围同
    `pipeline_stages._per_channel`;建账那一下就炸的由 `_broken` 补上那一格。"""
    try:
        with stage_segment(stage, _channel_label(collector)):
            try:
                _one_channel(stage, scope, run, collector)
            except Exception as e:                     # noqa: BLE001 - 见上
                _stage(stage, "error", f"{type(e).__name__}: {e}")
                results.failed(stage, scope["channel"], scope.get("accounts"),
                               f"{type(e).__name__}: {e}")
    except Exception as e:                             # noqa: BLE001 - 分段收尾自己炸了
        _broken(stage, scope, _scope_label(scope), f"{type(e).__name__}: {e}")


def _one_source(scope: dict, collector, steps: list[str], filters: dict, run: "Lanes",
                node: str) -> None:
    """一个来源的 抓取 → 导出,跑在它自己那条线程上(`Lanes._lane`)。"""
    from kb import fetch_rounds

    owner = run.owner
    if "crawl" in steps and not flow.advance(owner, node, "crawl"):
        _settle("crawl", scope, collector, "skipped", CUT_REST)
    elif "crawl" in steps:
        def _fetch(c, s: dict):
            """采集器报的覆盖范围要原样交上去(见 `pipeline_stages._one_channel`)。"""
            _log(f"采集通道: {_channel_label(c)}")
            return c.fetch(FetchScope(
                targets=tuple(s["accounts"]),
                since=filters.get("since_date", ""),
                until=filters.get("until_date", ""),
                force=bool(filters.get("force")),
            ))
        _guarded("crawl", scope, collector, _fetch)
    if "export" not in steps:
        return
    if not run.hold(node) or _state.get("stop_requested"):
        _settle("export", scope, collector, "stopped", STOPPED)
    elif flow.advance(owner, node, "export"):
        _guarded("export", scope, collector,
                 lambda c, s: fetch_rounds.note(run.key, c.materialize))
    else:
        _settle("export", scope, collector, "skipped", CUT)


def _open(steps: list[str], key: str, seg: str) -> None:
    """账本上给这一轮登记:要抓取就开轮(后面还导出的话,「这次运行还没交完」那一行
    同一笔留下);不抓取只导出就报到「要开始导出了」。登记不上照抛,原因先写进它那张
    卡片(`gate_refused`)。"""
    from kb import fetch_rounds

    step = "crawl" if "crawl" in steps else "export"
    try:
        if step == "crawl":
            planned = _state.get("planned_stages")
            fetch_rounds.open_round(
                key, seg=seg,
                materializes="export" in planned if isinstance(planned, list) else True)
        elif step in steps:
            fetch_rounds.note_begin(key, seg)
    except fetch_rounds.NoEvidence as exc:
        gate_refused(step, exc)
        raise


class Lanes:
    """一轮里同时在跑的那几路来源。编排层的用法只有三句:`start` → `wait_gate` → `join`。

    - `start`:进门、开轮、每个进了门的来源起一条线程。异常只在开轮那道闸上穿出去
      (同单来源那条路)。
    - `wait_gate`:全库那几步开跑之前调。等所有来源跑完;用户点了「不等了」、或者整轮
      被停,就不等了 —— 那一刻还没跑完的几路记成「这一轮不等」(`late`)。
    - `join`:收尾之前一定要调(放在 `finally` 里)。先宣布全库那几步走完了(没等的
      那几路这才开始导出),再等所有来源跑完,最后才记账本那一笔「交完了」。
    """

    def __init__(self, stages: list[str], crawl_filter: dict | None, owner: str):
        self.steps = [s for s in flow.SOURCE_STEPS if s in stages]
        self.crawl_filter = crawl_filter
        self.filters = crawl_filter or {}
        self.owner = owner
        self.key = self.seg = ""
        self.opened = False
        # 有一路的异常穿出了它自己的隔离(`_guarded` 之外):这一轮不记「交完了」。
        self.broken = False
        self.threads: list[tuple[str, threading.Thread]] = []
        self.late: set[str] = set()
        self.tail = threading.Event()
        self._lock = threading.Lock()

    def start(self) -> None:
        """账本上的这一轮等真有来源进门时才开(一个来源都没跑的不算一次抓取)。
        采集器每个来源只取一次,按来源顺序在主线程上取。"""
        if not self.steps:
            return
        scopes = crawl_channels(self.crawl_filter)
        self.key, self.seg = round_key()
        if _state.get("stop_requested"):
            # 停止是对整次同步说的:一个来源都不再起,但各自留一格「被停了」。
            for scope in scopes:
                collector, _ = _collector(scope)
                for stage in self.steps:
                    _settle(stage, scope, collector, "stopped", STOPPED)
            return
        entered = []
        for scope in scopes:
            node = flow.source_key(scope["channel"])
            if flow.enter(self.owner, node):
                entered.append((scope, node))
                continue
            collector, _ = _collector(scope)
            for stage in self.steps:
                _settle(stage, scope, collector, "skipped", SKIPPED)
        if not entered:
            return
        try:
            _open(self.steps, self.key, self.seg)
        except Exception as exc:
            # 这一轮没起跑:进了门的来源也要在卡住的那一步留下自己那一格;后面那一步
            # 没轮到,不替它编结论。
            for scope, node in entered:
                results.failed(self.steps[0], scope["channel"], scope.get("accounts"),
                               f"这一轮没有起跑:{exc}")
                flow.leave(self.owner, node)
            raise
        self.opened = True
        for i, (scope, node) in enumerate(entered):
            try:
                collector, broken = _collector(scope)
                thread = threading.Thread(target=self._lane,
                                          args=(scope, node, collector, broken),
                                          name=f"src-{scope['channel']}", daemon=True)
                thread.start()
            except BaseException as exc:
                self._abort(entered[i:], exc)
                raise
            self.threads.append((node, thread))

    def _abort(self, rest: list, exc: BaseException) -> None:
        """起到一半起不动了:已经起跑的那几路要等它们跑完才许往外抛(编排层还没拿到
        句柄,没人替它 `join`)。没起来的各留一格「没起跑」,这一轮不记「交完了」。"""
        self.broken = True
        for scope, node in rest:
            results.failed(self.steps[0], scope["channel"], scope.get("accounts"),
                           f"这一路没有起跑:{type(exc).__name__}: {exc}")
            flow.leave(self.owner, node)
        self.join()

    def _lane(self, scope: dict, node: str, collector, broken: str | None) -> None:
        with lanes.bind(scope["channel"]):
            try:
                if collector is None:
                    for stage in self.steps:
                        _broken(stage, scope, _scope_label(scope), broken)
                else:
                    _one_source(scope, collector, self.steps, self.filters, self, node)
            except Exception as e:                     # noqa: BLE001 - 一路炸了不带走别的
                self.broken = True
                _log(f"这一路意外中断:{type(e).__name__}: {e}")
            finally:
                flow.leave(self.owner, node)

    def running(self) -> list[str]:
        """还没跑完的那几类(节点 key,按来源顺序)。"""
        return [node for node, thread in self.threads if thread.is_alive()]

    def wait_gate(self) -> None:
        """全库那几步开跑之前:等所有来源跑完。用户点了「不等了」或者整轮被停,就不等。"""
        if not self.running():
            flow.gate(self.owner, "open")
            return
        flow.gate(self.owner, "wait")
        while self.running():
            if _state.get("stop_requested") or flow.released(self.owner):
                break
            time.sleep(0.5)
        with self._lock:
            # 还没跑完的一律算没等,已经在导出的也一样(进了导出证明不了这一轮的入库
            # 看得到它的文件)。拿不准就往「没等它」记:漏记是静默缺席。
            late = [] if _state.get("stop_requested") else self.running()
            self.late.update(late)
        if late:
            names = "、".join(flow.label_of(self.owner, n) for n in late)
            _log(f"这一轮不等 {names}：它照常跑完、照常记账，新内容进下一轮入库")
        flow.gate(self.owner, "go" if late else "open", late)

    def hold(self, node: str) -> bool:
        """这一路要开始导出了:没等它的那一路要等全库那几步走完。返回 False = 等的
        期间整轮被停了。「算不算被不等」在 `_lock` 里读。"""
        with self._lock:
            if node not in self.late:
                return True
        if not self.tail.is_set():
            flow.park(self.owner, node)
            _log("这一轮没等它，导出排在全库那几步之后")
        while not self.tail.wait(0.5):
            if _state.get("stop_requested"):
                return False
        return True

    def join(self) -> None:
        """收尾:宣布全库那几步走完了,等所有来源跑完,再记「交完了」。"""
        from kb import fetch_rounds

        self.tail.set()
        for _, thread in self.threads:
            thread.join()
        if self.opened and "export" in self.steps and not self.broken:
            # 「交完了」只在每一路都走完之后记;有异常穿出隔离的那一轮不记,留成「不可确认」。
            fetch_rounds.note_end(self.key, self.seg)


def run_sources(stages: list[str], crawl_filter: dict | None, owner: str) -> Lanes:
    """多来源那一档:各来源同时起跑,返回那一组(编排层接着 `wait_gate` / `join`)。"""
    run = Lanes(stages, crawl_filter, owner)
    run.start()
    return run
