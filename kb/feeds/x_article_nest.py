# -*- coding: utf-8 -*-
"""一个起点算不算一条 URL 的起点 —— 地址识别那两条正则的左边界判据。

全是纯函数和纯数据,没有模块级可变状态。只回答一个问题:正则命中的这个位置,是作者
写下的一条新地址的开头,还是别人那条 URL 内部的一段字符。

两个方向答错都是永久损坏(`put_items` 是 `ON CONFLICT(key) DO NOTHING`,重复同步补不回来):
- 嵌套答成"不是"(放行)→ `_drop` 把别人那条参考地址从中间剪断,`needs_article` 还为它
  白买一次长文询问,可能把别人那篇文章的全文写成这条推文的观点;
- 不是嵌套答成"是"(拒绝)→ `needs_article` 三条判据都不命中,链接本身当成正文入库,
  自己的长文永久漏抓。
判据因此一律要求可解释(取自 RFC 3986 的字符表和 CommonMark 的行内规则),**不许**是
"某个字符紧贴就拒"这类名单。

`x_article_links` 原样再导出这里的名字,`x_article` 再从它那里导出。
见 docs/decisions/x-article.md。
"""

from __future__ import annotations

import bisect
import re

# 外层 URL 的结构分隔符:候选紧贴在它们右边时,占的正是一个路径段 / 查询值 / 片段的位置。
# 它只是 `_nested` 第②步的一半证据,不是独立的闸,**不许写进正则**:这五个字符在正文里
# 全都另有身份(`全文=<地址>`、`阅读地址/<地址>`、`读过这篇吗?<地址>`),按紧贴的那一个
# 字符一律拒会把作者自己的真地址挡在正则层面(漏认 = 空正文永久固定);一律放行又会动到
# 整条嵌在别人 URL 里的地址(`…/?u=<地址>`、`…/#<地址>`、`…/go/<地址>`)。
_SEPARATORS = '=&/?#'
# 「一条已经开始的 URL 内部能出现的 ASCII 字符」,按 RFC 3986 的字符表取全集(下面四段
# 字面量照 unreserved / pct-encoded / sub-delims / gen-delims 分开写)。
# - 和 `_URL_CHARS` 不是一份,**不许合并**:那一份是②档的禁止集,这一份是 `_nested` 往左
#   追外层起点时能跨过的字符。
# - 少认一个字符,外层起点就追不回来(扫描会一路跨过路径、authority 乃至 scheme,所以
#   IPv6 字面量的 `[` `]` 也要认):`_nested` 误答"不是嵌套",别人那条地址被 `_drop` 永久
#   剪断。所以取标准全集,不逐个补样本。
# - 也不许加过头:塞进一个正文里也会出现的字符(汉字、空白)会把句读紧贴的真地址一起
#   判成嵌套(漏认)。`_text_closed` / `_inert` 还依赖这个集合里没有反斜杠和反引号。
# - 已知留着的缝:非 ASCII 的路径(`…/文档#<文章地址>` 照旧被摘)。汉字加不进来 —— 它和
#   放行样本 `参考https://example.org/说明?<文章地址>` 同形;百分号编码之后的写法判得对。
_URL_RUN = frozenset(
    'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~'  # unreserved
    '%'                                                                  # pct-encoded
    "!$&'()*+,;="                                                        # sub-delims
    ':/?#[]@')                                                           # gen-delims
_OUTER_START = re.compile(r'https?://|www\.', re.I)


def _target_closed(tail: str) -> bool:
    """这条 markdown 链接的目标在 `tail` 里就收尾了 —— 第一个不平衡的 `)`。

    取自 CommonMark 对 link destination 的定义:不带尖括号的目标里括号必须成对,第一个
    落单的 `)` 终止它(平衡的括号是路径内容)。

    只许对"紧前是 `](` 的起手式"问这一句:裸 URL 路径里孤立的 `)` 是合法字符
    (`https://example.org/a)b?u=<地址>`),拿这条去问会把一条还开着的外层 URL 误判成
    闭合,别人那条地址被 `_drop` 永久摘掉。
    """
    depth = 0
    for ch in tail:
        if ch == '(':
            depth += 1
        elif ch == ')':
            if not depth:
                return True
            depth -= 1
    return False


# 二分 `_code_spans` 的区间时用的右哨兵:跨度的终点永远 ≤ 行长,所以 `(at, _SPAN_END)`
# 必然排在所有起点为 `at` 的跨度后面。
_SPAN_END = 1 << 62


def _code_spans(line: str) -> tuple[tuple[int, int], ...]:
    """这一行里行内代码跨度占的区间 —— 里面的 `[` / `]` 不是链接结构字符。

    判据逐字取自 CommonMark(code span 的识别排在 link 之前):
    - 一串 N 个反引号开启,下一个恰好 N 个的串闭合(`` `a``b` `` 整条是一个跨度);
    - 找不到那样的闭合串时,这串反引号是字面文本、不构成跨度,后面的 `[` 照旧是结构字符;
    - 跨度外的反斜杠转义有效(`` \\` `` 不开启跨度);跨度里面的反斜杠是字面内容,所以
      找闭合串时**不许**认转义 —— 否则会越过真正的收尾反引号,跨度吃到下一段代码或者
      变成空区间,两个方向分别是自己的长文永久漏抓和别人的地址被剪断。

    范围是本行,和 `_text_closed` 的 `head` 一致;跨软换行的代码跨度因此看不见,这是已知
    留着的缝(线划在"一条链接、一段代码写在一行内")。
    """
    spans: list[tuple[int, int]] = []
    i, n = 0, len(line)
    while i < n:
        if line[i] == '\\':
            i += 2
            continue
        if line[i] != '`':
            i += 1
            continue
        run = i
        while run < n and line[run] == '`':
            run += 1
        fence, k, i = run - i, run, run
        while k < n:
            # 这里不认反斜杠转义(跨度里面的反斜杠是字面内容),见 docstring。
            if line[k] != '`':
                k += 1
                continue
            end = k
            while end < n and line[end] == '`':
                end += 1
            if end - k == fence:
                spans.append((run - fence, end))
                i = end
                break
            k = end
    return tuple(spans)


def _inert(line: str, at: int, spans: tuple[tuple[int, int], ...]) -> bool:
    """这个位置上的 `[` / `]` 不是 markdown 链接的结构字符:被反斜杠转义了,或者落在一段
    行内代码里。

    奇数个连续反斜杠才算转义:`\\[` 是字面左括号,`\\\\[` 是字面反斜杠加一个真的 link text
    起手。

    只有 `_text_closed` 的左半边(本行的自由文本)问这一句;右半边 `tail` 整段落在按
    `_URL_RUN` 吃出来的 run 里,那个集合既没有反斜杠也没有反引号,所以不用问。
    """
    # 二分而不是逐段扫:`spans` 按位置有序、互不重叠,而这个函数对本行每个方括号各调
    # 一次,逐段扫在长正文上是平方级(推文正文能写到两万字)。
    at_or_before = bisect.bisect_right(spans, (at, _SPAN_END)) - 1
    if at_or_before >= 0 and at < spans[at_or_before][1]:
        return True
    slashes = 0
    while at - slashes and line[at - slashes - 1] == '\\':
        slashes += 1
    return slashes % 2 == 1


def _text_closed(head: str, tail: str) -> bool:
    """这个起手式落在一段 markdown 链接的显示文字里,而那段显示文字在候选之前就收尾了
    —— 它不是一条 URL 的起点,是显示文字里的字。

    判据取自 CommonMark 对 `[text](dest)` 的定义,要两头的证据,缺一头就不是显示文字:
    - 左边(`head`,本行行首到起手式)里有一个还开着的 `[`;
    - 右边(`tail`,起手式到候选)里有一个落单的 `]` 紧跟着 `(`。

    下面每一条都承重,答反的后果都是永久损坏:
    - 左边那一半不能省:落单只说明 `tail` 里没有配对的 `[`;`head` 里没有 `[` 时那个 `](`
      是外层 URL 自己的内容(分享按钮把一段 markdown 塞进 `?text=` 是真实写法,如
      `<https://example.org/share?text=read](<别人的地址>)>`),省掉会把别人的地址剪断。
    - `head` 取本行,不是 run 的左边界,也不是整篇正文。link text 可以装空白和非 ASCII,
      按 run 取会把 `[Visit www.example.org](https://example.org/?q=foo)[article](<真地址>)`
      里那个 `[` 截在外面,自己的长文漏抓;取整篇则正文里任何一个落单的 `[` 都让这道闸
      成立,别人的地址被剪断。已知留着的缝:显示文字跨软换行时照旧判成嵌套。不往段落
      放宽 —— 那会把误判面扩到整段,线划在"一条链接写在一行内"上。
    - 往左数括号时跳过不是结构字符的方括号(`_inert`:被转义的、落在闭合的行内代码里
      的),否则一个字面 `[` 会被当成显示文字的开头,别人的地址被剪断。未转义的落单 `[`
      照旧算数。
    - 右边不问 `_inert`:`tail` 落在 run 里,`_URL_RUN` 没有反斜杠也没有反引号。
    - 右边要数深度:`https://example.org/share?text=[read](<别人的地址>)` 里那个 `](` 的
      `[` 在起手式之后、配对,外层 URL 还开着,照旧判嵌套。
    - `]` 后面必须紧跟 `(`:路径里的 `]` 是合法 URL 字符(`https://example.org/a]b?u=<地址>`),
      不要求紧跟会把一条还开着的外层 URL 误判成显示文字。
    - 第一个落单的 `]` 定胜负,不再往后找:它不紧跟 `(` 时返回 False、照旧判嵌套,方向上
      偏向保护别人的地址。
    """
    if '[' not in head:
        return False
    spans = _code_spans(head) if '`' in head else ()
    pending, standing = 0, False
    for at in range(len(head) - 1, -1, -1):
        ch = head[at]
        if ch not in '[]' or _inert(head, at, spans):
            continue
        if ch == ']':
            pending += 1
        elif pending:
            pending -= 1
        else:
            standing = True
            break
    if not standing:
        return False
    depth = 0
    for i, ch in enumerate(tail):
        if ch == '[':
            depth += 1
        elif ch == ']':
            if depth:
                depth -= 1
            else:
                return tail[i + 1:i + 2] == '('
    return False


def _nested(m: re.Match) -> bool:
    """这个匹配是嵌在别人那条 URL 里,不是这条推文自己写的地址。

    它是起点那一头唯一的判据,两档候选一视同仁地过。三步:

    ①紧贴左边那一段连续 URL 字符(run)里没有另一条还开着的 URL 的起点 → 不是嵌套。
      那一段就是作者自己写的文字(`全文=<地址>`、`阅读地址/<地址>`、`读过这篇吗?<地址>`)。
      - 只往左吃 URL 合法字符(`_URL_RUN`),不是"数到最近的空白":外层 URL 的结构字符
        必须紧邻它自己那条 URL,而正文里的汉字天然落在字符集外面;数到空白会误拒真地址
        (漏认 = 空正文永久固定)。
      - 起手式只认 `https?://` 和 `www.`(口径同 `daily_refs._autolinked`,大小写不敏感)。
        「裸域名 + 结构字符 + 嵌一条完整 X 地址」这道缝留着,不是真实写法。
      - `](` 只用来分类起手式,**不许用来截断扫描**:它可以是外层 URL 查询值的内容
        (`…/share?text=[read](<别人的地址>)`),而 markdown 产物里相邻几条链接之间没有空白、
        整段连成一个 run。所以往左一路扫到底,再逐个起手式问「它到候选这儿还开着吗」,
        两条收尾判据谁成立都跳过这个起手式、继续找下一个(两道互不冗余):
          - 它是一条链接的目标(紧前是 `](`)→ `_target_closed`;
          - 它落在一段链接的显示文字里 → `_text_closed`(`head` 按本行取,不按 run 取)。
        闭合之后那一段若仍是同一条链接的目标,照旧过第②步:
        `[a](https://example.org/?u=<别人的文章地址>)` 判成嵌套。
      - 多个起手式时取最左那个还开着的:查询串和片段只被空白和 `<` 终止,最左那个一旦
        进了 `?` / `#`,到候选之间的每个字符(包括中间又一条完整 URL)都还在它的值里。
        取末项会把 `…/share?text=Read+https://docs.example.org/+<地址>` 判成不是嵌套。
    ②有外层起点时,看候选占的是不是外层 URL 的一个结构位置。两种证据任一成立即算嵌套,
      两条缺一不可:
      - (a) 紧前那一个字符是 `_SEPARATORS` 之一 —— 路径段 / 查询值 / 片段的位置
        (`?u=<地址>`、`#<地址>`、`&u=<地址>`、`/go/<地址>`);
      - (b) 那个外层起手式之后出现过 `?` 或 `#` —— 候选落在查询串或片段这种不透明的值
        容器里(`?text=Read+<地址>`、`?target=(<地址>)`),值里装着不止一条网址时也一样。
    ③都不成立 → 放行。落在这一档的只有"外层 URL 的路径里用内容字符紧连着写了第二条
      地址"(`https://example.org/doc,<地址>`),人读的时候那就是两条并列的地址。

    已知留着的缝:进了外层的查询串之后再用内容字符紧连一条并列地址
    (`https://a.org/?x=1,<地址>`,中间还夹着另一条完整 URL 时同样)会被 (b) 判成嵌套。
    按 URL 语法它本来就是查询值,而且不是真实写法 —— 人并列写几条地址必然带空白,空白
    是第①步扫描的天然边界。线划在"查询串/片段是不透明值容器、路径是层级结构"上。

    三条判据都是切分、不是 markdown 解析,不要引入解析器。
    """
    text, start = m.string, m.start()
    if not start:
        return False
    # 从右往左逐字走,不在左半边做 `re.search`:后者在长正文上是平方级。
    i = start
    while i and text[i - 1] in _URL_RUN:
        i -= 1
    run, line = text[i:start], text.rfind('\n', 0, start) + 1
    for outer in _OUTER_START.finditer(run):
        head, tail = text[line:i + outer.start()], run[outer.end():]
        if head.endswith('](') and _target_closed(tail):
            continue
        if _text_closed(head, tail):
            continue
        return text[start - 1] in _SEPARATORS or any(c in '?#' for c in tail)
    return False
