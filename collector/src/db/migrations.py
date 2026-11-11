# -*- coding: utf-8 -*-
"""SQLite 增量迁移。"""

from __future__ import annotations

import sqlite3
import re

from src.utils.helpers import time_now

LATEST_SCHEMA_VERSION = 19


def apply_migrations(conn: sqlite3.Connection) -> None:
    # schema_migrations 得自己建:connection.py 会在 schema.sql(建这张表的地方)
    # 之前先调一次本函数,全新数据目录或旧库里还没有这张表。
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
          version     INTEGER PRIMARY KEY,
          applied_at  TEXT NOT NULL
        )
        """
    )
    row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
    current = int(row["v"]) if row and row["v"] is not None else 0

    if current < 2:
        _migrate_to_v2(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (2, time_now()),
        )
        conn.commit()
        current = 2

    if current < 3:
        _migrate_to_v3(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (3, time_now()),
        )
        conn.commit()
        current = 3

    if current < 4:
        _migrate_to_v4(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (4, time_now()),
        )
        conn.commit()
        current = 4

    if current < 5:
        _migrate_to_v5(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (5, time_now()),
        )
        conn.commit()
        current = 5

    if current < 6:
        _migrate_to_v6(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (6, time_now()),
        )
        conn.commit()
        current = 6

    if current < 7:
        _migrate_to_v7(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (7, time_now()),
        )
        conn.commit()
        current = 7

    if current < 8:
        _migrate_to_v8(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (8, time_now()),
        )
        conn.commit()
        current = 8

    if current < 9:
        _migrate_to_v9(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (9, time_now()),
        )
        conn.commit()
        current = 9

    if current < 10:
        _migrate_to_v10(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (10, time_now()),
        )
        conn.commit()
        current = 10

    if current < 11:
        _migrate_to_v11(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (11, time_now()),
        )
        conn.commit()
        current = 11

    if current < 12:
        _migrate_to_v12(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (12, time_now()),
        )
        conn.commit()
        current = 12

    if current < 13:
        _migrate_to_v13(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (13, time_now()),
        )
        conn.commit()
        current = 13

    if current < 14:
        _migrate_to_v14(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (14, time_now()),
        )
        conn.commit()
        current = 14

    if current < 15:
        _migrate_to_v15(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (15, time_now()),
        )
        conn.commit()
        current = 15

    if current < 16:
        _migrate_to_v16(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (16, time_now()),
        )
        conn.commit()
        current = 16

    if current < 17:
        _migrate_to_v17(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (17, time_now()),
        )
        conn.commit()
        current = 17

    if current < 18:
        _migrate_to_v18(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (18, time_now()),
        )
        conn.commit()
        current = 18

    if current < 19:
        _migrate_to_v19(conn)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (19, time_now()),
        )
        conn.commit()


def _migrate_to_v2(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='article_annotations'"
    ).fetchone()
    if not row:
        return
    cols = {
        r[1] for r in conn.execute("PRAGMA table_info(article_annotations)").fetchall()
    }
    if "is_read" not in cols:
        conn.execute(
            "ALTER TABLE article_annotations ADD COLUMN is_read INTEGER NOT NULL DEFAULT 0"
        )
    if "read_at" not in cols:
        conn.execute("ALTER TABLE article_annotations ADD COLUMN read_at TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_annotations_unread
        ON article_annotations (is_read) WHERE is_read = 0
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_annotations_starred
        ON article_annotations (starred) WHERE starred = 1
        """
    )


def _migrate_to_v3(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='article_bodies'"
    ).fetchone()
    if not row:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(article_bodies)").fetchall()}
    if "body_html" not in cols:
        conn.execute("ALTER TABLE article_bodies ADD COLUMN body_html TEXT")


def _migrate_to_v4(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='articles'"
    ).fetchone()
    if not row:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(articles)").fetchall()}
    if "source" not in cols:
        conn.execute(
            "ALTER TABLE articles ADD COLUMN source TEXT NOT NULL DEFAULT 'crawl'"
        )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_articles_source_time
        ON articles (source, create_time DESC, id DESC)
        """
    )
    conn.execute(
        """
        UPDATE articles
        SET source = 'import'
        WHERE source = 'crawl'
          AND (
            account_name = '链接导入'
            OR account_name IN (
              SELECT name FROM accounts WHERE fakeid LIKE 'import:%'
            )
          )
        """
    )


def _migrate_to_v5(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='articles'"
    ).fetchone()
    if not row:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(articles)").fetchall()}
    if "import_listed" not in cols:
        conn.execute(
            "ALTER TABLE articles ADD COLUMN import_listed INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_articles_import_listed_time
        ON articles (import_listed, create_time DESC, id DESC)
        WHERE import_listed = 1
        """
    )
    # 曾在「导入」中的文章：import_listed=1
    conn.execute("UPDATE articles SET import_listed=1 WHERE source='import'")
    # 订阅文章被误标 source=import：恢复 origin=crawl，保留在导入列表
    conn.execute(
        """
        UPDATE articles
        SET source='crawl', import_listed=1
        WHERE source='import'
          AND account_name != '链接导入'
          AND account_name NOT IN (
            SELECT name FROM accounts WHERE fakeid LIKE 'import:%'
          )
        """
    )


def _migrate_to_v6(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS article_notes (
          article_id   TEXT PRIMARY KEY REFERENCES articles(id) ON DELETE CASCADE,
          content      TEXT NOT NULL DEFAULT '',
          created_at   TEXT NOT NULL,
          updated_at   TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_article_notes_updated_at
        ON article_notes (updated_at DESC)
        """
    )


def _migrate_to_v7(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='articles'"
    ).fetchone()
    if not row:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(articles)").fetchall()}
    if "import_order" not in cols:
        conn.execute(
            "ALTER TABLE articles ADD COLUMN import_order INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_articles_import_listed_order
        ON articles (import_listed, import_order DESC, id DESC)
        WHERE import_listed = 1
        """
    )


def _migrate_to_v8(conn: sqlite3.Connection) -> None:
    """
    回填历史导入文章的 import_order，避免仍按发布时间观感排序。
    规则：按 updated_at/create_time 从旧到新分配递增序号，最新导入排最前。
    """
    conn.execute(
        """
        WITH ranked AS (
          SELECT
            id,
            ROW_NUMBER() OVER (
              ORDER BY
                COALESCE(NULLIF(updated_at, ''), NULLIF(create_time, ''), id) ASC,
                id ASC
            ) AS rn
          FROM articles
          WHERE import_listed = 1
            AND COALESCE(import_order, 0) = 0
        )
        UPDATE articles
        SET import_order = (
          SELECT rn FROM ranked WHERE ranked.id = articles.id
        )
        WHERE id IN (SELECT id FROM ranked)
        """
    )


def _migrate_to_v9(conn: sqlite3.Connection) -> None:
    """修复历史导入文章字数偏小（未提交事务导致回退到标题长度）的数据。"""
    rows = conn.execute(
        """
        SELECT ar.id, ar.title, ab.body_text
        FROM articles ar
        LEFT JOIN article_bodies ab ON ab.article_id = ar.id
        WHERE ar.import_listed = 1
        """
    ).fetchall()
    now = time_now()
    for row in rows:
        article_id = str(row["id"] or "")
        if not article_id:
            continue
        raw = row["body_text"]
        if raw is None:
            text = ""
        else:
            text = str(raw)
        cleaned = re.sub(r"\s+", "", text)
        if cleaned:
            wc = len(cleaned)
        else:
            wc = len(re.sub(r"\s+", "", str(row["title"] or "")))
        conn.execute(
            "UPDATE articles SET word_count=?, updated_at=? WHERE id=?",
            (wc, now, article_id),
        )


def _migrate_to_v10(conn: sqlite3.Connection) -> None:
    """区分爬取配置账号与链接导入占位账号。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
    if "in_crawl_config" not in cols:
        conn.execute(
            """
            ALTER TABLE accounts
            ADD COLUMN in_crawl_config INTEGER NOT NULL DEFAULT 1
            CHECK (in_crawl_config IN (0, 1))
            """
        )
    conn.execute(
        "UPDATE accounts SET in_crawl_config = 0 WHERE fakeid LIKE 'import:%'"
    )
    conn.execute(
        """
        UPDATE accounts SET in_crawl_config = 0
        WHERE in_crawl_config = 1
          AND (latest_crawl_at IS NULL OR latest_crawl_at = '')
          AND name IN (
            SELECT account_name FROM articles
            GROUP BY account_name
            HAVING SUM(CASE WHEN source != 'import' THEN 1 ELSE 0 END) = 0
               AND COUNT(*) > 0
          )
        """
    )


def _migrate_to_v11(conn: sqlite3.Connection) -> None:
    """accounts 加"已移出订阅列表"标记。

    移除一个有文章的号只打标记、不删行:articles.account_name 是指向它的外键,
    列表查询按 removed=0 过滤。
    """
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'"
    ).fetchone()
    if not row:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
    if "removed" not in cols:
        conn.execute(
            """
            ALTER TABLE accounts
            ADD COLUMN removed INTEGER NOT NULL DEFAULT 0
            CHECK (removed IN (0, 1))
            """
        )


def _migrate_to_v12(conn: sqlite3.Connection) -> None:
    """accounts 加"绿泡泡上的当前昵称"。

    公众号改名只更新这一列:name 是主键,被 articles.account_name(外键)和已导出的
    vault 目录名引用着,继续当不变的档案键。
    """
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'"
    ).fetchone()
    if not row:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
    if "display_name" not in cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN display_name TEXT NOT NULL DEFAULT ''"
        )


def _migrate_to_v13(conn: sqlite3.Connection) -> None:
    """accounts 加"上次核对昵称的时间":有它才能按间隔重新核对改名。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'"
    ).fetchone()
    if not row:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
    if "display_checked_at" not in cols:
        conn.execute("ALTER TABLE accounts ADD COLUMN display_checked_at TEXT")


def _migrate_to_v14(conn: sqlite3.Connection) -> None:
    """空操作(不再 DROP `article_fts`,见 v18)。"""


def _migrate_to_v15(conn: sqlite3.Connection) -> None:
    """空操作(不再 DROP `articles.cover_path`,见 v17)。

    编号不许抹掉:存量库的 `schema_migrations` 里记着 15 跑过了。
    """


def _migrate_to_v16(conn: sqlite3.Connection) -> None:
    """空操作(不再 DROP `accounts.display_checked_at`,见 v17)。"""


def _migrate_to_v17(conn: sqlite3.Connection) -> None:
    """把 `articles.cover_path` 和 `accounts.display_checked_at` 两列补回来。

    这个库被主干和 `wechat-oa` 两个分支同时打开(见仓库 CLAUDE.md),那条分支是
    冻结的,照旧读写这两列;缺了它就写不进任何文章,而且自己迁不回来。
    **主干不在这个库上做破坏性的 schema 变更**:要停用一列就停止读写它,别 DROP。
    已经迁过 v16 的存量库靠这一步把列加回来。
    """
    articles = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='articles'"
    ).fetchone()
    if articles:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(articles)").fetchall()}
        if "cover_path" not in cols:
            conn.execute("ALTER TABLE articles ADD COLUMN cover_path TEXT")
    accounts = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'"
    ).fetchone()
    if accounts:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(accounts)").fetchall()}
        if "display_checked_at" not in cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN display_checked_at TEXT")



def _migrate_to_v18(conn: sqlite3.Connection) -> None:
    """把 article_fts 建回来(空表),以后不再删它。

    **主干的迁移只增不减**,列和表一视同仁。判据是「另一条分支不重启会不会当场
    挂」,不是「它重启后能不能自己长回来」:那条分支的进程只在第一次打开库时跑
    schema,之后一直攥着同一个连接。ADD / CREATE 对在途连接安全,删东西不是。

    建出来是空表(主干不写它)。定义照抄 `wechat-oa` 分支 schema.sql 那一份,
    列名和 tokenize 必须一字不差,否则它的 INSERT 照样失败,且它重启也改不回来。
    """
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS article_fts USING fts5(
          article_id UNINDEXED,
          title_tok,
          digest_tok,
          body_tok,
          tokenize='unicode61 remove_diacritics 0'
        )
        """
    )


def _migrate_to_v19(conn: sqlite3.Connection) -> None:
    """新增 article_fetch_rounds:「这一篇是知识库哪一次业务抓取头一回发现的」。

    单开一张表,不给 articles 加列:`wechat-oa` 分支的 `upsert_article_from_blog`
    是逐列写死的,加一张它不碰的表对它零影响(口径同 v17/v18)。

    建出来是空表,存量文章不回填:它们的抓取身份是「说不清」而不是「不是本次」,
    硬回填等于凭空造事实(见 kb/fetch_rounds.py 的 `today`)。
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS article_fetch_rounds (
          article_id  TEXT PRIMARY KEY REFERENCES articles(id) ON DELETE CASCADE,
          round_key   TEXT NOT NULL
        )
        """
    )
