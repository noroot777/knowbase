# -*- coding: utf-8 -*-
"""流式渲染(React)的页面:把后到的那几段放回它们的占位上,得到浏览器里显示的那棵树。

服务端分段吐页面时,先吐的那一段里留着占位,后到的内容放在文末的 `<div hidden id="S:m">` 里,
跟着一句内联脚本写明它换掉谁:

- `$RC("B:n","S:m")`:`<template id="B:n">` 起、到配对的 `<!--/$-->` 止是占位期间露在外面的
  替身(骨架屏、只有头一条的列表),整段换成 `S:m` 里的内容;
- `$RS("S:m","P:k")`:`S:m` 里的内容放到 `<template id="P:k">` 的位置上。

**这是页面自己写明的替换关系,照做就是,不许拿它当成「藏着的一份副本」去跟露着的那份比谁更像
正文**:不替换的话同一段内容在树上有两份,提取器只能猜,而「藏着」「大半相同」都证明不了哪一份
是整篇(藏着的可以只是摘要,露着的可以只是替身)。

**页面上出现这几个字不等于浏览器执行过它**(注释里、代码示例里、脚本的字符串里、不执行的
`<script type="text/plain">` 里都可以有)。**指令只从解析出来的树上认,不在 HTML 原文里搜**,而且
只认说得清的那一种:一个会执行的内联脚本(`_runs`),整段只由 `$R…` 的定义和调用组成,调用是
顶层的一句,它调的那个函数在它之前定义过。脚本不执行、不求值,只看写法;看不懂的写法(正则、
模板字符串、注释、别的语句)整段脚本不认。认不出来的页面原样不动,交给提取器按普通页面读。
硬约束见 `docs/decisions/fulltext.md`。
"""
from __future__ import annotations

import re

from bs4 import Comment

# 段的开头和收尾(注释节点的内容),跟页面自带的那段运行时数的是同一组。
_OPENS = frozenset(('$', '$?', '$~', '$!', '&'))
_CLOSES = frozenset(('/$', '/&'))
# 会执行的内联脚本:`type` 是这几种之一(模块脚本不算 —— 它延后执行,给没声明过的名字赋值还会抛),
# 身上只有这几种属性或者 `data-*`。属性按白名单认:`src`(内联的那段不跑)、`nomodule`、`language`、
# `for` / `event` 各有各的不执行的情形,没列在这里的一律当成不会执行。
_RUNS = frozenset(('', 'text/javascript', 'application/javascript'))
_ATTRS = frozenset(('type', 'nonce', 'id', 'class', 'async', 'defer'))
# 浏览器把这些元素里面的东西当文字或者压根不跑,而 html.parser 照样解析出 `<script>`。
_INERT = frozenset('template noscript textarea title xmp iframe noembed noframes plaintext svg math'.split())
_NAME = r'\$R[A-Za-z]*'
_DECLARE = re.compile(rf'function ({_NAME})\(')
_ASSIGN = re.compile(rf'({_NAME})=(?!=)')
_INVOKE = re.compile(rf'({_NAME})\(')
# 替换指令的头两个实参:占位和内容的 id。编号是十六进制,前面可以带应用自己配的前缀。
_IDS = re.compile(r'\$R([CS])\("([^"\\\s]*[BS]:[0-9a-f]+)","([^"\\\s]*[SP]:[0-9a-f]+)"[,)]')
# 运行时搬内容用的那个调用。页面定义的 `$R…` 里一处都没有它,那就不是这套运行时。
_MOVES = 'insertBefore'


def _statements(source: str) -> list[tuple[str, str]] | None:
    """按顶层分号切成一句一句 `(原文, 把字符串内容掏空之后的代码)`;看不懂的写法返回 None。

    认的只有引号字符串和三种括号。斜杠(正则、除号、注释分不清)、反引号、没收口的引号和括号
    一律算看不懂:那之后哪些字在字符串里、哪一句在顶层都说不准了。
    """
    out, raw, code, depth, at = [], [], [], 0, 0
    while at < len(source):
        ch = source[at]
        if ch in '"\'':
            end = at + 1
            while end < len(source) and source[end] != ch:
                if source[end] == '\n':
                    return None
                end += 2 if source[end] == '\\' else 1
            if end >= len(source):
                return None
            raw.append(source[at:end + 1])
            code.append(ch + ch)
            at = end + 1
            continue
        if ch in '`/':
            return None
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth -= 1
            if depth < 0:
                return None
        if ch == ';' and not depth:
            out.append((''.join(raw).strip(), ''.join(code).strip()))
            raw, code = [], []
        else:
            raw.append(ch)
            code.append(ch)
        at += 1
    if depth:
        return None
    out.append((''.join(raw).strip(), ''.join(code).strip()))
    return [pair for pair in out if pair[0]]


def _spans(code: str, opener: str) -> bool:
    """`code` 里头一个 `opener` 括号配对的那一个收尾,是不是正好落在最后一个字符上。"""
    start, depth = code.find(opener), 0
    for at in range(max(start, 0), len(code)):
        depth += (code[at] in '([{') - (code[at] in ')]}')
        if not depth:
            return start >= 0 and at == len(code) - 1
    return False


def _read(source: str, known: dict, state: dict) -> list[tuple[str, str, str]] | None:
    """一段脚本里真会执行的替换指令 `(C 或 S, 头一个实参, 第二个实参)`;这段脚本不认时返回 None。

    `known` 记着到这段脚本为止每个 `$R…` 名字是不是函数(跨脚本累计);`state['moves']` 记着这些
    函数里出现过搬内容的调用没有。整段只许有三种顶层语句:`$R…=…`、`function $R…(…){…}`、
    `$R…(…)`。有一句别的就整段不认,连它的定义也不算数 —— 那一句做了什么、抛没抛异常都不知道。
    """
    statements = _statements(source)
    if not statements:
        return None
    steps = []
    for raw, code in statements:
        if (found := _DECLARE.match(code)) and _spans(code, '{'):
            steps.append(('define', found[1], code))
        elif found := _ASSIGN.match(code):
            body = code[found.end():]
            steps.append(('define', found[1], code) if body.startswith('function(') and _spans(body, '{')
                         else ('unset', found[1], ''))
        elif (found := _INVOKE.match(code)) and _spans(code, '('):
            steps.append(('call', found[1], raw))
        else:
            return None
    calls, mine, moves = [], dict(known), state['moves']
    for kind, name, text in steps:
        if kind == 'call':
            if not mine.get(name):
                break                             # 调一个不是函数的名字:抛异常,这段脚本后面的不跑
            if moves and (ids := _IDS.match(text)):
                calls.append(ids.groups())
        else:
            mine[name] = kind == 'define'
            moves = moves or _MOVES in text
    known.clear()
    known.update(mine)
    state['moves'] = moves
    return calls


def _runs(script) -> bool:
    if any(name not in _ATTRS and not name.startswith('data-') for name in script.attrs):
        return False
    if (script.get('type') or '').strip().lower() not in _RUNS:
        return False
    return not any(parent.name in _INERT for parent in script.parents)


def scripts(soup) -> list[tuple]:
    """页面上认得出的指令脚本,按执行的先后:`(那段脚本, 它里面真会执行的替换指令)`。"""
    known, state, out = {}, {'moves': False}, []
    for script in soup.find_all('script'):
        if _runs(script) and (calls := _read(script.string or '', known, state)) is not None:
            out.append((script, calls))
    return out


def settle(soup, html: str) -> None:
    """照页面里的替换指令把树改成浏览器里显示的样子。指令按执行的先后做(后面的会用到前面的结果)。"""
    calls = [(*call, script) for script, found in (scripts(soup) if '$R' in html else []) for call in found]
    if not calls:
        return
    ids, order = {}, {}
    for at, tag in enumerate(soup.find_all(True)):
        order[id(tag)] = at
        if tag.has_attr('id'):
            ids.setdefault(tag['id'], tag)
    for kind, one, two, script in calls:
        content, spot = (ids.get(two), ids.get(one)) if kind == 'C' else (ids.get(one), ids.get(two))
        # 两头都得是这套写法自己的形状:内容藏在带 `hidden` 的容器里,占位是一个 `<template>`;
        # 而且都得写在这段脚本前面 —— 脚本跑的时候,它后面的东西还不在页面上。
        if content is None or spot is None or not content.has_attr('hidden') or spot.name != 'template':
            continue
        if max(order[id(content)], order[id(spot)]) > order[id(script)]:
            continue
        content.extract()
        if kind == 'C':
            for node in fallback(spot):
                node.extract()
        for child in list(content.contents):
            spot.insert_before(child)
        spot.decompose()


def fallback(spot) -> list:
    """占位后面的替身:一直到配对的收尾注释。找不到配对的收尾就一个都不算(留着重复,不冒丢
    内容的险)。"""
    found, depth = [], 0
    for node in spot.next_siblings:
        if isinstance(node, Comment):
            if node in _CLOSES:
                if not depth:
                    return found
                depth -= 1
            elif node in _OPENS:
                depth += 1
        found.append(node)
    return []
