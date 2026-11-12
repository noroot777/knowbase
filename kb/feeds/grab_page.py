# -*- coding: utf-8 -*-
"""手动收录的网页那一侧:一个地址 → 标题、作者、发布时间、正文。

正文提取只有一份口径(`readable.read`),这里只多出元信息解析和准入判据。
`admit`(提取 + 判据,连先后顺序一起)由手动收录和订阅正文补抓共用,不是手动收录专用。
结论分三档(`Admission`:确认为正文 / 确定关卡 / 证据不足),后两档不许合成一档。

判不准一律拒,不许返回空壳:`put_items` 是 `ON CONFLICT DO NOTHING`,空正文落了库就
改不回来。话术在调用方(`grab._next_step`、`fulltext.fetch_pending` 的失败明细),准入在这里。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import NamedTuple
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from kb.feeds import page_gate, readable
from kb.feeds.fetching import oneline, plain

# 抓网页不是抓 feed:`fetching.request` 默认的 Accept 是 RSS 优先,有些站会据此回 XML 或 406。
# 手动收录自报浏览器身份,和采集那一侧(自报爬虫 UA)分开:绿泡泡文章页对爬虫 UA 会
# 302 到验证页,换浏览器 UA 直接给文章。关卡判据不因此放松(`verdict`),真回了验证页照旧拒。
BROWSER_UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36')
HEADERS = {'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
           'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8,*;q=0.5',
           'User-Agent': BROWSER_UA}
# 正文最多留多长。口径同 `x_article.MAX_CHARS`。
MAX_CHARS = 60000

# ── 访问关卡 ───────────────────────────────────────────────────────────────────
# 判据一律是「这一次响应/这一页自己的身份」(响应头、路由、页面真挂着的关卡组件、生效的
# 登录墙、页面自己的标题),一条成立就算确定关卡。不许靠调字数、堆关键词来修:正文里的
# 字只答得出「证据不足」那一档(见 `verdict` 的 A/B 两档)。

#: ②路由:各家关卡自己的路径/参数,按最终地址(跟完重定向之后)的 path + query 比。
#: 绿泡泡那两条(`appmsgcaptcha` / `wappoc_`)换了浏览器 UA 之后不常见,照旧留着:对方收紧
#: 风控它就回来,而漏一道关卡是把验证页永久钉成正文。
#: 通用英文词(`challenge`、`checkpoint`、`verify`)**不许进这张表**:正常文章的路径里就带着。
_GATE_ROUTES = ('appmsgcaptcha', 'wappoc_', '/cdn-cgi/l/chk', '/sorry/index',
                '__cf_chl_tk')
#: ③页面上真挂着的关卡组件:标记表和生效性在 page_gate(浏览器侧 x_page_state 经 ASSETS_JS
#: 消费同一口径)。只看 DOM 里真实的加载/提交属性和内联脚本,不在整份 HTML 上找子串。
#: ⑤标题自己就是一句关卡提示:只收祈使句或状态播报,话题词(`验证码`、`captcha`、
#: `challenge`)**不许进这张表**。标题单独不算数,要配上正文里也在说同一件事(见 `verdict`)。
_GATE_TITLES = ('just a moment', 'attention required', 'access denied',
                'checking your browser', 'verify you are human',
                'are you a robot', 'security check', 'one more step',
                '环境异常', '请完成验证', '完成验证后', '安全验证', '请稍候',
                '请在微信客户端打开')
#: 关卡措辞:只收强措辞(`captcha` 这类正常文章里会出现的词不在内)。
#: ⑤ 用它确认「正文里也在说这件事」,⑥ 用它算份额。
_GATE_PHRASES = ('环境异常', '完成验证', '请在微信客户端打开', 'enable javascript',
                 'verify you are human', 'checking your browser',
                 'just a moment', 'attention required')
#: ⑥通篇就是那几句提示:命中的句子占正文三分之二以上。结论是「证据不足」不是「确定
#: 关卡」—— 正文里的字答不出「对方有没有把请求拦下来」。按份额算、不设字数上限;
#: **不许用文字量、去重长度或段落形态给它开豁免**(纯文字拒绝说明页归 ⑦ `_REFUSAL`)。
_GATE_SHARE = 0.66
#: 句界。CJK 句读不要求后面跟空白;英文句末标点要求后面跟空白(域名、缩写、小数点不切句)。
#: `. ` 必须切、`\n` 也必须留:否则一整段算一句,份额随排版翻转。
_SENTENCE = re.compile(r'(?<=[。！？；])\s*|(?<=[.!?;])\s+|\n+')
#: ⑦这一页是一张「访问被拒绝」的说明。按字数占比算、不按命中次数(口径同
#: `readable._LEGAL`):讲 WAF 的文章引一两句是常态,真的拒绝说明页通篇就是这几句。
#: 进表的必须是「这一次请求被拒了」的整句状态播报;`denied`、`security policy`、
#: `captcha` 这类话题词**不许进**。结论同样是「证据不足」:扣留、不写库,也不说「对方拦着你」。
_REFUSAL = re.compile(
    r'(?:access to (?:this|the) \S{0,24}\s*(?:has been|is|was) denied'
    r'|(?:your |the )?(?:request|access) (?:was|has been|is) blocked'
    r'|blocked by the security policy'
    r'|enable javascript and cookies'
    r'|owner of this (?:site|website|domain)'
    r'|contact the (?:site |website )?(?:administrator|owner|admin)'
    r"|if you (?:think|believe) (?:this is|you have been|you've been|there has been)"
    r'|been blocked in error'
    r'|ray id'
    r'|访问(?:被|已被)(?:拒绝|拦截|限制)'
    r'|您的(?:请求|访问)(?:被|已被)'
    r')', re.I)
_REFUSAL_SHARE = 0.5
#: 提取不出正文时才用的宽词表:那时宁可多认一道关卡(多拒只是一句话,错存不可恢复)。
_GATE_WORDS = _GATE_PHRASES + ('captcha', '滑块验证', 'cf-browser-verification')
#: ④正文挡在一道登录/订阅墙后面。判据是结构不是措辞,两样:
#: ①DOM 里有一道拦在正文上的登录表单(`form` 里有生效的 `input[type=password]`,且不在
#:   页眉页脚侧栏里 —— 位置判据用 `readable.in_furniture`,不另写噪声名单);
#: ②页面用 schema.org 声明了内容不免费(`isAccessibleForFree: false`)。
#: 认不出的墙(纯文字、没有表单)交给 ⑧ `body_confirmed`。已知代价:在正文区渲染了真实
#: 生效密码框的教程会被误拒 —— 误拒可以重来,错存不可恢复。
_WALL_FREE_KEYS = ('isAccessibleForFree', 'isaccessibleforfree')
#: 「确定关卡」那三句:地址/组件一档、页面自己要求验证一档、登录墙一档。响应头那一档的
#: 话术在 `page_gate.SAY_REPLY`(`fetching.request` 也用它,口径只有一份)。
_SAY_ROUTE = '对方把这个地址挡在了一道验证页后面'
_SAY_PAGE = '这一页要求先完成验证或登录'
_SAY_WALL = '这一页的正文挡在登录或订阅后面'
#: 「证据不足」那几句一律以「看不出哪一段是正文」收尾:这一档不断言「对方拦着你」。
#: 写库两档一样严(都不写);落地不同:确定关卡走有限重试,证据不足另留一个等人看的
#: 待办(`fulltext.held` / `fulltext.release`)。
_SAY_SHARE = '这一页通篇在说「请先完成验证」那几句，看不出哪一段是正文'
_SAY_DENIED = '这一页看着是一张「访问被拒绝」的说明，看不出哪一段是正文'
#: ⑧内容本身确认不了:交出来的文字通篇是同一段在复读。判不准一律扣留。
_SAY_THIN = '这一页交出来的文字通篇在复读同一段，看不出哪一段是正文'

SHANGHAI = ZoneInfo('Asia/Shanghai')

#: 发布时间:结构化字段优先。「改动时间」不在这张表里,单独排在所有发布时间之后
#: (`_MODIFIED_META`):否则发布时间随对方每次编辑而变,还会进日报的时间窗口。
_TIME_META = ('meta[property="article:published_time"]', 'meta[property="og:published_time"]',
              'meta[name="article:published_time"]', 'meta[itemprop="datePublished"]',
              'meta[name="date"]', 'meta[name="pubdate"]', 'meta[name="publish_date"]')
#: 最后的回落:只有「改动时间」也比没有时间强,但必须排在所有发布时间来源之后。
_MODIFIED_META = ('meta[property="article:modified_time"]', 'meta[itemprop="dateModified"]')
#: 作者:人名在前、站点名在后,JSON-LD 的作者插在两者中间(`page_meta`)——
#: 合成一张表的话,站点名会抢在 JSON-LD 作者之前把位置占掉。
_AUTHOR_META = ('meta[name="author"]', 'meta[property="article:author"]',
                'meta[name="twitter:creator"]')
#: 兜底:实在找不到人名时,「这是哪个站」比空着强。
_SITE_META = ('meta[property="og:site_name"]', 'meta[name="application-name"]')
_TITLE_META = ('meta[property="og:title"]', 'meta[name="twitter:title"]',
               'meta[name="title"]')
#: ISO 8601 的那一截日期时间。形状对了还要过 `_real_clock`(`2026-99-99` 照样匹配);
#: 时区换算在 `as_published`。
_ISO = re.compile(r'(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}))?')


def _page_title(soup) -> str:
    """这一页自称的标题:`<title>` 和 og/twitter 那几个拼成一串(判据是子串命中)。

    不许回落到正文(`page_meta` 的回落链在这里不能用):那等于拿正文冒充标题。
    """
    parts = [_first_meta(soup, _TITLE_META)]
    if tag := soup.select_one('title'):
        parts.append(oneline(tag.get_text(' ', strip=True), 'text'))
    return ' | '.join(part for part in parts if part)


def _sentences(body: str) -> list[str]:
    """按 `_SENTENCE` 把正文切成句子;⑥⑦ 两道共用这一份口径。"""
    return [s.strip() for s in _SENTENCE.split(body or '') if s and s.strip()]


def _gate_share(body: str) -> float:
    """⑥ 正文里「这一句就是关卡提示」的句子占多少。没正文算 0。

    按句数不按字数:命中句偏长时,字数占比会把正经讲 captcha 的文章推过 `_GATE_SHARE`。
    """
    sentences = _sentences(body)
    if not sentences:
        return 0.0
    hits = sum(1 for s in sentences if any(p in s.lower() for p in _GATE_PHRASES))
    return hits / len(sentences)


def _refusal_share(body: str) -> float:
    """⑦ 正文里「拒绝说明样板」占了多少篇幅。没正文算 0。

    按字数占比(口径同 `readable.boilerplate_reason` 的版权区那一档),不按命中次数。
    """
    sentences = _sentences(body)
    total = sum(len(s) for s in sentences)
    if not total:
        return 0.0
    return sum(len(s) for s in sentences if _REFUSAL.search(s)) / total


def _live(node) -> bool:
    """这个节点此刻真生效吗:不在 `<template>` 里,而且(是 `<script>` 的话)它的 `type`
    浏览器真会执行(`application/json`、模板类是数据,不算)。

    生效性和位置(`readable.in_furniture`)要分开各判一次:DOM 里有某个片段不等于它在
    阻挡正文。带 `src` 和内联两种 `<script>` 共用这一道。
    """
    return page_gate.live(node)


def body_confirmed(body: str) -> bool:
    """这段正文确认得了吗:不重复的字数(`readable.substance`)过得了提取器那道门槛。

    口径只有一份,两处消费:抓到新正文时(`verdict` 的 ⑧)、重复投递时拿库里那一份重算
    (`grab.content_owing`)。它不保证这一篇就是目标文章,只是「这一次别固化终态」的判据;
    它认不出的东西另有与它无关的恢复入口(`GrabRequest.refetch` → `grab.replace`)。
    """
    return readable.substance(body or '') >= readable.MIN_CHARS


def _gate_assets(soup) -> bool:
    """这一页真挂着某家关卡自己的组件吗(见 `page_gate.ASSETS`)。页面上的文字不算。"""
    return page_gate.has_assets(soup)


def _wall_reason(soup) -> str:
    """正文是不是挡在一道登录/订阅墙后面(判据和代价见 `_WALL_FREE_KEYS` 那一节)。"""
    for node in soup.select('input[type=password]'):
        form = node.find_parent('form')
        if form is None or not _live(node) or readable.in_furniture(form):
            continue                     # 还没生效 / 长在页面家具里:都不是拦在正文上
        return _SAY_WALL
    free = _ld_json(soup)
    for key in _WALL_FREE_KEYS:
        if key in free:
            value = free[key]
            if value is False or (isinstance(value, str)
                                  and value.strip().lower() in ('false', 'no')):
                return _SAY_WALL
    return ''


def verdict(final_url: str, html: str, body: str = '', *,
            headers: dict | None = None) -> tuple[str, str]:
    """这一次响应能不能被确认为正文 —— 返回 `(确定关卡那半句, 证据不足那半句)`,
    最多一个非空;两个都空 = 没有任何一道判据拦着它。

    不变量:已经认出拦不住正文的响应,既不许落库、也不许被说成「这一页没找到正文」。
    每条写库链路只有一个调用点,而且排在「拿 `body` 做任何事」之前(顺序在 `admit`)。

    A. 确定关卡(问的是这一次响应/这一页自己的身份):
    ①关卡决策响应头(`page_gate.response_reason`;唯一一道不靠页面文字的判据,状态码不算);
    ②路由 `_GATE_ROUTES`(按最终地址比);③DOM 里真挂着且已生效的关卡组件 `_gate_assets`;
    ④生效且拦在正文上的登录/订阅墙 `_wall_reason`;⑤标题是一句关卡提示 `_GATE_TITLES` 且
    正文里也在说同一件事(`body` 空时不要正文佐证,另加宽词表 `_GATE_WORDS`)。

    B. 证据不足(只说得出「没能确认哪一段是正文」):
    ⑥正文通篇就是那几句提示(`_GATE_SHARE`);⑦正文是「访问被拒绝」的样板说明
    (`_REFUSAL`);⑧内容过不了质量那一道(`body_confirmed`)。
    没命中 A 证明不了「拿到了正文」,所以 B 是整道判据的底;但 B **不许冒充 A**:它读的
    是正文里的字,和一篇讲拦截页的正常文章在文字上不可分。结论是扣留:不写库,不说
    「对方拦着你」,补抓那一侧另留待办(`fulltext.held` / `fulltext.release`)。

    这八道一道都不往外搬,存量复查只取 `readable.boilerplate_reason`:落库之后身份证据
    (响应头、地址、DOM)就没了,而存量误拒是把已有正文换成壳。见 `docs/decisions/fulltext.md`。

    `headers=None` = 调用方没有这次响应:① 整道不成立,但不许把「没有响应证据」当成
    「这不是关卡」,余下七道照旧问。带关卡头的响应主要由 `fetching.request` 拦(抛
    `Gated`);这里是冗余带,两处共用 `page_gate` 同一张表、同一句话。
    """
    if reason := page_gate.response_reason(headers):
        return reason, ''
    parts = urlsplit((final_url or '').lower())
    route = parts.path + (f'?{parts.query}' if parts.query else '')
    if any(mark in route for mark in _GATE_ROUTES):
        return _SAY_ROUTE, ''
    # 一份 soup 走完所有 DOM 判据。要不要截断按「真标记」量(`readable.markup_size`),不按
    # 整份长度:内联脚本打头的大页面按整份截,组件和登录墙两道只看得到开头,漏一次就是
    # 把墙当正文永久落库。只在整份超线时才去量(短路顺序同 `readable.read`)。
    text = html or ''
    if len(text) > readable.MAX_HTML and readable.markup_size(text) > readable.MAX_HTML:
        text = text[:readable.MAX_HTML]
    soup = BeautifulSoup(text, 'html.parser')
    if _gate_assets(soup):
        return _SAY_ROUTE, ''
    if reason := _wall_reason(soup):
        return reason, ''
    titled = any(word in _page_title(soup).lower() for word in _GATE_TITLES)
    share = _gate_share(body)
    if titled and (share > 0 or not body):
        return _SAY_PAGE, ''
    if not body and any(word in (html or '')[:200000].lower() for word in _GATE_WORDS):
        return _SAY_PAGE, ''
    # 以下三道只说得出「我确认不了」。顺序:先说得出「它像什么」的,再说「它什么都不像」。
    if share >= _GATE_SHARE:
        return '', _SAY_SHARE
    if _refusal_share(body) >= _REFUSAL_SHARE:
        return '', _SAY_DENIED
    # ⑧ `body` 空时不成立:那时提取器自己给得出原因,不能说「通篇在复读同一段」。
    if body and not body_confirmed(body):
        return '', _SAY_THIN
    return '', ''


def _first_meta(soup, selectors) -> str:
    """按顺序取第一个非空的 meta content。

    一律按纯文本处理(`oneline(..., 'text')`):属性值已经解码过,再过一遍 HTML 解析会把
    标题里的 `<T>`、`<Button>` 当标签吃掉。"""
    for sel in selectors:
        el = soup.select_one(sel)
        value = oneline(str(el.get('content') or ''), 'text') if el else ''
        if value:
            return value
    return ''


def _ld_json(soup) -> dict:
    """JSON-LD 里的那一篇文章,拿不到就空 dict。

    一个异常都不许漏出去:形状由对方决定,而它只补作者和时间,不能带掉整条收录。
    """
    for tag in soup.select('script[type="application/ld+json"]')[:8]:
        try:
            data = json.loads(tag.string or tag.get_text() or '{}')
        except (ValueError, TypeError, RecursionError):
            continue
        pool = data if isinstance(data, list) else [data]
        if isinstance(data, dict) and isinstance(data.get('@graph'), list):
            pool = data['@graph']
        for node in pool:
            if not isinstance(node, dict):
                continue
            kind = node.get('@type') or ''
            kinds = kind if isinstance(kind, list) else [kind]
            if any(str(k).endswith(('Article', 'BlogPosting', 'NewsArticle', 'Report'))
                   for k in kinds):
                return node
    return {}


def _ld_author(node: dict) -> str:
    author = node.get('author') or node.get('creator') or ''
    if isinstance(author, list):
        author = author[0] if author else ''
    if isinstance(author, dict):
        author = author.get('name') or ''
    return oneline(str(author), 'text') if isinstance(author, str) else ''


def _real_clock(day: str, clock: str | None) -> bool:
    """`2026-10-15` / `18:02` 这两截是不是真存在的日期和时刻。"""
    try:
        datetime.strptime(f'{day} {clock}' if clock else day,
                          '%Y-%m-%d %H:%M' if clock else '%Y-%m-%d')
    except ValueError:
        return False
    return True


def as_published(value: str) -> str:
    """任意写法的时间串 → `YYYY-MM-DD HH:MM`(按项目时区;缺时分只给日期)。

    只认 ISO 那一截,不猜自然语言写法:认不出就留空 —— 假的发布时间会进日报的时间窗口。
    带时区的换算到 Asia/Shanghai;不带时区的按项目时区补齐,不按宿主机。
    """
    m = _ISO.search(value or '')
    if not m or not _real_clock(m.group(1), m.group(2)):
        # 形状对不等于是个日期(`2026-99-99`、`10:77` 过得了正则):留空,不放假时刻进排序和日报窗口。
        return ''
    if not m.group(2):
        return m.group(1)                # 只有日期:没有时刻可言,也就没有时区问题
    try:
        dt = datetime.fromisoformat((value or '').strip().replace('Z', '+00:00'))
    except ValueError:
        # 正则认得出、`fromisoformat` 认不出:时区未知,按不带时区办,原样留日期和时分。
        return f'{m.group(1)} {m.group(2)}'
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI)
    try:
        return dt.astimezone(SHANGHAI).strftime('%Y-%m-%d %H:%M')
    except (OverflowError, OSError, ValueError):
        # 日期合法但换算溢出(`9999-12-31T23:30:00Z`):留空,别让补充字段带掉整条收录。
        return ''


def page_meta(html: str, final_url: str) -> dict:
    """标题 / 作者 / 发布时间。一个都没有也不算故障 —— 承重的是正文。"""
    soup = BeautifulSoup(html, 'html.parser')
    node = _ld_json(soup)
    title = _first_meta(soup, _TITLE_META)
    if not title and isinstance(node.get('headline'), str):
        title = oneline(node['headline'], 'text')
    if not title and (tag := soup.select_one('title')):
        title = oneline(tag.get_text(' ', strip=True), 'text')
    if not title and (tag := soup.select_one('h1')):
        title = oneline(tag.get_text(' ', strip=True), 'text')
    author = (_first_meta(soup, _AUTHOR_META) or _ld_author(node)
              or _first_meta(soup, _SITE_META))
    when = _first_meta(soup, _TIME_META)
    if not when:
        for key in ('datePublished', 'dateCreated', 'uploadDate'):
            if isinstance(node.get(key), str) and node[key]:
                when = node[key]
                break
    if not when and (tag := soup.select_one('time[datetime]')):
        when = str(tag.get('datetime') or '')
    # 走到这儿还是空的才认「改动时间」(见 `_MODIFIED_META` 那段注释)。
    if not when:
        when = _first_meta(soup, _MODIFIED_META) or (
            node.get('dateModified') if isinstance(node.get('dateModified'), str) else '')
    return {'title': title[:500], 'author': author[:120], 'published': as_published(when)}


class Admission(NamedTuple):
    """`admit` 的结论。四个字段里最多一个非空(`why` 是 `unsure` 的附注)。

    - `body` 非空 = 确认为正文,可以写库(调用方那道 `limit` 已经生效)。
    - `gate` 非空 = 确定关卡:对方拦着,说得出下一步。
    - `unsure` 非空 = 证据不足:一律不写库,补抓那一侧另留待办(`fulltext.held`)。两个来处:
      `verdict` 那几道,和提取器自己确认不了读到的是不是正文(`readable.Reading.doubt`)。
    - `why` = 「读不懂」的那半句(`readable.Reading.why`),只在 `unsure`、`body`
      都空时才有意义。

    判决字段分开而不合成一个「拒绝原因」:两条链路按档落地不同,不许让调用方去匹配话术。
    四字段都空 = 这一页读不懂而且没有判据,调用方按通用文案处理。
    """
    body: str
    gate: str
    unsure: str
    why: str


def admit(final_url: str, html: str, limit: int | None = None, *,
          headers: dict | None = None) -> Admission:
    """这一页能不能被确认为这一篇的正文、写进库里。见 `Admission`。

    两条写库链路共用这一道(`grab._grab_web`、`fulltext.fetch_one`):判据、以及提取和
    关卡的先后顺序都只有这一份,不许在调用方各拼一遍。
    `headers` 要一路传进来,不许在调用方自己判:① 是唯一一道不靠页面文字的判据。
    `None` = 调用方确实没有响应,那时少问一道而不是多放一道。

    顺序不许反:先把提取结果收在手里、让 `verdict` 先答,拦住了就把那段文字丢掉,多长都丢。
    长度上限在这里面生效(`limit`),不许拿到正文之后再截:判据要落在最后真写进库的那一份上。
    `limit=None` = 不截(补抓那一侧原样入库,按 `fulltext.MAX_TRIES` 计次)。
    话术留给调用方(`grab._next_step`、补抓的失败明细):落地不同,准入相同。
    """
    seen = readable.read(html)
    body = seen.text if limit is None else seen.text[:limit]
    gate, unsure = verdict(final_url, html, body, headers=headers)
    if gate or unsure or seen.doubt:
        # 提取器自己确认不了的(`Reading.doubt`)排在这八道后面:关卡说得出下一步,先听它的。
        return Admission('', gate, unsure or ('' if gate else seen.doubt), '')
    return Admission(body, '', '', seen.why)


def title_fallback(soup_title: str, body: str, host: str) -> str:
    """标题一个字都没取到时的回落:正文第一行 → 站点名(口径同 `fetching.parse_feed`,截 100 字)。"""
    if soup_title:
        return soup_title
    first = next((ln.strip() for ln in (body or '').splitlines() if ln.strip()), '')
    return (first[:100] or host)[:500]


def plain_text(html_fragment: str) -> str:
    """给调用方留的口子:块级边界的口径只有 `fetching.plain` 这一份。"""
    return plain(html_fragment)
