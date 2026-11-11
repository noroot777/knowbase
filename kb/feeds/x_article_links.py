# -*- coding: utf-8 -*-
"""X 文章地址的识别,和把它从推文正文里摘掉。

只回答两个问题:①这一条要不要去问一次长文(`needs_article`);②问到之后,正文开头留什么
(`lead_text`,连同它的对偶 `quote_lines` —— 收回 `lead_text` 滤掉的那几行转推上下文)。
两个问题共用同一份地址识别(两条正则 + 起点闸 + 尾巴),必须待在一起:各写一份必然漂,
而后果是空正文或者作者的字永久消失(`put_items` 是 `ON CONFLICT(key) DO NOTHING`)。
起点闸那一族(`_nested` 和它的零件)排在最前面。

两个消费方的方向正好相反,每一条规则的取舍都按它算:`needs_article` 是 `search`(漏认 =
空正文永久固定,宁可认宽),`lead_text` 是 `sub`(多删 = 作者写的字永久消失,宁可少删)。

`x_article` 原样再导出这里的名字。
"""

from __future__ import annotations

import bisect
import re

# ---- 起点判据:正则命中的这个位置,是作者写下的一条新地址的开头,还是别人那条 URL 内部的一段字符 ----
# 两个方向答错都是永久损坏(`put_items` 是 `ON CONFLICT(key) DO NOTHING`,重复同步补不回来):
# - 嵌套答成「不是」(放行)→ `_drop` 把别人那条参考地址从中间剪断,`needs_article` 还为它白买一次
#   长文询问,可能把别人那篇文章的全文写成这条推文的观点;
# - 不是嵌套答成「是」(拒绝)→ `needs_article` 三条判据都不命中,链接本身当成正文入库,自己的长文
#   永久漏抓。
# 判据因此一律要求可解释(取自 RFC 3986 的字符表和 CommonMark 的行内规则),**不许**是「某个字符
# 紧贴就拒」这类名单。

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

# ---- 地址识别的两条正则,和把地址从正文里摘掉 ----

# 一条 URL 写在推文正文里时,它从哪儿起算。两条正则里的 `x.com` / `twitter.com` / `t.co`
# 只是一段字符,不要求它是主机名:不加起点判据,`https://fxtwitter.com/…`、
# `https://help.x.com/…`、`https://example.org/docs/x.com/…` 这类外部地址会从中间被当成
# 起点、后半截被 `sub` 掉,而 `DO NOTHING` 让这种删除永久固定。
#
# 判据按候选自己带不带 scheme 分成两档(合成一档会把省略号、波浪号紧贴的真地址拒掉 ——
# `.` `~` 既是域名的一部分,也是作者的标点):
# ①自带 scheme 的候选:起点那一头在正则里一个字符都不限,全交给 `_nested` 按上下文判
#   (`https://` 本身就宣告一条新 URL 开始,要排的只有"它嵌在另一条 URL 里")。
# ②裸域名的候选(`_BARE_HEAD`):起点就是主机名的第一个字符,域名后缀和路径嵌套都要排,
#   禁止集是 `_URL_CHARS`。代价是"标点 + 裸域名"一律被拒,取舍是故意的:裸写法不是 X
#   展开出来的形态,而域名后缀误认会把别人的文章记成这条推文的内容。
#   `_nested` 对两档一视同仁地跑(判据只有一份),在这一档上只可能多拒。
#
# - 禁止集必须逐个列出 ASCII,**不许写 `\w`**:str 模式下它是 Unicode 的,真地址会被自己
#   前面那个汉字挡住(漏认 = 空正文永久固定)。
# - `:` 两档都放行:`参考:https://x.com/…/article/1` 里那条地址是真的。
# - 不改成「先切出 URL 再 `urlsplit` 校验主机名」:那只是把同一个边界问题挪到切分那一步。
# - `_URL_CHARS` 和上面的 `_URL_RUN` 管的不是一件事,不许合并(见那边的注释)。
_URL_CHARS = r'A-Za-z0-9._~%+/=&?#@\-'
_BARE_HEAD = r'(?<![' + _URL_CHARS + r'])'
_URL_HOST = r'(?:https?://|' + _BARE_HEAD + r')'
# 一条 URL 写在推文正文里时,它的尾巴能长到哪儿(查询串、片段、尾斜杠)。两条正则都拿去
# `sub`,所以这里多认一个字符就是把作者写的字永久删掉一个。两道各挡一类,缺一不可:
# ①字符类只收 URL 的 ASCII 合法字符,中文天然落在外面。**不许写 `\S` 或 `\w`**(str 模式下
#   `\w` 也是 Unicode 的)。
# ②结尾必须落在"不像句读"的那一档(窄集比宽集少了 `.` `,` `;` `:` `!` `?` 和闭括号):
#   这些字符在 URL 中间算数,贴在尾巴上的那一个是作者的标点。
# `[/?#]` 后面要求至少一个字符(尾斜杠那一支单列),否则 `Did you read <url>?` 句末那个
# 问号会被当成空查询串吞掉。
_URL_TAIL = r'(?:[/?#][A-Za-z0-9_\-=&%.~+/?#:;,!]*[A-Za-z0-9_\-=&%~+/]|/)?'
# 正文里那条指向长文的裸链接(feedgrab 的产物正文就是它)。两种路径形式都要认:
# `/i/article/<article_id>`(t.co 展开出来的)和 `/<handle>/article/<tweet_id>`(X 自己 302
# 到的规范形式,也是 `article_page()` 生成的地址)—— 展开成哪一种由上游和 X 说了算,漏认
# 一种时那条链接本身会被当成正文入库,永久改不回来。
# - 地址主体宁可认宽(多认 = 最坏一次白跑的询问),但 handle 的字符类不许放宽(同
#   `_STATUS` / `_ARTICLE_PATH` 的 `[A-Za-z0-9_]{1,20}`):这条正则在 `lead_text` 里是拿去
#   `sub` 的,认宽了会把推文里真实的字删掉。
# - 尾巴反过来要收窄(`_URL_TAIL`):它只影响 `sub`,对 `search` 的真假没有影响。
# - 起点那一头(`_URL_HOST` + `_nested`)两个消费方一起收窄:被排掉的本来就不是这条推文
#   自己写的地址。但不能是"禁掉某几个字符紧贴"(省略号、句末问号、等号都会挡住真地址),
#   所以①档的起点在正则里不限,全交给 `_nested`。
_ARTICLE_LINK = re.compile(
    _URL_HOST + r'(?:x|twitter)\.com/[A-Za-z0-9_]{1,20}/article/\d+' + _URL_TAIL)
# t.co 短链:浏览器通道偶尔把它留在正文里。短码只有 ASCII,不许写 `\w+`(会把紧跟的中文
# 说明整段吞掉)。
_TCO = re.compile(r'https?://t\.co/[A-Za-z0-9_]+' + _URL_TAIL)

# 文章页的地址 = 推文地址把 `/status/` 换成 `/article/`,这是 X 自己的规范形式
# (`/i/article/<article_id>` 会 302 到它)。后路靠它成立:`article_id` 只出现在接口回包里,
# 而后路要在接口不可用时跑,手里只有推文 URL。
_ARTICLE_PATH = re.compile(r'^(https://(?:x|twitter)\.com/[A-Za-z0-9_]{1,20})/status/(\d+)')


def _first(pat: re.Pattern, text: str) -> re.Match | None:
    """第一个不是嵌在别人 URL 里的匹配。`needs_article` 判据① 的入口。"""
    return next((m for m in pat.finditer(text) if not _nested(m)), None)


def _drop(pat: re.Pattern, text: str) -> str:
    """只摘掉不是嵌在别人 URL 里的那些匹配,别人的地址一个字不动。

    和 `_first` 共用 `_nested`:"这个起点算不算一条新 URL 的起点"只能有一份口径。
    """
    return pat.sub(lambda m: ' ' if not _nested(m) else m.group(0), text)


def lead_text(body: str) -> str:
    """把正文里「这条推文自己说的话」摘出来:去掉转推上下文那行和光秃秃的链接。

    三样东西不算"说了话":转推的那行 `> 上下文`、指向长文的裸链接、t.co 短链。剩下的决定
    这一条要不要去补正文,补到之后也作为开头留在正文里。

    - 「指向长文的裸链接」和 `needs_article` 判据① 是同一条正则(`_ARTICLE_LINK`):少认
      一种形式,那条地址会原样留在正文开头。
    - 摘掉的只能是那条地址本身,紧挨着它的标点和文字一个都不许动(尾巴的口径在
      `_URL_TAIL`;中文不带空格,"吃到下一个空白为止"会把整句删掉)。
    - 左边同理:起点必须是一条 URL 的起点(`_URL_HOST` + `_nested`)。别人家的地址、整条
      嵌在别人查询串/片段里的地址一个字不动;句末问号紧贴的那条是作者自己的地址,照摘。
    """
    lines = [ln for ln in (body or '').splitlines() if not ln.lstrip().startswith('>')]
    return _drop(_TCO, _drop(_ARTICLE_LINK, '\n'.join(lines))).strip()


def quote_lines(body: str) -> str:
    """把正文里的转推/引用上下文摘出来 —— 就是 `lead_text` 滤掉的那几行 `> …`。

    那一行是「谁转发了这篇文章」的唯一记录(`x_browser._entry` 把它放在正文开头,它决定
    这一条是不是本人的观点),补完文章正文不能把它丢掉(`DO NOTHING` 之下缺了补不回来)。
    两半各摘各的,再和文章正文按原顺序合并:上下文 → 介绍 → 正文。
    """
    keep = [ln for ln in (body or '').splitlines() if ln.lstrip().startswith('>')]
    return '\n'.join(keep).strip()


def article_page(url: str) -> str:
    """推文 URL → 文章页 URL。认不出来返回空串。"""
    m = _ARTICLE_PATH.match((url or '').strip())
    return f'{m.group(1)}/article/{m.group(2)}' if m else ''


# 时间线采集给这条推文挂的「它带着一张长文卡片」信号(`x_browser._COLLECT_JS` 从 DOM 里读)。
# 它只是信号,地址不用它:文章页地址由推文自己的 URL 推出来(见 `article_page`),"有没有
# 长文"由接口/页面那一侧给。所以信号误判的代价只是一次白跑的询问,不会把别人的文章记到
# 这条推文头上。
HINT = 'article_hint'


def _strip_hint(entry: dict) -> dict:
    """摘掉那个内部信号键 —— 它不进 `feed_items`:`put_items` 把整份条目哈希成
    `content_hash`,多一个只有采集期间才有意义的键会让同一条推文在两条通道上算出不同的
    哈希。"""
    return {k: v for k, v in entry.items() if k != HINT} if HINT in entry else entry


def needs_article(entry: dict) -> bool:
    """这一条要不要去问一次长文。三条,各管一种形态:

    ①正文里明写着一条文章地址(确定的信号,哪怕作者还写了别的话)。两种路径形式都算
      (见 `_ARTICLE_LINK`);紧贴在它前面的标点一个都不许挡住它(口径在 `_URL_HOST` 和
      `_nested`);整条嵌在别人 URL 里的不算 —— 那是别人的文章。
    ②时间线上看见了那张长文卡片(`HINT`):浏览器通道上 X 把链接改渲染成卡片,「一句介绍
      + 一张卡片」的推文正文非空,没有别的信号。
    ③推文自己一个字都没说:卡片那条路上作者没写介绍。纯图、纯视频推文也满足它,这是
      故意的 —— 问一次的答复正好把它们分开(返回 None = 它没有长文)。

    不拿「正文里有 t.co 短链」当信号:那可能是图片、引用推、任意外链,等于给一大半推文
    各买一次调用。
    """
    if not entry.get('url'):
        return False
    body = entry.get('body') or ''
    if _first(_ARTICLE_LINK, body):
        return True
    return bool(entry.get(HINT)) or not lead_text(body)
