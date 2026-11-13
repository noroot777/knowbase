# -*- coding: utf-8 -*-
"""网页正文提取:把一个完整的 HTML 页面收窄成「文章正文那一块」的纯文本。

只在 `kb.feeds.fulltext` 那条路上用;硬约束见 `docs/decisions/fulltext.md`。输出是纯文本,
块级边界的口径由 `fetching.plain` 定死,所以刻意不装 readability/trafilatura。

提取不出来不是故障,是「这一页读不懂」:调用方保留 feed 原本那份壳。宁可少补一篇,
也不能把导航栏当正文写进知识库。
"""
from __future__ import annotations

import re
from typing import NamedTuple

from bs4 import BeautifulSoup, NavigableString

from kb.feeds.fetching import plain
from kb.feeds.readable_size import markup_size
from kb.feeds.readable_stream import pending

# 页面大小上限。打分成本是 O(节点数 × 深度);真遇到超大页面宁可直接说「读不懂」,
# 也不要把一轮同步卡在一次提取上。
MAX_HTML = 3 * 1024 * 1024
# 这条线量的是「要建成树的那部分」,不是整份文件有多长(见 `readable_size.markup_size`)。
MAX_CANDIDATES = 4000
# 嵌套层数上限,和上面两条是同一笔预算:剔噪和打分的成本都是 O(节点数 × 深度)(每个容器要数
# 一遍自己里面的字),层数不封顶时一页几千层的包装就是几千万次。真实页面在 70 层以内。
MAX_DEPTH = 256
# 提取结果短于这个数就当没提取到。一篇正文再短也有几百字;比这还短多半是
# 命中了摘要块、版权行或者一句"请开启 JavaScript"。
MIN_CHARS = 400
# 链接文字占比超过它 = 这是个链接堆(导航、相关阅读、归档列表),不是正文。
MAX_LINK_DENSITY = 0.4
# 授权/法律文字占到这个比例 = 这一块是版权区,不是文章(见 `boilerplate_reason`)。
# 真文章的占比在 0.1 上下,纯版权区接近 1,线放在中点上。
MAX_LEGAL_SHARE = 0.5
# 作者简介抬头之后还不够长的,整块就是作者简介。长文章末尾挂着作者简介是常态,
# 所以这一道只看开头、而且只在短块上成立。
MAX_BYLINE_CHARS = 1500

# 整块扔掉:它们要么不是内容(脚本、样式),要么在任何位置上都不是正文。
# <form>/<button>/<select> 一起扔是因为订阅框、搜索框常常夹在正文中间;
# <title> 是给没有 <body> 的页面片段兜底的(那时 root 会退回整份文档)。
_DROP_TAGS = ('script style noscript iframe nav form button select option textarea '
              'svg canvas video audio source track map area link meta title').split()
# 这三个要看位置:`<article><header>` 里装的是文章自己的标题、作者和日期,`<article><aside>`
# 多半是题外话或引文块,都是内容;只有落在 <article>/<main> 外面的才是站点页眉、页脚和侧栏。
_DROP_OUTSIDE = ('header', 'footer', 'aside')
# ARIA 角色比 class 名可靠:写了它的页面基本都写对了。
_DROP_ROLES = frozenset('navigation banner contentinfo complementary search form menu menubar'.split())
# class / id 里的噪声词。连字符、下划线、空格都算分隔符(`footerball` 这种词中词不误伤)。
# `author`/`byline` 在里面:作者卡够长、链接又少,在没有正文的壳页面上会直接赢;`<article>`
# 里的署名不受影响(`_noisy` 只对 div/section/ul/ol/figure/table 调用)。
_NOISE = re.compile(
    r'(?:^|[-_\s])(?:nav|navbar|menu|sidebar|side|footer|header|masthead|topbar|'
    r'comment|comments|disqus|respond|share|sharing|social|related|recommend|'
    r'promo|promotion|advert|ads|adsense|banner|breadcrumb|crumbs|pagination|pager|'
    r'popup|modal|overlay|cookie|consent|gdpr|subscribe|newsletter|signup|'
    r'author|byline|'
    r'toolbar|widget|skip|hidden|offscreen|sr-only|screen-reader)(?:[-_\s]|$)', re.I)
# 驼峰也算分隔符:CSS Modules 一类吐出来的 class 名是驼峰(`siteFooter`、`relatedPosts`),
# 先在「小写或数字 → 大写」的边界插一个空格再匹配,名单不用改。
_CAMEL = re.compile(r'(?<=[a-z0-9])(?=[A-Z])')
# 这几个标签说的是"这里是正文",给加权。<article> 最强:HTML5 里它的定义就是
# 一篇可独立分发的内容。
_SEMANTIC = {'article': 1.6, 'main': 1.4}
_CANDIDATE_TAGS = ('article', 'main', 'section', 'div', 'td')
# 收缩包装链时的容忍度:子容器得分到了父容器的这个比例就取子的。外层包装只多出几个字的
# 边框文字却因为更长而得分更高,取外层会把面包屑、作者卡、下一篇链接一起带进正文。
_SHRINK = 0.92

# 版权区的措辞。这张名单小而极稳 —— 这几句话几十年没变过,而且它们**不会**
# 成段出现在一篇文章里。
_LEGAL = re.compile(
    r'(?:all rights reserved|terms of (?:use|service)|privacy (?:policy|notice)'
    r'|cookie policy|do not sell|is a (?:registered )?trademark|trademarks? of'
    r'|subject to change without notice|may receive compensation|©|\(c\)\s*\d{4}'
    r'|copyright\s+\d{4}|user agreement|acceptable use|notice at collection)', re.I)
# 作者简介块的标准抬头。开头那个可选的 `/` 是面包屑残留。
# 只认「这一块是作者简介区」的抬头,不认署名:`written by` 不许加进来 —— 它是正常文章的
# 标准开头,而 `boilerplate_reason` 只凭开头加一个长度上限就整篇拒绝。
_BYLINE_HEAD = re.compile(
    r'^\s*(?:/\s*)?(?:about\s+(?:the\s+)?(?:author|contributor)s?'
    r'|author\s+bios?|作者简介|关于作者)\b', re.I)
# 断句:句末标点 + 空白,或者块级边界。`plain` 已经把块级边界变成换行了。
_SENTENCE = re.compile(r'(?<=[.!?。！？])\s+|\n+')

_META_CHARSET = re.compile(rb'<meta[^>]+charset=["\']?\s*([\w.-]+)', re.I)
_HTTP_CHARSET = re.compile(r'charset=\s*["\']?\s*([\w.-]+)', re.I)

# 能当网页解析的 content-type。`text/plain` 留着:大量小站把 HTML 页配成了它;
# 真正要挡的是二进制,由下面两道管。
_TEXT_TYPES = frozenset({'text/html', 'application/xhtml+xml', 'application/xhtml',
                         'application/html', 'text/plain'})
# 已知的二进制文件头。content-type 可以撒谎、也可以压根不发,而这些字节不会
# 出现在一个网页的开头。
_MAGIC = ((b'%PDF', 'PDF'), (b'%!PS', 'PostScript'), (b'\x89PNG', 'PNG 图片'),
          (b'GIF8', 'GIF 图片'), (b'\xff\xd8\xff', 'JPEG 图片'), (b'BM', 'BMP 图片'),
          (b'II*\x00', 'TIFF 图片'), (b'MM\x00*', 'TIFF 图片'), (b'\x00\x00\x01\x00', 'ICO 图标'),
          (b'PK\x03\x04', 'ZIP 或 Office 文件'), (b'\x1f\x8b', 'gzip 压缩包'),
          (b'7z\xbc\xaf', '7z 压缩包'), (b'Rar!', 'RAR 压缩包'),
          (b'\xd0\xcf\x11\xe0', '旧版 Office 文档'), (b'{\\rtf', 'RTF 文档'),
          (b'RIFF', 'RIFF 媒体'), (b'OggS', 'Ogg 媒体'), (b'\x1aE\xdf\xa3', 'Matroska 媒体'),
          (b'ID3', 'MP3 音频'), (b'\x7fELF', '可执行文件'), (b'\xca\xfe\xba\xbe', '可执行文件'))
_SNIFF = 4096
# BOM 定下的编码。**UTF-32 必须排在 UTF-16 前面**(`\xff\xfe\x00\x00` 以 `\xff\xfe` 开头,
# 反过来排 UTF-32 页面会被当成 UTF-16 解成乱码)。BOM 比 HTTP charset 和 `<meta>` 都更可信。
_BOM_CODECS = ((b'\x00\x00\xfe\xff', 'utf-32-be'), (b'\xff\xfe\x00\x00', 'utf-32-le'),
               (b'\xef\xbb\xbf', 'utf-8-sig'),
               (b'\xff\xfe', 'utf-16-le'), (b'\xfe\xff', 'utf-16-be'))


def html_problem(body: bytes, headers: dict | None = None) -> str:
    """这份响应能不能当网页解析 —— 不能就返回一句人话,否则返回空串。

    缺这一道,PDF 一类的字节会被解成乱码、当成够长的「正文」落库。三道,各管一类:
    ①声明的类型不在名单里;
    ②文件头命中已知魔数(content-type 配错或没发时靠它);
    ③头部有 NUL 字节。判据是「拿真正会用的那个解码器(`decode`)解一次,NUL 还在才算
      二进制」:UTF-16/32 的正常文本每隔一个字节就是 NUL;也不许另开一张宽编码名单,
      它和 `decode` 一漂,放行的页面会被解成乱码而补抓照报成功。

    调用方把它当抓取失败处理(保留 feed 原本那份壳,见 `fulltext._final`)。
    """
    ctype = ''
    for name, value in (headers or {}).items():
        if str(name).lower() == 'content-type':
            ctype = str(value)
    mime = ctype.split(';')[0].strip().lower()
    if mime and mime not in _TEXT_TYPES:
        return f'原文返回的不是网页（{mime}），没有可提取的正文'
    head = body[:_SNIFF].lstrip()
    for magic, label in _MAGIC:
        if head.startswith(magic):
            return f'原文返回的不是网页（{label}），没有可提取的正文'
    if b'\x00' in head and '\x00' in decode(body[:_SNIFF], headers):
        return '原文返回的像是二进制文件，没有可提取的正文'
    return ''


def decode(body: bytes, headers: dict | None = None) -> str:
    """按 BOM → HTTP 头 → <meta charset> → UTF-8 的顺序解码,一律不抛。

    `errors='replace'`:猜错编码只是几个字变成问号,抛出去就是整篇正文都没有。
    BOM 分支是 `html_problem` 那道 NUL 判据的前提,不许拿掉;UTF-8 的 BOM 也要认。
    """
    for bom, codec in _BOM_CODECS:
        if body.startswith(bom):
            return body.decode(codec, errors='replace')
    names = []
    if m := _HTTP_CHARSET.search((headers or {}).get('content-type', '')):
        names.append(m[1])
    if m := _META_CHARSET.search(body[:4096]):
        names.append(m[1].decode('ascii', 'ignore'))
    for name in [*names, 'utf-8']:
        try:
            return body.decode(name, errors='replace')
        except (LookupError, ValueError):       # 编码名是页面写的,可能根本不存在
            continue
    return body.decode('utf-8', errors='replace')


def _noisy(tag) -> bool:
    """这个容器是页面外围部件吗 —— 只看它自己声明的身份,不看内容。"""
    if (tag.get('role') or '').strip().lower() in _DROP_ROLES:
        return True
    if tag.get('aria-hidden') == 'true':
        return True
    # class 是个列表,id 是个字符串,拼成一段一起匹配;驼峰先拆开(见 `_CAMEL`)。
    marks = ' '.join(tag.get('class') or []) + ' ' + (tag.get('id') or '')
    return bool(_NOISE.search(_CAMEL.sub(' ', marks)))


def in_furniture(node) -> bool:
    """这个节点待在页面外围部件里吗 —— 页眉、页脚、侧栏、导航那一类。

    判据和正文提取剔噪是同一份,`kb.feeds.grab_page` 判登录墙位置也过它,不许两处各写一份
    名单。三类都要覆盖:`nav` 无条件算(同 `_DROP_TAGS`),`_DROP_OUTSIDE` 那三个看位置,
    其余按 `_noisy` 的 class/id/role。只看节点自己声明的身份,不看内容。
    """
    for parent in node.parents:
        if getattr(parent, 'name', None) is None:
            continue
        if parent.name == 'nav':
            return True
        if parent.name in _DROP_OUTSIDE and not parent.find_parent(['article', 'main']):
            return True
        if parent.name in _NAMED_TAGS and _noisy(parent):
            return True
    return False


def substance(text: str) -> int:
    """这段正文里不重复的字数:按行(提取器输出的段)去重再数,行内的重复不算。

    这不是提取器自己的门槛(`MIN_CHARS` 照旧按原始长度算),是手动收录那边的内容质量判据
    (`grab_page.verdict`);放在这里是因为它和 `plain` 的分段格式绑在一起。
    """
    seen: set[str] = set()
    total = 0
    for line in (text or '').splitlines():
        line = line.strip()
        if line and line not in seen:
            seen.add(line)
            total += len(line)
    return total


def _gone(node) -> bool:
    """这个节点已经被别人连根拔掉了吗。

    `find_all` 交出来的是一份快照,而 `decompose()` 会销毁整棵子树(bs4 把 `attrs` 置成
    None):噪声容器套噪声容器时,排在后面的后代再碰一下就是 `AttributeError`。
    `getattr` 兜一道是防哪个 bs4 版本没有 `decomposed`,那时退回看有没有父节点。"""
    if getattr(node, 'decomposed', False):
        return True
    return node.parent is None and node.name not in ('html', '[document]')


# 按名字该剔的容器分两类。**这一类是自己说了「我不是正文」的**,装着多少字、里面有什么都
# 照剔:它们自己就是成段的话,却不是文章 —— 评论区、作者卡、同意弹窗、订阅与推广。
_NEVER_WRAPS = re.compile(
    r'(?:^|[-_\s])(?:comment|comments|disqus|respond|author|byline|cookie|consent|gdpr|'
    r'popup|modal|overlay|subscribe|newsletter|signup|promo|promotion|advert|ads|adsense|'
    r'related|recommend)'
    r'(?:[-_\s]|$)', re.I)
# 整个名字就是这个词 = 它在说自己(`class="hidden"`);只是名字的一截
# (`overflow-hidden`、`field-label-hidden`)说的是别的东西怎么摆。
_HIDDEN_NAMES = frozenset('hidden offscreen sr-only screen-reader skip'.split())

# 按 class / id 认外围部件只对这几种标签做(见 `_strip`)。
_NAMED_TAGS = ('div', 'section', 'ul', 'ol', 'figure', 'table')
# `_strip` 留给 `_extract` 的两个记号,**只在页面没有主体时用**。第二遍:被放行的容器身上打
# `_SPARED`(选中的正文跟它有没有关系);第一遍:够当一篇正文的容器照剔,在它父节点上打 `_LOST`
# (它是从谁里面剔走的)。
_SPARED = 'data-kb-spared'
_LOST = 'data-kb-lost'
# 量外层时拿下来的小块在原地留的空位(见 `_strip`)。
_SLOT = 'kb-slot'
# 页面没有主体时两遍的结果怎么比(见 `read`、`_adds`):第二遍有这么大比例是第一遍没有的字,
# 两遍选中的就不是同一块。
_NEW_SHARE = 0.5
_SHINGLE = 8
#: 证据不足的那几句(`Reading.doubt`),口径同 `grab_page` 那几句:以「看不出哪一段是正文」收尾。
_SAY_SCRAPS = '这一页的主要区域里只有零碎的小块，看不出哪一段是正文'
_SAY_APART = '这一页圈出来的那一篇和读到的不是同一块，看不出哪一段是正文'
_SAY_PART = '这一页圈出来的那一篇只读到了一部分，看不出哪一段是正文'
_SAY_PENDING = '这一页的内容是分段加载的，露着的和藏着的各有一份，看不出哪一段是正文'


def _adds(text: str, known: str) -> float:
    """`text` 里有多大比例的内容是 `known` 里没有的。按 8 个字一截比,不分语言、不看排版。

    同一段话在页面上出现两份(藏着的流式正文和它渲染出来的那份、给读屏器的整段标题)时接近 0;
    两块不相干的文字接近 1。
    """
    def cuts(value: str) -> set[str]:
        flat = ' '.join(value.split()).lower()
        return {flat[at:at + _SHINGLE] for at in range(max(1, len(flat) - _SHINGLE + 1))}

    mine, theirs = cuts(text), cuts(known)
    return len(mine - theirs) / len(mine)


def _disowned(tag) -> bool:
    """这个按名字该剔的容器,是不是自己说了「我不是正文」:靠属性声明身份的(`role`、
    `aria-hidden`)、整个名字就是「我藏着」的(`_HIDDEN_NAMES`)、`_NEVER_WRAPS` 那几类。

    其余按名字该剔的是**布局类的名字**(`content-sidebar-wrap`、`overflow-hidden`、
    `has-breadcrumb`):名字只是在说页面怎么摆,里面装的可能就是正文。
    """
    if (tag.get('role') or '').strip().lower() in _DROP_ROLES or tag.get('aria-hidden') == 'true':
        return True
    names = [*(tag.get('class') or []), tag.get('id') or '']
    if any(name.lower() in _HIDDEN_NAMES for name in names):
        return True
    return bool(_NEVER_WRAPS.search(_CAMEL.sub(' ', ' '.join(names))))


def _prose(tag) -> int:
    """这个容器里不在链接上的字数。"""
    return (len(tag.get_text(' ', strip=True))
            - sum(len(a.get_text(' ', strip=True)) for a in tag.find_all('a')))


def _stated(tag):
    """这个容器里页面明说的文章主体:得分最高的那个 `<article>` / `<main>`,没有就是 None。

    得分为 0 的不算(几十个字的卡片、一堆链接):侧栏里的文章卡片不是「页面明说的正文」。
    """
    scored = [(_score(body), body) for body in tag.find_all(list(_SEMANTIC))]
    score, best = max(scored, key=lambda pair: pair[0], default=(0, None))
    return best if score > 0 else None


def _own(tag) -> int:
    """这个 `<article>` / `<main>` 自己名下不在链接上的字:套在里面的同名标签是另一篇
    (评论、列表里的卡片),不算它的。"""
    inner = [node for node in tag.find_all(tag.name) if node.find_parent(tag.name) is tag]
    return _prose(tag) - sum(_prose(node) for node in inner)


def _within(node, ids: set[int]) -> bool:
    """`node` 待在 `ids` 里某个节点的里面吗。"""
    return any(id(parent) in ids for parent in node.parents)


def _subject(root, layout: list, name: str):
    """页面用 `<name>` 圈出来的那一篇:信得过的那个,没有返回 None。

    **作证的只有页面圈出来的东西**:信得过 = 自己名下的字(`_own`)够当一篇正文(`MIN_CHARS`),
    而且比同一格里别的够当正文的同名标签加起来还多。格 = 包着它的最近一层够当一篇正文的
    布局类容器(`layout`),没有就是整页。比不过,它就只是一排卡片、一串回帖里的一条 —— 拿它
    当主体,真正的正文会被当成外围剔掉。套在它里面的同名标签不算对手(那是它的评论)。
    **旁边没人圈的字不参与**:文章底下一段没起对名字的讨论再长,也不能让文章不算文章。
    一格里只有字最多的那个可能比得过,每格只看一个。
    **量的时候它里面的东西都得在树上**(见 `_strip`):先把一部分拿掉再量,等于拿「假定它们
    不是正文」去证明「这里没有正文」。
    """
    cells = {id(node) for node in layout}
    groups = {}
    for node in root.find_all(name):
        own = _own(node)
        if own >= MIN_CHARS:
            cell = next((id(parent) for parent in node.parents if id(parent) in cells), 0)
            groups.setdefault(cell, []).append((own, node))
    tops = [(max(group, key=lambda pair: pair[0]), group) for group in groups.values()]
    for (own, node), group in sorted(tops, key=lambda top: -top[0][0]):
        if own > sum(other for other, rival in group
                     if rival is not node and not _within(rival, {id(node)})):
            return node
    return None


def _unclaimed(node, name: str) -> int:
    """`node` 里没被任何 `<name>` 圈起来的、不在链接上的字。"""
    found = node.find_all(name)
    nested = {id(body) for body in found}
    return _prose(node) - sum(_prose(body) for body in found if not _within(body, nested))


def _strip(soup, lenient: bool = False, hidden: bool = True) -> tuple[bool, object, bool, list]:
    """剔掉外围部件。返回 `(没有主体的页面上第一遍剔掉过够当一篇正文的布局类容器吗, 文章主体,
    主要区域里是不是只有零碎小块, 主体里每一段不在链接上的字)`。

    顺序是定死的:
    ①标签、位置、属性说了不是正文的,和 `_disowned` 的那几类,无条件先剔。
    ②布局类名字的容器**从里到外**分两堆:够当一篇正文的,和不够的(小块)。量外层时里层的小块
      先拿下来:一段注定要剔的东西再长,也不许替外层凑够「一篇正文」。量完全部放回去。
    ③认文章主体(`_subject`),**这时什么都还没按名字剔**。`<article>` 说的是「这是一篇独立的
      内容」:它里面的字全算,切成多少个布局名字的小块都算。没有信得过的 `<article>` 才看
      `<main>` —— 它只说了「这一片是页面的主要区域」,里面可以有正文也可以有页面零件,所以它
      名下不算小块的字也得够一篇正文;不够的那种(实测:议题页的元信息栏)不当主体,另外记
      一笔(`scraps`):分不出那是切碎了的正文还是页面零件,读到了别的东西也不许当成确认过的正文。
    ④**有主体的页面,去留只看跟主体的关系,不分第几遍**:
      - 在主体里面的不按名字剔,多短都不剔。小块里除了链接什么字都没有的那一截才剔
        (`_links_only`;整块都是就整块剔):链接多证明不了夹在里面的那句话是噪声。
      - 包着主体的不剔。
      - 跟主体不沾边的:小块不要;够当正文的,只有「没被圈起来的字不比主体少」才留 —— 分不出
        哪一块是正文(正文没圈、圈起来的只是张卡片),就两块都留,不在它们之间挑。
      **没有主体的页面**:小块不要;够当正文的,第一遍信名字照剔(留 `_LOST`),第二遍都放行
      (打 `_SPARED`,没有依据在几块之间取舍)。
    「够当一篇正文」= 不在链接上的字到了 `MIN_CHARS`,或者里面有页面明说的文章主体(`_stated`)。
    """
    for node in soup(_DROP_TAGS):
        if not _gone(node):
            node.decompose()
    for node in soup.find_all(_DROP_OUTSIDE):
        if not _gone(node) and not node.find_parent(['article', 'main']):
            node.decompose()
    if not hidden:
        # 带 `hidden` 属性的不要:脚本渲染的页面上留下的常是这种备用文案(给读屏器的整句标题、
        # 「加载中」、登录提示)。只有第一遍什么都没读出来之后的那一遍这么剔(见 `read`)。
        for node in soup.find_all(hidden=True):
            if not _gone(node):
                node.decompose()
    # 语义标签不参与噪声剔除:`<article class="post-header">` 说的是「文章的开头」,按 class 名
    # 删掉会从正文顶上切掉一截。外围部件用的是 div/section 这几种,它们才是这条规则的射程。
    named = [node for node in soup.find_all(_NAMED_TAGS) if _noisy(node)]
    for node in named:
        if not _gone(node) and _disowned(node):
            node.decompose()
    weighty, small, slots = [], [], []
    for node in reversed(named):                                       # 倒过来 = 从里到外
        if _gone(node):
            continue
        if _stated(node) is not None or _prose(node) >= MIN_CHARS:
            weighty.append(node)
        else:
            slot = soup.new_tag(_SLOT)
            node.replace_with(slot)
            slots.append((slot, node))
            small.append(node)
    for slot, node in slots:
        slot.replace_with(node)
    scraps, subject = False, _subject(soup, weighty, 'article')
    if subject is None and (subject := _subject(soup, weighty, 'main')) is not None:
        nested = {id(node) for node in small}
        apart = sum(_prose(node) for node in small
                    if not _within(node, nested) and node.find_parent('main') is subject)
        if _own(subject) - apart < MIN_CHARS:
            scraps, subject = True, None
    around, inside, most, said = set(), set(), 0, []
    if subject is not None:
        around, inside, most = {id(parent) for parent in subject.parents}, {id(subject)}, _own(subject)
        said = _said(subject)
    back = []
    for node in reversed(small):                                       # 外层先到
        if _gone(node) or id(node) in around:
            continue
        if _within(node, inside):
            back.append(node)
        else:
            node.decompose()
    cut = False
    for node in reversed(weighty):                                     # 外层先到
        if _gone(node) or id(node) in around or _within(node, inside):
            continue
        if subject is not None:
            if _unclaimed(node, subject.name) < most:
                node.decompose()
        elif lenient:
            node[_SPARED] = ''
        else:
            cut = True
            node.parent[_LOST] = ''
            node.decompose()
    spoken = {id(text) for text in said}
    for node in back:                             # 名字说它是外围,内容也只有链接:它,或者它里面的那一截
        for part in () if _gone(node) else (node, *node.find_all(_NAMED_TAGS)):
            if not _gone(part) and _links_only(part, spoken):
                part.decompose()
    return cut, subject, scraps, said


def _dense(node) -> bool:
    return _link_density(node, len(node.get_text(' ', strip=True))) > MAX_LINK_DENSITY


def _said(subject) -> list:
    """主体里每一段不在链接上的字(文本节点;光是标点和分隔符的不算)。

    **认出主体那一刻记下来,交出去的那一块得把它们都含着**(`_missing`)。主体里面按内容拿掉东西
    的每一步,都只许拿这张单子之外的;哪一步拿多了,结果是「确认不了」,不是一份少了字的正文。
    """
    linked = {id(text) for a in subject.find_all('a') for text in a.find_all(string=True)}
    return [text for text in subject.find_all(string=True)
            if type(text) is NavigableString and id(text) not in linked and any(map(str.isalnum, text))]


def _links_only(node, spoken: set[int]) -> bool:
    """这个容器里除了链接什么字都没有吗(`spoken` = `_said` 那张单子的节点)。分享条、翻页、
    一串标题链接是;链接再多,夹着一句不在链接上的话就不是。"""
    return not any(id(text) in spoken for text in node.find_all(string=True))


def _thin(subject, said: list) -> None:
    """主体自己链接太多、整个打不上分,而它里面有一块读得出的正文时,把它里面只有链接的容器
    拿掉(叫不叫布局名字都拿)。

    这种主体多半是正文后面跟着几串「延伸阅读」「最新文章」。只交打分最高的那一块的话,那一块
    之外的标题、导语、文末的一句提醒就悄悄没了;拿掉纯链接的容器之后主体读得出,就交主体整个。
    **混着字的容器不拿**:「链接占了大半」推不出「剩下那小半是噪声」。
    **先得有那一块读得出的正文**(调用方管):不然目录页拿掉一行行标题链接,剩下的日期和栏目名
    凑够了数就成了「正文」。读得出的主体不走这里,链接列表照旧是它的一部分。
    """
    spoken = {id(text) for text in said}
    for node in subject.find_all(_NAMED_TAGS):
        if not _gone(node) and _links_only(node, spoken):
            node.decompose()


def _missing(said: list, chosen) -> bool:
    """主体里不在链接上的字,有没有哪一段不在 `chosen` 里(被拿掉了,或者落在它外面)。"""
    here = {id(text) for text in chosen.find_all(string=True)}
    return any(id(text) not in here for text in said)


def _link_density(tag, length: int) -> float:
    if not length:
        return 1.0
    link = sum(len(a.get_text(' ', strip=True)) for a in tag.find_all('a'))
    return min(1.0, link / length)


def _score(tag) -> float:
    """这个容器有多像文章正文。0 = 不是。

    三个因子:纯文本长度、链接密度的补、段落数(封顶,免得几百条列表项的归档页顶掉真正文)。
    """
    text = tag.get_text(' ', strip=True)
    length = len(text)
    if length < MIN_CHARS:
        return 0.0
    density = _link_density(tag, length)
    if density > MAX_LINK_DENSITY:
        return 0.0
    paragraphs = len(tag.find_all(['p', 'pre', 'blockquote', 'h2', 'h3']))
    return length * (1 - density) * (1 + min(paragraphs, 20) * 0.08) * _SEMANTIC.get(tag.name, 1.0)


def _shrink(best, score: float):
    """沿着包装链往里走,找最深的那个"还是同一块内容"的容器。

    判据是得分不低于父容器的 `_SHRINK`,不是「更高」:包装层只多出几个字、得分略高,
    按「更高才换」永远收缩不动。
    """
    node = best
    while True:
        inner = [(c, _score(c)) for c in node.find_all(_CANDIDATE_TAGS, recursive=False)]
        picked = [(c, s) for c, s in inner if s >= score * _SHRINK]
        if len(picked) != 1:
            # 0 个 = 已经到正文了;2 个以上 = 这一层真的在并列几块内容,再往里
            # 走就只能二选一,那是在猜。两种都该停在当前这一层。
            return node
        node, score = picked[0]


def boilerplate_reason(text: str) -> str:
    """这段文字是页面样板区而不是文章主体吗 —— 是就返回一句人话,否则空串。

    `_score` 只答得了「拿到了一段网页文字」:纯 JS 渲染的页面上剩下的边角文字会成为唯一候选。
    缺这一道就是把版权声明当正文覆盖掉原内容,而且永久不再纠正。两道,各管一类:
    ①版权区:授权措辞占到 `MAX_LEGAL_SHARE`。判占比而不是命中次数(长文末尾挂版权声明是常态)。
    ②作者简介区:开头就是作者简介的抬头,而整块还不到 `MAX_BYLINE_CHARS`。只看开头。

    它和 `_NOISE` 那道 class 判据射程不重叠,都要有:有的样板块没有可认的 class;存量修复
    (`scripts/feed_fulltext_recheck.py`)手里只有 `body`、没有 HTML。
    判中之后 `extract` 返回空串,调用方按「这一页读不懂」处理。
    """
    parts = [s for s in _SENTENCE.split(text) if s and s.strip()]
    total = sum(len(s) for s in parts)
    if not total:
        return ''
    legal = sum(len(s) for s in parts if _LEGAL.search(s))
    if legal / total >= MAX_LEGAL_SHARE:
        return '原文页面上只有版权与授权声明，没有文章正文'
    if len(text) <= MAX_BYLINE_CHARS and _BYLINE_HEAD.match(text):
        return '原文页面上只有作者简介，没有文章正文'
    return ''


class Reading(NamedTuple):
    """`read` 的结论。

    - `text` 非空 = 读到的正文;`why` = 读不懂时说得出的那半句(只有样板区这一档有)。
    - `doubt` 非空 = 读到了字,却确认不了它是正文(那半句话):调用方不许当成正文写库
      (`grab_page.admit` 把它当「证据不足」扣留)。
    """
    text: str = ''
    why: str = ''
    doubt: str = ''


def read(html: str) -> Reading:
    """把一页读成正文。见 `Reading`。

    **页面圈出了主体的,一遍读完**:主体里不在链接上的每一段字都在结果里(`_strip` 不按名字动它,
    `_extract` 交出去之前照 `_said` 那张单子验一遍),没有哪一步在「这一遍读到的」和「另一遍读到的」
    之间挑。这一遍读不出字时照样有下一遍(剔掉带 `hidden` 的再读),那一遍守的是同一条规矩。
    **没有主体的页面才有第二遍**:第一遍按名字剔掉过够当一篇正文的布局类容器、读到的又不在一个
    没被动过的 `<article>` / `<main>` 里时,「非空」证明不了读到的就是正文;第一遍什么都没读出来
    时也再读一遍。第二遍只放宽一处(那些容器放行,其余门槛原样),它选中的出自被放行的容器、
    而且大半是第一遍没读到的字才用它 —— 没有主体,多出来的那一块分不出是正文的一段还是侧栏。
    """
    if not html or (len(html) > MAX_HTML and markup_size(html) > MAX_HTML):
        return Reading()
    seen = first = _extract(html, lenient=False)
    if not first.text or first.wrapped:
        again = _extract(html, lenient=True, hidden=bool(first.text))
        if not first.text:
            seen = again if again.text else _Read(why=first.why or again.why)
        elif again.text and again.wrapped and _adds(again.text, first.text) > _NEW_SHARE:
            seen = again
    return Reading(seen.text, seen.why, seen.doubt)


def extract_or_reason(html: str) -> tuple[str, str]:
    """`(正文纯文本, 读不懂的原因)`。正文非空时原因必为空,反之不一定。

    带理由的只有样板区这一档(给面板说得出是哪一类),别的读不懂两个都是空串。
    `boilerplate_reason` 判中就整个作废,不退而取次优(次优多半是同一摊边角文字)。
    确认不了的(`Reading.doubt`)在这里按读不懂算;要那半句话的走 `read`。
    """
    seen = read(html)
    return ('', seen.why) if seen.doubt else (seen.text, seen.why)


def _too_deep(soup) -> bool:
    depth = {id(soup): 0}
    for tag in soup.find_all(True):
        depth[id(tag)] = depth[id(tag.parent)] + 1
        if depth[id(tag)] > MAX_DEPTH:
            return True
    return False


class _Read(NamedTuple):
    """`_extract` 一遍的结果。`wrapped` 只在没有主体的页面上有意义:第一遍是「这个结果信不过」
    (剔掉过一个够当一篇正文的布局类容器,而且选中的那一块不在一个没被动过的 `<article>` /
    `<main>` 里);第二遍是「选中的出自(或含着)被放行的那一层」。"""
    text: str = ''
    why: str = ''
    wrapped: bool = False
    doubt: str = ''


def _extract(html: str, lenient: bool, hidden: bool = True) -> _Read:
    soup = BeautifulSoup(html, 'html.parser')
    if _too_deep(soup):
        return _Read()
    held = pending(soup)                          # 在剔东西之前问:占位和藏着的内容都还在树上
    wrapped, subject, scraps, said = _strip(soup, lenient, hidden)
    root = soup.find('body') or soup
    candidates = root.find_all(_CANDIDATE_TAGS)
    if len(candidates) > MAX_CANDIDATES:
        return _Read(wrapped=wrapped)
    # root 自己也要参赛:很多页面清掉外围部件之后 <body> 下面就直接是 <p> 了,
    # 压根没有一个包住正文的容器。
    scored = [(root, _score(root)), *((c, _score(c)) for c in candidates)]
    best, score = max(scored, key=lambda pair: pair[1])
    if score <= 0:
        return _Read(wrapped=wrapped)
    chosen, doubt = _shrink(best, score), ''
    if subject is not None:
        # **主体一定整个在结果里**,这是结果选择这一层唯一的规矩:选中的那一块含着它(或者就是它)
        # 才算数。别的情形:
        # - 选中的在它里面:选中的只是它的一截。它自己读得出(不是链接堆)就交它整个;链接太多
        #   就先拿掉它里面纯链接的容器(`_thin`)再看,读得出了交它整个,还是太多就只能交选中的
        #   那一块(整个交出去是把目录当正文)—— 少没少字由下面那一道验。
        # - 选中的跟它不沾边(旁边一块没人圈的字分数更高):分不出哪一块是正文。
        # **最后一道不分情形**:认出主体那一刻它里面不在链接上的每一段字(`_said`),都得在交出去
        # 的这一块里。前面哪一步拿多了、哪一块落在了外面,到这里都是「确认不了」。
        if chosen is not subject and not _within(subject, {id(chosen)}):
            if not _within(chosen, {id(subject)}):
                doubt, chosen = _SAY_APART, subject
            else:
                if _dense(subject):
                    _thin(subject, said)
                if not _dense(subject):
                    chosen = subject
        if not doubt and _missing(said, chosen):
            doubt = _SAY_PART
    elif scraps:
        doubt = _SAY_SCRAPS
    elif lenient:
        mark = {_SPARED: True}
        wrapped = bool(chosen.has_attr(_SPARED) or chosen.find_parent(attrs=mark) or chosen.find(attrs=mark))
    elif wrapped:
        circle = chosen if chosen.name in _SEMANTIC else chosen.find_parent(list(_SEMANTIC))
        wrapped = circle is None or circle.has_attr(_LOST) or circle.find(attrs={_LOST: True}) is not None
    if held:
        # 分段加载、有一段还悬着:树上同一个位置有两份内容,显示哪一份要浏览器跑过脚本才知道。
        # 读到什么都不算确认过的正文,不在两份之间猜(见 `readable_stream`)。
        doubt = _SAY_PENDING
    text = plain(str(chosen))
    why = '' if len(text) < MIN_CHARS else boilerplate_reason(text)
    if why or len(text) < MIN_CHARS:
        text = ''
    return _Read(text, why, wrapped, doubt if text else '')


def extract(html: str) -> str:
    """返回正文纯文本;提取不出来返回空串(调用方据此保留 feed 原本那份)。"""
    return extract_or_reason(html)[0]
