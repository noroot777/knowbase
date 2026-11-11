# -*- coding: utf-8 -*-
"""永久排除:判据、读侧两个问法、以及挂在文章上的附属状态写入。

口径只有一份(`_excluded_clause`),写语句和读侧都过它。
硬约束见 `docs/decisions/failure-drop.md` 第一节。
"""

from __future__ import annotations

from src.utils.helpers import time_now


def _excluded_clause(article_id: str, link: str) -> tuple[str, tuple[str, ...]]:
    """「这个身份在永久排除名单里吗」的 SQL 判据 + 参数。**整个仓储只有这一份。**

    写语句把它取反拼进自己的 WHERE,不许在 Python 那边先 SELECT 一次(查过之后
    到写入之间用户可能按下「不再抓取」,移除的文章会被插回来);`rowcount == 0`
    就是拒绝信号。读侧(`is_excluded` / `publishable`)也直接用它。

    键取 `article_identity.exclusion_keys`,和发现那一道同一组。
    算不出任何键时返回恒真:写入一侧拒写、读取一侧当成「已排除」。
    """
    from src.utils.article_identity import exclusion_keys

    keys = exclusion_keys(article_id, link)
    if not keys:
        return "1", ()
    holes = ",".join("?" * len(keys))
    return (f"EXISTS (SELECT 1 FROM deleted_articles WHERE article_id IN ({holes}))",
            keys)


class ExclusionMixin:
    """永久排除那一组读写。`self.conn` 由 `ArticleRepository` 提供。"""

    def is_excluded(self, article_id: str, link: str = "") -> bool:
        """这个身份被永久排除了吗(判据 = `_excluded_clause`)。

        给「读出来之后还要再核一次」的地方用;它回答不了「现在能不能写」,
        写入的判据必须待在写语句自己的 WHERE 里。
        """
        clause, keys = _excluded_clause(article_id, link)
        return bool(self.conn.execute(f"SELECT {clause}", keys).fetchone()[0])

    def publishable(self, article_id: str, link: str = "") -> bool:
        """这一篇此刻还能发布到知识库吗:行还在、没被标删、身份不在排除名单里。

        导出在 `BEGIN IMMEDIATE` 写事务里拿它复核一次再写文件(发布不可撤销)。
        """
        clause, keys = _excluded_clause(article_id, link)
        return self.conn.execute(
            f"""SELECT 1 FROM articles
                 WHERE id=? AND is_user_deleted=0 AND is_wx_deleted=0
                   AND NOT {clause}
                 LIMIT 1""",
            (article_id, *keys),
        ).fetchone() is not None

    def set_fetch_state(self, article_id: str, *, link_hash: str, failures: int,
                        retry_at: float, reason: str, link: str = "") -> bool:
        """记一笔正文重试状态。**文章不在了、或身份被永久排除,一律写不进来**(返回 False)。

        「文章还在」写成 WHERE 而不是靠外键报错:行不在就是 0 行,否则外键异常会
        把一次用户主动移除记成同步失败、把整轮判红。排除判据同 `_excluded_clause`。
        """
        clause, keys = _excluded_clause(article_id, link)
        guard = f"EXISTS (SELECT 1 FROM articles WHERE id=?) AND NOT {clause}"
        cur = self.conn.execute(
            f"""INSERT INTO article_fetch_state
                  (article_id, link_hash, failures, retry_at, reason)
                SELECT ?, ?, ?, ?, ? WHERE {guard}
                ON CONFLICT(article_id) DO UPDATE SET
                  link_hash=excluded.link_hash,
                  failures=excluded.failures,
                  retry_at=excluded.retry_at,
                  reason=excluded.reason
                WHERE {guard}""",
            (article_id, link_hash, failures, retry_at, reason,
             article_id, *keys, article_id, *keys),
        )
        return bool(cur.rowcount)

    def has_article(self, article_id: str) -> bool:
        """库里还有这一行吗。只给统计用(「刚才那次写入到底落没落」),不是写入判据。"""
        return self.conn.execute(
            "SELECT 1 FROM articles WHERE id=? LIMIT 1", (article_id,)
        ).fetchone() is not None

    def is_deleted_blacklist(self, article_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM deleted_articles WHERE article_id=?",
            (article_id,),
        ).fetchone()
        if row:
            return True
        row = self.conn.execute(
            "SELECT is_user_deleted FROM articles WHERE id=?", (article_id,)
        ).fetchone()
        return bool(row and row["is_user_deleted"])

    def add_deleted_blacklist(self, article_id: str) -> None:
        from src.utils.article_identity import remember_deleted_identity

        remember_deleted_identity(self, article_id)
        self.conn.execute(
            """
            INSERT OR IGNORE INTO deleted_articles (article_id, deleted_at)
            VALUES (?, ?)
            """,
            (article_id, time_now()),
        )
        self.conn.execute(
            "UPDATE articles SET is_user_deleted=1, updated_at=? WHERE id=?",
            (time_now(), article_id),
        )

    def exclude_identities(self, *keys: str) -> None:
        """把这几个身份记进永久排除名单(幂等)。

        `add_deleted_blacklist` 要从 `articles` 那一行读链接自己算身份;行已经不在
        时只有这条路,身份全靠调用方给。
        """
        now = time_now()
        for key in keys:
            if key:
                self.conn.execute(
                    "INSERT OR IGNORE INTO deleted_articles (article_id, deleted_at) "
                    "VALUES (?, ?)", (key, now))
