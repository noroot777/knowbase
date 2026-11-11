# -*- coding: utf-8 -*-
"""浏览器通道:用用户自己的 X 登录态,从时间线上按推文时间取增量。

- 边界是推文时间,不是页数(profile 页是虚拟列表):每个订阅记一个水位(上次抓到的最新推文
  时间),这一轮滚到比水位更老就停。「翻到底」怎么证明见 `_old_enough`。
- **没证明到就不推进水位**(滚动次数用完、时间预算用完、页面不再长出新内容而又不在底部):
  否则没读的那一段比旧水位新、又比新水位老,任何一轮增量都选不到它们。留着旧水位重叠重抓,
  `put_items` 按 URL 去重。
- 一次会话、串行遍历所有账号(`harvest`):同一个 profile 目录同时只能被一个 Chrome 实例打开。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from kb.feeds import x_account, x_article, x_body, x_cooldown, x_page_state, x_post, x_post_meta
from kb.feeds.x_cdp import Chrome, CdpError, has_login_footprint, profile_busy
# 登录窗口的生死在 `x_login_window`。
from kb.feeds.x_login_window import login_window_left, release_login_window
from kb.feeds.x_page_state import (
    ProblemConfirmation, XAccessBlocked, XBrowserError, XRateLimited, navigate, read)
from kb.feeds.x_timeline_state import TimelineState, wait_state

SHANGHAI = ZoneInfo('Asia/Shanghai')
# 连续多少条老推文算"翻到底了"。1 不够:转推带的是原推时间,单条老的很常见。
_OLD_STREAK = 3
# 没有水位时(新订阅)最多往回翻多少天。真正的历史下界由 `sync._within_history`
# 按订阅创建时间钉死,这里只是"别无限滚"的兜底。
FIRST_DAYS = 14
# 单个账号的上限:滚动次数与墙上时间。两道都要,滚动次数防"一直有新内容"
# (盘点号一天几十条),时间防"每次滚都等满超时"。
MAX_SCROLLS = 40
ACCOUNT_SECONDS = 50.0
# 每次滚动后等新节点出现的上限(X 的懒加载通常 0.3~1.5 秒)。
_SETTLE_SECONDS = 2.5
_SETTLE_STEP = 0.25
# 「滚不出新东西」要连着几次、而且每次都停在页面底部,才算真的到底了:
# 慢网络下的一次懒加载空窗和「时间线到底了」长得一模一样。
_BOTTOM_TRIES = 3

# 注进页面的那几段 JS 在 `x_timeline_js`;这里按原名再导出,本模块和外部都按这几个名字取。
from kb.feeds.x_timeline_js import (  # noqa: E402 - 再导出,见上
    _COLLECT_JS as _COLLECT_JS,
    _RESET_JS as _RESET_JS,
    _SCROLL_JS as _SCROLL_JS,
    _STATE_JS as _STATE_JS,
)


def _as_published(iso: str) -> str:
    """ISO UTC → 项目里 published 的统一写法(Asia/Shanghai,分钟精度)。

    和 `fetching.parse_feed` 一个口径:日报按 `published` 做字符串比较筛窗口。
    """
    try:
        dt = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    except (ValueError, AttributeError):
        return ''
    return dt.astimezone(SHANGHAI).strftime('%Y-%m-%d %H:%M')


def _utc(iso: str) -> datetime | None:
    """任意 ISO 写法 → UTC。不带时区的按项目时区(Asia/Shanghai)补齐,不按宿主机。

    `astimezone` 对 naive 默认拿宿主机时区补;而被比较的另一头(`_as_published`)固定按上海算,
    两头口径不一致时当天凌晨那几个小时的推文会静默翻不到。
    """
    try:
        dt = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    except (ValueError, AttributeError):
        return None
    return dt.replace(tzinfo=dt.tzinfo or SHANGHAI).astimezone(timezone.utc)


def _is_pinned(context: str) -> bool:
    return any(k in context for k in ('Pinned', '置顶'))


def _is_promoted(context: str) -> bool:
    return any(k in context for k in ('Promoted', '推广', '赞助'))


def _in_timeline(item: dict, handle: str) -> bool:
    """这一条是不是从这个账号的时间线里长出来的 —— 入库资格就是它。

    两种不算:推广位;作者不是这个号、又没有转推那一行上下文的(推荐位。转推一定带一行
    socialContext,不会被丢掉)。置顶算:它不参与「翻到底」的计数(见 `_own_tweet`),
    但不入库就是丢一条真内容。
    """
    context = (item.get('context') or '').strip()
    if _is_promoted(context):
        return False
    foreign = handle and (item.get('author') or '').lower() != handle.lower()
    return not (foreign and not context)


def _own_tweet(item: dict, handle: str) -> bool:
    """这一条身上那个时间能不能当成「读到时间线哪儿了」的证据。

    只有这个号自己发的原创推算:时间线按活动时间倒序,而 `<time datetime>` 给的是原推时间。
    置顶的时间可能是几年前;转推「很老」证明不了已经翻过水位(可能是刚转的一条老推),
    「很新」倒能证明还没翻过去(由 `_old_enough` 的重置分支接住)。
    """
    if (item.get('context') or '').strip():          # 置顶、转推、推荐位都带它
        return False
    if not handle:
        return True
    return (item.get('author') or '').lower() == handle.lower()


def _quote_only(item: dict) -> bool:
    return bool(item.get('quoted') and not (item.get('text') or '').strip()
                and not item.get('article') and not item.get('truncated'))


def _entry(item: dict) -> dict | None:
    """一条推文 → feed_items 的条目形状。没正文也没链接的不要。"""
    published = _as_published(item.get('datetime', ''))
    text = (item.get('text') or '').strip()
    if not item.get('url') or not (text or published):
        return None
    if _quote_only(item):
        return None
    name = item.get('name') or item.get('author') or ''
    context = (item.get('context') or '').strip()
    context = f'> {context}' if context and not _is_pinned(context) else ''
    body = x_body.context_body(context[2:] if context else '', text)
    out = {'url': item['url'], 'title': (text or x_body.placeholder(name))[:500],
           'body': body, 'author': name, 'published': published,
           'content_kind': 'post'}
    # 「这条带着长文卡片」的信号,只在采集期间有意义:`x_article.fill` 用完就把
    # 它摘掉(`_strip_hint`),不会进 `feed_items`。
    if item.get('article'):
        out[x_article.HINT] = str(item['article'])
    prefix = x_post_meta.context_prefix(body, context)
    if item.get('truncated'):
        out[x_post.HINT] = prefix
    out = x_post_meta.stamp(out, 'post', prefix, author_text=x_post_meta.AuthorText(text, 'tweetText'))
    return x_body.record(out, text, prefix=prefix)


def _wait_state(page: Chrome, handle: str, deadline: float, *, budget_limited=False) -> dict:
    return wait_state(page, handle, deadline, _STATE_JS, budget_limited=budget_limited)


def _harvest_one(page: Chrome, handle: str, floor: datetime | None, *,
                 deadline=None, max_scrolls=None, should_stop=None, on_ready=None, precise=False,
                 account_seconds=None, budget_limited=None) -> tuple[list[dict], str]:
    """Return selected previews and an honest coverage gap, with optional scheduler limits."""
    ready_started = time.monotonic()
    account_seconds = min(ACCOUNT_SECONDS, ACCOUNT_SECONDS if account_seconds is None else account_seconds)
    budget_limited = deadline is not None and deadline < ready_started + account_seconds if budget_limited is None else budget_limited
    deadline = min(deadline or float('inf'), ready_started + account_seconds)
    effective_seconds = max(0, deadline - ready_started)
    scroll_limit = MAX_SCROLLS if max_scrolls is None else max_scrolls
    navigate(page, f'https://x.com/{handle}')
    state = _wait_state(page, handle, deadline, budget_limited=True) if budget_limited else _wait_state(page, handle, deadline)
    if on_ready:
        on_ready(time.monotonic() - ready_started)
    page = TimelineState(page, handle, state, _STATE_JS)
    page.eval(_RESET_JS)
    seen_articles = parsed = 0
    items: list[dict] = []
    incomplete = f'本次 {scroll_limit} 次滚动用完,没有读到上次的位置' if floor else ''
    dry = 0                                        # 连着几次"滚完没长出新东西"
    for _ in range(scroll_limit):
        if should_stop and should_stop():
            incomplete = '已按停止请求中断,时间线未读完'
            break
        snap = json.loads(page.eval(_COLLECT_JS))
        seen_articles, parsed, items = snap['articles'], snap['parsed'], snap['items']
        if page.incomplete:
            incomplete = page.incomplete
            break
        if floor and _old_enough(items, floor, handle):
            incomplete = ''
            break
        if time.monotonic() > deadline:
            if floor:
                incomplete = f'单个账号的 {effective_seconds:.3g} 秒用完,没有读到上次的位置'
            break
        before = len(items)
        bottom = json.loads(page.eval(_SCROLL_JS))['bottom']
        grew = False if page.incomplete else _settle(page, before, deadline)
        if page.incomplete:
            incomplete = page.incomplete
            break
        if grew:
            dry = 0
            continue
        # 滚完没长出新东西,一次不算(见 `_BOTTOM_TRIES`)。
        dry += 1
        if dry < _BOTTOM_TRIES:
            continue                               # 回到循环顶上:再 collect、再滚一次
        if bottom:
            incomplete = ''                        # 停在底部、连着几次没新内容 = 真到底
        elif floor:
            incomplete = '页面不再长出新内容,而且不在时间线底部'
        break
    if seen_articles and not parsed:
        # 有推文卡片却一个字段都解析不出来 = X 改了 DOM,不是「没有推文」:必须抛,
        # 安静返回空会让这条通道从某天起永远没有新内容,而面板上一切正常。
        raise XBrowserError(f'@{handle} 的页面结构看不懂了(读到 {seen_articles} 条卡片,'
                            '一条都解析不出来),X 可能改版了')
    rejected: list[str] = []
    entries = _select(items, floor, handle, rejected=rejected)
    if precise:
        stamps = {item.get('url'): item.get('datetime', '') for item in items}
        for entry in entries:
            entry['x_observed_at'] = stamps.get(entry['url'], '')
    if rejected:
        note = (f'@{handle} 有 {len(rejected)} 条推文的来源或上下文无法确认,'
                f'本轮已跳过(如 {rejected[0]});其余推文照常收录,'
                '同步位置保持不变,下次同步重试')
        incomplete = f'{incomplete};{note}' if incomplete else note
    page.check()
    return entries, ';'.join(dict.fromkeys(filter(None, [page.incomplete, incomplete])))


def _old_enough(items: list[dict], floor: datetime, handle: str = '') -> bool:
    """按页面出现顺序连续 `_OLD_STREAK` 条「自己发的推」都老于 floor 才算翻到底。

    - 按页面顺序,不按时间排序:排序会把散落在新推之间的几条旧推拼成一条「连续的老尾巴」,
      第一屏就判翻到底(`items` 的顺序由 `_COLLECT_JS` 那个 Map 的插入顺序保证)。
    - 只有原创推算证据(`_own_tweet`);置顶和转推照旧入库,只是不参与这个证明。
    - 任何一条新于 floor 的时间线条目都重置计数:转推显示的原推时间必然 ≤ 它的活动时间,
      「它很新」足以证明这个位置还没翻过水位。
    """
    streak = 0
    for item in items:                             # 页面出现顺序
        if not _in_timeline(item, handle):
            continue                               # 推广位、推荐位:不是这条时间线
        when = _utc(item.get('datetime', ''))
        if not when:
            continue
        if when > floor:
            streak = 0
        elif _own_tweet(item, handle):
            streak += 1
            if streak >= _OLD_STREAK:
                return True
    return False


def _settle(page: Chrome, before: int, deadline: float) -> bool:
    """等懒加载吐出新推文。返回 False = 等满了也没有新的。"""
    end = min(time.monotonic() + _SETTLE_SECONDS, deadline)
    while time.monotonic() < end:
        time.sleep(_SETTLE_STEP)
        count = len(json.loads(page.eval(_COLLECT_JS))['items'])
        if getattr(page, 'incomplete', ''):
            return False
        if count > before:
            return True
    return False


class TimelineEntries(list):
    """Selected entries plus informational skips and their observed timestamps."""

    def __init__(self):
        super().__init__()
        self.skipped_quotes = 0
        self.skipped_newest = None


def _select(items: list[dict], floor: datetime | None, handle: str = '', *,
            rejected: list[str] | None = None) -> TimelineEntries:
    """落到 feed_items 之前的最后一道:去掉不属于这条时间线的和过老的,转成条目形状。

    入库口径只有 `_in_timeline` 那一份(置顶照收)。来源证据不足只跳过该条,
    URL 交给 rejected 供调用方提示没读完并保留水位。
    """
    out = TimelineEntries()
    for item in sorted(items, key=lambda i: i.get('datetime') or ''):
        if not _in_timeline(item, handle):
            continue
        when = _utc(item.get('datetime', ''))
        if floor and when and when <= floor:
            continue
        try:
            entry = _entry(item)
        except x_post.PostUnavailable:
            if rejected is not None:
                rejected.append(item['url'])
            continue
        if entry:
            out.append(entry)
        elif _quote_only(item) and item.get('url') and when:
            out.skipped_quotes += 1
            out.skipped_newest = max(out.skipped_newest, when) if out.skipped_newest else when
    return out


def browser_session(profile: str, chrome_path: str = '', *, attach: bool = False):
    """这一轮用哪个浏览器。返回一个还没进入的上下文管理器。

    `attach=False`:我们自己起一个独立 profile 的无头 Chrome(`x_cdp.Chrome`);`attach=True`:
    连用户日常那个浏览器(`cdp_attach.Attached`),`profile` 和 `chrome_path` 这时没有意义。
    """
    if attach:
        from kb.feeds.cdp_attach import Attached
        return Attached()
    return Chrome(profile, headless=True, chrome_path=chrome_path)


def harvest(jobs: list[tuple[str, str]], *, profile: str, chrome_path: str = '',
            budget: float = 0.0, on_progress=None, should_stop=None,
            attach: bool = False) -> dict[str, dict]:
    """一次会话抓完所有账号。

    jobs:  [(handle, 水位 ISO 或空串)]
    返回:  {handle: {'entries': [...], 'error': '', 'watermark': ISO}}

    整批共用一个浏览器会话(`attach` 见 `browser_session`):独立 profile 同时只能被一个实例
    打开,直连那条每次连接都可能弹一次授权。普通账号失败只落在它自己那一项上;明确限流则
    停止余批,保留已完成账号的结果,未完成账号报同一原因且不推进水位。
    """
    results: dict[str, dict] = {}
    if not jobs:
        return results
    if should_stop and should_stop():
        # 早就按下的停止不去排队:起完 Chrome 也只会把每个账号逐个跳过。
        return {h: {'entries': [], 'error': '', 'skipped': '已按停止请求中断'}
                for h, _ in jobs}
    deadline = time.monotonic() + budget if budget else None
    if not attach:
        # 开工前先把到点的登录窗口关掉:它攥着 profile 的 ProcessSingleton 锁,不关的话
        # `browser_session` 起不来,每个账号各记一条同样的失败。没到点的不动。
        if note := release_login_window(profile):
            if on_progress:
                on_progress(note)
    try:
        with browser_session(profile, chrome_path, attach=attach) as page:
            page.open_page('about:blank')
            cool = x_cooldown.of(page)
            # 待重试队列:被启动限流挡掉的账号排到队尾再试一次(每个号只排一次,
            # 余下由预算闸和停止请求兜住)。
            queue, retried = list(enumerate(jobs, 1)), set()
            while queue:
                index, (handle, water) = queue.pop(0)
                # 换下一个账号之前先走完冷却(见 `x_cooldown`)。`announce` 在第一次 sleep
                # 之前说那句话,免得面板停在上一个账号上像是卡住了。
                cool.wait(deadline=deadline, should_stop=should_stop, announce=on_progress)
                stopping = should_stop() if should_stop else False
                if stopping or (deadline and time.monotonic() > deadline):
                    # 重排过的号第一遍已经记下了限流那句话,别用「预算用完」顶掉它。
                    results.setdefault(handle, {
                        'entries': [], 'error': '',
                        'skipped': '已按停止请求中断' if stopping
                                   else '本轮时间预算用完,留待下次同步'})
                    continue
                if on_progress:
                    on_progress(index, len(jobs), handle)
                hits = cool.hits
                floor = _utc(water) if water else (
                    datetime.now(timezone.utc) - timedelta(days=FIRST_DAYS))
                # 这一轮真正用过的下界。没读完时存回它而不是存 `water`:新订阅的 `water`
                # 是空的(`watermark_patch` 对空值不产生补丁),下一轮现算的下界会随时间
                # 往前滑,没读完的那段就漏了。`_select` 两轮都按同一个排他下界筛。
                started = water or floor.isoformat()
                unavailable = []
                try:
                    entries, incomplete = _harvest_one(page, handle, floor)
                    skipped_quotes = getattr(entries, 'skipped_quotes', 0)
                    observed_watermark = _newest(entries, water)
                    note = (f'跳过 {skipped_quotes} 条本人无正文的引用推文,未冒充本人观点入库'
                            if skipped_quotes else '')
                    # 长文(Article)推文在时间线上没有正文,要单独取一次;取不到的本轮
                    # 不入库、并按「没读完」办(空正文落库后 `DO NOTHING` 改不回来,见
                    # `x_article`)。`session=page` 是长文接口挂掉时的后路:这个账号的
                    # 时间线已经读完,导航走是安全的。
                    # 整轮预算和停止条件必须传下去:这一步落在外面那两道闸之间,
                    # 否则一个发了几十篇长文的账号不受任何预算约束。
                    entries, missing = x_post.complete(
                        entries, session=page,
                        deadline=deadline, should_stop=should_stop, unavailable=unavailable)
                    if missing:
                        incomplete = f'{incomplete};{missing}' if incomplete else missing
                    # 没读完就不推进水位(理由见模块说明):留着这一轮的下界,下一轮重叠重抓。
                    results[handle] = {
                        'entries': entries, 'error': '', 'incomplete': incomplete,
                        **x_post.unavailable_report(unavailable),
                        'skipped_quotes': skipped_quotes,
                        'note': ';'.join(filter(None, [note, x_post.unavailable_note(unavailable)])),
                        'watermark': started if incomplete else observed_watermark}
                    if timeline := getattr(page, '_x_timeline', None):
                        timeline.finalize(results[handle], started)
                    if cool.hits == hits:
                        # 这个号整条读下来、期间没再撞上限流:退避回到起点。
                        cool.cleared()
                except (XRateLimited, XAccessBlocked, x_post.PostSessionUnavailable) as e:
                    if unavailable:
                        results[handle] = {'entries': [], 'error': str(e),
                                           **x_post.unavailable_report(unavailable)}
                    raise
                except x_account.XAccountUnavailable as e:
                    results[handle] = {'entries': [], 'error': str(e),
                                       'account_state': e.state, 'account_evidence': e.evidence}
                except x_page_state.XSessionThrottled as e:
                    # 启动接口被限流:这个号本轮没读到,但不停整批(这一档几分钟就过去)。
                    # 代价是必须显式冷却、并把它排到队尾重试一次。
                    results[handle] = {'entries': [], 'error': str(e),
                                       **x_post.unavailable_report(unavailable)}
                    cool.throttled()
                    if handle not in retried:
                        retried.add(handle)
                        queue.append((index, (handle, water)))
                except (XBrowserError, CdpError, x_post.PostUnavailable) as e:
                    results[handle] = {'entries': [], 'error': str(e),
                                       **x_post.unavailable_report(unavailable)}
    except (XRateLimited, XAccessBlocked, x_post.PostSessionUnavailable, CdpError, EOFError, OSError) as e:
        # 浏览器整个起不来/中途死了:剩下的账号统一记成同一个原因,
        # 而不是逐个报一条看不出共同根因的错。
        reason = str(e) if isinstance(e, (XBrowserError, x_post.PostSessionUnavailable, CdpError)) else f'浏览器会话中断:{e}'
        for handle, _ in jobs:
            results.setdefault(handle, {'entries': [], 'error': reason})
    return results


def _newest(entries: list[dict], fallback: str) -> str:
    """这一轮抓到的最新推文时间,作为下一轮的水位。

    一条都没抓到时沿用旧水位,不许改成「现在」:水位只前进到确实见过的那条推文。
    """
    stamps = [_utc(entry['published']) for entry in entries if entry.get('published')]
    stamps.append(getattr(entries, 'skipped_newest', None))
    newest = max((stamp for stamp in stamps if stamp is not None), default=None)
    return newest.isoformat() if newest else fallback


def open_login_window(profile: str, chrome_path: str = '') -> str:
    """开一个有头窗口让用户自己登录 X(独立 profile,不是他日常那个 Chrome),起完立刻返回。

    必须有头、也必须是用户点出来的。这个窗口攥着 profile 的 ProcessSingleton 锁,忘了关就是
    这条通道每轮全红:所以起完要记下它、起一个守望线程到点关掉(见 `x_login_window`),
    抓取和「检查连接」开工前各兜一道。自动关只是下限,文案照旧请用户自己关。
    """
    from kb.feeds.x_cdp import find_chrome
    from kb.feeds.x_login_window import (LOGIN_WINDOW_TTL,
                                         remember_login_window,
                                         watch_login_window)
    binary = find_chrome(chrome_path)
    os.makedirs(profile, exist_ok=True)
    if profile_busy(profile):
        raise XBrowserError('登录窗口已经开着了,请在那个窗口里完成登录')
    try:
        proc = subprocess.Popen(
            [binary, f'--user-data-dir={profile}', '--no-first-run',
             '--no-default-browser-check', 'https://x.com/login'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        raise XBrowserError(f'打不开登录窗口:{e}') from None
    # 先记录、再守望:守望线程第一跳就要读这份记录,反过来它会读到「没有我们的窗口」当场收工。
    # 句柄要一起交给守望线程:`Popen` 返回时 Chrome 还没建好 ProcessSingleton 锁
    # (见 `watch_login_window`)。
    remember_login_window(profile, proc.pid)
    watch_login_window(profile, proc=proc)
    return ('已打开登录窗口。在里面登录你要用的 X 账号,登录成功后**关掉这个窗口**'
            f'(抓取时要独占这个 profile);忘了关也不要紧,{int(LOGIN_WINDOW_TTL // 60)} '
            '分钟后它会自动关闭。登录完回来点一次「检查连接」。')


def verify_timeline(page, timeout: float = 0.0) -> tuple[str, dict]:
    """在一个已经导航到 `x.com/home` 的会话上,把落地状态判成一个结论码。

    返回 `(结论码, 最后那份状态)`:`ok`(读到推文了)、`login`(掉回登录页)、`limited`(限流)、
    `session_limited`(应用启动请求被限流,页面停在启动闪屏)、`failed`(请求出错)、
    `challenge`(安全验证)、`not-loaded`(首页没加载完)、`no-tweets`(加载完了却没有推文)。
    只判、不写文案:同一个状态在不同入口下该说的下一步不同,文案留给调用方。

    `timeout` 的缺省值在调用时才取,不许写成形参默认值 `timeout=ACCOUNT_SECONDS`:
    那个数会在 `def` 那一刻绑死,之后调小 `ACCOUNT_SECONDS` 改不动它。
    """
    deadline = time.monotonic() + (timeout or ACCOUNT_SECONDS)
    last: dict = {}
    errors = ProblemConfirmation()
    confirmed = ''
    while time.monotonic() < deadline:
        last = read(page, _STATE_JS)
        if last['login']:
            return 'login', last
        confirmed = errors.check(last)
        if verdict := x_page_state.terminal(last, confirmed):
            return verdict, last
        time.sleep(_SETTLE_STEP)
    if verdict := x_page_state.terminal(last, confirmed, expired=True):
        return verdict, last
    return ('no-tweets' if last.get('ready') == 'complete' else 'not-loaded'), last


def probe(profile: str, chrome_path: str = '', *,
          attach: bool = False) -> tuple[bool, str]:
    """真连一次浏览器,看这份登录态还读不读得到时间线(用户点「检查连接」才走,允许慢)。

    它和抓取走同一条路(同一个 `browser_session`、同一套页面脚本),结论才是真的;
    `x_channels.readiness` 只看文件和端口,cookie 过期看不出来。
    """
    if attach:
        from kb.feeds import cdp_attach
        if cdp_attach.discover() is None:
            if problem := cdp_attach.explicit_problem():
                return False, f'{problem}。{cdp_attach.ENDPOINT_HINT}'
            return False, '没有发现开着远程调试的浏览器。' + cdp_attach.ENABLE_HINT
    else:
        if profile_busy(profile):
            # 到点的先关掉再判:我们自己起的、早该关的那个窗口不该算成「行不通」。
            release_login_window(profile)
            if profile_busy(profile):
                left = login_window_left(profile)
                if left:
                    return False, (f'X 登录窗口还开着,它占着这个 profile。'
                                   f'在那个窗口里登录完就关掉它,或者等 {int(left // 60) + 1} '
                                   '分钟它自动关闭')
                return False, '这个 profile 正被另一个窗口占着(登录窗口还开着?)。关掉它再试'
        # 「登录过没有」这一档不许和上面那档挂成 if/elif 兄弟:窗口到点被我们关掉之后还要
        # 再过它(最容易留下这种窗口的正是从没登录成功过的 profile)。attach 那条路不过这一档。
        if not has_login_footprint(profile):
            return False, ('浏览器通道还没有登录过 X:先点「打开登录窗口」登录一次,'
                           '或者点「从日常浏览器导入登录态」')
    try:
        with browser_session(profile, chrome_path, attach=attach) as page:
            page.open_page('about:blank')
            navigate(page, 'https://x.com/home')
            verdict, last = verify_timeline(page)
            if verdict == 'login':
                # 两条路的下一步不一样:直连那条得在他自己的浏览器里登。独立 profile 这档
                # 两颗按钮都要说 —— 登录态是导入来的人,要的只是再导一次。
                return False, ('这个浏览器里的 X 登录态已失效,'
                               '请在它里面打开 x.com 登录一次,再回来检查'
                               if attach else
                               'X 登录态已失效:点「打开登录窗口」重新登录一次,'
                               '或者再点一次「从日常浏览器导入登录态」')
            if verdict == 'challenge':
                # 不许说成登录失效,也不许说成限流:这张页要先有登录态才会出现
                # (文案和采集那一侧同一个口径,见 `x_page_state`)。
                return False, ('X 要求先过一次安全验证（账号访问受限）:请在对应通道的'
                               '浏览器里打开 x.com/account/access，完成验证后重试，'
                               '不必因此重新登录')
            if verdict == 'limited':
                return False, 'X 暂时限制了访问频率,稍后再试'
            if verdict == 'session_limited':
                # 不许说成登录失效、也不许说成「一条推文都没读到」:应用压根没启动,登录态是好的。
                return False, ('X 限制了访问频率,页面应用没能启动,这一次没能验证登录态;'
                               '稍后点「检查连接」重试,不必因此重新登录')
            if verdict == 'failed':
                return False, 'X 页面请求出错,暂时无法验证登录态;稍后点「检查连接」重试,不必因此重新登录'
            if verdict == 'ok':
                return True, f'登录态有效,首页读到 {last["articles"]} 条推文'
            observed = '没有加载完' if verdict == 'not-loaded' else '一条推文都没读到'
            local = ('请在对应浏览器中确认 X 首页能否打开' if attach else
                     '本地已有登录痕迹,不代表当前登录态有效;可点「打开登录窗口」查看 X 首页')
            return False, f'X 首页{observed};未能判出原因。{local},再点「检查连接」重试'
    except (XBrowserError, CdpError) as e:
        return False, str(e)
    except (EOFError, OSError) as e:
        return False, f'浏览器会话中断:{e}'
