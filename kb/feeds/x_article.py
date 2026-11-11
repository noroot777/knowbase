# -*- coding: utf-8 -*-
"""X 长文(Article)的正文补全:时间线上只有一张卡片,正文得单独取一次。

硬约束见 `docs/decisions/x-article.md` 第一节,改这块之前先读。

- 长文推文本身一个字都没有(`text` 只是一条指向 `x.com/i/article/<id>` 的 t.co 链接)。主路是
  FxTwitter 的公开接口(`tweet.article.content` 按 Draft.js 的块结构给出整篇):不要登录、只认
  推文 URL、不开浏览器。它是第三方服务,所以有后路(`browser_fetch`):`browser` / `attach`
  两条通道手里有一个已经登录的浏览器;`feedgrab` 没有,补不到就不入库。
- 两个开关各管一条路:`KB_X_ARTICLE_API` 设成空串关掉接口(手里有浏览器就只走后路),
  `KB_X_ARTICLE_BROWSER` 设成 '0' 关掉后路。
- **取不到的那一条要退出这一轮,而且不推进水位**(`fill` 的 note 并进 `incomplete`):
  `put_items` 是 `ON CONFLICT(key) DO NOTHING`,空正文一旦落库就再也不会被更新。唯一的例外是
  接口明确答复「这条推文没有长文」:那是确定的结论,原样入库(`kb/extract.py` 的 `body_gap`)。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from kb.feeds.fetching import FeedError, request
# 地址识别与正文清理在 `x_article_links`;这里原样再导出,外部照旧按 `x_article.xxx` 取。
from kb.feeds.x_article_links import (  # noqa: F401  (re-export)
    HINT, _ARTICLE_LINK, _ARTICLE_PATH, _BARE_HEAD, _drop, _first, _nested,
    _OUTER_START, _SEPARATORS, _strip_hint, _TCO, _URL_CHARS, _URL_HOST,
    _URL_RUN, _URL_TAIL, article_page, lead_text, needs_article, quote_lines)
from kb.feeds import x_body, x_cooldown
from kb.feeds.x_cdp import CdpError, XBudgetExceeded
from kb.feeds.x_post_meta import stamp

# 读文章页的那段脚本住在采集扩展目录里,这里原样读进来:人工补长文要在扩展里跑同一段,而扩展
# 只拿得到它自己目录下的文件 —— 两边各抄一份就有两份口径(见 `docs/decisions/x-article.md`)。
READ_JS_FILE = Path(__file__).resolve().parents[1] / 'static/browser-extension/knowbase-capture/x_article_read.js'
_READ_JS = READ_JS_FILE.read_text(encoding='utf-8')

# 接口地址。设成空串 = 整个关掉这一步(不发请求、不拦任何条目)。
API = os.environ.get('KB_X_ARTICLE_API', 'https://api.fxtwitter.com').rstrip('/')
# 单次请求的墙钟上限。
TIMEOUT = float(os.environ.get('KB_X_ARTICLE_TIMEOUT', '20'))
# 连着几次请求失败就不再试了:接口整个挂掉时,每条各等满 TIMEOUT 会把整轮采集拖垮。
# 失败的那些照旧算没读完。
_GIVE_UP_AFTER = 3
# 正文最多留多长。比这再长的多半不是一篇要读的文章(见过的最长真实样本约 3 万字符)。
MAX_CHARS = 60000

# 推文 URL 里的 handle 和 id。
_STATUS = re.compile(r'(?:x|twitter)\.com/([A-Za-z0-9_]{1,20})/status/(\d+)')

# Draft.js 的块类型 → markdown 前缀。认不出的块按普通段落走。
_PREFIX = {
    'header-one': '# ', 'header-two': '## ', 'header-three': '### ',
    'header-four': '#### ', 'header-five': '##### ', 'header-six': '###### ',
    'unordered-list-item': '- ', 'ordered-list-item': '1. ', 'blockquote': '> ',
}


# ---- 回包的结构判定与块级零件 ----
# 这一族回答同一个问题:第三方回包在这个位置给的东西合不合格。判据是「这一处是正文,还是装饰」:
# - 可选(图片地址、entityMap 的行、media 表的行)认不出来就地降级:那张图、那一块跳过,整篇照旧
#   补得到(`_rows` / `_media_urls` / `_entity_image` / `_entities`);
# - 必需(正文块本身、块里的文字和类型)认不出来一律抛 `ArticleUnavailable`(`_must_block` /
#   `_must_text`):丢掉它们之后剩下的块会拼出一段非空的残缺正文,而 `put_items` 是
#   `ON CONFLICT DO NOTHING`,落了库就纠不回来。
# 抛出去只是扣留:手里有浏览器的通道接着走后路,没有就本轮不入库、水位留在原处、下一轮重试。

class ArticleUnavailable(RuntimeError):
    """没问到。message 是成品文案。和「它没有长文」是两回事 —— 后者返回 None。"""


def _rows(value) -> list:
    """上游给的「一串东西」。非列表一律当空。

    `for x in <标量>` 抛的 `TypeError` 会漏出账号隔离(那几层只认 `ArticleUnavailable` /
    `XBrowserError` / `CdpError`),后面的账号一个都不同步。
    """
    return value if isinstance(value, list) else []


def _media_urls(article: dict) -> dict[str, str]:
    """`media_id` → 图片地址。文章里的图是按 id 引用的,地址在另一张表里。

    每一层都明确判类型,不靠 `or {}` 兜底(它只对假值生效,挡不住非空的错类型)。
    认不出的那一条跳过。
    """
    out = {}
    for media in _rows(article.get('media_entities')):
        if not isinstance(media, dict):
            continue
        info = media.get('media_info')
        if not isinstance(info, dict):
            continue
        raw = info.get('original_img_url')
        url = raw.strip() if isinstance(raw, str) else ''
        if url and (mid := str(media.get('media_id') or '')):
            out[mid] = url
    return out


def _entity_image(block: dict, entities: dict, media: dict) -> str:
    """atomic 块指向的那张图。认不出来就返回空串(这一块整个跳过)。

    三层嵌套各判一次类型,理由同 `_media_urls`。
    """
    ranges = _rows(block.get('entityRanges'))
    if not ranges or not isinstance(ranges[0], dict):
        return ''
    value = entities.get(str(ranges[0].get('key')))
    if not isinstance(value, dict) or value.get('type') != 'MEDIA':
        return ''
    data = value.get('data')
    if not isinstance(data, dict):
        return ''
    for item in _rows(data.get('mediaItems')):
        if not isinstance(item, dict):
            continue
        if url := media.get(str(item.get('mediaId') or '')):
            return url
    return ''


def _entities(content: dict) -> dict:
    """`entityMap`。上游给的是列表 `[{key, value}, …]` 而不是字典,而块里的
    `entityRanges[].key` 是数字,所以键一律按字符串比。"""
    raw = content.get('entityMap')
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items()}
    out = {}
    for row in _rows(raw):
        if isinstance(row, dict) and 'key' in row:
            out[str(row['key'])] = row.get('value')
    return out


def _must_text(block: dict, field: str) -> str:
    """块的必需文字字段。缺失或 null 当空串,其余非字符串一律抛。

    不许 `str()` 强转:`{'text': '原文'}` 强转出来是非空字符串,会被当成正文永久落库
    (`put_items` 是 `DO NOTHING`,空正文回填也不选它)。强转不抛异常,`fetch` 的兜底
    接不住,所以这一道自己承重。只对必需的块结构这么严(可选数据见 `_media_urls`)。
    """
    value = block.get(field)
    if value is None:
        return ''
    if isinstance(value, str):
        return value
    raise ArticleUnavailable(
        f'长文接口给的块 {field} 不是文字:{type(value).__name__}')


def _must_block(row) -> dict | None:
    """正文块列表的成员。空值当「这里没东西」跳过,非空的错类型一律抛。

    和 `_must_text` 是同一条口径的两半。整个成员不符合格式时不许 `continue`:剩下的
    正常块照样拼出一段非空正文,这篇文章就永久少一段(是「残缺」不是「空」,`fetch`
    那道「正文为空就抛」接不住)。
    空值(`None` / `''` / `0` / `[]` / `False`)跳过:它们携带不了内容线索,真的空块是 `{}`。
    """
    if isinstance(row, dict):
        return row
    if row:
        raise ArticleUnavailable(
            f'长文接口给的正文块不是对象:{type(row).__name__}')
    return None


def _code_body(lines: list[str]) -> str:
    """把攒起来的代码行拼成围栏内容。行内容一律原样,一个字节都不改。

    行尾空白可能正是数据(多行字符串、定宽文本),不许逐行 `rstrip`。只在整组边界削
    完全空的行:纯空格的行和代码中间的空行都原样留着。
    """
    rows = '\n'.join(lines).split('\n')
    a, b = 0, len(rows)
    while a < b and not rows[a]:
        a += 1
    while b > a and not rows[b - 1]:
        b -= 1
    body = '\n'.join(rows[a:b])
    return body if body.strip() else ''


def _fence(code: str) -> str:
    """把一段代码包成 markdown 代码围栏(只有围栏能原样留住换行和缩进)。

    围栏长度避开代码里已有的反引号串,否则内容里一行 ``` 就把围栏提前收尾。
    """
    n = max([3] + [len(t) + 1 for t in re.findall(r'`{3,}', code)])
    bar = '`' * n
    return f'{bar}\n{code}\n{bar}'


def render(article: dict) -> str:
    """文章 JSON → markdown 正文。

    只按块级结构转,不动块内偏移(粗体、行内链接不展开):那些偏移是 UTF-16 码元下标,
    Python 按码点索引,正文里有一个 emoji 就全部错位。标题不写进正文(`sync.export` 会写)。

    正文块只收合格结构,认不出来一律抛 `ArticleUnavailable`(`_must_block` / `_must_text`):
    丢掉坏块之后剩下的会拼出一段非空正文,那是拿残缺内容报成功。可选的(图片地址)只跳过。
    """
    content = article.get('content')
    if not isinstance(content, dict):
        return ''
    entities, media = _entities(content), _media_urls(article)
    out: list[str] = []
    code: list[str] = []

    def flush() -> None:
        if body := _code_body(code):
            out.append(_fence(body))
        code.clear()

    for row in _rows(content.get('blocks')):
        block = _must_block(row)
        if block is None:
            continue
        kind = _must_text(block, 'type') or 'unstyled'
        if kind == 'atomic':
            flush()
            if url := _entity_image(block, entities, media):
                out.append(f'![]({url})')
            continue
        text = _must_text(block, 'text').replace('\x00', '')
        if kind == 'code-block':
            # Draft.js 的代码块是一行一个块,攒起来合并成一个围栏。每一行原样攒着(行首缩进
            # 和行尾空白都是内容,见 `_code_body`);占位空块只在整组边界处理。
            code.append(text)
            continue
        flush()
        if stripped := text.strip():
            out.append(_PREFIX.get(kind, '') + stripped)
    flush()
    return '\n\n'.join(out)[:MAX_CHARS].strip()


def from_payload(article: dict) -> dict:
    """回包里自带的那一篇长文 → `{'title','body'}`。取不到正文一律抛。

    `fetch` 和手动收录(`kb.feeds.grab._grab_x`)共用这一份判据:各写一份的话「只给了标题
    算不算补到了」会漂,漂错的那一边放行一条空正文落库。
    """
    try:
        body = render(article)
    except (AttributeError, TypeError, KeyError, IndexError, ValueError) as e:
        # 兜底(承重的是各层的类型检查和 `_must_text`):回包来自第三方,异常漏出 `fill`
        # 会带掉后面所有账号;归到这儿只是这一条扣留。只圈这几类数据形状异常,不许写成
        # `except Exception`(会把浏览器会话中断这类该往上报的故障吃掉)。
        raise ArticleUnavailable(
            f'长文接口的回包解析不了:{type(e).__name__}: {e}') from None
    raw_title = article.get('title')
    title = raw_title.strip() if isinstance(raw_title, str) else ''
    # 只有标题不算补到了(回包被截断、`content.blocks` 为空、或者真是一篇空文章都归这儿):
    # 空正文落库后改不回来,抛出去才有后路和下一轮重试。
    # 不许退回「标题正文同时为空才算」。
    if not body:
        raise ArticleUnavailable(
            f'长文接口只给了标题「{title[:40]}」、没有正文' if title
            else '长文接口给了一篇空文章')
    return {'title': title, 'body': body}


def fetch(url: str, *, timeout: float = 0.0) -> dict | None:
    """问一次这条推文的长文。返回 {'title','body'};它没有长文时返回 None。

    两个返回值必须分得开:None 是确定的结论(纯图推文就是这样),调用方按它原样入库;
    问不到则抛 `ArticleUnavailable`,调用方据此不推进水位。
    """
    if not API:
        return None
    m = _STATUS.search(url or '')
    if not m:
        return None
    endpoint = f'{API}/{m.group(1)}/status/{m.group(2)}'
    deadline = time.monotonic() + (timeout or TIMEOUT)
    try:
        resp = request(endpoint, {'Accept': 'application/json'}, deadline=deadline)
        payload = json.loads(resp.body.decode('utf-8', 'replace'))
    except FeedError as e:
        # 只取分号前那一半:`fetching` 的后半截「请检查来源…」是订阅采集的文案,在这儿是胡话。
        raise ArticleUnavailable(
            f'长文接口没答复:{re.split(r"[;；]", str(e))[0].strip()}') from None
    except (OSError, ValueError, UnicodeError, RecursionError) as e:
        # `RecursionError` 不是 `ValueError`:嵌得太深的回包让 `json.loads` 抛的正是它,
        # 漏过去会把整批采集带掉。
        raise ArticleUnavailable(f'长文接口的回包读不懂:{e}') from None
    if not isinstance(payload, dict) or not isinstance(payload.get('tweet'), dict):
        raise ArticleUnavailable('长文接口的回包里没有推文')
    article = payload['tweet'].get('article')
    if not isinstance(article, dict) or not article:
        # 缺失、null、空对象都是在说「这条推文没有长文」—— 确定的结论,返回 None。
        # 非空的错误类型不是:把它当成「确定没有」会放行一条空正文落库、后路也不触发。
        # 判不准一律抛(同 `browser_fetch`),代价顶多是重叠重抓一次。
        if article:
            raise ArticleUnavailable(
                f'长文接口给的 article 不是对象:{type(article).__name__}')
        return None                       # 确定的结论:这条推文没有长文
    return from_payload(article)


# ----------------------------------------------------------------- 后路:登录态浏览器

# 后路:接口不可用时,在一个已经登录的浏览器里直接把文章页读出来(只有 `browser` /
# `attach` 两条通道手里有浏览器)。设成 '0' 关掉。
BROWSER_FALLBACK = os.environ.get('KB_X_ARTICLE_BROWSER', '1') != '0'
# 文章页等多久。X 的长文是异步渲染的,首屏通常 2~5 秒。
PAGE_WAIT = float(os.environ.get('KB_X_ARTICLE_PAGE_WAIT', '15'))
_PAGE_POLL = 0.8

# 浏览器此刻停在哪一篇。`/<handle>/article/<id>` 与 `/<handle>/status/<id>` 都带着推文 id;
# 只比 id,不比 handle(handle 大小写不敏感、改名之后旧地址照样跳得到)。
_SPOT = re.compile(r'/(article|status)/(\d+)')


def _spot(path: str) -> tuple[str, str]:
    """一个路径(或地址)落在哪一篇上。返回 (`article`/`status`, 推文 id)。

    认不出来返回 `('', '')`(首页、登录墙、`about:blank`),调用方按「没打开」办。
    """
    m = _SPOT.search(path or '')
    return (m.group(1), m.group(2)) if m else ('', '')


#: `read_snapshot` 的第三种答复:这一页还没渲染出正文,调用方自己决定再等还是认输。
NOT_YET = object()


def read_snapshot(snap, want: str):
    """读页脚本(`_READ_JS`)交回的一份快照 → 这一篇的长文(`want` 是那条推文的 id)。
    `browser_fetch` 和人工补长文(`kb.feeds.x_article_capture.save`)共用这一份判据。

    返回 `{'title','body'}` = 读到了;`None` = 确定这条推文没有长文(X 把这一页弹回了推文页);
    `NOT_YET` = 还没渲染出来。身份对不上、回包读不懂一律抛 `ArticleUnavailable`。
    """
    if not isinstance(snap, dict):
        raise ArticleUnavailable('长文页面的回包读不懂')
    seen = _spot(str(snap.get('path') or ''))
    # 承重那一道:这一页是不是我们要的那一篇。导航没生效时页面停在上一篇文章上,正文非空,
    # 不核对身份就会把上一篇的标题和正文写进这一条,而且再同步也纠不回来。
    # 只比数字 id(见 `_spot`)。认不出 id 的路径不在这里拦:那是「没打开」,下面答 `NOT_YET`。
    if seen[1] and seen[1] != want:
        raise ArticleUnavailable(
            f'浏览器没跳到这一篇,还停在 /{seen[0]}/{seen[1]} 上')
    if snap.get('back') and seen[1] == want:
        return None               # X 自己弹回推文页:这条确实没有长文
    # 正文只在「确实停在这一篇的文章页上」时才收(JS 那边的 `at` 答形状,这里答身份)。
    if seen == ('article', want):
        # `_rows`:非列表一律当空(= 还没渲染出正文,答 `NOT_YET`),不许漏出 `TypeError`。
        # 列表里的非文字成员不许丢掉(同 `_must_block`):丢掉后剩下的照样拼出非空正文,
        # 残缺的那一份落库后补不回来。空值跳过。
        blocks = []
        for row in _rows(snap.get('blocks')):
            if isinstance(row, str):
                if row.strip():
                    blocks.append(row)
            elif row:
                raise ArticleUnavailable(
                    f'文章页读出来的正文块不是文字:{type(row).__name__}')
        if blocks:
            body = '\n\n'.join(blocks)[:MAX_CHARS].strip()
            seen_title = snap.get('title')
            title = seen_title.strip() if isinstance(seen_title, str) else ''
            return {'title': title, 'body': body}
    return NOT_YET


def browser_fetch(session, url: str, *, wait: float | None = None,
                  deadline: float | None = None) -> dict | None:
    """后路:在 `session` 那个已经登录的浏览器里读这篇长文。

    返回值和 `fetch` 同义。**判不准一律抛,不许返回 None**:把「有长文」说成「没有」会让
    空正文永久落库,反过来只是下一轮重叠重抓一次。只有 X 把我们弹回这一条推文自己的推文页
    才算「没有」;登录墙、空壳、渲染超时、CDP 报错、没跳过去全部抛。

    `wait` 是这一页最多等多久(默认 `PAGE_WAIT`),`deadline` 是整轮预取的绝对截止时刻,取先到的。
    """
    page = article_page(url)
    if not page:
        return None
    want = _spot(page)[1]
    limit = time.monotonic() + (PAGE_WAIT if wait is None else wait)
    if deadline is not None:
        limit = min(limit, deadline)
    try:
        nav = session.goto(page)
    except XBudgetExceeded:
        raise
    except CdpError as e:
        raise ArticleUnavailable(f'长文页面打不开:{e}') from None
    # 早一道:导航明确失败时(回包带 `errorText`,页面停在原处)当场说出原因,不等满上限。
    # 承重的是 `read_snapshot` 里那道身份核对 —— 不交回导航结果的会话下这一道不生效。
    broke = str((nav or {}).get('errorText') or '') if isinstance(nav, dict) else ''
    if broke:
        raise ArticleUnavailable(f'长文页面没打开({broke})')
    while True:
        try:
            snap = json.loads(session.eval(_READ_JS))
        except XBudgetExceeded:
            raise
        except CdpError as e:
            raise ArticleUnavailable(f'长文页面读不动:{e}') from None
        except (ValueError, TypeError, UnicodeError) as e:
            raise ArticleUnavailable(f'长文页面的回包读不懂:{e}') from None
        got = read_snapshot(snap, want)
        if got is not NOT_YET:
            return got
        if time.monotonic() > limit:
            raise ArticleUnavailable(
                '长文页面没渲染出正文' if snap.get('at')
                else '长文页面没打开(多半是这个浏览器没登录 X)')
        time.sleep(_PAGE_POLL)


def _over(deadline: float | None, should_stop=None) -> str:
    """还能不能再为一条长文发请求。返回拦下的原因,空串 = 可以继续。

    这一步跑在账号的时间线读完之后,外面两道预算闸都够不着它,而 `_GIVE_UP_AFTER` 只数
    连续失败、限不住「大量慢但成功」的请求。所以每一条新请求之前都要问这一句。
    """
    if should_stop and should_stop():
        return '已按停止请求中断'
    if deadline is not None and time.monotonic() > deadline:
        return '本轮时间预算用完'
    return ''


def _slice(deadline: float | None, cap: float) -> float:
    """这一次请求最多还能花多久。没有整轮预算时就是 `cap`。下界只是防浮点边界。"""
    if deadline is None:
        return cap
    return min(cap, max(0.01, deadline - time.monotonic()))


def _one(entry: dict, session, *, deadline: float | None = None,
         should_stop=None) -> dict | None:
    """一条推文的长文:先问接口,接口不可用就走浏览器后路。两条路的「没有长文」都是确定
    结论(返回 None,接口答了就不再走后路),两条路都问不到才抛 `ArticleUnavailable`。
    """
    if API:
        try:
            return fetch(entry['url'], timeout=_slice(deadline, TIMEOUT))
        except ArticleUnavailable:
            if session is None or not BROWSER_FALLBACK:
                raise
            # 切到浏览器之前再问一次预算和停止:开一张标签页是这一步最贵的动作。
            if _over(deadline, should_stop):
                raise
            # 刚撞上启动限流也不开新页:调度层的冷却只拦在换下一个账号之前,拦不住同一个
            # 账号里的这些导航(见 `x_cooldown.cooling`)。
            if why := x_cooldown.cooling(session):
                raise ArticleUnavailable(why) from None
        return browser_fetch(session, entry['url'], deadline=deadline)
    # 接口被整个关掉(`KB_X_ARTICLE_API=''`):手里有浏览器就只走后路,没有就什么都不做。
    if session is None or not BROWSER_FALLBACK:
        return None
    if why := x_cooldown.cooling(session):
        raise ArticleUnavailable(why)
    return browser_fetch(session, entry['url'], deadline=deadline)


def merge(entry: dict, got: dict) -> dict:
    """把取到的长文并进这一条推文。口径只有这一份,`fill` 和手动收录(`kb.feeds.grab`)都过它:
    同一篇长文从两条路进来必须长出同一种正文,先到的那份被 `DO NOTHING` 钉死。

    三段按原顺序:转推上下文(`> …`,不能漏,见 `quote_lines`)→ 推文里的介绍(`lead_text`,
    顺手去掉那条指向长文的裸链接)→ 文章正文。
    """
    from kb.feeds.x_post import HINT as POST_HINT

    src = entry.get('body') or ''
    parts = (quote_lines(src), lead_text(src), got['body'])
    complete = {**entry, 'title': (got['title'] or entry.get('title') or '')[:500],
                'body': '\n\n'.join(p for p in parts if p)}
    complete.pop(POST_HINT, None)
    complete = x_body.record(complete, '\n\n'.join(part for part in parts[1:] if part),
                             prefix=f'{parts[0]}\n\n' if parts[0] else '')
    return stamp(complete, 'article', '')


def fill(entries: list[dict], *, session=None,
         deadline: float | None = None, should_stop=None) -> tuple[list[dict], str]:
    """把这一批里的长文正文补上。返回 (留下的条目, 没补全的原因)。

    原因非空 = 这一轮没补全:调用方把它并进 `incomplete`,水位留在原处;补不到的本轮不入库。
    `session` 是一个还活着的 CDP 会话(后路用),None = 只有接口这一条路。`deadline` 和
    `should_stop` 在每一条新请求之前各问一次(见 `_over`),不传 = 没有上限。
    """
    if not API and (session is None or not BROWSER_FALLBACK):
        return [_strip_hint(e) for e in entries], ''
    kept, missed, fails, halt = [], 0, 0, ''
    for entry in entries:
        want = needs_article(entry)
        # 每一条之前都重新问一次:停止请求和预算都可能在这一批跑到一半时才成立。
        if want and not halt:
            halt = _over(deadline, should_stop)
        if not want or halt or fails >= _GIVE_UP_AFTER:
            if want:
                missed += 1          # 该补而没补:扣留,下一轮重试
                continue
            kept.append(_strip_hint(entry))
            continue
        try:
            got = _one(entry, session, deadline=deadline, should_stop=should_stop)
            fails = 0
        except ArticleUnavailable:
            fails += 1
            missed += 1
            continue
        if got:
            entry = merge(entry, got)
        kept.append(_strip_hint(entry))
    note = ''
    if missed:
        note = f'有 {missed} 条推文的长文正文没取到,留到下次同步再试'
        if halt:
            note = f'{note}({halt})'
    return kept, note
