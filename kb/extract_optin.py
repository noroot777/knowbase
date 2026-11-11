# -*- coding: utf-8 -*-
"""订阅级的「要不要买提取」:feeds 来源那道闸的零件(跨库 ATTACH、两个库之间的路径契约、
feeds 来源的名字)。判据本身在 `kb.extract.pending_docs`;这些名字在 `kb.extract` 那边
原样再导出。"""

from __future__ import annotations

from contextlib import contextmanager, suppress

# feeds 那几类来源的 vault 路径:`sync._export` 写的是
# `<vault>/source/<kind>/<item_key>.md`,`documents.path` 存的是它相对 vault 根的那一截。
# 订阅开关在 feeds.db、文档在 kb.db,两边只能靠这个拼法对上 —— 一条隐式契约:
# `_export` 改了落盘路径,这里会静默匹配不上,开着提取的订阅一篇都排不进队列。
FEED_DOC_PATH = "'source/' || s.kind || '/' || si.item_key || '.md'"
# ATTACH 的别名。取一个不会和 kb.db 自己的 schema 撞的名字。
FEEDS_ALIAS = "feedsreg"


def feed_kinds() -> set[str]:
    """feeds 那几类来源的名字。`documents.source` 对它们存的就是 kind
    (`config.sources()` 里 `Source(name=kind, ...)`),所以两边能直接比。"""
    from kb.source_types import feed_types
    return set(feed_types())


@contextmanager
def attached_feeds(conn):
    """把 feeds.db 以只读挂到这条 kb.db 连接上,出去时一定摘掉。

    ATTACH 只用于只读 JOIN,**写入绝不跨库**:WAL 下跨库事务不是原子的,`mode=ro` 让它
    物理上做不到(见 `docs/decisions/extract-optin.md`)。地址必须是 `db_uri` 给的规范
    URI(路径里的 `#`/`?` 否则会被当成 fragment / query,打开的是另一个库,`mode=ro` 也
    一起丢),`conn` 要带 SQLITE_OPEN_URI 才认它;地址走参数绑定,不拼字符串(冗余带,
    别删)。进来之前先 DETACH 一次:上一次没摘干净的话同名 ATTACH 会报「already in use」。
    """
    from kb.feeds import registry as reg
    from kb.store import db_uri
    uri = db_uri(reg.db_path()) + "?mode=ro"
    with suppress(Exception):
        conn.execute(f"DETACH DATABASE {FEEDS_ALIAS}")
    # 先只读挂上去看一眼,再决定要不要跑迁移;不许先 `reg.db()` 后 ATTACH:
    # ① `reg.db()` 会建表、补种默认订阅,碰上被截成 0 字节的 feeds.db 会把它重建成
    #    全新的空库,JOIN 正常返回 0 条 —— 该去恢复备份的状态成了「没有待提取」。
    # ② 它每次都要抢一次 feeds.db 的写锁,而这个函数在面板每次刷新那条路上。
    # 判据是「挂上来之后有没有 `subscriptions` 表」:空库和垃圾文件过不了,旧库过得了
    # (只是少一列)。`mode=ro` 保证这一路不会建出任何东西。
    conn.execute(f"ATTACH DATABASE ? AS {FEEDS_ALIAS}", (uri,))
    try:
        cols = {r[1] for r in conn.execute(
            f"PRAGMA {FEEDS_ALIAS}.table_info(subscriptions)")}
        if not cols:
            raise LookupError(
                f"订阅库里没有 subscriptions 表,不像是一个可用的订阅库:{reg.db_path()}")
        if "extract" not in cols:
            # 补列迁移要先于这次只读 JOIN:`subscriptions.extract` 只在 `reg.db()` 里
            # 补,没碰过注册库就 JOIN 会报 `no such column`。借 `reg.db()` 跑一遍
            # (幂等,口径只有那一份)。只读的这一份要先摘掉,否则同一进程里一边挂着
            # 只读快照一边写它。
            conn.execute(f"DETACH DATABASE {FEEDS_ALIAS}")
            with reg.db():
                pass
            conn.execute(f"ATTACH DATABASE ? AS {FEEDS_ALIAS}", (uri,))
        yield
    finally:
        with suppress(Exception):
            conn.execute(f"DETACH DATABASE {FEEDS_ALIAS}")
