# -*- coding: utf-8 -*-
"""一份 HTML 里要建成树的那部分有多大(`readable.MAX_HTML` 那条线量的就是它)。

单独一个文件:它只走标签流、不建树,跟正文提取的判据没有共用的东西。硬约束见
`docs/decisions/fulltext.md`。
"""
from __future__ import annotations

import re

# `readable.MAX_HTML` 量的是「要建成树的那部分」,不是整份文件有多长(`markup_size`):脚本和样式的内容
# 是原始文本,不建树。**不变量:扣掉的那部分不许超过 html.parser 会当成原始文本的范围;
# 判不准只许多算,不许少算**(少算 = 预算形同虚设,多算顶多拒掉一篇)。所以不许用无上下文的
# 正则去认,要真的走一遍标签流:认注释、认声明、按 html.parser 的规矩确认开标签收口。
# 游标只进不退,O(len);只在整份超线时才扫。
#: 标签里「值的界符或标签收口」那几个字符。**`=` 也要认**:引号只有紧跟在 `=` 后面
#: 才是值的界符 —— `<div don't>` 里那个撇号是属性名的一部分,真解析器在 `>` 处收口。
_ATTR_OR_END = re.compile(r'[>"\'=]')
#: 标签名。字符集照 html.parser 的 `tagfind_tolerant`。
_TAG_NAME = re.compile(r'[a-zA-Z][^\s/>\x00]*')
#: 原始文本元素的闭标签。**宽着收**:早一点认出结束 = 少扣一点 = 偏向拒稿那一头。
_RAW_CLOSE = {'script': re.compile(r'</\s*script', re.I),
              'style': re.compile(r'</\s*style', re.I)}


def _tag_end(html: str, lt: int) -> tuple[int, bool] | None:
    """这个开标签收口在哪:`(">" 的下标, 是不是自闭合)`。拿不准返回 None。

    按 html.parser 的起始标签文法走,不按直觉:
    - 引号只有紧跟 `=` 才是值的界符(`<div don't>` 的撇号在属性名里);
    - 引号没收口、或者收口之后紧跟着不该跟的东西,整个标签就不算标签:真解析器把这一段
      当文本发出去、不进 cdata。返回 None,调用方一个字节都不扣。
    """
    at, after_equals = lt + 1, False
    while (hit := _ATTR_OR_END.search(html, at)) is not None:
        char = hit.group()
        if char == '>':
            return hit.start(), html[hit.start() - 1] == '/'
        if char == '=':
            after_equals, at = True, hit.end()
            continue
        if not after_equals:
            at = hit.end()
            continue
        quoted = html.find(char, hit.end())
        if quoted < 0 or html[quoted + 1:quoted + 2] not in ('', ' ', '\t', '\n', '\r',
                                                            '\x0c', '/', '>'):
            return None
        at, after_equals = quoted + 1, False
    return None


def markup_size(html: str) -> int:
    """这份 HTML 里要建成树的那部分有多大(扣掉脚本和样式的内容)。

    不变量见 `_ATTR_OR_END` 上面那段:拿不准一律不扣 —— 认不出的标签直接收工(剩下的全算真标记)。
    """
    total, raw, at = len(html), 0, 0
    while (lt := html.find('<', at)) >= 0:
        if html.startswith('<!--', lt):
            # 注释整段跳过,但它的字节照旧算真标记:注释里的 `<script>` 不开原始文本模式。
            if (end := html.find('-->', lt + 4)) < 0:
                break
            at = end + 3
            continue
        if html.startswith('<!', lt) or html.startswith('<?', lt):
            if (end := html.find('>', lt + 2)) < 0:
                break
            at = end + 1
            continue
        closing = html.startswith('</', lt)
        name = _TAG_NAME.match(html, lt + 2 if closing else lt + 1)
        if name is None:
            at = lt + 1                  # `<` 后面不是标签名 = 这就是正文里的一个尖括号
            continue
        if (closed := _tag_end(html, lt)) is None:
            break
        gt, selfclosing = closed
        at = gt + 1
        # 自闭合的 `<script/>` 不开原始文本模式(html.parser 走的是 `handle_startendtag`)。
        if closing or selfclosing or name.group().lower() not in _RAW_CLOSE:
            continue
        if (end := _RAW_CLOSE[name.group().lower()].search(html, at)) is None:
            # 没有闭合标签 = 剩下的整份都是这一段的内容(html.parser 也是这么收场的)。
            raw += total - at
            break
        raw += end.start() - at
        at = end.end()
    return total - raw
