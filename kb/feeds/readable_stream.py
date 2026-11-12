# -*- coding: utf-8 -*-
"""流式渲染(React)的页面:把后到的那几段放回它们的占位上,得到浏览器里显示的那棵树。

服务端分段吐页面时,先吐的那一段里留着占位,后到的内容放在文末的 `<div hidden id="S:m">` 里,
跟着一句内联脚本写明它换掉谁:

- `$RC("B:n","S:m")`:`<template id="B:n">` 起、到配对的 `<!--/$-->` 止是占位期间露在外面的
  替身(骨架屏、只有头一条的列表),整段换成 `S:m` 里的内容;
- `$RS("S:m","P:k")`:`S:m` 里的内容放到 `<template id="P:k">` 的位置上。

**这是页面自己写明的替换关系,照做就是,不许拿它当成「藏着的一份副本」去跟露着的那份比谁更像
正文**:不替换的话同一段内容在树上有两份,提取器只能猜,而「藏着」「大半相同」都证明不了哪一份
是整篇(藏着的可以只是摘要,露着的可以只是替身)。只认内联脚本这一种写法;认不出来的页面原样
不动,交给提取器按普通页面读。硬约束见 `docs/decisions/fulltext.md`。
"""
from __future__ import annotations

import re

from bs4 import Comment

# 一句替换指令。编号是十六进制;前面可以带应用自己配的前缀(`identifierPrefix`)。
_CALL = re.compile(r'\$R([CS])\("([^"]*[BS]:[0-9a-f]+)","([^"]*[SP]:[0-9a-f]+)"')
_OPENS = frozenset(('$', '$?', '$!'))
_CLOSE = '/$'


def settle(soup, html: str) -> None:
    """照页面里的替换指令把树改成浏览器里显示的样子。指令按出现的先后做(后面的会用到前面的结果)。"""
    calls = _CALL.findall(html) if '$R' in html else []
    if not calls:
        return
    ids = {}
    for tag in soup.find_all(id=True):
        ids.setdefault(tag['id'], tag)
    for kind, one, two in calls:
        content, spot = (ids.get(two), ids.get(one)) if kind == 'C' else (ids.get(one), ids.get(two))
        # 两头都得是这套写法自己的形状:内容藏在带 `hidden` 的容器里,占位是一个 `<template>`。
        if content is None or spot is None or not content.has_attr('hidden') or spot.name != 'template':
            continue
        content.extract()
        if kind == 'C':
            for node in fallback(spot):
                node.extract()
        for child in list(content.contents):
            spot.insert_before(child)
        spot.decompose()


def fallback(spot) -> list:
    """占位后面的替身:一直到配对的 `<!--/$-->`。找不到配对的收尾就一个都不算(留着重复,
    不冒丢内容的险)。"""
    found, depth = [], 0
    for node in spot.next_siblings:
        if isinstance(node, Comment):
            if node == _CLOSE:
                if not depth:
                    return found
                depth -= 1
            elif node in _OPENS:
                depth += 1
        found.append(node)
    return []
