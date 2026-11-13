# -*- coding: utf-8 -*-
"""分段加载(React 流式渲染)的页面:认出「有一段内容还悬着」,不猜它最后换没换上去。

服务端分段吐页面时,先吐的那一段里留着占位(`<template id="B:n">`,后面跟着占位期间露在外面
的替身;分段里再分段的占位是 `P:k`),后到的内容放在文末的 `<div hidden id="S:m">` 里,由页面
自带的一段脚本把它换到占位上 —— 也可能不换(那一段在服务端渲染失败时,脚本把后到的内容扔掉、
留着替身)。

**所以这种页面上同一个位置有两份内容,显示哪一份只有浏览器跑过脚本才知道。** 这里不执行脚本,
也**不许看脚本的写法去推断换没换**:要推得对,得证明那句指令之前页面上没有任何别的脚本动过
它用的名字,而真实页面上那句指令前面总有十几段读不懂的脚本。照着猜的后果是原网页明明显示着
的一段被换掉,没有任何提示。认出这个形状就交给调用方按「确认不了」处理(`readable._extract`),
要正文走从浏览器里拿渲染结果的那条路。硬约束见 `docs/decisions/fulltext.md`。
"""
from __future__ import annotations

import re

# 这套协议自己的编号:占位 `B:` / `P:`,后到的内容 `S:`,十六进制,前面可以带应用配的前缀。
_SPOT = re.compile(r'[BP]:[0-9a-f]+$')
_HELD = re.compile(r'S:[0-9a-f]+$')


def pending(soup) -> bool:
    """树上是不是既有占位、又有等着换上去的内容。

    两样都在才算:只有藏着的内容、没有占位,它没处可换,照普通的隐藏元素读;只有占位、内容没到,
    页面上显示的就是替身。**只看 `id`,不看标签和 `hidden`**:换的那段脚本是按 `id` 找节点的,
    别的都不查 —— 判窄了漏掉一张,就是照两份内容都在的树去读。
    """
    spot = held = False
    for tag in soup.find_all(id=True):
        name = tag['id'] if isinstance(tag['id'], str) else ''
        spot = spot or bool(_SPOT.search(name))
        held = held or bool(_HELD.search(name))
        if spot and held:
            return True
    return False
