# -*- coding: utf-8 -*-
"""日报的编排与定时:到点先把所有来源同步一遍,再生成当天的日报。

同步借 `kb.pipeline` 跑一轮(各来源同时抓取→导出,再跑全库的索引→提取),入库一走完
就出报。同步和出报之后的整理用 `pipeline.open_batch('daily')` 归成一个业务批次,
整批合并着落盘,前面的失败明细才不会被后一轮的成功抹掉。
硬约束在 `docs/decisions/sync-schedule.md`。
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta

from kb import daily
from kb import pipeline_flow as flow
from kb import run_trigger
from kb import config
from kb.config import (ScheduleUnreadable, announce_config_issue,
                       config_clock, config_day, config_flag, config_names, config_stamp,
                       derive_config, read_config_file, write_config_file)
# 连 `_lock` 一起导进来:设置回写、定时账本、运行状态共用同一把锁。
from kb.daily_state import (SETTLED, state_file, _halting, _load_last_run,
                            _lock, _log, _save_last_run, _set, _state,
                            _sync_issues, fresh_round, get_state, is_running)
from kb.daily_library import library_tail
# 只带 `_sync_round`,不带 `_wait_idle`(本模块没有它的调用点,见 `kb.daily_sync`)。
from kb.daily_sync import _sync_round, _sync_sources
from kb.sched_ledger import Ledger


def settings_file():
    return config.data_dir() / 'daily_report.json'


# 抓取那一段按通道分,入库那一段扫全库、只跑一次。条目化/wiki 不在这两段里,排在
# 日报出完之后单跑(`kb.daily_library`)。
FETCH_STAGES = ['crawl', 'export']
DIGEST_STAGES = ['index', 'extract']
# 入库那一段在成绩单上的身份;它不属于任何来源,channel 留空,消费方只读 label。
DIGEST_LABEL = '入库处理（索引与提取）'
# 用户在同步中心那条线上点了「本次跳过」的那一项(口径同 `pipeline_flow.enter`)。
SKIPPED = '本次跳过'
# 抓取那一段的时间预算。超了就不等没跑完的通道,拿已有内容入库、出日报。
SYNC_BUDGET = int(os.environ.get('KB_DAILY_SYNC_BUDGET', str(3 * 3600)))
# 入库那一段的保底预算:抓取超预算时它照样要跑,否则这一轮抓回来的东西进不了这份日报。
DIGEST_BUDGET = int(os.environ.get('KB_DAILY_DIGEST_BUDGET', str(1800)))
# 定时那一轮临时失败后,隔多久重试、同一天最多补几次。
RETRY_AFTER = timedelta(minutes=30)
MAX_RETRIES = 2


def _new_namespace() -> str:
    """这个进程的身份段。在模块加载时取一次,重启就换一个。"""
    return uuid.uuid4().hex[:8]


# 每一轮的身份,面板拿它认「出现了一轮新的已结束运行」。身份要跨重启也唯一
# (`finished_at` 只到秒、进程内计数器重启归零),所以前面加一段进程启动时取的命名空间。
_RUN_NS = _new_namespace()
_run_seq = 0


# ── 设置 ────────────────────────────────────────────────────────────────────────

def _channel_labels() -> dict[str, str]:
    from kb.collectors import collection_channels
    return {c['id']: c['label'] for c in collection_channels()}


def default_channels() -> list[str]:
    """默认同步范围:公众号 + 全部订阅类来源。"""
    from kb.collectors import active_collector
    from kb.source_types import feed_types
    return [active_collector().name, *feed_types()]


def _raw_settings() -> dict:
    """盘上那份原样内容(补齐缺省值),不问采集器注册表(定时线程每 30 秒读一次)。

    读不出来抛 `ScheduleUnreadable`,不许降级成「没开」;没有这个文件是空 dict。
    """
    d = read_config_file(settings_file(), '日报定时设置')
    return derive_config('日报定时设置', lambda: _settings_from(d))


def _settings_from(d: dict) -> dict:
    """原样内容 → 带缺省值的设置。字段乱值由 `derive_config` 归一成 `ScheduleUnreadable`。"""
    return {'enabled': config_flag(d, 'enabled'),
            'time': config_clock(d, 'time', '08:00'),
            'sync': config_flag(d, 'sync', True),
            # 出完报之后跑不跑条目化和 wiki。缺省必须是开(理由在 `kb.daily_library`)。
            'library': config_flag(d, 'library', True),
            # 没有上一份日报时回溯几天。老配置里这个键叫 days / max_days,照旧认。
            'first_days': max(1, min(7, int(d.get('first_days') or d.get('max_days')
                                            or d.get('days') or 0) or daily.FIRST_DAYS)),
            'channels': config_names(d, 'channels'),
            'last_fired': config_day(d, 'last_fired'),
            'fail_day': config_day(d, 'fail_day'),
            'fail_count': int(d.get('fail_count') or 0),
            'next_run': config_stamp(d, 'next_run')}


def load_settings() -> dict:
    from kb.collectors import known_channels
    d = _raw_settings()
    known = _channel_labels()
    # known_channels 先把退役的公众号通道名换成接替它的那条,旧名字不能当成不认识的丢掉。
    channels = [c for c in known_channels(d['channels']) if c in known]
    # 一个通道都不认识时回落到默认范围,不留空列表(那会每天跑出「一个来源都没同步」)。
    return {**d, 'channels': channels or [c for c in default_channels() if c in known]}


def save_settings(enabled: bool, time_str: str, channels: list[str] | None = None,
                  sync: bool = True, first_days: int = daily.FIRST_DAYS,
                  library: bool = True) -> dict:
    """`library` 见 `kb.daily_library`:出完报之后跑不跑条目化和 wiki。"""
    if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', time_str or ''):
        raise ValueError(f'时间格式应为 HH:MM,收到 {time_str!r}')
    if not 1 <= int(first_days) <= 7:
        raise ValueError('第一份日报的回溯天数须在 1 到 7 天之间')
    from kb.collectors import known_channels
    known = _channel_labels()
    picked = [c for c in known_channels(channels or []) if c in known]
    if channels and not picked:
        raise ValueError('同步范围里没有一个可用的来源通道')
    with _lock:
        cur = load_settings()
        now = datetime.now()
        hour, minute = map(int, time_str.split(':'))
        nxt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        # 保存只安排下一次,绝不"补跑"今天已经过去的时刻;同一天也只跑一次。
        if nxt <= now or cur['last_fired'] == now.strftime('%Y-%m-%d'):
            nxt += timedelta(days=1)
        cur.update({'enabled': bool(enabled), 'time': time_str, 'sync': bool(sync),
                    'library': bool(library),
                    'first_days': int(first_days), 'channels': picked or cur['channels'],
                    'next_run': nxt.isoformat(timespec='minutes') if enabled else ''})
        write_config_file(settings_file(), cur)
        return cur


def _write_settings(**changes) -> None:
    """改定时状态的那几格(last_fired / next_run / 失败计数)并落盘。

    调用方必须已经持着 `_lock`,而且从「算出要写什么」到这里是同一个临界区,否则
    另一条线程的收尾会被这一步拿更旧的参数盖回去。
    """
    if not _lock._is_owned():          # noqa: SLF001 - RLock 自带的持有判断
        raise RuntimeError('改定时状态要在 _lock 里:判断、账本、算参数、写盘'
                           '必须是同一个临界区(见本函数 docstring)')
    with _lock:
        try:
            cur = _raw_settings()
        except ScheduleUnreadable as e:
            # 读不出来就一个字都不改:拿缺省值当底写出去会把用户的设置静默换掉。
            announce_config_issue('日报定时设置', f'{e};这一次不改它')
            return
        cur.update(changes)
        try:
            write_config_file(settings_file(), cur)
        except OSError as e:
            # 回写失败不往外抛:事实已经记在进程里的账本上,盘上那份原封不动。
            announce_config_issue('日报定时设置',
                                  f'定时状态没能写进磁盘({e});本进程内照常,'
                                  '重启后可能再跑一轮')


# 定时这一轮的事实记在进程里,盘上那份配置只是副本:不许用「回写没成功」反过来证明
# 它没发生(见 `kb.sched_ledger`)。
_book = Ledger(settings_file)      # 跟着数据目录走,换库作废


def _report_done(day: str) -> bool:
    """今天这份日报已经落盘了吗(重启之后唯一还作数的证据)。查不出来返回 False:
    宁可多跑一轮,不要把今天的日报跳掉。"""
    try:
        done = daily.report(day) is not None
    except Exception as e:     # noqa: BLE001 - 见上:查不出来不许当成"已经有了"
        announce_config_issue('今天这份日报', f'查不出来({type(e).__name__}: {e});'
                                              '按"还没有"处理,可能多跑一轮')
        return False
    announce_config_issue('今天这份日报', '')
    return done


def _at(day: datetime, time_str: str) -> str:
    return day.strftime('%Y-%m-%d') + 'T' + time_str


def _mark_attempt(now: datetime, day: str) -> None:
    """定时起了一轮:把下一跳推到重试时刻,不记「今天已出报」(那要等 `_finish_schedule`)。

    账本先推进,再写盘;判断 done、推进账本、算参数、写盘必须在同一把锁里
    (见 `_write_settings`)。
    """
    with _lock:
        book = _book.book(day)
        if book.done:
            # 这一轮已经收尾了:它写的那几格才是最新的,这里不许再盖。
            return
        book.attempt((now + RETRY_AFTER).isoformat(timespec='minutes'))
        _write_settings(next_run=book.next_due)


def _finish_schedule(day: str, retry: bool) -> None:
    """定时这一轮收尾。retry=True 表示临时故障,同一天内补几次;False 表示
    今天到此为止(出报成功、没有素材、或者用户自己按了停止)。

    事实先记进账本,再去写盘(见 `kb.sched_ledger`)。
    """
    with _lock:
        now = datetime.now()
        # 跨零点的那一轮第二天才收尾:day 比账本里那天早时不许把账本挪回去,只写盘。
        book = _book.book(day) if day >= _book.book().day else None
        try:
            cur = _raw_settings()
        except ScheduleUnreadable as e:
            # 读不出来就不写盘(见 `_write_settings`),但下面的事实照样记进账本。
            cur = None
            announce_config_issue('日报定时设置', f'{e};这一次不改它')
        # 补到第几次:盘上那个和账本里那个取大的(回写失败时盘上那个不涨)。
        on_disk = cur['fail_count'] if cur and cur['fail_day'] == day else 0
        count = (book.retries(on_disk) if book else on_disk) + (1 if retry else 0)
        done = not retry or count > MAX_RETRIES
        later = (now + RETRY_AFTER).isoformat(timespec='minutes')
        if book:
            # done 之后把退避清空:今天再不再起由 `done` 自己挡。
            book.finish(count if retry else 0, done, '' if done else later)
        if cur is None:
            return
        _write_settings(
            last_fired=day if done else cur['last_fired'],
            fail_day=day if retry else '', fail_count=count if retry else 0,
            next_run=(_at(datetime.strptime(day, '%Y-%m-%d') + timedelta(days=1), cur['time'])
                      if done else later))


STOP_IDLE = '当前没有正在运行的日报任务'
STOP_GENERATING = ('日报正在生成,这一阶段不能中途停止:模型已经在出稿,'
                   '这一轮会照常保存(需要的话生成完可以删掉这一份)')
STOP_STALE = '这一轮日报已经结束或换了一轮,刷新一下再看'
STOP_OK = '当前阶段结束后停止,这一轮不生成日报;已同步的内容会保留'
# 日报的结论已经落下、只剩整理在跑时用这句:不许再说「这一轮不生成日报」。
STOP_TAIL = '正在整理的那一段结束后停止;日报这一轮的结果不受影响'


def request_stop(batch: str = '') -> tuple[bool, str]:
    """停下这一轮日报:剩下的通道不同步了,日报也不生成。返回 `(受理了没有, 说明)`。

    `batch` 非空 = 只停这一批,核对和落笔在同一把锁里,对不上就不停。没有在跑的、
    已经进了生成阶段的(`daily.generate()` 写完文件才返回,停不下来)不受理。
    只停自己起的那一轮管道。
    """
    from kb import pipeline as pl
    with _lock:
        if not _state['running']:
            return False, STOP_IDLE
        if batch and _state.get('batch') != batch:
            return False, STOP_STALE
        # 和 `_run` 里「进入生成阶段」共用 `_lock`:要么停止先落下,要么生成已开跑、停止被拒。
        if _state['phase'] == 'generate':
            return False, STOP_GENERATING
        mine, settled = _state['pipeline_run'], _state['phase'] in SETTLED
        if not _state['stop_requested']:
            _state['stop_requested'] = True
            _log('已请求停止:' + (STOP_TAIL if settled else
                 '当前阶段结束后不再继续,这一轮不生成日报'))
    # 带上 id,由 pipeline 在它自己的锁里核:我们那一轮可能已经收尾,不该停别人起的同步。
    if mine:
        pl.request_stop(mine)
    return True, STOP_TAIL if settled else STOP_OK


# ── 执行 ────────────────────────────────────────────────────────────────────────


def _run(since: datetime | None, until: datetime | None, sync: bool,
         channels: list[str], first_days: int,
         approval: daily.Approval | None = None) -> None:
    sched_day, retry, batch = _state['sched_day'], False, ''
    # 手动起的那一轮跳过来源退避,定时那一轮照旧遵守(判据在 `kb.run_trigger`)。
    trigger = _state.get('trigger')
    try:
        if sync:
            from kb import pipeline as pl     # 延迟:它反过来 import 本模块
            labels = _channel_labels()
            budget_end = time.monotonic() + SYNC_BUDGET
            # 开业务批次:每一轮子轮收尾都把整批合并着落盘(`pipeline_state._publish_in_batch`),
            # 进程任何一刻退出都不丢前几轮的失败。不能事后补开。
            batch = _state['batch'] = pl.open_batch('daily')
            # 这一批按类型排的那条线;它建不起来不许拦住日报,只是点不了跳过。
            try:
                flow.open_daily(batch, channels, _library_on())
            except Exception as e:                   # noqa: BLE001 - 见上
                _log(f'这一批没有类型计划(跳过 / 提前结束不可用):{e}')
            if _state['stop_requested']:
                _state['channels'].extend(
                    [{'channel': c, 'label': labels.get(c, c), 'status': 'skipped',
                      'detail': '已停止,未同步'} for c in channels]
                    + [{'channel': '', 'label': DIGEST_LABEL, 'status': 'skipped',
                        'detail': '已停止,未入库'}])
            elif channels:
                # 各来源同时跑,一轮管道(`daily_sync._sync_sources`)。
                _state['channels'].extend(_sync_sources(
                    channels,
                    run_trigger.apply_force(
                        {'channels': [{'channel': c, 'accounts': []} for c in channels]}, trigger),
                    labels, FETCH_STAGES, DIGEST_STAGES, DIGEST_LABEL,
                    budget_end, DIGEST_BUDGET, batch=batch))
            elif not flow.enter(batch, 'ingest'):
                _state['channels'].append(
                    {'channel': '', 'label': DIGEST_LABEL, 'status': 'skipped',
                     'detail': SKIPPED})
            else:
                # 一个来源都没勾:只剩入库那一段(库里已经有、还没入库的那些)
                try:
                    _state['channels'].append(_sync_round(
                        DIGEST_STAGES, None, DIGEST_LABEL,
                        max(budget_end, time.monotonic() + DIGEST_BUDGET),
                        halted=lambda: bool(_state['stop_requested']), batch=batch))
                finally:
                    flow.leave(batch, 'ingest')
            # 批次不在这里关:出报之后那一段要进同一个批次,关它在 `finally`。
        # 用户按了停止就不生成(超预算不算停止,照常出报)。这个判断和「进入生成阶段」
        # 必须在同一把锁里,否则挤在中间的停止会被受理却照样生成。
        with _lock:
            if _state['stop_requested']:
                _set('stopped', '已按请求停止,这一轮没有生成日报')
                return
            # 「生成日报」那一类被跳过:同停止一档收尾(不出报、不置 retry)。
            if batch and not flow.enter(batch, 'daily'):
                _set('stopped', '按请求跳过了生成日报,这一轮只同步')
                return
            flow.advance(batch, 'daily', 'generate')
            _set('generate', '正在生成日报')
        # 没显式指定时 until 由 generate 在同步跑完之后取 now:同步期间产出的内容也算数。
        issues = _sync_issues()
        res = daily.generate(since=since, until=until, first_days=first_days,
                             progress=lambda text: _set('generate', text),
                             sync_issues=issues, approval=approval)
        _state.update(result=res, date=res['date'], since=res['since'], until=res['until'])
        # 完成这句话要把同步缺口说出来,否则看不出是拿旧素材出的报。
        note = f"日报已生成:{res['docs']} 条素材"
        if res['late']:
            note += f"(另有 {res['late']} 条补录)"
        if issues:
            note += (f";{len(issues)} 项未完成("
                     + '、'.join(i['label'] for i in issues) + ')')
        # 记账没写成要说出来:这一天的素材会在下一份里重复出现(见 `daily.generate`)。
        if res.get('carry_error'):
            note += f";上报记录没写进库({res['carry_error']}),这一天的素材会在下一份里重复出现"
        _set('done', note)
    except LookupError as e:
        # "这段时间没有新内容"不是故障,重试多少次都是同一个结果。
        _state['error'] = str(e)
        _set('failed', str(e))
    except daily.OverwriteRefused as e:
        # 要盖的不是用户批准的那一天:同 LookupError 一档,不置 retry,得让用户再确认。
        _state['error'] = str(e)
        _set('failed', str(e))
    except Exception as e:                       # noqa: BLE001 - 面板要看到原因
        retry = True
        _state['error'] = str(e)
        _set('failed', f'日报生成失败: {e}')
    finally:
        # 出报之后的收尾在 `library_tail`。它自己炸了不许挡住 `_release_round`:
        # 那是唯一把 `running` 放回 False 的地方。
        try:
            flow.leave(batch, 'daily', {'status': _state['phase'],
                                        'detail': _state['detail']})
            library_tail(batch, _sync_round,
                         _state['detail'] or '日报这一轮没有留下结论')
        finally:
            # 这一批还有一轮在跑(没等的那几路)时,批次和计划归那一轮收尾时收
            # (`pipeline_batch.close_batch`),这里不许作废。
            from kb.pipeline import batch_live     # 延迟:同上(不出报时 `pl` 没 import)
            if not batch_live(batch):
                flow.end(batch)
            _release_round(sched_day, retry)


def _library_on() -> bool:
    """出报之后那一段这一批跑不跑(只为排节点)。读不出设置按不跑 —— 口径同
    `daily_library.library_round`:那一档它自己会记一条「读不出,没整理」。"""
    try:
        return bool(load_settings()['library'])
    except ScheduleUnreadable:
        return False


def _release_round(sched_day: str, retry: bool) -> None:
    """一轮跑完的收尾:先把这一天的终态提交掉,最后才发布「可以受理下一轮」。

    唯一一处把 `running` 放回 False 的地方,整段是一个临界区:先发布空闲再提交终态
    的话,调度线程会在中间按旧状态多起一轮或提前重试。
    """
    # 直接取锁,不写成「不在锁里就抛」:本函数在 `finally` 里跑,抛出去 `running` 回不到 False。
    with _lock:
        _state['pipeline_run'] = ''
        _state['finished_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        _save_last_run()
        if sched_day:
            # 终态必须先落下来,和下面那一句之间不许放开锁。
            _finish_schedule(sched_day, retry)
        _state['running'] = False


def start(since: datetime | None = None, until: datetime | None = None,
          sync: bool = True, channels: list[str] | None = None,
          first_days: int | None = None, trigger: str = run_trigger.MANUAL,
          sched_day: str = '', approval: daily.Approval | None = None) -> bool:
    """起一轮日报。已经在跑返回 False。

    `since`/`until` 都不给时由 `daily.next_window()` 接着上一份日报算。`sched_day` 是
    定时那一跳的日期:成败记回那一天,不记在收尾时刻所在的那一天(同步可能跨零点)。
    """
    from kb.collectors import known_channels
    settings = load_settings()
    known = _channel_labels()
    picked = [c for c in known_channels(
        channels if channels is not None else settings['channels']) if c in known]
    if since and until and since >= until:
        raise ValueError('日报的起始时刻必须早于截止时刻')
    # 勾了「先同步」却一个来源都没选:拒掉,不许静默降级成「不同步直接出报」。
    if sync and not picked:
        raise ValueError('同步范围里一个可用来源都没有:先勾选至少一个,'
                         '或者把「先同步一轮」的勾去掉(只用已入库的内容出报)')
    # 覆盖授权早一道(真正那一道在 `daily.generate` 落盘之前);排在入参检查之后。
    daily.check_overwrite((until or datetime.now()).date().isoformat(), approval)
    with _lock:
        if _state['running']:
            return False
        global _run_seq
        _run_seq += 1
        # 归零那几格的口径在 `daily_state.fresh_round()`;这里只填这一轮自己的身份。
        _state.update({
            **fresh_round(),
            'running': True,
            'run_id': f'daily-{_RUN_NS}-{_run_seq}',
            'date': until.date().isoformat() if until else '',
            'since': since.strftime(daily.STAMP) if since else '',
            'until': until.strftime(daily.STAMP) if until else '',
            'sync': bool(sync), 'trigger': trigger, 'sched_day': sched_day,
            'started_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        })
        window = f'{since:%m-%d %H:%M} 起' if since else '接上一份日报'
        _log(f'开始生成日报({window})'
             + (f',先同步 {len(picked)} 个来源' if sync else ''))
    threading.Thread(target=_run, args=(since, until, bool(sync), picked,
                                        first_days or settings['first_days'],
                                        approval),
                     daemon=True).start()
    return True


# ── 定时 ────────────────────────────────────────────────────────────────────────

def tick() -> bool:
    """由 kb.pipeline 的调度线程每 30 秒调一次。到点了就起一轮,返回是否起了。
    读不出设置就跳过这一跳并留原因,不许按「没开」处理。"""
    with _lock:
        try:
            s = _raw_settings()
        except ScheduleUnreadable as e:
            announce_config_issue('日报定时设置', f'{e};这一跳跳过,定时暂停')
            return False
        announce_config_issue('日报定时设置', '')
        if not s['enabled'] or _state['running']:
            return False
        now = datetime.now()
        today = now.strftime('%Y-%m-%d')
        book = _book.book(today)
        # 到期时刻取盘上那个和账本里那个更晚的一个(退避不因回写失败而丢)。
        due_at = book.due_at(s['next_run'])
        due = (now.isoformat(timespec='minutes') >= due_at if due_at
               else now.strftime('%H:%M') >= s['time'])
        if not due:
            return False
        # 「今天到此为止」三个来源任一成立就不再起:盘上的 last_fired、账本、已落盘的日报。
        if book.done or today == s['last_fired'] or _report_done(today):
            return False
        # 退避是「受理过一轮」的记账:下面两步都可能没起来,受理了才推后。
        try:
            settings = load_settings()
        except ScheduleUnreadable as e:
            announce_config_issue('日报定时设置', f'{e};这一跳跳过,定时暂停')
            return False
        # 受理和记账在同一个临界区里,否则工作线程的收尾计划会被更旧的计划盖回去。
        # 定时这一轮不指定窗口:起点接上一份日报的截止时刻,终点是同步跑完的那一刻。
        started = start(sync=settings['sync'], channels=settings['channels'],
                        first_days=settings['first_days'],
                        trigger=run_trigger.SCHEDULE, sched_day=today)
        if started:
            _mark_attempt(now, today)      # 受理了才记
        return started
