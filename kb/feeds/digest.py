# -*- coding: utf-8 -*-
"""简报:每期一个汇总页,页里并列着几十条带外链的简讯。

硬约束见 `docs/decisions/digest.md` 第一节,改这块之前先读。

- 两跳绕不过去:RSS 每条代表一整期、没有正文,而期号地址猜不出来(未发的日期也回 200 +
  营销页)。所以「有哪些期」从 RSS 拿,「正文」从每期落地页拿,并且走预取:在 `sync.collect`
  开头整批抓完,`fetch_source` 开头按订阅 `take()` 自己那一份。
- 拆块的判据不复用 `page_list`:这里认的是一页上并列的、结构路径逐字相同的重复块
  (每块 = 一个外链 + 一段够长的文字)。
- 不需要补抓:正文直接取自落地页;外链指向别人家的原文,抓它收回来的不是这条简讯。
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import date
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from kb.feeds import readable
from kb.feeds.fetching import FeedError, canonical_url, parse_feed, plain, request
from kb.source_types import feed_types

# 一组至少这么多块才算"并列的简讯区"。两块太容易是巧合(页头/页脚常有成对的
# 卡片),而简报的一期动辄十几条。
MIN_ITEMS = 3
# 每块至少这么多字。导航、面包屑、页脚链接的块都够不着,真简讯都比它长。
MIN_BODY = 80
MAX_BODY = 4000
MAX_TITLE = 300
# 一轮最多抓几期(每期一次 HTTP):给「停机很久之后第一次跑」兜底,不限会把采集预算吃光。
# **截断只许截掉新的那一头,所以读取顺序必须是从旧到新**(见 `_harvest_one`)。
MAX_ISSUES = 6
# 一组里至少这么大比例的块合格,才算「并列的简讯区」。不要求每一块都合格:一期里会夹着
# 站内广告块(过不了「外链」那一关),要求全合格会让整期一条都拆不出来。
# 比例这道闸负责挡住「恰好有几个外链的导航区」。
MIN_SHARE = 2 / 3
# 广告位。认的是站点自己的声明(标题结尾的 `(Sponsor)` 一类通行写法),不是域名名单 —— 名单会漂。
# 招聘位不特判:它没有稳定标记,多收一条的代价比「哪天换个平台就静默漏判」小。
_AD = re.compile(r'[(\[【（]\s*(?:sponsor(?:ed)?|ad|advertisement|广告|赞助)\s*[)\]】）]\s*$',
                 re.I)

_WATER_KEY = 'digest_issue'
# 两头都认不出日期的期号,读过之后按地址记在这儿 —— 日期水位记不住它们(见 `_wanted`)。
# 它的上限是当前那份清单自己,不是一个常数(见 `taken_patch`)。
_SEEN_KEY = 'digest_undated'
# 期号地址里的日期。TLDR 的期号地址逐字就是 `/ai/2026-10-09`。
_URL_DAY = re.compile(r'(\d{4})-(\d{2})-(\d{2})')
_NO_DAY = '未标日期的一期'
_lock = threading.Lock()
_harvest: dict[int, dict] = {}


def supports(kind: str) -> bool:
    return feed_types()[kind].adapter == 'digest' if kind in feed_types() else False


def targets(sources: list[dict]) -> list[dict]:
    return [s for s in sources if supports(s['kind'])]


def watermark(source: dict) -> str:
    try:
        return (json.loads(source.get('config') or '{}') or {}).get(_WATER_KEY, '')
    except (ValueError, TypeError):
        return ''


def watermark_patch(value: str) -> dict:
    return {_WATER_KEY: value} if value else {}


def taken(source: dict) -> list[str]:
    """已经读过的那些**没有日期**的期号地址。"""
    try:
        got = (json.loads(source.get('config') or '{}') or {}).get(_SEEN_KEY) or []
    except (ValueError, TypeError):
        return []
    return [u for u in got if isinstance(u, str)] if isinstance(got, list) else []


def taken_patch(source: dict, took: list[str], listed: list[str]) -> dict:
    """把这一轮新读的无日期期号并进那份名单(和条目同一个事务提交)。

    **裁剪按「还在不在当前清单里」,不许按容量淘汰**:被挤出去的地址仍然列在 RSS 里,下一轮
    又算「未读」,而无日期期号排序恒在最前面,会先把 `MAX_ISSUES` 的额度用光,后面的真未读
    期号永远轮不到。清单这一轮没拿到(空的)时一条都不裁。
    """
    had = taken(source)
    keep = [u for u in had if u in set(listed)] if listed else had
    out = keep + [u for u in took if u not in set(keep)]
    return {} if out == had else {_SEEN_KEY: out}


def _tag_path(node) -> tuple:
    parts = []
    while node is not None and getattr(node, 'name', None):
        parts.append(node.name)
        node = node.parent
    return tuple(reversed(parts))


def _outbound(node, host: str) -> str:
    """这一块指向站外的那个链接。简报的每一条都是"荐读别人家的文章"。"""
    for a in node.find_all('a', href=True):
        href = (a.get('href') or '').strip()
        if not href.startswith(('http://', 'https://')):
            continue
        try:
            url = canonical_url(href)
        except ValueError:
            continue
        other = (urlsplit(url).hostname or '').lower()
        if other and host and (other == host or other.endswith('.' + host)):
            continue
        if other:
            return url
    return ''


def _title_of(node) -> str:
    for tag in node.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6']):
        if text := ' '.join(tag.get_text(' ').split()):
            return text[:MAX_TITLE]
    if link := node.find('a'):
        if text := ' '.join(link.get_text(' ').split()):
            return text[:MAX_TITLE]
    return ''


def _is_ad(title: str) -> bool:
    return bool(_AD.search(title))


def split_issue(body: bytes, url: str, published: str,
                headers: dict | None = None) -> list[dict]:
    """一期的落地页 → 条目。字段与 `fetching.parse_feed` 一致。

    一条都拆不出来一律抛(口径同 `page_list`):静默返回空会让这条订阅从某天起永远
    「今天没有新内容」。站点改版和「这一期还没发」(落地页回落成营销页)都是这个形态。
    """
    if why := readable.html_problem(body, headers):
        raise FeedError(why)
    soup = BeautifulSoup(readable.decode(body, headers), 'html.parser')
    for tag in soup(['script', 'style', 'noscript', 'template']):
        tag.decompose()
    host = (urlsplit(url).hostname or '').lower()
    buckets: dict[tuple, list] = {}
    for node in soup.find_all(True):
        buckets.setdefault(_tag_path(node), []).append(node)
    best = None
    for path, nodes in buckets.items():
        if len(nodes) < MIN_ITEMS:
            continue
        picked = [n for n in nodes
                  if len(' '.join(n.get_text(' ').split())) >= MIN_BODY
                  and _outbound(n, host)]
        if len(picked) >= MIN_ITEMS and len(picked) >= len(nodes) * MIN_SHARE:
            # 路径最短 = 最外层;同样长时取块数多的那个。这是条确定性兜底:真有两层都
            # 合格时,结果不取决于 `find_all` 的遍历顺序。
            key = (len(path), -len(picked))
            if best is None or key < best[0]:
                best = (key, picked)
    if best is None:
        raise FeedError('这一页上没有并列的简讯块 —— 可能这一期还没发布（落地页会回落'
                        '成订阅介绍页），也可能站点结构变了，需要适配')
    entries, seen = [], set()
    for node in best[1]:
        title = _title_of(node)
        link = _outbound(node, host)
        if not title or not link or link in seen or _is_ad(title):
            continue
        seen.add(link)
        text = plain(str(node))
        # 正文去掉开头那一行标题:面板上标题就显示在正文正上方,留着就是同一句
        # 话读两遍(口径同 `page_list.shell_body`)。
        if text.startswith(title):
            text = text[len(title):].lstrip(' ·—-\n')
        body_text = (text or title)[:MAX_BODY]
        entries.append({'url': link, 'title': title, 'body': body_text,
                        'author': '', 'published': published,
                        'content_kind': 'summary'})
    if not entries:
        raise FeedError('这一页上有并列的块，但一条简讯都没解析出来 —— 站点结构'
                        '可能变了，需要适配')
    return entries


def _url_day(url: str) -> str:
    """从期号地址里认一个日期,认不出来返回空串。feed 漏了 `pubDate` 时这是第二个证据源。

    只看 path 的最后一段:认出来的日期会把这一期排除掉(`_wanted`),认错一个就是静默丢一期;
    认不出来不编一个,交给 `_wanted` 照收。只认真日历日,一段里有多个时取最右边那个。
    """
    last = (urlsplit(url).path.rstrip('/').rsplit('/', 1) or [''])[-1]
    best = ''
    for m in _URL_DAY.finditer(last):
        try:
            date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue
        best = m.group(0)
    return best


def issues(body: bytes, url: str) -> list[tuple[str, str]]:
    """简报 RSS → `[(这一期的地址, 发布时间)]`。

    feed 没给日期时从期号地址里认一个(`_url_day`)。日期在这条通道上是承重的(选期、
    历史下界、增量水位全靠它),口径只有这一份,区间补抓和日常同步都过它。
    """
    out = []
    for entry in parse_feed(body, url):
        if entry['url']:
            out.append((entry['url'], entry['published'] or _url_day(entry['url'])))
    return out


def prefetch(sources: list[dict], settings: dict, *, budget: float = 0.0,
             since: str = '', until: str = '',
             on_progress=None, should_stop=None) -> dict:
    """整批抓完放进本轮缓存。失败落在它自己那一项上,不抛。

    `since`/`until` 是区间补抓那段日期(日常同步两个都是空)。两件事都在这一处定:
    ①按那段日期选期号、不看日常水位(水位很可能已经停在那段日期之后);
    ②日常水位一步不动(交回去的 `watermark` 是空串,`watermark_patch` 不产生补丁)——
      拿区间读到的当增量进度,就是宣布中间那段已经收过。
    """
    picked = targets(sources)
    result: dict[int, dict] = {}
    deadline = time.monotonic() + budget if budget else None
    for source in picked:
        if should_stop and should_stop():
            break
        got = {'entries': [], 'watermark': watermark(source)}
        try:
            got.update(_harvest_one(source, deadline, on_progress, should_stop,
                                    since, until))
        except Exception as e:                                   # noqa: BLE001
            got['error'] = f'{type(e).__name__}: {e}'[:400]
        result[source['id']] = got
    with _lock:
        _harvest.clear()
        _harvest.update(result)
    return result


def _harvest_one(source: dict, deadline, on_progress, should_stop,
                 since: str = '', until: str = '') -> dict:
    ranged = bool(since and until)
    # 区间补抓绕过日常水位(见 `prefetch`),也不推进它。
    water = '' if ranged else watermark(source)
    response = request(source['url'], deadline=deadline)
    found = issues(response.body, response.url)
    if ranged:
        # 闭区间,按日期前缀比 —— 期号的时刻是 `parse_feed` 按项目时区格式化
        # 出来的 `YYYY-MM-DD HH:MM`,而用户点的是日期。
        todo = [(url, day) for url, day in found if day and since <= day[:10] <= until]
    else:
        # 只抓比水位新的那几期(一期是原子的:要么整页拆下来,要么这一轮没拿到)。
        # 历史下界也在这儿筛:下界之前的期号反正入不了库,而额度是从旧往新截的,不筛的话
        # 新订阅头几轮全耗在旧期上。区间补抓不筛。两个条件合在 `_wanted` 里:日期认不出来的
        # 那一档必须一起判。
        floor = (source.get('history_floor') or '')[:10]
        seen = set(taken(source))
        todo = [(url, day) for url, day in found if _wanted(url, day, water, floor, seen)]
    # 从旧到新读,额度只截掉新的那一头:水位是一个标量,只能连续推进,中间跳过一期,
    # 那一期就从此任何一轮增量都选不到。所以 `MAX_ISSUES` 必须在排序之后截。
    # 代价是积压时先补旧的那几期,剩了几期由面板说出来。
    todo.sort(key=lambda x: x[1])
    left, todo = todo[MAX_ISSUES:], todo[:MAX_ISSUES]
    entries, newest, failed, took = [], water, [], []
    for i, (url, day) in enumerate(todo):
        if should_stop and should_stop():
            left = todo[i:] + left
            break
        if on_progress:
            on_progress(url)
        try:
            page = request(url, deadline=deadline)
            entries.extend(split_issue(page.body, page.url, day, dict(page.headers)))
        except Exception as e:                                   # noqa: BLE001
            # 这一期没拿到就停在这儿:后面几期即使拿得到也不推水位,否则中间
            # 这一期从此任何一轮增量都选不到。
            failed.append(f'{day or _NO_DAY}: {type(e).__name__}')
            left = todo[i:] + left
            break
        if day:
            newest = max(newest, day) if newest else day
        else:
            # 日期水位记不住它(它没有日期可比),所以读成了就按地址记一笔。
            took.append(url)
    out = {'entries': entries, 'watermark': '' if ranged else newest}
    if not ranged:
        # 已读名单要按当前清单裁剪,所以把这一轮列出来的期号一起交回去(见 `taken_patch`)。
        out['listed'] = [u for u, _ in found]
        if took:
            out['taken'] = took
    note = _unread_note(left, ranged, failed)
    if not note and ranged and not todo and found:
        # 点名的那段日期一期都没选中,得说出为什么:期号清单只能从 RSS 拿,而它只留最近
        # 几十期。不说的话面板上就是一句「新增 0 条、同步已完成」。
        oldest = min((day for _, day in found if day), default='')[:10]
        note = (f'这段日期不在简报还列着的 {len(found)} 期里（最早 {oldest}）——'
                f'期号清单只能从 RSS 拿，更早的已经滚出去了')
    if note:
        out['incomplete'] = note
    return out


def _wanted(url: str, day: str, water: str, floor: str, seen: set[str]) -> bool:
    """日常同步要不要读这一期。

    两头都认不出日期的照收(口径同 `sync._within_history`):丢掉不可恢复 —— 水位会越过它。
    下界和水位两个条件都不许单独把空日期剔掉。收下之后按地址记一笔(`seen`,取自
    `taken()`):日期水位记不住它,而它排序恒在最前面,不记就会反复重读、挤掉额度之外的期号。
    """
    if not day:
        return url not in seen
    return (not water or day > water) and (not floor or day[:10] >= floor)


def _unread_note(left: list[tuple[str, str]], ranged: bool, failed: list[str]) -> str:
    """这一轮没读完的那句话(经 `take` → `summary['partial']` 上面板)。

    剩了几期必须说出来。区间那一侧尤其:它不推水位,下一轮不会自动接上,用户得按提示把
    起始日期改一下再补一次,否则重复点同一个区间永远只读最旧那几期。
    """
    notes = list(failed)
    if left:
        # 最早那个**有日期**的 —— 没有日期的期号排序时恒在最前面(空串最小),
        # 拿它去填"把起始日期改到 X"会给出一句空话。
        oldest = next((day[:10] for _, day in left if day), '')
        where = f'（最早 {oldest}）' if oldest else ''
        notes.append(f'指定区间里还有 {len(left)} 期没读{where}——'
                     f'把起始日期改到 {oldest} 再补一次' if ranged and oldest else
                     f'还有 {len(left)} 期没读{where}，下一轮同步继续')
    return '；'.join(notes)[:200]


def take(source: dict, settings: dict) -> tuple[list[dict], dict]:
    """取这条订阅在本轮预取里的那一份,形状同 `fetch_source` 的返回值。"""
    with _lock:
        got = _harvest.get(source['id'])
    if got is None:
        raise LookupError('简报这一轮没有抓到这条订阅')
    if got.get('error'):
        raise ValueError(got['error'])
    meta = {k: source.get(k, '') for k in ('etag', 'modified', 'resolved_url')}
    # 水位和无日期期号名单走同一份 config 补丁,和条目在同一个事务里提交(`sync._save_result`):
    # 分开提交的话,存盘失败那一轮「已经读过」已经落下,而这一期的简讯一条都没入库。
    if patch := {**watermark_patch(got.get('watermark', '')),
                 **taken_patch(source, got.get('taken') or [],
                               got.get('listed') or [])}:
        meta['config_patch'] = patch
    if note := got.get('incomplete'):
        meta['note'] = note
    return got['entries'], meta


def reset() -> None:
    with _lock:
        _harvest.clear()
