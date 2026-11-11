# -*- coding: utf-8 -*-
"""手动收录:给一条链接,把内容抓回来写进知识库。

硬约束见 `docs/decisions/link-grab.md` 第一节,改这块之前先读。

- 它是独立的一类来源 `inbox`(`pollable=False`):crawl 阶段对它空转,抓取发生在用户给出链接
  的那一刻;翻译、导出、索引、提取这后半条链原样复用。
- **抓不到正文一律不入库。** `registry.put_items` 是 `ON CONFLICT(key) DO NOTHING`,空正文
  落了库就再也改不回来。所以这里所有「拿不准」都抛 `GrabError`。
- 两条取法按地址分流(`classify`):X 的单条推文走 FxTwitter 的公开接口(不需要登录态);其他
  网页(含绿泡泡文章)走一次 HTTP + 正文提取(`grab_page`),实际撞上关卡才拒,不绕关卡。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from kb.feeds import grab_page, readable, registry as reg, x_article, x_body
# 「库里那一条」那一族在 grab_store;这几个名字原样再导出,调用方都按 `grab.xxx` 引用。
from kb.feeds.grab_store import (KIND, known, owing,  # noqa: F401
                                 reclaim_export, replace)
from kb.feeds.fetching import FeedError, Gated, body_text, canonical_url, oneline, request

#: 整条收录的墙钟上限。X 那边最多两次接口请求(推文 + 长文),网页那边一次 HTTP;
#: 用户正盯着这颗按钮等,所以比采集那一侧(`SOURCE_SECONDS`)给得紧一些。
GRAB_SECONDS = 40
SHANGHAI = ZoneInfo('Asia/Shanghai')

#: X 的域。判据是「等于其中一个」而不是 `endswith`:后者会把 `notx.com`、`fakex.com`
#: 一起圈进来,然后拿一个陌生站点的地址去问 FxTwitter。
_X_HOSTS = frozenset(('x.com', 'www.x.com', 'twitter.com', 'www.twitter.com',
                      'mobile.twitter.com', 'mobile.x.com'))
#: 推文地址里的 handle 和 id。`x_article._STATUS` 认的是「正文里出现过」,
#: 这一条认的是「整个路径就是它」—— 手动收录拿到的是用户粘的那一条地址本身。
_STATUS_PATH = re.compile(r'^/([A-Za-z0-9_]{1,20})/status/(\d+)/?$')
#: 绿泡泡文章地址:没收下时那半句「下一步」要指向公众号通道(见 `_next_step`)。
_WECHAT_HOSTS = frozenset(('mp.weixin.qq.com', 'weixin.qq.com'))

#: 收件桶的名字。桶 = `inbox` 这一类下的一条订阅,**按站点一个** —— 面板上
#: 那排卡片于是读得出「这个站存了几篇」,而条目列表能按它筛。
_BUCKET_LABELS = {'x.com': 'X / Twitter', 'mp.weixin.qq.com': '绿泡泡公众号'}


class GrabError(ValueError):
    """这条链接没收下来。消息面向用户,**而且必须说清下一步**。"""


def normalize(raw: str) -> str:
    """用户粘进来的那一串 → 规范地址。规范化只有 `canonical_url` 这一份口径
    (`put_items` 的键按 url 算,两处不一致时同一篇内容会变成两条记录)。

    **`social=True` 只给 X 自己的域。** 那一档只看路径、不看域名(给 X 镜像桥接用的);对任意
    地址开着它,`notx.com/alice/status/1` 会在分流之前就被改写成 x.com。这道约束待在调用方,
    不许挪进 `canonical_url`。
    """
    value = (raw or '').strip()
    if not value:
        raise GrabError('请先给一条链接')
    if '://' not in value:
        # 复制过来的地址常常掉了协议头:补 https 再按同一套规则校验。
        value = 'https://' + value.lstrip('/')
    try:
        return canonical_url(value, social=(urlsplit(value).hostname or '').lower() in _X_HOSTS)
    except ValueError as e:
        raise GrabError(f'{e}') from None


def classify(url: str) -> str:
    """这条地址走哪条取法:`'x'`(单条推文)或 `'web'`(其他网页)。

    只有「单条推文」算 X 那一档(账号主页、搜索页该去「大V观点」做订阅)。绿泡泡的文章不在
    这里特判:不许按域名先拒,实际撞上验证页才拒(见 `_gate`);代价是能直接读到的那一篇会在
    收件桶和公众号树下各留一份,见 `link-grab.md`。
    """
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    if host in _X_HOSTS:
        if not _STATUS_PATH.match(parts.path or ''):
            raise GrabError('这是 X 的页面但不是单条推文。想按账号持续收的话，'
                            '去「大V观点」把它加成一条订阅。')
        return 'x'
    return 'web'


def bucket_label(host: str) -> str:
    """站点 → 收件桶的名字。认识的给人话名,其余就用它的域名。

    截到 120 字(`save_subscription` 的名字上限,超了会在正文抓好之后才抛);去重认的是地址。
    """
    host = (host or '').lower().removeprefix('www.')
    if host in _X_HOSTS or host in _BUCKET_LABELS:
        return _BUCKET_LABELS.get('x.com' if host in _X_HOSTS else host, host)
    return (host or '手动收录')[:120]


def bucket(url: str) -> dict:
    """这条地址归哪个收件桶(没有就建一个)。

    桶是启用着的订阅(面板要显示它、`put_items` 要挂在它身上),但不会被轮询(`pollable=False`)。
    `extract=True`:用户亲手挑的内容值得提取(见 `extract-optin.md`)。
    `fulltext=False` 是必须的:那个开关会把条目扣在导出闸门外等补正文,而正文已经在手里了。
    """
    host = (urlsplit(url).hostname or '').lower().removeprefix('www.')
    # IPv6 的 `hostname` 是脱了方括号的,照原样拼回去是个畸形地址,`normalize_url` 会拒掉。
    home = f'https://[{host}]/' if ':' in host else f'https://{host}/'
    for source in reg.subscriptions(KIND):
        if source['url'] == home:
            return source
    try:
        return reg.save_subscription(KIND, {'name': bucket_label(host), 'url': home,
                                            'enabled': True, 'extract': True,
                                            'fulltext': False})
    except ValueError:
        # 两条投递同时撞上同一个新站点:`UNIQUE(kind,url)` 挡住后一个,重查一次拿赢的那一条。
        for source in reg.subscriptions(KIND):
            if source['url'] == home:
                return source
        raise


# ------------------------------------------------------------------ X 的单条推文

def _as_published(stamp) -> str:
    """推文的 epoch 秒 → 项目里 published 的统一写法(Asia/Shanghai,分钟精度)。

    格式必须和 `fetching.parse_feed`、`x_browser._as_published` 逐字一致:日报按 `published`
    做字符串比较筛窗口。宿主机时区不参与。
    """
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
        return ''
    try:
        return datetime.fromtimestamp(float(stamp), SHANGHAI).strftime('%Y-%m-%d %H:%M')
    except (ValueError, OSError, OverflowError):
        return ''


def _media_lines(media) -> str:
    """纯图 / 纯视频推文的正文:媒体地址各占一行,免得这一条变成空正文落库。"""
    return x_body.media_lines(media)


def _quote_line(quote) -> str:
    """被引用的那条推文:一行 `> @谁：说了什么`。形状同 `x_browser._entry` 留的那一行:
    下游(`x_article.lead_text` / `quote_lines`)按 `> ` 前缀分辨哪一段是作者自己写的字。
    """
    if not isinstance(quote, dict):
        return ''
    author = quote.get('author') if isinstance(quote.get('author'), dict) else {}
    who = oneline(str(author.get('screen_name') or author.get('name') or ''), 'text')
    text = oneline(str(quote.get('text') or ''), 'text')[:280]
    if not who and not text:
        return ''
    return f"> 引用 @{who}：{text}" if who else f'> 引用：{text}'


def _tweet_payload(url: str, deadline: float) -> dict:
    """问一次这条推文。错误分档,一档一句话。和 `x_article` 是同一个接口,这里只取推文那
    一半字段;长文那一半照旧交给 `x_article`,它的判据不在这儿重写。
    """
    if not x_article.API:
        raise GrabError('X 的公开接口被关掉了（KB_X_ARTICLE_API 是空的），'
                        '这条推文没法收。')
    m = _STATUS_PATH.match(urlsplit(url).path or '')
    if not m:                            # classify 已经挡过一次,这是构造上的第二道
        raise GrabError('这不是一条推文的地址')
    endpoint = f'{x_article.API}/{m.group(1)}/status/{m.group(2)}'
    try:
        resp = request(endpoint, {'Accept': 'application/json'}, deadline=deadline)
        payload = json.loads(resp.body.decode('utf-8', 'replace'))
    except FeedError as e:
        # 只取分号前那一半:后半截「请检查来源或更换订阅桥接」在这儿是胡话
        # (口径同 `x_article.fetch`)。
        raise GrabError(f'X 的公开接口没答复：{re.split(r"[;；]", str(e))[0].strip()}'
                        '；稍后再试一次') from None
    except (OSError, ValueError, UnicodeError, RecursionError) as e:
        # `RecursionError` 不是 `ValueError`:嵌得太深的回包让 `json.loads` 抛的正是它。
        raise GrabError(f'X 的公开接口回包读不懂：{e}') from None
    if not isinstance(payload, dict) or not isinstance(payload.get('tweet'), dict):
        # 删掉的、仅粉丝可见的、以及 handle 打错的都落在这一档。
        raise GrabError('这条推文读不到：可能已被删除、设为仅关注者可见，'
                        '或者地址里的用户名不对。')
    return payload['tweet']


def _grab_x(url: str, deadline: float) -> dict:
    """一条推文 → 待入库的条目。

    条目形状(标题回落、`[:500]`、`content_kind='post'`)逐字照 `x_browser._entry`:同一条推文
    从采集通道和手动收录两条路进来,库里那行必须长得一样 —— 先到的那份被 `DO NOTHING` 钉死。
    """
    tweet = _tweet_payload(url, deadline)
    author = tweet.get('author') if isinstance(tweet.get('author'), dict) else {}
    name = oneline(str(author.get('name') or author.get('screen_name') or ''), 'text')
    # 文字只收字符串:强转出来的 `"{'text': …}"` 非空,会被当成「这条有正文」落库。
    # 正文按纯文本处理、换行一个都不许压掉(推文的分行就是作者的分段);标题那一头必须是单行。
    raw = str(tweet.get('text')) if isinstance(tweet.get('text'), str) else ''
    text = body_text(raw, 'text').strip()
    context, media = _quote_line(tweet.get('quote')), _media_lines(tweet.get('media'))
    pieces = [part for part in (context, text, media) if part]
    entry = {'url': url, 'title': (oneline(text, 'text') or x_body.placeholder(name))[:500],
             'body': '\n\n'.join(pieces), 'author': name,
             'published': _as_published(tweet.get('created_timestamp')),
             'content_kind': 'post'}
    from kb.feeds.x_post_meta import AuthorText, context_prefix, stamp
    entry = stamp(entry, 'post', context_prefix(entry['body'], context),
                  author_text=AuthorText(text, 'tweet.text'))
    entry = x_body.record(entry, text, prefix=context + '\n\n' if context else '', media=media)
    # 回包里那个结构化的长文信号(`tweet.article`)先收下,不许丢掉再凭展示文本去推断:
    # 长文推文的 `text` 可能只是标题或一句介绍,`needs_article` 那几条间接判据会全被挡住,
    # 残缺正文随后被 `DO NOTHING` 永久钉死。信号挂成已有的 `x_article.HINT`,
    # 「要不要去取长文」仍然只有 `needs_article` 这一份判据。
    raw = tweet.get('article')
    article = raw if isinstance(raw, dict) and raw else None
    # 形状认不出来(非空的非 dict)也算信号:回包在说「有长文」而我们读不懂它,
    # 去问一次接口,问不到就拒。
    if raw:
        entry[x_article.HINT] = url
    # 没有浏览器后路(手动收录不持有 CDP 会话),取不到就抛、什么都不写。
    if x_article.needs_article(entry):
        got, problem = None, ''
        try:
            got = x_article.fetch(url, timeout=max(1.0, deadline - time.monotonic()))
        except x_article.ArticleUnavailable as e:
            problem = f'{e}'
        if got is None and article:
            # 接口那一跳没成,而手里这份回包自己就带着文章内容:用它(`from_payload` 就是
            # `fetch` 的尾段,判据和渲染是同一份)。
            try:
                got = x_article.from_payload(article)
            except x_article.ArticleUnavailable as e:
                problem = problem or f'{e}'
        if got:
            entry = x_article.merge(entry, got)
        elif raw:
            # 确认是长文、正文又没拿到:一个字都不许写(落库之后再投也换不回真正文)。
            raise GrabError('这条推文是一篇长文，正文这次没取到：'
                            f'{problem or "接口没给出正文"}；稍后再点一次')
        elif problem:
            raise GrabError(f'这条推文是一篇长文，正文这次没取到：{problem}；'
                            '稍后再点一次')
    # 信号键不进 `feed_items`:`put_items` 把整份条目哈希成 `content_hash`,多一个键会让
    # 同一条推文从两条路进来算出两个哈希(剥离口径同 `fill`)。
    entry = x_article._strip_hint(entry)
    if not entry['body']:
        # 接口说没有长文,推文自己又一个字一张图都没有:不许入库(永久空正文)。
        raise GrabError('这条推文没有可保存的文字或图片')
    return entry


# ---------------------------------------------------------------------- 其他网页

def _next_step(final_url: str) -> str:
    """没收下之后那半句「下一步」。按站点分,只有这一份口径:判据是实际响应,
    域名只决定这半句话怎么说(绿泡泡指向它自己的通道)。
    """
    host = (urlsplit(final_url).hostname or '').lower()
    if host in _WECHAT_HOSTS:
        return ('绿泡泡的文章走「公众号」那一类：在绿泡泡里打开一次，'
                '它就进了本机数据库，同步公众号时会收进来。')
    return '在浏览器里打开它、把正文复制出来，或者换一个可直接访问的地址。'


def _gate(reason: str, final_url: str = '') -> GrabError:
    """没收下那一句:为什么没收下(判据给的那半句)+ 下一步。确定关卡和证据不足两档
    共用它:用户能做的事一样(两档落地不同的是补抓那一侧,见 `fulltext.held`)。
    """
    return GrabError(f'{reason}，所以正文抓不到。{_next_step(final_url)}')


def _grab_web(url: str, deadline: float) -> dict:
    """一个网页 → 待入库的条目。正文口径只有 `readable` 那一份。

    「提取成功」证明不了「拿到了那篇文章」(验证页也提取得出一段够长的文字,落库后永久改不回):
    准入排在所有出路的前面,成功和失败共用 `grab_page.admit` 这一个调用点,这一次响应的
    状态码和响应头一并交进去。「先提取、后问关卡」的顺序也在 `admit` 里,和订阅正文补抓共用。
    """
    from kb.feeds.markdown_source import accept, entry, fetch, from_response
    # 专用原文抓取和通用抓取共用同一道错误转换:`fetch` 把普通失败吞成 `None`,但 `Gated`
    # 会原样抛出来,必须落在这个 try 里,否则它逃出 `grab()` 变成 500。
    try:
        if markdown := fetch(url, transport=request, deadline=deadline):
            return entry(url, markdown)
        resp = request(url, accept(grab_page.HEADERS), deadline=deadline)
    except Gated as e:
        # 只给关卡这一档配「在浏览器里打开」那句下一步(同一个 `_gate`);限流、连不上、
        # 4xx 该说的是「稍后重试」或者「换个地址」。
        raise _gate(re.split(r'[;；]', str(e))[0].strip(), url) from None
    except FeedError as e:
        raise GrabError(f'{re.split(r"[;；]", str(e))[0].strip()}') from None
    if markdown := from_response(resp):
        return entry(url, markdown)
    if problem := readable.html_problem(resp.body, dict(resp.headers)):
        # 「这后面压根不是网页」要认出来:PDF 解码出来的乱码在提取器眼里就是够长的正文。
        raise GrabError(f'{problem}')
    html = readable.decode(resp.body, dict(resp.headers))
    final = resp.url or url
    # 截断交给 `admit`,不许在这之后再截:判据要落在真写进库的那一份上。
    seen = grab_page.admit(final, html, limit=grab_page.MAX_CHARS,
                           headers=dict(resp.headers))
    if seen.gate or seen.unsure:
        # 两档都在这里一次拦掉,排在「拿 body 做任何事」之前;哪一档由 `admit` 判。
        raise _gate(seen.gate or seen.unsure, final)
    body, why = seen.body, seen.why
    if not body:
        # 读不到正文这一档也要带上下一步(同一个 `_next_step`);`why` 只当补充附在后面。
        raise GrabError(f'这一页没找到正文{f"（{why}）" if why else ""}。{_next_step(final)}')
    meta = grab_page.page_meta(html, final)
    host = (urlsplit(final).hostname or '').lower().removeprefix('www.')
    return {'url': url, 'title': grab_page.title_fallback(meta['title'], body, host),
            'body': body, 'author': meta['author'] or host,
            'published': meta['published'], 'content_kind': 'content'}


def from_page(url: str, title: str, body: str) -> dict:
    """人正在浏览器里看着的那一页 → 待入库的条目。只组装,不写库(写库是 `save`)。

    内容来自人打开着的标签,断言「这一页就是那篇文章」的是人自己:`body_provenance` 记
    `browser_grab` 而不是 `web`,两种来历在库里必须分得出来。准入只剩长度那两道(下不足
    `body_confirmed`、上超 `MAX_CHARS`,口径同 `browser_capture._admit_body`);关卡那几道
    在这条路上没有意义。

    **超上限一律拒,不许截了之后接着存**:这一段是人指着那一页交过来的,截一刀库里那条就
    不是他指的那一页了,而且正文不可恢复(`_grab_web` 可以截,那一段是我们自己抓的)。

    X 不接:单条推文有自己的取法(`_grab_x`),从这里进来会留下一条形状不对的推文。
    """
    url = normalize(url)
    if classify(url) == 'x':
        raise GrabError('X 的单条推文不走这条路，点「收录这条链接」即可。')
    body = body.replace('\r\n', '\n').replace('\r', '\n').strip()
    if not grab_page.body_confirmed(body):
        raise GrabError(f'这一页读到的内容不足 {readable.MIN_CHARS} 个不重复字符，'
                        f'看着不像一篇完整正文。请先在文章里选好全文，再读一次。')
    if len(body) > grab_page.MAX_CHARS:
        # 只拒不截(理由见 docstring);数字说出来,他才知道该选掉多少。
        raise GrabError(f'这一页读到 {len(body)} 个字符，超过单条 '
                        f'{grab_page.MAX_CHARS} 字符的上限。请在文章里选中要收录的'
                        f'那一部分，再读一次 —— 截断之后存进去的就不是你核对过的那一份了。')
    host = (urlsplit(url).hostname or '').lower().removeprefix('www.')
    return {'url': url, 'title': grab_page.title_fallback(title.strip(), body, host),
            'body': body, 'author': host, 'published': '',
            # `confirmed=False`:这份正文没有人逐字看过(人选的是这一页,正文是提取器读的)。
            # 只有「手动粘贴」那条路记 True。
            'content_kind': 'content', 'body_provenance': json.dumps(
                dict(method='browser_grab', page_url=url, page_title=title.strip(),
                     captured_at=reg.now(), confirmed=False), ensure_ascii=False)}


# -------------------------------------------------------------------------- 入口

def grab(url: str, *, deadline: float | None = None) -> dict:
    """抓一条链接的内容。只抓,不写库(写库是 `save`)。

    分两步:抓取可能慢、可能失败,写库要么全成要么没动;中间还能回答「已经在库里了」(`known`)。
    """
    url = normalize(url)
    deadline = deadline if deadline is not None else time.monotonic() + GRAB_SECONDS
    return (_grab_x if classify(url) == 'x' else _grab_web)(url, deadline)


def save(entry: dict) -> dict:
    """把抓好的条目写进 `inbox`。返回 `{'added', 'source', 'item'}`。

    `added=0` 不是失败:再投一次时 `DO NOTHING` 挡住它,调用方据此说「这条已经收过了」。
    """
    if not (entry.get('url') and entry.get('body')):
        # 构造上的最后一道:空正文永久改不回来,所以绝不让它走到 INSERT。
        raise GrabError('没有可保存的正文')
    source = bucket(entry['url'])
    added = reg.put_items(source, [entry])
    if not added:
        from kb.feeds.exclusion import item_key
        with reg.db() as conn:
            excluded = conn.execute('SELECT 1 FROM feed_item_exclusions WHERE key=?',
                                    (item_key(KIND, entry['url']),)).fetchone()
        if excluded:
            raise GrabError('这一条已设为「不再抓取」，没有重新收录')
    return {'added': added, 'source': source, 'item': entry}
