# -*- coding: utf-8 -*-
"""同一轮里几个来源同时跑时,「这句话是哪一路说的」。

几个来源各开一条线程跑自己的抓取 → 导出(`pipeline_sources`)。汇报那几处
(`pipeline_state._stage` / `_log`、分段卡片、结果账)的归属按线程认:跑某个来源的那条
线程进门时 `bind(通道)`,之后它报的每一句都算那一路的 —— 归错的话一路的结论会记到另一路
的账上,当日账本拿它去结清别人的旧失败。没绑过的线程(管道主线程跑全库那几步、存量提取
那条线程)说的话归「全库」。

采集器自己开的工作线程不继承绑定(`threading.local` 不跨线程)。从工作线程里报进度时,
分段与结果账各有一道「只有一路开着就算它的」兜底,日志则归「全库」:宁可归错到全库,
不许归到另一个来源头上。

日志按来源各留一份上限(`trim`):否则一路刷屏会把别的来源仅有的几行(往往就是它的
失败原因)挤出去。
"""
from __future__ import annotations

import re
import threading
from contextlib import contextmanager

#: 日志每一类(每个来源各一类,全库那几步合一类)各留多少行。
LOG_KEEP = 40

_local = threading.local()

# 日志行里来源标记的写法:`[11-03 09:00:02] <rss> 检查 9/9 个来源`。时间戳由
# `pipeline_state._stamp` 打在最前面,标记紧跟其后;前端 `pipeLogLine` 按同一个式样拆。
_TAG = re.compile(r"^(\[[^\]]*\] )<([A-Za-z0-9_.:-]+)> ")


def current() -> str:
    """这条线程绑着哪一路(通道名);没绑就是空串 = 全库。"""
    return getattr(_local, "channel", "")


@contextmanager
def bind(channel: str):
    """这一段时间里,这条线程上的汇报都算 `channel` 那一路的。可嵌套,出来时还原。"""
    prev = current()
    _local.channel = channel or ""
    try:
        yield
    finally:
        _local.channel = prev


def tag(msg: str, channel: str | None = None) -> str:
    """给一行日志打上来源标记(不带时间戳)。全库那几步不打。"""
    who = current() if channel is None else channel
    return f"<{who}> {msg}" if who else msg


def who(line: str) -> str:
    """这一行日志是哪一路说的;没有标记(全库、或者升级前的老日志)就是空串。"""
    hit = _TAG.match(line or "")
    return hit.group(2) if hit else ""


def trim(lines: list[str], keep: int = LOG_KEEP) -> list[str]:
    """每一类各留最近 `keep` 行,顺序不变。

    按类各留,不按总数留:否则刷得最快的那一路会把别的来源整段挤掉。
    """
    seen: dict[str, int] = {}
    out: list[str] = []
    for line in reversed(lines):
        k = who(line)
        seen[k] = seen.get(k, 0) + 1
        if seen[k] <= keep:
            out.append(line)
    out.reverse()
    return out
