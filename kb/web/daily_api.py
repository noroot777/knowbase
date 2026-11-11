# -*- coding: utf-8 -*-
"""日报 API:定时设置、立即生成、运行状态、已生成日报的读取与删除。

生成本身在 kb.daily / kb.daily_run,这里只是它们的 HTTP 外壳——与管道面板
(kb.web.pipeline_api)同一个分工。
"""

from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from kb import daily, daily_run, daily_trans, fetch_rounds
from kb.config import ScheduleUnreadable
from kb.web.common import vault_name, unreadable_config

router = APIRouter(prefix='/api/daily')


def _check_day(value: str | None) -> str | None:
    if value in (None, ''):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise HTTPException(400, '日期须为 YYYY-MM-DD') from None


def _check_time(value: str | None) -> datetime | None:
    """把界面上的 datetime-local(`2026-09-29T08:00`)解析成本地时刻。"""
    if value in (None, ''):
        return None
    try:
        return datetime.fromisoformat(value).replace(second=0, microsecond=0)
    except ValueError:
        raise HTTPException(400, '时刻须为 YYYY-MM-DDTHH:MM') from None


@router.get('/settings')
def get_settings():
    from kb.collectors import collection_channels
    try:
        settings = daily_run.load_settings()
    except ScheduleUnreadable as e:
        raise unreadable_config(e) from None
    return {'settings': settings,
            'channels': collection_channels(),
            'default_channels': daily_run.default_channels()}


class SettingsRequest(BaseModel):
    enabled: bool
    time: str = '08:00'
    sync: bool = True
    #: 出完报之后跑不跑条目化和 wiki(`daily_run.LIBRARY_STAGES`)。缺省必须是 True:
    #: 老客户端不带这个字段,缺省 False 等于一次升级把图鉴和图谱静默停更(见 `sync-schedule.md`)。
    library: bool = True
    first_days: int = Field(default=daily.FIRST_DAYS, ge=1, le=7)
    channels: list[str] | None = None


@router.post('/settings')
def set_settings(body: SettingsRequest):
    try:
        return daily_run.save_settings(body.enabled, body.time, body.channels,
                                       body.sync, body.first_days, body.library)
    except ScheduleUnreadable as e:
        # 保存要先读旧那份来合并(last_fired / next_run)。读不出来时宁可存不下,也不拿
        # 缺省值当底写出去:那会把「今天已经出过报」这类事实抹掉。
        raise unreadable_config(e) from None
    except OSError as e:
        # 写不进去也要如实说(界面照它显示「未保存」并保留草稿)。原来那份还在
        # (原子替换,见 `kb.config.write_config_file`)。
        raise HTTPException(503, f'没能保存定时设置({e})。原来那份还在。') from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@router.get('/status')
def status():
    return daily_run.get_state()


@router.get('/window')
def window():
    """下一份日报默认覆盖的区间 + 再生成一次能多带进来多少 + 今天抓了几次。界面拿它预填。

    三条都零模型调用;查不出来时窗口预填照旧,提示不该让面板打不开。

    `pending` 是取材那一侧的两个问题,别混:`gain` = 再生成一次会多带进来几条没进过日报的
    内容,按钮文案和按钮显不显示只认它;`items`/`late`/`total` = 队列里一共积着多少,只进
    tooltip(名额每轮只带得走固定条数)。口径在 `daily.pending`。
    `pending: null` 和 `pending.gain: null` 都是「不知道」,不是「没有新内容」:前端照旧显示
    按钮(后者见 `daily_gain._will_add` 第三档)。

    `fetch` 是抓取自己的事实(`kb.fetch_rounds`):今天第 N 次同步往 vault 新落了多少篇。
    它和 `gain` 不是一个问题,不许互相冒充;生成、重新生成、删掉日报都不改变它。
    - `fetch: null` 是「不可确认」,不是「没抓到」(`{'n': 0}` 才是确定今天还没抓过)。
    - `fetch.partial`:次数确定,这一轮的条数只是下界(见 `fetch_rounds.note_end` / `_note`)。
    - `fetch.added` 带着构成:`fresh` / `carried` / `unsure`,三个相加等于 `added`;差额如实
      拆开交给前端,不从 `added` 里减掉(见 `docs/decisions/daily.md`)。
    这几个数原样透传,这里不做合并;前端文案在 `daily_chip.js` 的 `renderDailyGenButton`。

    `day` / `has_report` 是藏按钮要的另一半:这一次会写到哪一天、那一天的日报文件此刻在不在。
    只有 `gain == 0` 且 `has_report is true` 才允许藏按钮,两件事必须同一趟回包给出来
    (界面的日报列表缓存答不了「此刻」)。`null` = 不知道,不藏。
    """
    # 这条只给窗口预填(回溯几天),不报「定时开没开」(那由 /settings 回答),所以读不出来时
    # 退回缺省天数照常给出窗口。
    try:
        first_days = daily_run.load_settings()['first_days']
    except ScheduleUnreadable:
        first_days = daily.FIRST_DAYS
    settings = {'first_days': first_days}
    try:
        info = daily.pending(settings['first_days'])
    except Exception:                               # noqa: BLE001 - 提示失败不该让面板打不开
        since, until = daily.next_window(settings['first_days'])
        # 算不出来时「那一天有没有日报」也报不知道:给 False 等于替界面答了一个没核实的答案。
        info = {'since': since, 'until': until, 'items': None, 'late': None,
                'gain': None, 'day': None, 'has_report': None}
    try:
        got = fetch_rounds.today()
    except Exception:                               # noqa: BLE001 - 同上
        got = None
    return {'since': info['since'].isoformat(timespec='minutes'),
            'until': info['until'].isoformat(timespec='minutes'),
            'first_days': settings['first_days'],
            'fetch': got,
            'day': info['day'], 'has_report': info['has_report'],
            'pending': (None if info['items'] is None else
                        {'items': info['items'], 'late': info['late'],
                         'total': info['items'] + info['late'],
                         'gain': info['gain']})}


class RunRequest(BaseModel):
    since: str | None = None
    until: str | None = None
    sync: bool = True
    channels: list[str] | None = None
    #: 用户在界面上批准覆盖的是哪一天那一版日报(`kb.daily_overwrite`)。浏览器日期不是
    #: 写文件时的目标身份,所以批准跟着请求下来、在落盘之前核对。
    overwrite_day: str | None = None
    #: 他看到的是哪一版:`'<时刻>'` / `'*'`(明确告知过「查不到有没有」)/ `''`(压根没问过)。
    #: 三档的含义和失败方向见 `kb.daily_overwrite`。
    overwrite_version: str = ''


@router.post('/run')
def run(body: RunRequest | None = None):
    body = body or RunRequest()
    # 手动这条路一律带着一份批准,带不出来就是空的那一份(day、version 都空):已经有一份
    # 日报时它会被拒,而不是静悄悄盖过去。定时那条路走 `daily_run.tick`,不经过这里。
    approval = daily.Approval(day=_check_day(body.overwrite_day) or '',
                              version=body.overwrite_version or '')
    try:
        started = daily_run.start(_check_time(body.since), _check_time(body.until),
                                  sync=body.sync, channels=body.channels,
                                  approval=approval)
    except daily.OverwriteRefused as e:
        # 不是入参错,是授权对不上目标:让界面原样说出这句话,用户据此再确认一次。
        raise HTTPException(409, str(e)) from None
    except ScheduleUnreadable as e:
        # 手动生成也要读设置拿同步范围;读不出来如实报,不拿缺省范围替它跑(等于悄悄换了同步范围)。
        raise unreadable_config(e) from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    if not started:
        raise HTTPException(409, '日报任务已在运行中')
    return {'ok': True}


class StopRequest(BaseModel):
    """`batch` = 点停止那一刻页面上那一批(同步中心那份计划的 owner)。空串 = 不核对。"""
    batch: str = ''


@router.post('/stop')
def stop(body: StopRequest | None = None):
    accepted, detail = daily_run.request_stop(body.batch if body else '')
    if not accepted:
        # 没在跑、或者已经进了生成阶段(那一档停不了,原因照搬 daily_run 的说明)
        raise HTTPException(409, detail)
    return {'ok': True, 'detail': detail}


@router.get('/reports')
def list_reports(limit: int = 60):
    return {'reports': daily.reports(max(1, min(200, limit)))}


@router.get('/reports/{day}')
def read_report(day: str):
    found = daily.report(_check_day(day))
    if not found:
        raise HTTPException(404, '这一天还没有生成日报')
    return found


@router.delete('/reports/{day}')
def delete_report(day: str):
    if not daily.delete(_check_day(day)):
        raise HTTPException(404, '这一天还没有生成日报')
    return {'ok': True, 'detail': '日报已删除'}


class TranslationsRequest(BaseModel):
    urls: list[str] = Field(default_factory=list)


@router.post('/translations')
def translations(body: TranslationsRequest):
    """这批出处地址里,哪几条在本地读得到中文译文(判据见 kb.daily_trans)。回包里只有找到的,
    没有的照旧只有原文链接。"""
    return {'docs': daily_trans.translations(body.urls), 'vault': vault_name()}
