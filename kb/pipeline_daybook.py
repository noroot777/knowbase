# -*- coding: utf-8 -*-
"""当日账本:今天各来源各目标各步骤还有哪些没完成。「重试失败项」的计划和范围从它派生。

硬约束在 `docs/decisions/retry-scope.md` 第一节,改这块之前先读那一份。

- 按 (步骤, 来源, 目标) 记一格,只认今天:跨天由日键清零,昨天的账一格都不参与合成。
- 结清只认执行事实:采集器交回的「真跑成了哪几个」(`covered`)写成功,「整条来源跑完
  且全成了」(`whole`)才清掉这个来源这一步的全部旧账;一个都没跑成就一格都不动。
  报不出来时按计划范围推断,而推断值只在这一步真执行过时才算证据(`_coverage`)。
- 红记在计划范围上,宁可多记一格失败(漏记是静默丢数据,多记顶多重抓一次);留下了
  失败名单时收窄到名单,名单之外真跑成的照旧记成功。
- 抓取和导出各读自己的有效范围(导出读 `export_filter`);这里不用 `run_scopes`。
- 一轮收尾时折一次,折的是这一轮自己的终态,不拿整批合并那一份事后折(会把别的来源染红)。
- 后记的那一格盖掉先记的,不取最重的那一档(否则今天之内再也变不回绿色)。
- 写不上的那一轮留在内存里(`_pending`),下一次 `fold` 补上,合成快照时也先盖上去。

两份范围的分工见 `kb/pipeline_results.py` 模块头,契约在 `kb.collectors.Coverage`。
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from zoneinfo import ZoneInfo

from kb import pipeline_state as ps
from kb.pipeline_persist import _dump_bytes, _load_json_strict, _write_atomic

TZ = ZoneInfo('Asia/Shanghai')
# 一格里属于账本自己的记账字段,合成快照时要摘掉(否则跟着 `_merge_stage` 混进阶段结论)。
_BOOK_KEYS = ('run', 'at', 'accounts', 'note')
# 「不限定」那一格用空串当键:通道那一层 = 不挂在任何具名来源上(全库那几步永远是它);
# 目标那一层 = 整条通道。合成范围时空通道整格跳过,空目标写成 `accounts: []`。
_WHOLE = ''
# 折进账本失败、只留在内存里的那几轮:{(账本文件, 日键): [run, ...]}。键带账本文件和日键:
# 昨天那一笔不许折进今天的账本,不同账本文件之间也不许串。
_pending: dict[tuple[str, str], list[dict]] = {}
# 连内存都没留住的轮数(超过上限挤掉的)。要说出来:这一档是真的丢了。
_lost: dict[tuple[str, str], int] = {}
# 每一桶(账本文件, 日键)最多替多少轮欠着;满了挤掉最早的并记 `_lost`。旧日的桶归 `_sweep()`。
_PENDING_MAX = 20
# 一共最多留多少天的桶。只有「今天」那一桶会被折进账本;扫掉旧桶不是把旧账搬进今天。
# 留两桶是跨零点那一刻的冗余带:正在收尾的那一轮日键可能还是昨天。
_PENDING_DAYS = 2


def _book_file():
    """账本就在 `_state_file()` 旁边,名字从它派生。"""
    return ps._state_file().with_name(
        f'{ps._state_file().stem}_today{ps._state_file().suffix}')


def _day(now: datetime | None = None) -> str:
    """日键,按项目时区 Asia/Shanghai,不按宿主机。"""
    at = now or datetime.now(TZ)
    at = at.replace(tzinfo=TZ) if at.tzinfo is None else at.astimezone(TZ)
    return at.strftime('%Y-%m-%d')


def read(now: datetime | None = None) -> dict:
    """今天那份账本。`{}` = 今天还没有任何一轮折进来(含跨天清零那一档)。

    读不出来照抛,降级由调用方决定(见 `unfinished`):吞成 `{}` 就分不开「今天还没跑过」
    和「账本坏了」。「可解析但形状不对」同样抛;形状只在这一处判。
    """
    raw = _load_json_strict(_book_file()) or {}
    if not isinstance(raw, dict) or raw.get('day') != _day(now):
        return {}
    stages = raw.get('stages')
    if not stages:
        return {'day': raw['day'], 'stages': {}}
    if not _shape_ok(stages):
        raise ValueError('当日账本的形状不对')
    return {'day': raw['day'], 'stages': stages}


def _shape_ok(stages) -> bool:
    """账本那三层是不是 {步骤: {来源: {目标: 一格}}}。"""
    if not isinstance(stages, dict):
        return False
    for owned in stages.values():
        if not isinstance(owned, dict):
            return False
        for targets in owned.values():
            if not isinstance(targets, dict) or not all(
                    isinstance(cell, dict) for cell in targets.values()):
                return False
    return True


def _owners(run: dict, stage: str) -> list[dict]:
    """这一轮这个步骤挂在哪几个来源上:`[{"channel", "accounts"}]`。至少一格。

    只有 crawl / export 按来源算。两步各读自己那一份范围:导出读 `export_filter`(重试轮里
    它和抓取范围不一样),回落到 `crawl_filter` 只为没有这个字段的旧记录。
    没指定来源的那一轮照旧要有一格,键是空串(`_WHOLE`):丢掉的话整库同步失败一格都不记。
    """
    from kb.pipeline_stages import crawl_channels   # 延迟:避开模块级环
    if stage not in ('crawl', 'export'):
        return [{'channel': _WHOLE, 'accounts': []}]
    key = 'export_filter' if stage == 'export' else 'crawl_filter'
    scopes = crawl_channels(run.get(key) or run.get('crawl_filter'))
    return scopes or [{'channel': _WHOLE, 'accounts': []}]


def _bucket(now: datetime | None = None) -> tuple[str, str]:
    """内存欠账那两个键:哪一份账本、哪一天。它是 `_pending` / `_lost` 唯一的访问入口,顺手扫旧桶。"""
    key = str(_book_file()), _day(now)
    _sweep(key)
    return key


def _sweep(key: tuple[str, str]) -> None:
    """把旧日那些桶丢掉(`_pending` 和 `_lost` 一起):只留今天往前 `_PENDING_DAYS` 天(含今天)。

    判据是和今天差几天,不是「现存日键里最近那几个」(隔几天不开机时后者扫不掉最老那一桶)。
    只扫同一份账本自己的。
    """
    from datetime import date, timedelta
    try:
        floor = (date.fromisoformat(key[1])
                 - timedelta(days=_PENDING_DAYS - 1)).isoformat()
    except ValueError:               # 日键读不出来:**宁可不扫**,别误删还欠着的
        return
    for book in (_pending, _lost):
        for k in [k for k in book if k[0] == key[0] and k[1] < floor]:
            del book[k]


def fold(run: dict, now: datetime | None = None) -> None:
    """把刚收尾的这一轮折进今天的账本。`_end_run` 是唯一的调用方(已持 `_lock`)。

    只折这一轮计划过的那几步:没计划过的折进去就是拿「这一轮没跑它」盖掉早些时候的失败。
    之前写不上的那几轮一起折(`_pending`),折成了才清;写盘/读盘失败照旧抛给 `_end_run`。
    """
    key = _bucket(now)
    held = _pending.setdefault(key, [])
    held.append(deepcopy(run))
    while len(held) > _PENDING_MAX:
        del held[0]
        _lost[key] = (_lost.get(key) or 0) + 1
    book = read(now) or {'day': _day(now), 'stages': {}}
    for payload in held:
        _fold_into(book, payload, now)
    _write_atomic(_book_file(), _dump_bytes(book))
    _pending.pop(key, None)


def _fold_into(book: dict, run: dict, now: datetime | None = None) -> None:
    """把一轮折进 `book`(就地改)。纯内存,不读盘不写盘。

    `fold` 和 `_overlay` 都过这里:「一格长什么样」只有这一份口径。
    """
    from kb.pipeline_results import cell_for
    from kb.pipeline_state import retry_notes
    from kb.pipeline_retry import stage_failed
    planned = run.get('planned_stages')
    if not isinstance(planned, list):
        # 存量快照没有这一格:按「状态不是跳过的就算计划过」摊平(宁可多记一格)。
        planned = [s for s, st in (run.get('stages') or {}).items()
                   if (st or {}).get('status') not in ('skipped', '', None)]
    notes = retry_notes(run)
    at = run.get('finished_at') or ps._now()
    for name in planned:
        st = (run.get('stages') or {}).get(name)
        if name not in ps.STAGES or not st:
            continue
        cells = book['stages'].setdefault(name, {})
        for scope in _owners(run, name):
            channel = scope['channel']
            # 这个来源自己那一条结论(结果账),有就必须用它;拿不到才退回整步那张合并卡片
            # (保守档:不带来源归属,这一轮范围里每一格都记成欠着)。
            mine = cell_for(run, name, channel)
            here = mine or st
            failed = stage_failed(here)
            # 失败名单只有抓取那一步留得下来,按来源各一份;没留下名单的来源照旧按原范围重跑。
            note = deepcopy(notes[channel]) if name == 'crawl' and channel in notes else None
            aimed, covered, whole = _coverage(mine, scope, here)
            if not (failed or covered or whole):
                # 零覆盖又没有红要记:这一格不许动。一个目标都没真跑成(被退避/缺配置/预算
                # 挡住、被停、这一步没执行过),写进去就是拿「没跑」盖掉早些时候的失败。
                continue
            owned = _restable(channel, cells.setdefault(channel, {}))
            done = {str(t) for t in (note or {}).get('targets') or ()}
            if not failed:
                # 没有红要记:只有真跑成的那几格写进去(键是归一到稳定 id 的那一份),旧红就此结清。
                if whole:
                    # 整条来源跑完且全成了:覆盖这一步的每一个目标,先清旧账再写。
                    owned.clear()
                wanted = list(covered)
            else:
                # 有红要记:记在计划范围上(`aimed`)。名单之外、这一轮真跑成了的照旧记成功,
                # 免得下一次重试又去抓它们。
                for ok_target in [t for t in covered if t not in done]:
                    # 说明要自己写,不许抄整步那一条:那条带着「失败 N 个」,`stage_failed`
                    # 认的正是这几个字,抄过来的成功格会被当成失败。
                    owned[ok_target] = _cell({'status': 'ok', 'detail': '这一轮已抓成'},
                                             run, at, ok_target, None)
                # 收窄顺序:计划范围 ∩ 名单 → 整个计划范围 → 名单(整条来源那一轮
                # 计划范围是空的,欠的就是名单里那几个)→ 都说不出来就记整条来源。
                wanted = [t for t in aimed if t in done] or aimed or sorted(done)
            for target in (wanted or [_WHOLE]):
                owned[target] = _cell(here, run, at, target, note)


def _coverage(mine: dict | None, scope: dict,
              here: dict) -> tuple[list[str], list[str], bool]:
    """这一轮在这个来源上:计划作用于谁、真跑成了谁、是不是整条跑完了。

    - 有结果账那一条 ⇒ 按它(执行事实,口径在 `kb.collectors.Coverage`);
    - 没有 ⇒ 退回这一轮计划过的范围(空 = 整条来源),也算覆盖:否则全库那几步和存量留档
      的红一格都记不下来;
    - 旧格式的结果账只有 `covered` 一格,含义是计划范围,按老口径读。

    推断出来的那两档还要过「这一步执行过没有」(`pipeline_retry.stage_ran`,判的是 `here`):
    跳过、被停、没轮到的步骤不许拿推断的覆盖结清旧失败。采集器自己报过的(`reported`)
    是执行事实,不过这一道。
    """
    from kb.pipeline_retry import stage_ran        # 延迟,同 `_fold_into`
    accounts = [str(a) for a in (scope.get('accounts') or [])]
    if mine is None:
        aimed, covered = accounts, list(accounts)
        whole, reported = not accounts, False
    elif 'whole' not in mine:
        covered = [str(t) for t in (mine.get('covered') or [])]
        aimed, whole, reported = (covered or accounts), not covered, False
    else:
        covered = [str(t) for t in (mine.get('covered') or [])]
        aimed = ([str(t) for t in (mine.get('planned') or [])]
                 if 'planned' in mine else accounts)
        whole, reported = bool(mine.get('whole')), bool(mine.get('reported'))
    if not reported and not stage_ran(here):
        # 没执行过的那一步交回零覆盖:有红照旧按 `aimed` 记,没红就连这一格都不动。
        return aimed, [], False
    return aimed, covered, whole


def _restable(channel: str, owned: dict) -> dict:
    """把这一格里读进来的旧键归一到稳定 id(`pipeline_results.stable_keys`);就地改,返回同一个字典。

    旧键不归一的话,同一条订阅会同时留下旧名的失败和 id 的成功,成功清不掉失败。
    撞到同一个 id 时晚的那一笔留下;比不出先后就留着 id 那一格上原有的。
    """
    from kb.pipeline_results import stable_keys       # 延迟,同 `_fold_into`
    for raw, stable in stable_keys(channel, owned).items():
        if raw == stable or raw not in owned:
            continue
        cell = owned.pop(raw)
        cur = owned.get(stable)
        if cur is None or _later(cell, cur):
            owned[stable] = cell
    return owned


def _later(a: dict, b: dict) -> bool:
    """a 这一格比 b 那一格晚。比不出来就不算晚(保守:留着 b)。"""
    from kb.pipeline_retention import parse_stamp
    ta, tb = parse_stamp(a.get('at')), parse_stamp(b.get('at'))
    return bool(ta and tb and ta > tb)


def _cell(st: dict, run: dict, at: str, target: str, note: dict | None) -> dict:
    """账本里一格长什么样。只有这一处。"""
    cell = {k: deepcopy(v) for k, v in st.items() if k not in _BOOK_KEYS}
    cell.update(run=run.get('run_id') or '', at=at,
                accounts=[target] if target else [])
    if note is not None:
        cell['note'] = deepcopy(note)
    return cell


def unfinished(latest: dict, now: datetime | None = None) -> tuple[dict, str]:
    """今天还没完成的那些事,摆成一轮运行的样子;外加一句降级说明(没有就空串)。

    摆成运行的样子,计划和范围才照旧由 `retry_failed_plan` / `retry_crawl_scopes` /
    `start_retry_failed` 从一份快照派生(口径只有一份)。

    今天的账本是空的就退回 `latest`。三种降级也退回 `latest`,且都要把原因说出来(一路
    给到面板):账本读不出来(含形状不对)、合成不出来、今天有几轮连内存都没留住。
    账本非空时合成之前先把内存里欠着的那几轮和 `latest` 各盖一次(`_overlay`)。
    """
    key = _bucket(now)

    def alone(why: str) -> tuple[dict, str]:
        """退回「最近一次运行」,但照旧按结果账折它一遍(口径同账本:`_fold_into` → `cell_for`)。

        原样交出去的话,合并卡片会把已经成功的来源也算成欠着。折不出来、或 `latest` 是空的,
        就原样退回:兜底的兜底,不许再抛。
        """
        plain = deepcopy(latest or {})
        if not latest:
            return plain, _and_lost(why, key)
        try:
            day = _day(now)
            return _snapshot(_overlay({}, latest, day, now), day), _and_lost(why, key)
        except Exception:                        # noqa: BLE001 - 见 docstring
            return plain, _and_lost(why, key)

    try:
        book = read(now)
    except Exception as e:                       # noqa: BLE001 - 见 docstring
        return alone(f'今天的账本读不出来({e})，这一次只按最近一次运行补')
    cells = book.get('stages') or {}
    if not cells and not _pending.get(key):
        return alone('')
    day = book.get('day') or _day(now)
    try:
        return _snapshot(_overlay(cells, latest or {}, day, now), day), _and_lost('', key)
    except Exception as e:                       # noqa: BLE001 - 见 docstring
        # 合成那一步自己炸了:和读不出来分开说。不许再走 `alone` 里那条合成(刚炸的就是它)。
        return deepcopy(latest or {}), _and_lost(
            f'今天的账本合不成这一次的范围({e})，这一次只按最近一次运行补', key)


def _and_lost(why: str, key: tuple[str, str]) -> str:
    """降级说明外加一句「今天有几轮压根没记上」(单独说:丢了的再也补不回来)。两句都可能是空的。"""
    lost = _lost.get(key) or 0
    parts = [t for t in (why, f'今天有 {lost} 轮同步的结果没能记进账本，'
                              '这一次补不到它们' if lost else '') if t]
    return '；'.join(parts)


def _overlay(cells: dict, latest: dict, day: str, now: datetime | None = None) -> dict:
    """账本那几格之上,再盖一次内存里欠着的那几轮和「最近一次运行」。返回要用的那一份(不改入参)。

    账本不许盖住还没写进去的那几轮自己报出来的失败(只读账本就是漏报)。内存里那几轮
    无条件先盖;`latest` 再过两道:
    - 账本里已有它那一轮(按 run id 认)就不盖。批次那一档尤其不许盖:那时 `latest` 是整批
      合并出来那一份(`pipeline_batch._batch_aggregate`),盖上去会把别的来源那一格染红。
    - 账本比它新就不盖(同一个时钟):昨晚那一轮的红不会被搬进今天。两边的时刻都读不出来
      时照旧盖,宁可多抓一次。
    """
    from kb.pipeline_retention import parse_stamp, run_stamp
    book = {'day': day, 'stages': deepcopy(cells)}
    # 键用传进来的 `day`(合成的是账本自己那一天),不是「现在是哪天」。
    for payload in list(_pending.get((str(_book_file()), day)) or []):
        _fold_into(book, payload, now)
    cells = book['stages']
    if not latest:
        return cells
    rid = latest.get('run_id') or ''
    folded = [cell for owned in cells.values()
              for targets in owned.values() for cell in targets.values()]
    if rid and any(cell.get('run') == rid for cell in folded):
        return cells
    stamps = [at for at in (parse_stamp(cell.get('at')) for cell in folded) if at]
    at = run_stamp(latest)
    if stamps and at and at < max(stamps):
        return cells
    _fold_into(book, latest, now)
    return book['stages']


def _owed(owned: dict) -> tuple[list[str], dict | None] | None:
    """这个来源这一步今天还欠什么:`(要重跑的目标, 失败名单)`;不欠就 `None`。

    名单只在它收窄得住全部欠账时才用(`retry_crawl_scopes` 拿名单替换整个范围):整通道
    那一格欠着时只认它自己那一份;逐目标那几格要每一格都有名单才合起来用,否则整个不用。
    """
    from kb.pipeline_retry import stage_failed
    failing = [(target, cell) for target, cell in owned.items() if stage_failed(cell)]
    if not failing:
        return None
    whole = [cell for target, cell in failing if target == _WHOLE]
    if whole:
        return [], whole[0].get('note') if len(failing) == 1 else None
    merged = None
    for _, cell in failing:
        if not cell.get('note'):
            return [target for target, _ in failing], None
        merged = _merge_note(merged, cell['note'])
    return [target for target, _ in failing], merged


def _merge_note(a: dict | None, b: dict) -> dict:
    """两格各自那份失败名单并起来。

    `at` 取早的那个,有一份没有时间就整个不设:它用来问「这个目标后来成功过没有」
    (`sync.still_failing`),取晚的会把该抓的摘掉,取早的顶多多抓一次。
    """
    if not a:
        return deepcopy(b)
    targets = list(dict.fromkeys([*(a.get('targets') or []), *(b.get('targets') or [])]))
    ats = [t for t in (a.get('at'), b.get('at')) if t]
    return {'targets': targets, 'at': min(ats) if len(ats) == 2 else ''}


def _snapshot(cells: dict, day: str) -> dict:
    """把账本那几格合成一份运行快照。纯合成:不读盘、不写盘。"""
    from kb.collectors import channel_labels      # 延迟:它反过来 import 管道层
    from kb.pipeline_merge import _merge_stage     # 阶段合并的口径只有那一份
    labels = channel_labels()
    run_id = f'daybook-{day}'
    stages, planned = {}, []
    crawl_scopes, export_scopes, notes = [], [], {}
    # 每一步欠在哪几个来源上(空串 = 不挂在具名来源上的那一格),面板拿它念「哪个来源的哪一步」。
    sources: dict[str, list[str]] = {}
    for name in ps.STAGES:
        owned = cells.get(name) or {}
        if not any(targets for targets in owned.values()):
            # 今天没跑过这一步:必须是「未选择」而不是「失败」,否则 `retry_failed_plan` 的
            # 链式规则每次重试都把整条链重跑一遍。
            stages[name] = {'status': 'skipped', 'detail': '未选择'}
            continue
        planned.append(name)
        # 挂名挂到目标那一层(`_merge_stage` 把这个名字写进 detail 前缀)。
        stages[name] = _merge_stage([
            (_label(labels, channel, target),
             {k: v for k, v in cell.items() if k not in _BOOK_KEYS})
            for channel, targets in owned.items()
            for target, cell in targets.items()])
        for channel, targets in owned.items():
            if _owed(targets) is not None:
                sources.setdefault(name, []).append(channel)
            # 空串那个通道不进来源范围:范围保持空 = 照默认采集器全抓,不往里塞空名字。
            if channel == _WHOLE:
                continue
            owed = _owed(targets)
            if owed is None:
                continue
            accounts, note = owed
            scope = {'channel': channel, 'accounts': list(accounts)}
            if name == 'crawl':
                crawl_scopes.append(scope)
                if note:
                    notes[channel] = deepcopy(note)
            else:
                export_scopes.append(scope)
    # 导出范围要盖住抓取那几个来源:重抓之后必须跟着导出一遍,而它的导出这一格今天可能是绿的。
    # 并进来的那一格放宽到整条通道(导出按来源扫,不按订阅)。
    for scope in crawl_scopes:
        if not any(s['channel'] == scope['channel'] for s in export_scopes):
            export_scopes.append({'channel': scope['channel'], 'accounts': []})
    return {
        'run_id': run_id, 'run_kind': 'daybook', 'planned_stages': planned,
        'stages': stages,
        'crawl_filter': _scope_filter(crawl_scopes),
        'export_filter': _scope_filter(export_scopes),
        # 身份要和 `run_id` 对得上:`retry_notes` 拿这两样核对,对不上一律当成没有名单。
        'crawl_retry': {'run': run_id, 'channels': notes},
        'owed_sources': sources,
    }


def _label(labels: dict, channel: str, target: str) -> str:
    """这一格在阶段结论里挂谁的名。空通道那一格不挂名(它就是「全库」)。"""
    name = labels.get(channel) or channel
    return f'{name}·{target}' if name and target else name


def _scope_filter(scopes: list[dict]) -> dict:
    """几个来源范围写成一份 `crawl_filter`。口径同 `pipeline_merge.scope_payload`。"""
    from kb.pipeline_merge import scope_payload
    return scope_payload(scopes)
