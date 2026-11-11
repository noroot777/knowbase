# -*- coding: utf-8 -*-
"""面板上那个「再出一份日报能多带进来多少」,外加它赖以成立的素材版本指纹。

同一个问题的两半:取材那一刻送进模型的是哪一版(`material_sig`,落盘时记进账本),和
此刻再生成一次会不会多出东西(`pending` / `_will_add`)。两半必须待在一起:比对那一侧
算指纹用的就是写进去时的同一个函数。

取材口径本身不在这里:`_select` / `_enrich` 在 `kb.daily`,这边在函数里现取
(`from kb import daily`)。

硬约束见 `docs/decisions/daily.md`。
"""

from __future__ import annotations

import hashlib
from datetime import datetime


def material_sig(doc: dict) -> str:
    """这一条送进模型的那一份的指纹(`_enrich` 出来的那个字典)。

    账本记下它(`daily_carried.material_sig`),面板据它回答「再生成一次会不会多出东西」
    (只按路径答不了:同一篇的正文、摘要、实体/主题变了就是另一份内容)。

    覆盖的就是进 prompt 和素材清单的那几样(`_material` / `_page`),不多不少:多算一样
    (比如 `indexed_at`)会把无关的重索引报成新内容,少算一样就是把真变化说成没变。
    改那两处用到的字段时,这里要跟着改。
    """
    parts = [str(doc.get(k) or '')
             for k in ('source', 'account', 'title', 'published', 'url', 'excerpt')]
    parts.append('\x1e'.join((doc.get('entities') or [])[:6]))
    parts.append('\x1e'.join((doc.get('topics') or [])[:4]))
    parts.append('1' if doc.get('late') else '0')   # 两个桶的写法不同,见 `_material`
    return hashlib.blake2s('\x1f'.join(parts).encode('utf-8'),
                           digest_size=12).hexdigest()


def _will_add(conn, row, when: datetime | None, late: bool) -> bool | None:
    """再生成一次,这一条会不会给模型多带一份它没见过的内容:会 / 不会 / 不知道(`None`)。

    ① 一份日报都没进过(`mine_at` 空):会。
    ② 今天那一份带走过,账本里记着当时那一版的指纹:和现在这一版比。
    ③ 带走过、但账本里没有指纹:返回 `None`,由 `pending` 把整个 `gain` 报成 `None`。
       不许回落到 `indexed_at > carried_at`(改变素材的是提取,它不碰 `indexed_at`),
       也不许一律算「会」(升级那一刻今天带走的每一条都会被报成新内容)。
    """
    if not row['mine_at']:
        return True
    if row['mine_sig']:
        from kb import daily
        return row['mine_sig'] != material_sig(daily._enrich(conn, row, when, late))
    return None


def _on_disk(day: str) -> bool | None:
    """那一天的日报文件此刻在不在。读不出来时答 `None`(不知道)。

    和 `gain` 同一次调用给出来:界面要用它俩一起决定能不能把按钮藏掉。账本盖的章和 vault
    里那个文件是两头东西(文件被移走时章还在,`gain` 照样是 0)。
    """
    from kb import daily
    try:
        return daily._path_for(day).is_file()
    except (OSError, ValueError):
        return None


def pending(first_days: int | None = None,
            now: datetime | None = None) -> dict:
    """面板右上角那两个数,零模型调用。

    - `items` / `late`:队列里还积着多少一份日报都没进过的。只给 tooltip 用(名额
      `MAX_ITEMS` / `LATE_ITEMS` 每轮只带得走固定条数,它不等于点下去能得到的)。
    - `gain`:再生成一次会给模型多带几条它没见过的内容(判据在 `_will_add`),这个数才上
      按钮。有一条答不上来整个就是 `None`,不是 0。取材口径必须和 `collect` 逐字一致
      (同一个 `_select`、同样先截 `MAX_ITEMS` / `LATE_ITEMS` 再数)。
    - `day` / `has_report`:这一次会写到哪一天、那天的日报文件此刻在不在。藏按钮要
      `gain == 0` 而且 `has_report is True`,所以必须同一次读、同一个回包给出去。

    这几个数来自同一次读:`_select` 传今天(和 `collect` 同一个 `day_key`),「今天盖的章、
    盖的是哪一版」由 `mine_at` / `mine_sig` 在同一条 SQL 里给出,指纹也在同一个快照里算;
    不许再补一次查询去扣减或比对。

    误差方向只许倒向「多报」:`gain` 偏大只是按钮多显示一次,偏小是把按钮藏掉而确实有
    新内容(所以盖章排在落盘之后)。
    """
    from kb import daily, store
    # 缺省值现取:写成形参默认值就得在模块加载时反向 import `kb.daily`(循环)。
    days = first_days or daily.FIRST_DAYS
    since, until = daily.next_window(days, now)
    conn = store.connect()
    try:
        daily._ensure_ledger(conn, days, until)     # 这一步可能要写,排在读事务外面
        # 两个桶是两条 SELECT,而 legacy `isolation_level` 下 SELECT 自己不开事务:显式 BEGIN
        # 才是同一份快照,否则中间夹进一次 `mark_carried` 提交会折出两个版本拼起来的数。
        # 先收干净上一步可能留下的事务:嵌套 BEGIN 会抛,而这条路面板每 15 秒走一次。
        if conn.in_transaction:
            conn.commit()
        conn.execute('BEGIN')
        try:
            picked, late = daily._select(conn, since, until, daily._day_key(None, until))
            # 「队列里还积着多少」只问「一份日报都没进过」,和 gain 不是同一个问题:
            # 两处各用各的判据,别合成一个。
            waiting = [sum(1 for _, row in rows if not row['mine_at'])
                       for rows in (picked, late)]
            # 指纹在这同一个快照里算(`_will_add` 要现读这一条的实体/主题/摘要)。
            said = [_will_add(conn, row, w, False)
                    for w, row in picked[:daily.MAX_ITEMS]]
            said += [_will_add(conn, row, w, True)
                     for w, row in late[:daily.LATE_ITEMS]]
            # 一条「不知道」就让整个数变成「不知道」:当 0 加进去等于把答不上来的充成「确定没变」。
            gain = None if any(v is None for v in said) else sum(said)
        finally:
            conn.rollback()                         # 只读,没什么要提交的
    finally:
        conn.close()

    day = daily._day_key(None, until)
    return {'since': since, 'until': until,
            'items': waiting[0], 'late': waiting[1], 'gain': gain,
            'day': day, 'has_report': _on_disk(day)}
