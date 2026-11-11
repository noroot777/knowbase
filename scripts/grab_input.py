# -*- coding: utf-8 -*-
r"""手动收录那条命令行入口的输入层:一行一条地址,原样交出去。

这一层只认「这一行整个是不是一条地址」,不认地址合不合法 —— 后者只有后端
`grab.normalize` 那一份口径说得准。

这里不从一段文字里挑链接:调用方是大模型(skill `kb-grab`),挑地址是它那一步的活。
自己从文字里找链接的正确性判据等于 CommonMark 规范,而猜错不可恢复(`put_items` 是
`ON CONFLICT DO NOTHING`,收错一篇写死在库里)。见 `docs/decisions/link-grab.md` 的
「为什么输入层不解析 Markdown」。

不合格的那一行是整体报错(`NotAnAddress`),不跳过、也不原样发:
- 跳过等于断言「这几行没有地址」,用户要收的那一条可能正夹在里面,静默漏掉。
- 原样发会部分成功,用户看不出哪条算哪条。
- 报错的代价只是重贴一次。三者里只有它不丢东西。
"""
from __future__ import annotations

import re

#: 「这一行整个就是一条地址」,判据只有这一份。协议名钉死 http/https:别的后端收不了。
WHOLE_LINE = re.compile(r'^https?://\S+$', re.I)

#: 回显那一行时截到多长。剪贴板里可能是一整篇文章,整行打出来会淹掉后面那句出路。
_SNIP = 120


class NotAnAddress(ValueError):
    """标准输入里有一行不是一条地址。失败关闭:一个请求都不发。

    带着行号和那一行的开头 —— 「第几行」是用户唯一能据以改输入的信息。
    """

    def __init__(self, line_no: int, line: str) -> None:
        self.line_no, self.line = line_no, line
        shown = line if len(line) <= _SNIP else line[:_SNIP] + '…'
        super().__init__(
            f'标准输入第 {line_no} 行不是一条地址:「{shown}」\n'
            '这条入口只收一行一条地址。要从一段文字里挑出链接,交给大模型挑'
            '(它会一条一个参数传进来),或者用网页端的「手动收录」。')


def whole_line(line: str) -> bool:
    """这一行整个就是一条地址吗(是的话原样交后端,一个字符都不动)。"""
    return bool(WHOLE_LINE.match(line))


def dedupe(items) -> list[str]:
    """按出现顺序去重,空串丢掉。集合判在不在、列表保顺序(输入可能上万条,不用 `not in 列表`)。"""
    out: list[str] = []
    seen: set[str] = set()
    for one in items:
        if one and one not in seen:
            seen.add(one)
            out.append(one)
    return out
