# -*- coding: utf-8 -*-
"""文章 / 公众号 SQLite 仓储。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from src.db.body_text import normalize_body_text
from src.db.connection import ensure_database_ready, get_connection
from src.db._repo_exclusion import ExclusionMixin, _excluded_clause
from src.utils.helpers import time_now


def _parse_create_time_unix(create_time: str) -> int | None:
    create_time = (create_time or "").strip()
    if not create_time:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(datetime.strptime(create_time, fmt).timestamp())
        except ValueError:
            continue
    return None


# ── 文章表的列清单只写一份 ────────────────────────────────────────────────────
# `upsert_article_from_blog` 的两条写语句(试插 + upsert)用同一组列和占位符,
# 必须逐字一致。`is_user_deleted` 写成字面量 0(本地标记,不跟采集结果走),
# 所以占位符比列少一个。
_ARTICLE_COLUMNS = (
    "id, account_name, title, digest, link, cover_url,"
    " create_time, create_time_unix, is_wx_deleted, is_user_deleted,"
    " item_show_type, llm_summary, word_count, ingested_at, updated_at,"
    " source, import_listed"
)
_ARTICLE_VALUES = "?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?"


class AccountNameTaken(Exception):
    """要订阅的号和一个已有档案同名,而那个档案属于另一个 `__biz`。

    `accounts.name` 是主键,`articles.account_name` 和导出的 vault 目录都按它归档:
    把那一行的 fakeid 换成新号,等于把旧号的全部历史接到新号身份上,而外键全都
    合法、谁也不报错。只能拒掉,由调用方说清楚。
    """

    def __init__(self, name: str, held: str, wanted: str) -> None:
        super().__init__(name)
        self.name, self.held, self.wanted = name, held, wanted


class ArticleRepository(ExclusionMixin):
    """文章 / 公众号仓储。「不再收录」那一块在同目录的 `_repo_exclusion.py`(mixin)。"""

    def __init__(self, conn: sqlite3.Connection | None = None) -> None:
        self._own_conn = conn is None
        ensure_database_ready()
        self.conn = conn or get_connection()

    def close(self) -> None:
        if self._own_conn:
            self.conn.close()

    def __enter__(self) -> ArticleRepository:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    # ── 公众号 ─────────────────────────────────────────────────────────────

    def upsert_account(
        self,
        name: str,
        fakeid: str,
        latest_crawl_at: str = "",
        *,
        in_crawl_config: int = 1,
    ) -> None:
        now = time_now()
        self.conn.execute(
            """
            INSERT INTO accounts (name, fakeid, latest_crawl_at, in_crawl_config, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
              fakeid=excluded.fakeid,
              latest_crawl_at=COALESCE(NULLIF(excluded.latest_crawl_at,''), accounts.latest_crawl_at),
              in_crawl_config=MAX(accounts.in_crawl_config, excluded.in_crawl_config),
              updated_at=excluded.updated_at
            """,
            (name, fakeid, latest_crawl_at or "", int(in_crawl_config), now, now),
        )

    def upsert_import_account(self, name: str) -> None:
        """链接导入：仅满足外键的占位账号，不加入批量爬取配置。"""
        now = time_now()
        fakeid = f"import:{name}"
        self.conn.execute(
            """
            INSERT INTO accounts (name, fakeid, latest_crawl_at, in_crawl_config, created_at, updated_at)
            VALUES (?, ?, '', 0, ?, ?)
            ON CONFLICT(name) DO NOTHING
            """,
            (name, fakeid, now, now),
        )

    def enable_crawl_account(self, name: str, fakeid: str) -> str:
        """用户主动添加:加入批量爬取配置。返回实际入库的档案键。

        先按 fakeid 认号:认出来了只更新那一行、把新名字记进 display_name,不插
        新行。name 是主键,文章和 vault 目录都按它归档 —— 改名后照新名字再插一行,
        同一个号的文章会裂成两套主键、两个目录。

        这个名字已经是另一个 `__biz` 的档案时抛 `AccountNameTaken`,不覆盖它。
        """
        now = time_now()
        fakeid = (fakeid or "").strip()
        if fakeid:
            # removed=0 的优先:移除过又重新订阅时,复活旧行而不是另起一行
            row = self.conn.execute(
                "SELECT name FROM accounts WHERE fakeid=? ORDER BY removed, created_at "
                "LIMIT 1", (fakeid,)
            ).fetchone()
            if row is not None and row["name"] != name:
                existing = str(row["name"])
                self.conn.execute(
                    "UPDATE accounts SET in_crawl_config=1, removed=0, updated_at=? "
                    "WHERE name=?", (now, existing),
                )
                # 用户搜到的这个名字就是绿泡泡上的当前昵称,顺手把改名记下来
                self.set_account_display_name(existing, name)
                return existing
        cur = self.conn.execute(
            """
            INSERT INTO accounts (name, fakeid, latest_crawl_at, in_crawl_config, created_at, updated_at)
            VALUES (?, ?, '', 1, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
              -- WHERE 放行时只剩三种可能:这个名字没人占、占着的就是同一个
              -- fakeid、或者占着的是个占位键。空 fakeid 一律不许把已有归属抹掉
              -- ——那种调用只是在说"确保这个名字在采集列表里",没在声明身份。
              fakeid=CASE WHEN excluded.fakeid <> '' THEN excluded.fakeid
                          ELSE accounts.fakeid END,
              in_crawl_config=1,
              removed=0,
              updated_at=excluded.updated_at
            -- **归属判定就在这里,不在 Python 那边先 SELECT 一次。** 先查后写是
            -- TOCTOU:两个请求(面板上那个 tgtBusy 只管单个页面,管不到另一个标签
            -- 页、更管不到独立的 CLI 进程)都读到"这个名字没人占",随后第二条
            -- UPSERT 照样把第一条刚写进去的 fakeid 盖掉,两边都报「已添加」
            -- (2026-10-01 第 3 轮审查 50/50 复现,真实 HTTP→CLI→仓储一条链也
            -- 复现了)。SQLite 把写入串行化,所以判据只有待在写语句自己的 WHERE
            -- 里,才和那次写入同生共死。放行不了就是 0 行,由调用方抛出来。
            WHERE excluded.fakeid = ''
               OR accounts.fakeid = ''
               OR accounts.fakeid = excluded.fakeid
               OR substr(accounts.fakeid, 1, 7) = 'import:'
            """,
            (name, fakeid, now, now),
        )
        if cur.rowcount == 0:
            raise AccountNameTaken(name, self.name_held_by(name), fakeid)
        return name

    def name_held_by(self, name: str) -> str:
        """这个档案名现在挂在哪个 `__biz` 上。只给错误文案用,不是闸门 ——
        闸门是 `enable_crawl_account` 那条 UPSERT 自己的 WHERE。

        `import:` 占位键和空 fakeid 不算占着(还没核实过归属),跟那条 WHERE 里的
        两句豁免一一对应。
        """
        row = self.conn.execute(
            "SELECT fakeid FROM accounts WHERE name=?", (name,)
        ).fetchone()
        held = str(row["fakeid"] or "") if row is not None else ""
        return "" if held.startswith("import:") else held

    def account_in_crawl_config(self, name: str) -> bool:
        row = self.conn.execute(
            "SELECT in_crawl_config FROM accounts WHERE name=? AND removed=0",
            (name,),
        ).fetchone()
        return bool(row and int(row["in_crawl_config"] or 0) == 1)

    def list_accounts(self, *, crawl_config_only: bool = True) -> list[dict[str, Any]]:
        # removed=1 是"已移出订阅列表"的行,只为撑住 articles 的外键才留着,不该露面
        where = "WHERE a.removed = 0"
        if crawl_config_only:
            where += " AND a.in_crawl_config = 1"
        rows = self.conn.execute(
            f"""
            SELECT a.name, a.fakeid, a.display_name, a.latest_crawl_at,
                   a.in_crawl_config, COUNT(ar.id) AS article_count
            FROM accounts a
            LEFT JOIN articles ar ON ar.account_name = a.name
              AND ar.is_wx_deleted = 0 AND ar.is_user_deleted = 0
            {where}
            GROUP BY a.name, a.fakeid, a.display_name, a.latest_crawl_at,
                     a.in_crawl_config
            ORDER BY a.name
            """
        ).fetchall()
        return [
            {
                "name": r["name"],
                "fakeid": r["fakeid"],
                "display_name": r["display_name"] or "",
                "latest_update_time": r["latest_crawl_at"] or "",
                "article_count": r["article_count"],
                "in_crawl_config": int(r["in_crawl_config"] or 0),
            }
            for r in rows
        ]

    def get_name2fakeid(self, *, crawl_config_only: bool = True) -> dict[str, str]:
        if crawl_config_only:
            rows = self.conn.execute(
                "SELECT name, fakeid FROM accounts "
                "WHERE removed = 0 AND in_crawl_config = 1"
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT name, fakeid FROM accounts WHERE removed = 0"
            ).fetchall()
        return {r["name"]: r["fakeid"] for r in rows}

    def set_account_latest_crawl(self, name: str, t: str) -> None:
        self.conn.execute(
            "UPDATE accounts SET latest_crawl_at=?, updated_at=? WHERE name=?",
            (t, time_now(), name),
        )

    def set_account_display_name(self, name: str, display: str) -> bool:
        """记下公众号在绿泡泡上的当前昵称。改了返回 True,没变或读不到返回 False。

        不动 name:它是主键,articles.account_name 指向它(没有 ON UPDATE CASCADE),
        已导出的 vault markdown 也按它归档。
        """
        display = (display or "").strip()
        if not display:
            return False
        row = self.conn.execute(
            "SELECT display_name FROM accounts WHERE name=?", (name,)
        ).fetchone()
        # 没这个号或昵称没变:不写,免得每篇文章都白翻一次 updated_at
        if row is None or (row["display_name"] or "") == display:
            return False
        self.conn.execute(
            "UPDATE accounts SET display_name=?, updated_at=? WHERE name=?",
            (display, time_now(), name),
        )
        return True

    def remove_account_from_list(self, name: str) -> None:
        """仅从订阅列表移除，保留已爬文章。

        有文章的号只打 removed 标记(列表查询按 removed=0 过滤),不许 DELETE:
        articles.account_name 是指向它的外键,删父行会留下孤儿;PRAGMA
        foreign_keys=OFF 在事务里被忽略,绕不过去。一篇都没有的才真删。
        """
        has_articles = self.conn.execute(
            "SELECT 1 FROM articles WHERE account_name=? LIMIT 1", (name,)
        ).fetchone()
        if has_articles:
            self.conn.execute(
                "UPDATE accounts SET removed=1, in_crawl_config=0, updated_at=? "
                "WHERE name=?",
                (time_now(), name),
            )
        else:
            self.conn.execute("DELETE FROM accounts WHERE name=?", (name,))

    # ── 文章写入 ─────────────────────────────────────────────────────────────

    def upsert_article_from_blog(
        self,
        account_name: str,
        blog: dict[str, Any],
        *,
        source: str = "crawl",
        fetch_round: str = "",
    ) -> bool:
        """入库 / 更新一篇文章。**被永久排除的身份一律写不进来,返回 False。**

        排除优先:发现阶段的黑名单检查只是早一道,授权不了更晚的写入。判据
        (`_excluded_clause`)取反拼进每一条写语句自己的 WHERE,包括探「是不是首次
        插入」那一条。

        `fetch_round`(知识库哪一次业务抓取头一回发现它)只在首次落库时记,和首次
        元数据一起落、一起撤:
        - 先拿同一组值试插一次,`rowcount == 1` 就是「首次插入且没被排除」的确证。
        - 不能等正文抓完再补记(正文落库后这一篇不再进采集队列),也不能靠「身份表
          里没有行」倒推(存量文章、手工导入同样没有行)。
        - 拿不到批次号就什么都不记:首次来源保持未知,后面也不许有谁替它补。
        - 身份行用 `INSERT OR IGNORE`,只为容忍外键没开时删文章留下的孤行。

        第二条语句无条件跑,它的 rowcount 才是拒写的判据;它同时兜住试插那条
        `OR IGNORE` 吞掉的 CHECK / NOT NULL 违反。

        整篇写入是一个可回滚的单元:先 `SAVEPOINT`,任何一步抛出来就 `ROLLBACK TO`
        撤掉这一篇再原样上抛 —— 否则调用方逐篇接住异常后,下一篇的 commit 会把
        「有文章、没来源」的半条提交掉,来源再也补不上。用 savepoint 而不是
        `rollback()`:调用方事务里别的业务写入不能连带撤掉。不按错误类型分支。
        自动提交态下进来时,收尾的 `RELEASE` 会把这一篇提交掉(拒写时同理)。

        见 `docs/decisions/failure-drop.md`(排除)、`docs/decisions/daily.md`(首次抓取身份)。
        """
        aid = str(blog.get("id") or "").strip()
        if not aid:
            return False
        now = time_now()
        create_time = str(blog.get("create_time") or "")
        cover_url = str(blog.get("cover") or "")
        article_source = "import" if source == "import" else "crawl"
        import_listed = 1 if source == "import" else 0
        link = str(blog.get("link") or "")
        excluded, keys = _excluded_clause(aid, link)
        guard = f"NOT {excluded}"
        values = (
            aid,
            account_name,
            str(blog.get("title") or ""),
            str(blog.get("digest") or ""),
            link,
            cover_url,
            create_time,
            _parse_create_time_unix(create_time),
            1 if blog.get("is_deleted") else 0,
            int(blog.get("item_show_type") or 0),
            str(blog.get("summary") or "") or None,
            blog.get("word_count"),
            now,
            now,
            article_source,
            import_listed,
        )
        self.conn.execute("SAVEPOINT one_article")
        try:
            wrote = self._write_one_article(aid, values, keys, guard,
                                            fetch_round, blog)
        except BaseException:
            # 只撤这一篇(调用方事务里别的写入原样留着),撤完原样上抛,不吞。
            self.conn.execute("ROLLBACK TO SAVEPOINT one_article")
            self.conn.execute("RELEASE SAVEPOINT one_article")
            raise
        self.conn.execute("RELEASE SAVEPOINT one_article")
        return wrote

    def _write_one_article(self, aid: str, values: tuple, keys: tuple,
                           guard: str, fetch_round: str,
                           blog: dict[str, Any]) -> bool:
        """`upsert_article_from_blog` 的写入正文。**只许在 savepoint 里调。**

        这个函数里的全部写 = 「这一篇」的原子单元 = 排除判据的覆盖范围:
        往这里加的语句也得带上 `guard`。
        """
        # 探「是不是首次插入」那一条也带 guard:被排除的身份连这一条都不许插进来。
        first = self.conn.execute(
            f"INSERT OR IGNORE INTO articles ({_ARTICLE_COLUMNS})"
            f" SELECT {_ARTICLE_VALUES} WHERE {guard}",
            (*values, *keys),
        ).rowcount == 1
        round_key = str(fetch_round or "").strip()
        if first and round_key:
            self.conn.execute(
                "INSERT OR IGNORE INTO article_fetch_rounds (article_id, round_key)"
                " VALUES (?, ?)",
                (aid, round_key),
            )
        # SQLite 要求带 upsert 的 `INSERT ... SELECT` 必须有 WHERE,这里正好是判据。
        # DO UPDATE 那半也带一遍:冲突的那一行可能正是被排除的身份,不带的话它会
        # 被这次采集原地改成一条正常行。
        cur = self.conn.execute(
            f"""
            INSERT INTO articles ({_ARTICLE_COLUMNS})
            SELECT {_ARTICLE_VALUES}
            WHERE {guard}
            ON CONFLICT(id) DO UPDATE SET
              account_name=excluded.account_name,
              title=excluded.title,
              digest=excluded.digest,
              link=excluded.link,
              cover_url=excluded.cover_url,
              create_time=excluded.create_time,
              create_time_unix=excluded.create_time_unix,
              is_wx_deleted=excluded.is_wx_deleted,
              item_show_type=excluded.item_show_type,
              llm_summary=COALESCE(excluded.llm_summary, articles.llm_summary),
              word_count=COALESCE(excluded.word_count, articles.word_count),
              updated_at=excluded.updated_at,
              source=articles.source,
              import_listed=CASE
                WHEN excluded.import_listed = 1 THEN 1
                ELSE articles.import_listed
              END
            WHERE {guard}
            """,
            (*values, *keys, *keys),
        )
        if not cur.rowcount:
            return False                    # 这个身份已经被永久排除,一个字节都没写
        tags = blog.get("tags")
        if isinstance(tags, list) and tags:
            self.set_llm_tags(aid, [str(t) for t in tags if str(t).strip()])
        return True

    def set_llm_tags(self, article_id: str, tags: list[str]) -> None:
        self.conn.execute(
            "DELETE FROM article_llm_tags WHERE article_id=?", (article_id,)
        )
        for tag in tags:
            t = tag.strip()
            if t:
                self.conn.execute(
                    "INSERT OR IGNORE INTO article_llm_tags (article_id, tag) VALUES (?, ?)",
                    (article_id, t),
                )

    def set_body_text(self, article_id: str, raw: Any, *, link: str = "") -> bool:
        """落一篇正文。**被永久排除的身份一律写不进来,返回 False。**

        判据和 `upsert_article_from_blog` 同一份(`_excluded_clause`):正文是抓取
        链路上最后落库的东西,用户可能在抓取中途按下「不再抓取」,只守元数据那
        一道的话正文会以孤儿身份写回来。
        """
        text = normalize_body_text(raw)
        now = time_now()
        excluded, keys = _excluded_clause(article_id, link)
        guard = f"NOT {excluded}"
        cur = self.conn.execute(
            f"""
            INSERT INTO article_bodies (article_id, body_text, source_kind, fetched_at, updated_at)
            SELECT ?, ?, 'crawl', ?, ? WHERE {guard}
            ON CONFLICT(article_id) DO UPDATE SET
              body_text=excluded.body_text,
              updated_at=excluded.updated_at
            WHERE {guard}
            """,
            (article_id, text, now, now, *keys, *keys),
        )
        return bool(cur.rowcount)

    def get_body_text(self, article_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT body_text FROM article_bodies WHERE article_id=?",
            (article_id,),
        ).fetchone()
        return row["body_text"] if row else None

    def has_body_html(self, article_id: str) -> bool:
        row = self.conn.execute(
            """
            SELECT 1 FROM article_bodies
            WHERE article_id=? AND body_html IS NOT NULL AND length(trim(body_html)) > 0
            LIMIT 1
            """,
            (article_id,),
        ).fetchone()
        return row is not None

    def set_body_html(self, article_id: str, html: str, *, link: str = "") -> bool:
        """同 `set_body_text`:排除优先,写不进来就返回 False。"""
        now = time_now()
        excluded, keys = _excluded_clause(article_id, link)
        guard = f"NOT {excluded}"
        cur = self.conn.execute(
            f"""
            INSERT INTO article_bodies (article_id, body_text, body_html, source_kind, fetched_at, updated_at)
            SELECT ?, '', ?, 'crawl', ?, ? WHERE {guard}
            ON CONFLICT(article_id) DO UPDATE SET
              body_html=excluded.body_html,
              updated_at=excluded.updated_at
            WHERE {guard}
            """,
            (article_id, html, now, now, *keys, *keys),
        )
        return bool(cur.rowcount)

    def remove_article(self, article_id: str, account: str) -> bool:
        row = self.conn.execute(
            "SELECT id FROM articles WHERE id=? AND account_name=?",
            (article_id, account),
        ).fetchone()
        if not row:
            return False
        self.add_deleted_blacklist(article_id)
        self.conn.execute("DELETE FROM articles WHERE id=?", (article_id,))
        self.conn.execute(
            "DELETE FROM article_bodies WHERE article_id=?", (article_id,)
        )
        self.conn.execute(
            "DELETE FROM article_llm_tags WHERE article_id=?", (article_id,)
        )
        return True

    def set_word_count(self, article_id: str, count: int) -> None:
        self.conn.execute(
            "UPDATE articles SET word_count=?, updated_at=? WHERE id=?",
            (count, time_now(), article_id),
        )

    # ── 缓存清理 ─────────────────────────────────────────────────────────────

    def commit(self) -> None:
        self.conn.commit()
