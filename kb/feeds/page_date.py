# -*- coding: utf-8 -*-
"""列表页上的发布时间:一段文字怎么读,以及整页一次把它们索引起来。

**硬约束在 `docs/decisions/page-list.md` 第一节 —— 改这块之前先读那一份。**

这个模块不认识链接、分组、记录容器,只认文字和节点区间。

整页建一次索引、之后按区间查,不许每问一次就扫一遍子树:上移要逐层问祖先,逐个问一律是
二次的,按节点记备忘也挡不住(每个节点只算一次,不保证它的后代只被遍历固定次数)。
- 整页所有文本节点按文档顺序归一化空白、用单空格连成一串 `text`,每个节点记下自己那段的
  `[lo, hi)`。对正常的记录容器,这一串和 `' '.join(node.get_text(' ').split())` 逐字相同;
  不保证任意节点都相同(`CData` 和 `script`/`style`/`template`/`rt` 自己的文本这里不读,
  它们不是记录容器)。
- 四个日期正则各在 `text` 上 `finditer` 一次;查一个节点 = 在它区间里二分找第一个命中。
不变量:`O(页面)` 建一次、`O(log n)` 查一次,同一片子树只被遍历固定次数,不依赖"日期形状
很稀疏"这类输入假设。

候选和提取必须是同一串文字、同一套正则、同一个优先级:日期可以跨文本节点
(`<span>Oct 20,</span><span>2026</span>`),按单个文本节点判候选会漏。
"""

from __future__ import annotations

import re
from bisect import bisect_left
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from bs4 import NavigableString

TZ = ZoneInfo('Asia/Shanghai')

_MONTH = {m: i for i, m in enumerate(
    ['jan', 'feb', 'mar', 'apr', 'may', 'jun',
     'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], 1)}
_ISO = re.compile(r'\b(\d{4})-(\d{1,2})-(\d{1,2})'
                  r'(?:[T ](\d{1,2}):(\d{2})(?::\d{2})?(?:\.\d+)?'
                  r'(Z|z|[+-]\d{2}:?\d{2})?)?')
_CN = re.compile(r'\b(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日')
_MDY = re.compile(r'\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b')
_DMY = re.compile(r'\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})\b')
# 优先级:ISO 最明确,中文次之,英文月名两种写法最后。顺序不许改 —— 一段文字里同时出现
# 两种写法时,换顺序就换了结论。
_PATTERNS = (_ISO, _CN, _MDY, _DMY)


def _day(y: int, m: int, d: int) -> str:
    """`YYYY-MM-DD`,算不成一个真实日期就返回空串(挡住 2 月 30 日那类)。"""
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return ''


def _stamp(pattern, m) -> tuple[bool, str]:
    """一处命中 → `(这一处算不算定局, 时间)`。

    "定局"和"读出来了"是两件事,别合并:`_ISO` / `_CN` 命中就定局,哪怕日子非法
    (`2026-02-30`)也返回空、不再试后面的写法(既有边界);`_MDY` / `_DMY` 命中而月份词
    不认识(`Hello 20, 2026`)时不定局,接着试下一种写法。

    索引查询和 `read_published` 都过这个函数:同一段文字两边必须给同一个答案。
    """
    if pattern is _ISO:
        day = _day(int(m[1]), int(m[2]), int(m[3]))
        if not day or not m[4]:
            return True, day
        hour, minute = int(m[4]), int(m[5])
        if hour > 23 or minute > 59:
            return True, day
        stamp = datetime.fromisoformat(f'{day}T{hour:02d}:{minute:02d}')
        if zone := m[6]:
            # 非法的时区写法(`+25:00`、换算溢出)只让这一处"读不出钟点",不许往外抛:
            # 日子读得出来就如实给到日。否则页脚一个无关的坏时间会让整条订阅同步失败。
            # 判空和报错在 `page_list.parse_page_list` 那一层。
            try:
                if zone in ('Z', 'z'):
                    offset = timezone.utc
                else:
                    sign = -1 if zone[0] == '-' else 1
                    raw = zone[1:].replace(':', '')
                    offset = timezone(
                        sign * timedelta(hours=int(raw[:2]), minutes=int(raw[2:])))
                stamp = stamp.replace(tzinfo=offset).astimezone(TZ)
            except (ValueError, OverflowError):
                return True, day
        return True, stamp.strftime('%Y-%m-%d %H:%M')
    if pattern is _CN:
        return True, _day(int(m[1]), int(m[2]), int(m[3]))
    if pattern is _MDY:
        if month := _MONTH.get(m[1][:3].lower()):
            return True, _day(int(m[3]), month, int(m[2]))
        return False, ''
    if month := _MONTH.get(m[2][:3].lower()):
        return True, _day(int(m[3]), month, int(m[1]))
    return False, ''


def read_published(text: str) -> str:
    """一段文字里的发布时间 → `YYYY-MM-DD HH:MM` / `YYYY-MM-DD` / 空串。

    精度如实保留:列表页给到日就只给到日,不补一个 00:00(`sync._within_history` 和
    `daily.parse_ts` 对只有日期的写法都成立)。

    不带时区的写法一律按项目时区补齐,不按部署机器的(口径同 `x_browser._utc`):被比较的
    那一头固定按 Asia/Shanghai 格式化,两头时区不同会差出一整天。
    """
    t = ' '.join((text or '').split())
    if not t:
        return ''
    for pattern in _PATTERNS:
        if m := pattern.search(t):
            decided, stamp = _stamp(pattern, m)
            if decided:
                return stamp
    return ''


class DateIndex:
    """整页建一次,之后按节点区间查发布时间(不变量见模块开头)。

    整页节点按文档顺序(前序)编号一次,任何节点的子树都是一段连续的编号区间
    `[p, p + size)`;文本按同一顺序归一化拼成一串,每个节点的文字是这串上的一段 `[lo, hi)`。

    子树大小按逆前序累加算,不沿 parent 链往上走(那是 `O(文本节点 × 深度)`,深嵌套页面上
    又是二次)。

    `root` 可以是整棵 soup,也可以是任意一个标签(`item_published` 不带索引调用时),语义一样。
    """

    def __init__(self, root):
        order = [root] + list(root.descendants)
        self._pre = {id(node): i for i, node in enumerate(order)}
        parent = [-1] * len(order)
        size = [1] * len(order)
        for i in range(len(order) - 1, 0, -1):
            parent[i] = self._pre[id(order[i].parent)]
            size[parent[i]] += size[i]
        self._parent, self._size = parent, size
        self.text, spans = _flatten(order)
        self._spans = spans
        self._first_text = _scan_forward(spans)
        self._last_text = _scan_backward(spans)
        # 正则要先于 `<time>` 那一遍:后者读自己那段文字也走区间查询。
        self._hits, self._starts = {}, {}
        for pattern in _PATTERNS:
            self._hits[pattern] = list(pattern.finditer(self.text))
            self._starts[pattern] = [m.start() for m in self._hits[pattern]]
        self._times, self._time_at = self._time_stamps(order)
        self._first_time = _scan_forward(self._time_at)
        # 从第 j 个 `<time>` 起,第一个读得出日期的是第几个。`<time>` 优先的语义是"子树里
        # 第一个读得出日期的 time",不是"第一个 time"。
        self._next_read = [len(self._times)] * (len(self._times) + 1)
        for j in range(len(self._times) - 1, -1, -1):
            self._next_read[j] = j if self._times[j][1] else self._next_read[j + 1]

    def _time_stamps(self, order: list) -> tuple[list, list]:
        """整页每个 `<time>` 读出来的时间(可能是空),以及它排第几。

        文字那一路也走区间查询,不许 `get_text` 自己那片子树:`<time>` 嵌套时那是二次的
        (外层读一遍又把所有内层遍历一遍),会超出单来源采集预算。
        """
        times, at = [], [None] * len(order)
        for i, node in enumerate(order):
            if getattr(node, 'name', None) != 'time':
                continue
            stamp = (read_published(node.get('datetime') or '')
                     or self._from_text(i, i + self._size[i]))
            at[i] = (len(times), stamp)
            times.append((i, stamp))
        return times, at

    def subtree_tally(self, marks) -> list:
        """`out[i]` = 第 i 号节点那片子树里有几个不同的标签值。

        `marks` 是 `(前序位置, 标签)` 的序列,同一个位置可以挂几个标签。按不同的标签值数
        而不按位置数:同一个地址的几份显示副本只算一条记录(见 `page_list._holds_records`)。

        按逆前序"小的并进大的"合并,不逐个祖先重扫子树(那在记录多的页面上是二次的)。
        """
        at: dict = {}
        for pos, label in marks:
            at.setdefault(pos, []).append(label)
        out = [0] * len(self._parent)
        if not at:
            return out
        sets: list = [None] * len(self._parent)
        for i in range(len(self._parent) - 1, -1, -1):
            cur, sets[i] = sets[i], None
            if (labels := at.get(i)) is not None:
                if cur is None:
                    cur = set(labels)
                else:
                    cur.update(labels)
            if cur is None:
                continue
            out[i] = len(cur)
            if (up := self._parent[i]) < 0:
                continue
            if (big := sets[up]) is None:
                sets[up] = cur
            elif len(big) >= len(cur):
                big |= cur
            else:
                cur |= big
                sets[up] = cur
        return out

    def subtree(self, node) -> tuple[int, int]:
        """这个节点的子树在前序编号上的那一段 `[start, end)`。

        前序编号下子树是连续一段,调用方数"某片子树里有几个某种东西"可以二分,不必沿
        parent 链逐个往上比(深嵌套页面上是二次的)。
        """
        start = self._pre[id(node)]
        return start, start + self._size[start]

    def published(self, node) -> str:
        """这个节点的发布时间:子树里第一个读得出日期的 `<time>` 优先,否则读子树文字。"""
        start = self._pre[id(node)]
        end = start + self._size[start]
        if stamp := self._from_time(start, end):
            return stamp
        return self._from_text(start, end)

    def _from_time(self, start: int, end: int) -> str:
        # 从 `start + 1` 起,节点自己那个 `<time>` 不算:语义同 bs4 的 `find_all`(只找后代)。
        at = self._first_time[start + 1]
        if at >= end:
            return ''
        j = self._next_read[self._time_at[at][0]]
        if j < len(self._times) and self._times[j][0] < end:
            return self._times[j][1]
        return ''

    def _from_text(self, start: int, end: int) -> str:
        first, last = self._first_text[start], self._last_text[end - 1]
        if first >= end or last < start:
            return ''
        lo, hi = self._spans[first][0], self._spans[last][1]
        # 和 `read_published` 同一个循环:按写法的优先级依次问这一段上的第一处命中,
        # 不定局就接着试下一种。
        for pattern in _PATTERNS:
            if m := self._first_hit(pattern, lo, hi):
                decided, stamp = _stamp(pattern, m)
                if decided:
                    return stamp
        return ''

    def _first_hit(self, pattern, lo: int, hi: int):
        """`[lo, hi)` 这一段上这种写法的第一处命中 —— 同 `pattern.search(那段)`。"""
        hits, starts = self._hits[pattern], self._starts[pattern]
        i = bisect_left(starts, lo)
        while i < len(hits) and hits[i].start() < hi:
            if hits[i].end() <= hi:
                return hits[i]
            # 这一处伸出了节点的右边界:整页串上它是一处命中,在这个节点自己的文字上却
            # 可能是另一处更短的命中(`<time>` 里写 `2026-10-20`、右边兄弟写 `12:30`)。
            # 所以按截到 `hi` 的那一段重试一次,不成才接着往后找。
            if m := pattern.match(self.text, hits[i].start(), hi):
                return m
            i += 1
        return None


def _flatten(order: list) -> tuple[str, list]:
    """整页文字归一化拼成一串;顺带记下每个文本节点占这串的哪一段。

    `type(...) is NavigableString` 而不是 `isinstance`:要把 `Comment` 排除掉(`get_text`
    也不要它)。`CData` 和 `script`/`style`/`template`/`rt` 自己的文本这里也不读(`get_text`
    读),差异只在直接问这几种标签自己时出现,它们不是记录容器。
    """
    parts, spans, off = [], [None] * len(order), 0
    for i, node in enumerate(order):
        if type(node) is not NavigableString:
            continue
        if norm := ' '.join(node.split()):
            spans[i] = (off, off + len(norm))
            parts.append(norm)
            off += len(norm) + 1
    return ' '.join(parts), spans


def _scan_forward(marks: list) -> list:
    """`out[i]` = 从 i 起(含)第一个有标记的下标;没有就给越界值。"""
    out = [len(marks)] * (len(marks) + 1)
    for i in range(len(marks) - 1, -1, -1):
        out[i] = i if marks[i] is not None else out[i + 1]
    return out


def _scan_backward(marks: list) -> list:
    """`out[i]` = 从 i 往前(含)第一个有标记的下标;没有就给 -1。"""
    out = [-1] * len(marks)
    last = -1
    for i, mark in enumerate(marks):
        last = i if mark is not None else last
        out[i] = last
    return out


def item_published(node, index: DateIndex | None = None) -> str:
    """这条记录的发布时间。`<time>` 优先,它是"这是个时间"的标准语义。

    不带索引时就地建一个(只覆盖 `node` 自己的子树),不许另写一条"直接扫子树"的实现:
    同一个问题两处各判一遍必然会漂。
    """
    return (index if index is not None else DateIndex(node)).published(node)
