# -*- coding: utf-8 -*-
"""结果账:这一步在这个来源上实际覆盖了哪些目标、结论是什么。

硬约束见 `docs/decisions/retry-scope.md` 第一节,改这块之前先读。

合并之后的阶段卡片不带来源归属,拿它按请求范围摊到每个来源上,会把一个来源的失败记到
另一个来源头上。所以这份账只记执行器交回来的事实,不从请求反推。一格
(`_cells[步骤][来源]`)里:

- `planned`:这一轮点名了谁(空 = 不限定)。红记在它头上,宁可多记一格失败。
- `covered` / `whole`:执行事实(`kb.collectors.Coverage`)。只有真跑成了的才敢结清旧
  失败,`whole` 才敢清空这个来源这一步的旧账。请求的范围不是执行的范围,两份不能合一。
- `reported`:上面两样是采集器报的,还是按计划推断的。推断那一档只在这一步真执行过时
  才算成功证据(`pipeline_daybook._coverage` → `stage_ran`)。
- 目标键一律是采集器认的稳定 id,不是显示名:同一条订阅记成两格,成功就清不掉红。

说不出来就记窄的那一档:覆盖范围报宽了会把没真跑过的旧失败清掉(静默丢数据),报窄了
顶多多跑一次。翻不出稳定 id 的目标原样留着,不许从账上摘掉。

这份账只补充、不替代计划范围:折账照旧按计划过的来源摊开(`pipeline_daybook._owners`),
账上没有自己结论的来源退回「这一步整体那个结论」。
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from copy import deepcopy

# {步骤: {来源: 一格}},一格的字段见模块头。
_cells: dict[str, dict[str, dict]] = {}
# {步骤: 这一刻正在跑这一步的那几个来源}。`_stage` 据它知道该把结论记到哪一格。
# 几个来源同时跑时「当前」按线程认(`_mine`):每个来源一条线程,谁报的记谁那一格,
# 否则一个来源的绿会记到同时在跑的另一个来源头上(见 `pipeline_lanes` 模块头)。
_current: dict[str, list[str]] = {}
_mine = threading.local()
#: 这几步按来源跑(口径同 `pipeline_stages.run_scopes`、前端 `PIPE_SOURCE_STAGES`)。
SOURCE_STAGES = ('crawl', 'export')
#: 这一步扫的是整条来源、不按目标收窄。判据是执行契约:`materialize()` 不收目标参数
#: (`kb.collectors.SourceCollector`),`fetch(FetchScope)` 收。往里加之前先确认那一步
#: 真的扫整条来源,宽了就是把没跑过的旧失败一起清掉。
WHOLE_SOURCE_STAGES = ('export',)


def planned_targets(collector, stage: str, requested) -> list[str]:
    """这一步在这个来源上计划作用于哪几个目标(`[]` = 不限定)—— 是「红记在谁头上」那
    一份,不是「谁真跑成了」(见 `cover`)。

    按优先级:扫整条来源的步骤(`WHOLE_SOURCE_STAGES`)⇒ `[]`,不管请求点了谁;请求没
    点名 ⇒ `[]`;点名了 ⇒ 归一到稳定 id(`TargetIdentity`),采集器报不出来就原样留着。
    """
    if stage in WHOLE_SOURCE_STAGES:
        return []
    return _stable(collector, requested)


def _stable(collector, targets) -> list[str]:
    """这几个目标归一到采集器认的稳定 id。身份口径只有这一份(口径不一,同一条订阅会
    记成两格,一格的 ok 清不掉另一格的 error)。"""
    wanted = [str(t) for t in (targets or [])]
    if not wanted:
        return []
    from kb.collectors import target_identity
    naming = target_identity(collector)
    if naming is None:
        return wanted
    hit = naming.stable_targets(wanted)
    # 答不出一份名单就用原样那几个(`stable_targets` 是可选能力,协议只看方法名在
    # 不在)。退回去只会更宽,不会把谁从账上摘掉。
    if not isinstance(hit, (list, tuple, set, frozenset)):
        return wanted
    return [str(t) for t in hit]


def stable_keys(channel: str, keys) -> dict[str, str]:
    """这几个从账本读进来的键各自的稳定 id:`{原键: 稳定键}`。

    账本里的键可能还是显示名(旧记录),不归一的话同一条订阅留下两格、成功清不掉失败。
    只有唯一匹配才归一,翻不出来或有歧义时原样留着(并错或摘掉都是静默丢数据)。
    一个异常都不许漏出去:归一只是折账路上的辅助,不该让这一轮的账写不上。
    """
    out = {str(k): str(k) for k in keys}
    if not out:
        return out
    from kb.collectors import active_collector, target_identity
    try:
        naming = target_identity(active_collector(channel))
    except Exception:                              # noqa: BLE001 - 见 docstring
        return out
    if naming is None:
        return out
    for raw in list(out):
        if not raw:
            continue      # 空键 = 整条通道那一格,它不是目标,没有身份可归
        try:
            hit = [str(t) for t in naming.stable_targets([raw])]
        except Exception:                          # noqa: BLE001 - 见 docstring
            continue
        if len(hit) == 1:
            out[raw] = hit[0]
    return out


@contextmanager
def channel_run(stage: str, channel: str, collector, requested):
    """这一段时间里对 `stage` 的汇报,算「`channel` 这个来源这一步的结论」。

    - 进来就先建一格(running):建在跑之前,中途抛出去也带着覆盖范围记得下来。
    - 收尾时还是 running ⇒ 采集器没报过最终状态,不替它编一个成功。
    - 出去时把「当前来源」摘掉:`_end_run` 给没跑完的阶段补的那一次 `_stage(...)` 不该
      记到最后那个来源头上(摘掉之后折账退回整步那个结论)。
    """
    planned = planned_targets(collector, stage, requested)
    # 执行事实从「按计划算」起步(报不出覆盖范围的采集器就按点名的范围记账),报得出
    # 来的在 `cover` 里换成真事实。起步写零覆盖的话,那些来源连失败都记不下。
    cell = {'planned': planned, 'covered': list(planned), 'whole': not planned,
            # 推断出来的要标成推断:`cover` 收到真 `Coverage` 才翻成 True,否则一步
            # 压根没跑的 skipped 也带着「整条覆盖」去清旧账。
            'reported': False, 'status': 'running', 'detail': ''}
    _cells.setdefault(stage, {})[channel] = cell
    _current.setdefault(stage, []).append(channel)
    own = _own()
    outer = own.get(stage)
    own[stage] = channel
    try:
        yield
    except Exception as e:                         # noqa: BLE001 - 见下,照抛
        # 抛出去就是失败,不管它之前报过什么(导出进门时会先把卡片写成 ok,随后才
        # 可能炸);否则账本说这个来源好着,而编排层把整步记成 error。
        cell.update(status='error', detail=f'{type(e).__name__}: {e}')
        raise
    finally:
        if cell.get('status') == 'running':
            cell.update(status='error', detail=cell.get('detail') or '没有返回结果')
        own[stage] = outer
        running = _current.get(stage) or []
        if channel in running:
            running.remove(channel)


def _own() -> dict:
    own = getattr(_mine, 'stages', None)
    if own is None:
        own = _mine.stages = {}
    return own


def _owner(stage: str) -> str:
    """`_stage` 这一句记到哪个来源头上:这条线程自己进了门的那一个。没进过门的线程只在
    这一步此刻只有一个来源开着时算它的(接住采集器自己的工作线程);几路同时开着就谁也
    不记,折账退回整步那个结论 —— 不许猜一个记上去。"""
    own = _own().get(stage)
    if own:
        return own
    running = _current.get(stage) or []
    return running[0] if len(running) == 1 else '\x00'


def failed(stage: str, channel: str, requested, detail: str) -> None:
    """这个来源这一步连门都没进去(采集器取不到、建账就炸了):给它记一格失败。

    红记在这一轮点名的范围上(原样,空 = 整条来源),覆盖范围一律记零 —— 不许拿它清
    任何旧账。已经有自己那一格的不动(那是执行时交回来的事实)。
    """
    owned = _cells.setdefault(stage, {})
    if isinstance(owned.get(channel), dict):
        return
    owned[channel] = {'planned': [str(t) for t in (requested or [])], 'covered': [],
                      'whole': False, 'reported': False,
                      'status': 'error', 'detail': detail}


def cover(stage: str, report) -> None:
    """采集器交回来的执行事实:这一轮在当前这个来源上真跑成了哪几个目标。
    `report` 不是 `Coverage` 就一个字都不改(退回按计划范围记账)。

    身份不在这儿再归一一次,所以这个函数不收采集器:`Coverage` 交回来的就是稳定
    身份,而 `_stable` 那份范围匹配是选源方向的口径(id 相等或 name 相等)。选源宽一点
    只是多抓一条;记账宽一点是拿没发生的成功清掉另一条订阅的真实失败。键对不上顶多
    多抓一次,所以宁可不认。
    """
    from kb.collectors import Coverage
    cell = (_cells.get(stage) or {}).get(_owner(stage))
    if cell is None or not isinstance(report, Coverage):
        return
    cell['covered'] = [str(t) for t in report.targets]
    cell['whole'] = bool(report.whole)
    # 这两样现在是执行事实了,不再过「这一步执行过没有」那一道
    # (`pipeline_daybook._coverage`):中途被停掉的那一轮里真抓成的照旧结清。
    cell['reported'] = True


def note(stage: str, entry: dict) -> None:
    """`_stage` 写了一条结论:记进当前这个来源那一格。没有当前来源就不记(全库那几步
    没有来源可挂;收尾补那一笔时当前来源已经摘掉了,见 `channel_run`)。"""
    cell = (_cells.get(stage) or {}).get(_owner(stage))
    if cell is None:
        return
    # 记账那几样要留住:`_stage` 交来的是阶段结论,它不知道这一格的范围。
    keep = {k: cell[k] for k in ('planned', 'covered', 'whole', 'reported')
            if k in cell}
    cell.clear()
    cell.update(deepcopy(entry), **keep)


def snapshot() -> dict:
    """这一轮到此为止的结果账,拷一份(它要跟着落盘走)。"""
    return deepcopy(_cells)


def clear() -> None:
    """收尾之后清掉。下一轮要是接着用上一轮的账,就等于拿昨天的结论清今天的欠账。"""
    _cells.clear()
    _current.clear()


def cell_for(run: dict, stage: str, channel: str) -> dict | None:
    """这一轮里「这个来源这一步」自己那条结论;没有就 `None`(退回保守档):旧记录没有
    这份账、全库那几步不按来源记、或这一轮没轮到它就被停了。"""
    if stage not in SOURCE_STAGES:
        return None
    cell = ((run.get('results') or {}).get(stage) or {}).get(channel)
    return deepcopy(cell) if isinstance(cell, dict) else None


def merge(records: list[dict]) -> dict:
    """几轮的结果账合成一份(给 `pipeline_merge._merge_runs`):同一个 `(步骤, 来源)`
    后面那一轮说了算 —— 前一轮失败、后一轮单独跑成功了,就该是绿的。"""
    out: dict[str, dict[str, dict]] = {}
    for run in records:
        for stage, owned in ((run.get('results') or {})).items():
            if not isinstance(owned, dict):
                continue
            for channel, cell in owned.items():
                if isinstance(cell, dict):
                    out.setdefault(stage, {})[channel] = deepcopy(cell)
    return out
