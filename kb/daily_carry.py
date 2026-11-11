# -*- coding: utf-8 -*-
"""日报的上报账本:「这一条被哪一份日报带走过」。

只管一张表和三件事:启用时一次性盖章、一份日报带走了哪些、删一份日报把它们放回去。
不认识 vault 里的日报文件和取材口径 —— 已有的日报(窗口 + 实际带走的素材清单)由
`kb.daily` 读出来传进来,两个模块不互相 import。`STAMP` / `parse_ts` 住在这里。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NamedTuple

from kb import filelock
from kb import config
# 叶子模块(只认字符串),直接取口径不会绕回 `kb.daily`
from kb.daily_page import flat as page_flat

STAMP = '%Y-%m-%d %H:%M:%S'
# 启用账本时盖的那批章用的 day 值:不是 YYYY-MM-DD,撞不上任何一份日报,`release()` 也删不到。
SEED_DAY = '#seed'
# 人工从队列里丢弃那一批用的 day 值(同样不会和真实日期撞上)。和 `#seed` 的区别是
# 它算不回来:是人当场拍的,库里推导不出来,所以 `seed_locked` 重算时必须把它留下。
DROP_DAY = '#drop'
EPOCH_KEY = 'carry_epoch'
# 盖章算法的版本。改了算法**必须跟着加一**(清单解析器也是盖章算法的一部分):账本
# 是懒初始化的,已经盖过章的库走快路径直接返回,不加一的话修好的算法在它们身上一次
# 都跑不到。版本不一致时整张表按当前算法重算(证据在各份日报自己的文件里)。
SEED_REV_KEY = 'carry_seed_rev'
# 当前口径:归属只认各份日报的素材清单;无 url 的素材只认日报自己记下的名单
# (frontmatter 的 `carried_plain`),没有名单的日报上无 url 的标题命中一律不盖章。
SEED_REV = '10'
# 落盘与记账、放回与删文件、启用时盖章,三段之间要整体互斥(见 `commit_lock`)。
LOCK_NAME = 'daily-report.lock'

# 「这一条还没有被别的日报带走过」。`day` 是正在写的那一份自己的日期:重新生成同一天
# 的日报时,它上一版带走的那些必须重新可选(同名文件是整份覆盖的)。
UNCARRIED = (' AND NOT EXISTS(SELECT 1 FROM daily_carried c'
             ' WHERE c.path=d.path AND c.day<>?)')


@dataclass(frozen=True)
class PastReport:
    """一份已经生成过的日报:窗口、日期,和它实际带走的那些素材。

    - `keys`:素材身份的集合,从那一份自己的「素材清单」读回来(口径 `daily._doc_key`)。
      读不出清单的交空集合 —— 含义是「提供不了证据」,不是「什么都没带走」。
    - `plain`:实际带走的无链接素材的文档路径(frontmatter 的 `carried_plain`)。无 url 的
      素材只认它(见 `seed_locked`);老日报没有这一行,交空名单。
    - `rows` / `text`:清单逐条的原文和整份正文(都归一过),给解析不出身份的条目兜底:
      露过面就不许判成历史存量。`text` 不经过任何切分,清单起点选错时兜底才拦得住。
    """
    since: datetime
    until: datetime
    day: str
    keys: frozenset
    rows: tuple = ()
    text: str = ''
    plain: tuple = ()


def parse_ts(value) -> datetime | None:
    """把库里的时间字符串解析成本地朴素时间;认不出来给 None。

    `published` 在库里有好几种写法(带不带 `T`、时区、只有日期),不能拿字符串直接比
    大小。带时区的先换算到本地,只有日期的按当天 00:00(唯一能确定的下界)。
    """
    s = str(value or '').strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.astimezone().replace(tzinfo=None) if dt.tzinfo else dt


def day_key(day: str | None, until: datetime) -> str:
    return day or until.date().isoformat()


@contextmanager
def commit_lock():
    """圈住「落盘 + 记账」和「放回 + 删文件」这两段,让它们整体互斥:两段交错会留下
    「记着已上报、却没有任何日报文件」的条目,从此两头落空。

    不借用 `kb.maintenance` 那把维护锁(它会被一轮大索引攥住几分钟,而这里是出完稿之后
    的最后两步)。这把锁自己一个 lockfile,只圈毫秒级的两段,不和任何别的锁嵌套。
    """
    config.data_dir().mkdir(parents=True, exist_ok=True)
    fh = (config.data_dir() / LOCK_NAME).open('a+')
    try:
        filelock.flock(fh.fileno(), filelock.LOCK_EX)
        yield
    finally:
        fh.close()                       # 关闭即释放 flock


def _state(conn) -> dict:
    return {r['key']: str(r['value'])
            for r in conn.execute('SELECT key,value FROM daily_state')}


def _seeded(state: dict) -> str:
    """已经按当前算法盖过章了吗 —— 是就给那条分界线,否则空串。"""
    return state.get(EPOCH_KEY, '') if state.get(SEED_REV_KEY) == SEED_REV else ''


def ensure_ledger(conn, chain_of, key_of,
                  fallback_days: int, now: datetime) -> str:
    """账本首次启用时一次性盖章(本体见 `seed_locked`),返回那条分界线。幂等。
    常态只花一句 SELECT、连锁都不取:它在面板每一跳那条路上。"""
    done = _seeded(_state(conn))
    return done or _lock_and_seed(conn, chain_of, key_of,
                                  fallback_days, now)


def _lock_and_seed(conn, chain_of, key_of, fallback_days, now) -> str:
    with commit_lock():
        return seed_locked(conn, chain_of, key_of, fallback_days, now)


def seed_locked(conn, chain_of, key_of,
                fallback_days: int, now: datetime) -> str:
    """盖章本体。调用方必须已经持有 `commit_lock()`(别在里面再取一次)。

    `chain_of` 取已有日报(每份一条 `PastReport`,按截止时刻升序),只在真要盖章时才调
    (要读 vault 里每一份日报)。`key_of(url, title)` 是素材身份的口径,和清单那一侧共用。
    不盖章的话账本一启用,全部历史文章都算「没上报过」,倒灌进后面的日报。

    - 归属只认「那一份自己的素材清单」,不按发布时间推断(补录的发布时间早于窗口,窗口
      里装不下的又没被带走,两头都错)。认不出的一律不盖章:多报一遍可以,盖错是永久写死。
    - 「到得比分界线还晚」(`indexed_at > 分界线`)的不盖:账本是懒初始化的,启用前补抓
      回来的那批发布时间多半早于链头。清单上有它就不问这一道。
    - 分界线一旦钉下就不再往前挪(`prior or …`):升版重算只修归属。
    - 一份日报都没有时:分界线取 `fallback_days` 天前,到达分界取「此刻」,现有的都算存量。
    """
    # 取锁之后先落盘:下面那次状态读要看得见别人刚提交的,后面还要 BEGIN
    # IMMEDIATE(攥着没提交的写事务去等锁会把持锁者卡在它自己的写上)。
    if conn.in_transaction:
        conn.commit()
    # 锁内再问一次:两个进程同时首访时,后一个在这里就看得见前一个盖的章 ——
    # 不问的话它会把前一个盖完、之后又真生成过日报的那些章一起 DELETE 掉。
    state = _state(conn)
    done = _seeded(state)
    if done:
        return done
    chain = chain_of()
    head = chain[-1].until if chain else now
    start = chain[0].since if chain else now - timedelta(days=max(1, fallback_days))
    stamp = state.get(EPOCH_KEY, '') or head.strftime(STAMP)
    # 同一条素材出现在两份清单里时按最后带走它的那一份记(链条按截止时刻升序)。
    # 命中之后只有带 url 的那一支算证据(见下面那个分支)。
    owner = {k: c for c in chain for k in c.keys}
    # 各份日报自己记下的「带走的无链接素材是哪几篇」(按文档路径),无 url 素材唯一的
    # 硬证据。同一个 path 出现在两份名单里时同样按最后那一份记。
    by_path = {p: c.day for c in chain if c.day for p in c.plain}

    # 先在锁内把章算好(纯内存分类),再一个事务落盘。`indexed_at` 只有一种写法、可以
    # 直接比字符串;`published` 必须 parse_ts 之后再比。
    listed = _listing(chain)
    # 库里独一份的标题。同稿副本不许靠标题兜底(见 `_on_a_list`)
    seen_titles: dict[str, int] = {}
    for row in conn.execute('SELECT title FROM documents'):
        key = page_flat(row['title'])
        seen_titles[key] = seen_titles.get(key, 0) + 1
    once = {k for k, n in seen_titles.items() if n == 1}
    marked, at = [], datetime.now().strftime(STAMP)
    for row in conn.execute('SELECT path,url,title,published,'
                            'indexed_at FROM documents'):
        url = str(row['url'] or '').strip()
        when = parse_ts(row['published'])
        doc = Candidate(key_of(row['url'], row['title']),
                        str(row['indexed_at'] or ''))
        # 名单排在所有推断之前:按文档路径一一对应,不经过清单解析器。
        day = by_path.get(row['path'])
        if day:
            marked.append((row['path'], day, at))
            continue
        past = owner.get(doc.key)
        if past and past.day:      # 盖章要落到某一天上,没有日期的那一份不作数
            # 没有 url 时「标题撞上某份清单」不盖章:`doc_key` 这时退化成标题,命中只说明
            # 同名;正面证据只有上面那份名单。名单没命中就按证据不足办 —— 不记归属,也
            # 不往下走到 `#seed`(两种都是永久写死),留在队列里最多多报一遍。
            if url:                # url 本身就是身份,清单那一行存的就是它
                marked.append((row['path'], past.day, at))
            continue
        if doc.arrived > stamp:
            continue                  # 到得比分界线还晚 ⇒ 不可能被哪一份带走过
        if when is None or when <= start:
            if _on_a_list(row['url'], row['title'], listed, once):
                continue      # 露过面 ⇒ 证据不全,不许下"历史存量"这个终态
            marked.append((row['path'], SEED_DAY, at))
        # 剩下这一档不盖:到得不晚、发布在链条覆盖的那段里、却不在任何一份的清单上
        # (当时名额装不下的,或落在链条缺口里的),留在队列里等下一份接着带。

    conn.execute('BEGIN IMMEDIATE')
    try:
        # 版本升级时整张表重算:清掉的章都能从日报文件里再读回来,读不回来的按不盖章
        # 办。`#drop` 那批留下:它是人工丢弃,重算算不回来(见 `DROP_DAY`)。
        conn.execute('DELETE FROM daily_carried WHERE day<>?', (DROP_DAY,))
        conn.executemany('INSERT OR IGNORE INTO daily_carried(path,day,carried_at)'
                         ' VALUES(?,?,?)', marked)
        conn.executemany('INSERT OR REPLACE INTO daily_state(key,value)'
                         ' VALUES(?,?)',
                         ((EPOCH_KEY, stamp), (SEED_REV_KEY, SEED_REV)))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return stamp


def _listing(chain) -> tuple:
    """把各份清单预处理成 (全文, 按首字符分桶的条目):标题只可能命中首字符相同的那几条,
    不分桶就是全库 × 全部条目的比较,而这段全程攥着提交锁。"""
    buckets: dict[str, list[str]] = {}
    for c in chain:
        for row in c.rows:
            buckets.setdefault(row[:1], []).append(row)
    return '\n'.join(c.text for c in chain), buckets


class Candidate(NamedTuple):
    """一篇文档和清单对质用的两样:`key` 是素材身份(`daily._doc_key`:有 url 就是 url,
    没有就退化成标题),`arrived` 是 `indexed_at`(只和分界线比)。"""
    key: str
    arrived: str


def _on_a_list(url, title, listed: tuple, once: set) -> bool:
    """这一篇在某一份日报的素材清单上露过面吗(按原文找,写法差异先归一掉)。

    只用来否决 `#seed` 这个终态,不用来盖归属。空值不参与(空串在任何字符串里都「找得
    到」,会把整库豁免掉)。标题这一支只认库里独一份的标题(`once`):同稿的其余副本是
    另外的文档,拿标题兜底会把它们倒灌进后面的日报;url 那一支不设这道。
    """
    joined, buckets = listed
    u = page_flat(url)
    if u and u in joined:
        return True
    t = page_flat(title)
    if not t or t not in once:
        return False
    # 标题总在一条的开头(链接那一支多一个 `[`);裸子串会被短标题在任意一条的中间撞上。
    return any(row.startswith(t) for row in buckets.get(t[:1], ())) or \
        any(row.startswith('[' + t) for row in buckets.get('[', ()))


def mark_carried(conn, day: str, paths, sigs=None) -> int:
    """记下这一份日报带走了哪些条目;重新生成同一天时整批替换。返回条数。

    **只能在日报文件真的落盘之后调,而且两步一起待在 `commit_lock()` 里**:反过来文件
    没写成、素材却已盖成「报过了」,下一份再也选不到,不可恢复。

    `sigs` 是 {路径: 这一条送进模型的那一份的指纹}(`kb.daily_gain.material_sig`),记的
    是取材那一刻的版本,必须由落盘那一侧交过来、不能在这里现查库。缺一条就记空,含义是
    「没记下」,不是「和现在一样」。
    """
    if day in (SEED_DAY, DROP_DAY):
        raise ValueError('不能用 #seed / #drop 这两个保留值记一份日报')
    sigs = sigs or {}
    rows = [(p, day, datetime.now().strftime(STAMP), sigs.get(p) or None)
            for p in dict.fromkeys(paths) if p]
    if conn.in_transaction:
        conn.commit()
    conn.execute('BEGIN IMMEDIATE')
    try:
        conn.execute('DELETE FROM daily_carried WHERE day=?', (day,))
        conn.executemany('INSERT OR IGNORE INTO'
                         ' daily_carried(path,day,carried_at,material_sig)'
                         ' VALUES(?,?,?,?)', rows)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return len(rows)


def mark_dropped(conn, paths) -> int:
    """把这些条目从日报队列里永久丢弃(`#drop`),返回实际写进去的行数(不是名单长度)。
    只增不改:分几次丢要累加,不能像 `mark_carried` 那样先 `DELETE WHERE day=?`。"""
    rows = [(p, DROP_DAY, datetime.now().strftime(STAMP))
            for p in dict.fromkeys(paths) if p]
    if not rows:
        return 0
    if conn.in_transaction:
        conn.commit()
    before = conn.total_changes
    conn.execute('BEGIN IMMEDIATE')
    try:
        conn.executemany('INSERT OR IGNORE INTO daily_carried(path,day,carried_at)'
                         ' VALUES(?,?,?)', rows)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return conn.total_changes - before


def release(conn, day: str) -> int:
    """删掉一份日报 ⇒ 它带走的那些条目回到队列,下一份会重新覆盖它们。"""
    if day in (SEED_DAY, DROP_DAY):
        raise ValueError('#seed / #drop 这两批都不随日报删除')
    cur = conn.execute('DELETE FROM daily_carried WHERE day=?', (day,))
    conn.commit()
    return cur.rowcount
