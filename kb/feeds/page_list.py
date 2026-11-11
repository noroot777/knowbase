# -*- coding: utf-8 -*-
"""没有 RSS 的站点:把它的文章列表页拆成条目。

硬约束在 `docs/decisions/page-list.md` 第一节 —— 改这块之前先读那一份。

判据只有一条:带发布时间的那一组链接就是文章列表。不认 CSS 类名、不认 tag 名,也不认
「哪一组链接最多」(最大的那组常常是页脚菜单)。

- 分组按结构路径(从根到 `<a>` 的 tag 序列,再加上它是不是标题链接),不按父节点。
- 日期不一定在链接的祖先上:容器读不到日期时允许上移到读得到的那一层,边界是同组的
  下一条记录(`_dated_boxes`)。
- 卡片里的字段链接(分类角标、作者页、`Read more`)不是记录,按从属关系剔
  (`_drop_subordinate`),不看谁在文档里排前面。
- 入选的组全都收下,不是只取带日期最多的那一组:整页至少有一条结构路径够 `MIN_DATED`
  条带日期(这一页是不是列表页),再逐组判算不算文章区(`_list_group`)—— 否则单独
  展示的头条会被静默丢掉。
- 「这一页上一条都没解析出来」一律抛异常,不返回空列表:静默返回空会让这条订阅永远
  「今天没有新文章」。
- 正文不碰:这里只给一份壳(分类 · 日期 + 链接),正文靠订阅级的 `fulltext` 补抓。
"""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from urllib.parse import urljoin, urlsplit

import feedparser
from bs4 import BeautifulSoup, NavigableString

from kb.feeds import readable
from kb.feeds.fetching import FeedError, canonical_url, discover_feed
# 日期怎么读、整页日期索引都在 `page_date`;`read_published` / `item_published` 在这里
# 转出一次,老调用方照旧能用。
from kb.feeds.page_date import DateIndex, item_published, read_published  # noqa: F401

# 一组里至少几条带日期才算「文章列表」。1 条太容易是巧合;宁可报错也不要把导航当列表。
MIN_DATED = 2
# 比这更长的文本块是摘要而不是标题(featured 卡片那种);比下限更短的是角标。
MAX_TITLE, MIN_TITLE = 300, 4
MAX_ITEMS = 500                     # 同 `fetching.parse_feed`
HEADINGS = ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']

def _blocks(node, skip=frozenset()) -> list[str]:
    """这条记录里的文本块,按出现顺序、已归一空白;`skip` 里那些容器不算。"""
    out = []
    for raw in node.descendants:
        # `type(...) is` 而不是 isinstance:`Comment` / `CData` / `Doctype` 都是子类,
        # 照收会把注释内容当成标题(同 `fetching.plain`)。
        if type(raw) is not NavigableString:
            continue
        parent, dropped = raw.parent, False
        while parent is not None and not dropped:
            dropped = id(parent) in skip
            parent = parent.parent
        if not dropped and (text := ' '.join(raw.split())):
            out.append(text)
    return out


def _meta_box(node) -> set:
    """`<time>` 所在的那个最小子容器 —— 日期和角标在里面,标题不在。

    这是结构判据,比「哪个块最长」可靠:标题可能比分类还短。
    """
    out = set()
    for tag in node.find_all('time'):
        box = tag.parent if tag.parent is not None and tag.parent is not node else tag
        out.add(id(box))
    return out


def item_title(node) -> str:
    """这条记录的标题。

    `h1`-`h6` 优先;没有标题标签时先摘掉 `<time>` 那个 meta 容器,剩下的块里取最长的。
    摘完一块不剩时退回全部块(`<time>` 和标题平级的那种结构)。
    """
    for tag in node.find_all(HEADINGS):
        if title := ' '.join(tag.get_text(' ').split()):
            return title[:500]
    blocks = _blocks(node, _meta_box(node)) or _blocks(node)
    best = ''
    for text in blocks:
        if MIN_TITLE <= len(text) <= MAX_TITLE and len(text) > len(best) \
                and not read_published(text):
            best = text
    return best[:500]


def item_subject(node, title: str) -> str:
    """分类、栏目这类角标(Anthropic 的 `Announcements`)。拿不到就空着。"""
    out = [t for t in _blocks(node)
           if t != title and len(t) <= 40 and not read_published(t)]
    return ' · '.join(dict.fromkeys(out))[:120]


def shell_body(subject: str, published: str, url: str) -> str:
    """还没有正文时写进库的那份壳。

    不重复标题(面板上标题就显示在正文上方),也不写「正文待补抓」这类状态:补抓失败时
    它会永久留在 vault 里(状态由面板说,见 `registry.items`)。
    """
    head = ' · '.join(x for x in (subject, published) if x)
    return f'{head}\n{url}' if head else url


def _list_group(soup: BeautifulSoup, base_url: str, index: DateIndex | None = None):
    """页面上的文章区 → `[(容器, 绝对地址)]`,真列表排在单独的头条卡片前面。

    `index` 是整页的日期索引(`page_date.DateIndex`),缺省自己建;它必须整页建一次、跨分组用。
    """
    if index is None:
        index = DateIndex(soup)
    pairs = []
    for anchor in soup.find_all('a', href=True):
        href = (anchor.get('href') or '').strip()
        if not href or href.startswith(('#', 'mailto:', 'javascript:', 'tel:')):
            continue
        try:
            url = canonical_url(urljoin(base_url, href))
        except ValueError:
            continue
        if urlsplit(url).scheme not in ('http', 'https'):
            continue
        pairs.append((anchor, url))
    if not pairs:
        return []
    # 记录容器在整页的尺度上算,不在组内算:组内算时单条分组的容器会一路长到根节点,
    # 把页面别处的日期和文字当成自己的。
    boxes = _containers([a for a, _ in pairs])
    # 整页原生带日期的链接在哪 —— 上移靠它判断「这一层是不是已经装着一个列表」(`_holds_a_list`)。
    lists = _dated_spots(pairs, boxes, index)
    buckets: dict[tuple, list] = {}
    for (anchor, url), box in zip(pairs, boxes):
        buckets.setdefault(_record_path(anchor), []).append((anchor, box, url))
    groups, reach = [], Counter()
    for key, items in buckets.items():
        fixed = [(anchor, box, url) for (anchor, _, url), box
                 in zip(items, _dated_boxes(items, index, lists))]
        # 数的是「几条记录带日期」,按去重后的地址算,不按链接条数:否则几百条同址导航
        # 链接借到日期后会整组入选、排在真列表前面。同一篇文章被链两次也只算一条。
        dated = len({url for _, box, url in fixed if item_published(box, index)})
        # 整页这道闸按结构路径数,不按分组数:「是不是标题链接」只管上移资格和选主,
        # 拿它数会把同一个列表(一行 `<h3>`、一行 `<span>`)拆散、整页拒收。
        reach[key[0]] += dated
        # 零日期的分组也留着当候选:`published` 为空是合法条目,它可能靠下面
        # 「这条结构路径已经是个列表」那条入选。
        groups.append((dated, fixed, key[0], len({url for _, _, url in fixed})))
    if not groups or max(reach.values()) < MIN_DATED:
        # 整页一条结构路径都不够 `MIN_DATED` = 这不是列表页。只问一次,不逐组问 ——
        # 逐组问会把单条头条卡片关在门外。
        return []
    # 三种入选,都按记录(去重地址)算:够 `MIN_DATED` 条带日期;每条都带日期(单独展示的
    # 头条常只有一条);整页那道闸已认定这条结构路径是列表(`reach` 够数 —— 少了它,同一个
    # 列表里标题写法不同的行会被按分组否决,静默漏收)。
    # 代价是导航里孤立的带日期链接会被收进来:多一条条目,比漏掉头条轻。
    picked = [(d, items) for d, items, path, urls in groups
              if d >= MIN_DATED or d == urls or reach[path] >= MIN_DATED]
    # 带日期的条目越多越像主列表,排在前面:`parse_page_list` 按地址先到先得去重,
    # 而 featured 卡片的容器里连摘要一起,标题判定不如列表里那份准。
    picked.sort(key=lambda g: (-g[0], len(g[1])))
    return _drop_subordinate(picked)


def _drop_subordinate(picked: list):
    """收下所有入选记录,把卡片里的字段链接(分类标签、作者页、`Read more`)剔出去。

    判据是从属关系,不是「像不像文章」;两道,都不许依赖组的先后:

    1. 一个记录容器只属于一条记录,多条链接共享同一个容器时取文字最长的那条。这是
       冗余带:角标抢容器已由 `_dated_boxes` 的上移资格挡在前面,别指望它挡角标。
    2. 容器互相嵌套时,外层的是记录、内层的是它的一个字段。挡住 featured 卡片角标的
       是这一道。

    代价:真·嵌套列表(卡片里再嵌一个「相关文章」)会被当成字段漏掉。
    """
    items = [triple for _, group in picked for triple in group]
    owners: dict[int, str] = {}
    ranks: dict[int, tuple] = {}
    for anchor, box, url in items:
        rank = len(' '.join(anchor.get_text(' ').split()))
        if id(box) not in ranks or rank > ranks[id(box)]:
            ranks[id(box)], owners[id(box)] = rank, url
    out = []
    for _, box, url in items:
        if owners[id(box)] != url:
            continue
        # 从 `box.parent` 起走,不从 box 自己起 —— 否则每条记录都是自己的宿主。
        host = _host_url(box.parent, owners)
        if host is None or host == url:
            out.append((box, url))
    return out


def _host_url(node, owners: dict):
    """这条链接落在谁的记录容器里面;没有宿主返回 None(它自己就是一条记录)。"""
    while node is not None and getattr(node, 'name', None):
        if (url := owners.get(id(node))) is not None:
            return url
        node = node.parent
    return None


def _tag_path(node) -> tuple:
    """从根到这个节点的 tag 序列。同一个列表里的链接,这条路径逐字相同。"""
    parts = []
    while node is not None and getattr(node, 'name', None):
        parts.append(node.name)
        node = node.parent
    return tuple(reversed(parts))


def titled(anchor) -> bool:
    """这条链接是不是标题链接 —— 标题标签在 `<a>` 里面或外面都算。

    两个方向都得认(`<a><h3>` 和 `<h3><a>` 一样常见):只认内部会把记录判给同一张卡片里
    文字更长的角标,输出「真标题 + 错地址」。
    这个口径同时进分组签名(`_record_path`)和上移资格(`_dated_boxes`),两处必须一致。
    """
    return (anchor.find(HEADINGS) is not None
            or anchor.find_parent(HEADINGS) is not None)


def _record_path(anchor) -> tuple:
    """这条链接的结构签名 = 从根到 `<a>` 的路径 + 它是不是标题链接。

    必须算进「是不是标题链接」:一行里平级的标题/摘要/分类 `<a>` 路径逐字相同,不分开
    组内就混着不同地址。也只能算这一个特征:「有没有 `<img>`」是显示变体,算进去会把
    同一个列表拆散到够不着 `MIN_DATED`。
    """
    return _tag_path(anchor), titled(anchor)


def _dated_boxes(items: list, index: DateIndex, lists: tuple):
    """一组同构链接各自的记录容器;容器里读不到日期就上移到读得到的那一层
    (日期跟链接常常是兄弟而不是祖孙)。

    上移的闸,缺一道就会把日期发错人:

    一、只有标题链接够资格上移(`titled`):日期是记录的属性,字段链接上移会把真文章的
    日期据为己有,再把真文章剔成自己的字段。
    二、走到第一个「同组里不止我一条记录」的祖先就停手(`_group_owners`)。按地址定界,
    不按链接条数;只问同组,不许扩到整页 —— 扩到整页会把同一张卡片里的 heading 角标
    算成「别人」,真文章读不到本卡片的日期。同址导航链接上移过头由 `_holds_a_list` 和
    选组那道闸(按记录数)挡,不在这里猜。

    「不许跨过另一条自带日期的异址链接」这条加不上去:它和精选卡片(卡片里有一条自带
    日期的分类角标)在 DOM 上同构,收紧就丢真文章。按「漏报重于误报」留宽。

    只有组内 ≥ `MIN_DATED` 条才允许上移:单条分组的同组定界形同虚设,它靠整页尺度的
    `_containers` 停在自己那张卡片上。
    """
    if len(items) < MIN_DATED:
        return [box for _, box, _ in items]
    chains = []
    for anchor, _, _ in items:
        chain, node = [], anchor
        while node is not None and getattr(node, 'name', None):
            chain.append(node)
            node = node.parent
        chains.append(chain)
    owner = _group_owners(items, index)
    out = []
    for (anchor, box, url), chain in zip(items, chains):
        if item_published(box, index) or not titled(anchor):
            out.append(box)
            continue
        # 从内往外逐层问,原容器里面那一段也要问:父容器里一个非法日期形状就能让它读空,
        # 而里面小容器的日期本来读得出来。日期查询走整页索引(`page_date.DateIndex`),
        # 不许再按「单个文本节点有没有日期形状」剪枝 —— 提取按拼接后的子树文字。
        # 走 parent 链,不在 chain 里找下标:`in` / `index` 用的是 bs4 的内容相等,深层
        # 同名容器上会 `RecursionError`。这个模块里认节点一律按身份(`id(node)`)。
        rank = {id(node): i for i, node in enumerate(chain)}
        above = chain[:rank.get(id(box), 0)]
        node = box.parent
        while node is not None and getattr(node, 'name', None):
            above.append(node)
            node = node.parent
        for node in above:
            # 先问「这一层是不是已经装着别人的记录」再问日期:共享那一层上的日期属于下一条记录。
            if owner.get(id(node), url) != url:
                break
            if _holds_a_list(node, url, index, lists):
                break
            if item_published(node, index):
                box = node
                break
        out.append(box)
    return out


def _group_owners(items: list, index: DateIndex) -> dict:
    """组内定界:`{节点: 这一层下面只有谁}`,有第二个地址就记成空串。

    一个地址只在「它的全部副本都在这一层里面」时才算这一层的一条记录,所以从那几份
    副本的最近共同祖先开始往上标,不从每个链接自己往上标:
    - 按地址、不按链接条数:同一篇文章在一张卡片里被链两次时不该挡住自己上移;
    - 副本跨出卡片的地址(出现在好几张卡片上的分类角标)是整页共享的字段,不算哪一张
      卡片里的记录;只出现在一张卡片里的角标仍然挡着(DOM 上和并排的另一条记录不可区分)。
    """
    spread: dict[str, list] = {}
    for anchor, _, url in items:
        spread.setdefault(url, []).append(anchor)
    owner: dict[int, str] = {}
    for url, anchors in spread.items():
        # 从最靠前那份副本往上走,走到盖住最靠后那份为止 —— 换别的起点会走到根之上
        # (`parent` 成 None),别省这次排序。
        spread[url] = anchors = sorted(anchors, key=lambda a: index.subtree(a)[0])
        last = index.subtree(anchors[-1])[0]
        node = anchors[0]
        while index.subtree(node)[1] <= last:  # 还没盖住最后那份副本
            node = node.parent
        while node is not None and getattr(node, 'name', None):
            if owner.setdefault(id(node), url) != url:
                owner[id(node)] = ''  # 这一层下不止一条记录
            node = node.parent
    return owner


def _dated_spots(pairs: list, boxes: list, index: DateIndex) -> tuple:
    """整页原生容器就读得出日期的链接在哪:`(每层几条, 按地址分开)`。

    一个地址算一条记录:`subtree_tally` 按标签去重,每份副本各挂一个标记就够。
    """
    by_url: dict[str, list] = {}
    for (anchor, url), box in zip(pairs, boxes):
        if item_published(box, index):
            by_url.setdefault(url, []).append(index.subtree(anchor)[0])
    for spots in by_url.values():
        spots.sort()
    marks = [(at, url) for url, spots in by_url.items() for at in spots]
    return index.subtree_tally(marks), by_url


def _holds_a_list(node, url: str, index: DateIndex, lists: tuple) -> bool:
    """这个容器里装着一个列表,所以它不是哪一条记录的容器。

    判据是 `MIN_DATED`:子树里有不止一条异址、而且原生就读得出日期的记录。按地址数,
    不按链接条数(同一个角标渲染两份不算两条)。
    阈值不许降到 1,也不许和组内定界合并:精选卡片里就有一条自带日期的分类角标,
    一刀切会挡掉真文章的日期。它挡的是另一侧:同址导航链接一路上移到 `<body>`、
    把真文章的日期借走。

    代价:卡片里嵌着原生带日期的「相关文章」时,外层卡片那条记录读不到日期。
    """
    tally, by_url = lists
    lo, hi = index.subtree(node)
    total = tally[lo]
    same = by_url.get(url, ())
    if same and lo <= same[0] and same[-1] < hi:
        total -= 1  # 自己那个地址不算,它的几份显示副本也只算这一次
    return total >= MIN_DATED


def _containers(anchors: list):
    """每条链接的记录容器 = 它祖先链上最后一个「只属于它」的节点。

    按祖先计数一次扫完(线性、无递归),不对每个祖先 `find_all`(那是 O(n²))。
    """
    chains, seen = [], Counter()
    for anchor in anchors:
        chain, node = [], anchor
        while node is not None and getattr(node, 'name', None):
            chain.append(node)
            node = node.parent
        chains.append(chain)
        for node in chain:
            seen[id(node)] += 1
    out = []
    for chain in chains:
        box = chain[0]
        for node in chain:
            if seen[id(node)] > 1:
                break
            box = node
        out.append(box)
    return out


def parse_page_list(body: bytes, base_url: str, headers: dict | None = None) -> list[dict]:
    """一张 HTML 列表页 → 条目,字段与 `fetching.parse_feed` 一致。"""
    if why := readable.html_problem(body, headers):
        raise FeedError(why)
    if feedparser.parse(body).get('version'):
        raise FeedError('这个地址返回的是 RSS / Atom，请改用「RSS」来源添加它')
    soup = BeautifulSoup(readable.decode(body, headers), 'html.parser')
    # 整页的日期索引建一次、全程共用(见 `page_date`);它只读 soup、不改 DOM。
    index = DateIndex(soup)
    found = _list_group(soup, base_url, index)
    if not found:
        if feed := discover_feed(body, base_url):
            raise FeedError('这一页上找不到带发布时间的文章列表，但它声明了一个订阅'
                            f'地址 {feed} —— 请改用「RSS」来源添加它')
        raise FeedError('这一页上找不到带发布时间的文章列表。请确认填的是列表页'
                        '（而不是某一篇文章），以及这一页不需要登录或由脚本渲染')
    entries, seen = [], set()
    for box, url in found:
        if url in seen:
            continue
        title = item_title(box)
        if not title:
            continue
        seen.add(url)
        published = item_published(box, index)
        entries.append({'url': url, 'title': title,
                        'body': shell_body(item_subject(box, title), published, url),
                        'author': '', 'published': published, 'content_kind': 'summary'})
    if not entries:
        raise FeedError('这一页上有文章列表，但一条标题都没解析出来 —— 站点结构'
                        '可能变了，需要适配')
    entries.sort(key=lambda e: e['published'], reverse=True)
    return entries[:MAX_ITEMS]
