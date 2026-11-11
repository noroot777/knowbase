# -*- coding: utf-8 -*-
"""SQLite 索引存储:documents / chunks / FTS5 / 向量表。

中文 FTS:FTS5 的 unicode61 不分中文词,所以入库前用 jieba 分词、
空格连接存到 *_tok 列;查询同样先分词。这与 WeChatOA_Aggregation
的做法一致。

向量表用 sqlite-vec 的 vec0 虚拟表;没装 sentence-transformers 或
没跑过 embed 时向量表为空,检索层自动退化为纯 FTS。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import jieba
import sqlite_vec

from kb import config
from kb.config import EMBEDDING_DIM
# 老库升级在 kb/store_migrate.py(收藏表 DDL 也在那儿)
from kb import store_migrate as mig
from kb import favorite_recovery, scan_evidence
from kb.scan_status import ScanReport

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
  path          TEXT PRIMARY KEY,
  source        TEXT NOT NULL,
  title         TEXT NOT NULL DEFAULT '',
  account       TEXT NOT NULL DEFAULT '',
  published     TEXT NOT NULL DEFAULT '',
  url           TEXT NOT NULL DEFAULT '',
  content_hash  TEXT NOT NULL DEFAULT '',
  indexed_at    TEXT,
  extracted_at  TEXT,          -- NULL = 还没做 entity/topic 提取
  summary       TEXT NOT NULL DEFAULT '',
  -- 软广判定(提取阶段顺带产出,见 kb/extract.py)
  promo_level   TEXT NOT NULL DEFAULT '',  -- '' = 未判定;none/soft/hard
  promo_reason  TEXT NOT NULL DEFAULT '',
  promo_at      TEXT,
  -- 「这一版内容里没有可提取的文字」的终态(见 kb/extract.py 的 body_gap)。
  -- 存的是当时那份 content_hash,不是一个布尔:正文哪天被补回来、或者 md 以
  -- 任何方式变了,hash 就对不上,这一篇自动回到提取队列。
  no_body_hash  TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS index_scan_roots (
  root TEXT PRIMARY KEY,
  device INTEGER NOT NULL,
  inode INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS index_scan_directories (
  path TEXT PRIMARY KEY,
  device INTEGER NOT NULL,
  inode INTEGER NOT NULL
);
-- idx_documents_promo 在 store_migrate.migrate_promo 里建(老库先补列才能建索引)

CREATE TABLE IF NOT EXISTS doc_tags (
  path  TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE,
  tag   TEXT NOT NULL,
  PRIMARY KEY (path, tag)
);
CREATE INDEX IF NOT EXISTS idx_doc_tags_tag ON doc_tags(tag);

-- LLM 提取出的实体(比 tag 结构化:带类型)
CREATE TABLE IF NOT EXISTS entities (
  path    TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE,
  entity  TEXT NOT NULL,      -- 原始名,如 Claude Code
  kind    TEXT NOT NULL DEFAULT '',  -- project/product/org/model/research/other
  norm    TEXT NOT NULL DEFAULT '',  -- entity_norm 归一键,变体聚合/过滤用
  PRIMARY KEY (path, entity)
);
CREATE INDEX IF NOT EXISTS idx_entities_entity ON entities(entity);
-- idx_entities_norm 在 store_migrate.migrate_entities 里建(老库先补列才能建索引)

CREATE TABLE IF NOT EXISTS chunks (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  path     TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE,
  seq      INTEGER NOT NULL,
  heading  TEXT NOT NULL DEFAULT '',
  text     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  chunk_id UNINDEXED,
  title_tok,
  text_tok,
  tokenize='unicode61'
);

-- 问答会话(web UI 的 chatbox,与索引数据同库但互不相干)
CREATE TABLE IF NOT EXISTS conversations (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  title       TEXT NOT NULL DEFAULT '',
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  conversation_id  INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role             TEXT NOT NULL,               -- user / assistant
  content          TEXT NOT NULL,
  refs_json        TEXT NOT NULL DEFAULT '[]',  -- assistant 消息的引用来源
  plan_json        TEXT NOT NULL DEFAULT '',    -- assistant 消息的查询计划
  model            TEXT NOT NULL DEFAULT '',
  created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id);

-- 日报的「这一条上报过没有」账本。日报原来只按时间窗 + top-N 取材,于是没挤进
-- 名额的条目在下一个窗口里两个桶都选不到,**静默永久丢失**(实测一份日报
-- late_total=679 而只带得走 30 条)。判据换成「这一条有没有被哪一份日报带走过」,
-- 没带走的就留在队列里等下一份 —— 口径在 kb/daily.py。
--
-- 故意**不**对 documents 建外键:清理脚本删掉一篇文章不该让它重新变成未上报
-- (它确实报过),而残留的孤儿行是惰性的。
CREATE TABLE IF NOT EXISTS daily_carried (
  path       TEXT NOT NULL,
  day        TEXT NOT NULL,   -- 带走它的那一份日报的日期;'#seed' = 启用账本时一次性盖的章,
                             -- '#drop' = 人工从队列里丢弃(见 kb/daily_carry.py 的 DROP_DAY)
  carried_at TEXT NOT NULL,
  -- 当初送进模型的那一份素材的指纹(kb.daily_gain.material_sig)。可空:老行的空值
  -- 是「没记下」,不是「和现在一样」(那一档面板报「不知道」,不报 0)。面板那个
  -- 「再出一份能多带进来多少」靠它认出"带走过、但带走的是另一个版本"
  -- (正文后来补全了、摘要刚提取出来)。
  -- 老库补列在 store_migrate.migrate_daily_sig。
  material_sig TEXT,
  PRIMARY KEY (path, day)
);

-- 日报自己的几个标量状态(目前只有 carry_epoch:账本是什么时候启用的)。
CREATE TABLE IF NOT EXISTS daily_state (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

_VEC_SCHEMA = f"""
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_vec USING vec0(
  chunk_id INTEGER PRIMARY KEY,
  embedding float[{EMBEDDING_DIM}]
);
"""


def tokenize(text: str) -> str:
    """jieba 分词,空格连接 —— 入库和查询用同一个函数。"""
    return " ".join(t for t in jieba.cut_for_search(text) if t.strip())


def promo_exclude_sql(alias: str = "d") -> str:
    """软广排除子句,检索(kb.search)和枚举(kb.aggregate)共用同一份。

    挡两样东西:被判 hard 的原文,以及它拆出来的条目(条目自己的 promo_level 永远
    是空的,按 documents.url 回溯到原文)。
    `pm.url <> ''` 不能省:否则一篇空 url 的文章被判 hard,所有空 url 文档会被一并挡掉。
    alias 只由本仓库的调用方传固定字面量,不接受外部输入。返回的是裸条件,
    不带前导 AND。
    """
    return (f"{alias}.promo_level <> 'hard'"
            f" AND NOT EXISTS (SELECT 1 FROM documents pm"
            f" WHERE pm.url = {alias}.url AND pm.url <> ''"
            f" AND pm.promo_level = 'hard')")


def promo_level_sql(alias: str = "d") -> str:
    """一篇文档的有效软广档位,作为 SELECT 表达式用。

    自己判过就用自己的;没判过(条目化衍生条目永远是空的)就按 url 从被拆的那篇原文
    继承,回溯关系必须和 promo_exclude_sql 一致。
    同一个 url 挂多篇时按 hard > soft > none 取最重的一档。`pm.url <> ''` 的理由同
    promo_exclude_sql。
    """
    return (
        f"CASE WHEN {alias}.promo_level <> '' THEN {alias}.promo_level ELSE"
        f" COALESCE((SELECT pm.promo_level FROM documents pm"
        f" WHERE pm.url = {alias}.url AND pm.url <> '' AND pm.path <> {alias}.path"
        f" AND pm.promo_level <> ''"
        f" ORDER BY CASE pm.promo_level WHEN 'hard' THEN 0 WHEN 'soft' THEN 1"
        f" ELSE 2 END LIMIT 1), '') END"
    )


def effective_promo_levels(conn, paths: list[str]) -> dict[str, str]:
    """批量取一批文档的有效软广档位,口径与 promo_level_sql 同一份。

    给检索用:排序要在截断 top-k **之前**知道谁是 soft,而那时还没查文档元数据。
    只有 soft/hard 才进返回值,none 和未判定的不占位。
    """
    out: dict[str, str] = {}
    for i in range(0, len(paths), 400):     # SQLITE_MAX_VARIABLE_NUMBER 留余量
        chunk = paths[i:i + 400]
        ph = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"SELECT d.path, {promo_level_sql('d')} AS lvl FROM documents d"
            f" WHERE d.path IN ({ph})", chunk
        ):
            if r["lvl"] in ("soft", "hard"):
                out[r["path"]] = r["lvl"]
    return out


def db_uri(db_path: Path) -> str:
    """一个库文件的规范 `file:` URI。口径只有这一份。

    必须用 `Path.as_uri()` 做 percent-encode,不许手写 `f"file:{path}"`:路径里的 `#`
    和 `?` 会被 SQLite 当成 fragment / query 截断,打开的是另一个名字更短的库。
    """
    return Path(db_path).absolute().as_uri()


def connect(db_path: Path | None = None, *,
            check_same_thread: bool = True) -> sqlite3.Connection:
    """开一条 kb.db 连接。

    `check_same_thread=False` 只给「一条连接被同一个逻辑任务串行地跨线程用」
    的场合(流式响应的同步生成器,见 `kb/web/chat_api.py` 的 `api_ask_stream`);
    会被并发使用的连接不许关这道检查。
    """
    db_path = db_path or config.db_path()
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    # `uri=True` 是为了这条连接上后来的 ATTACH(`extract_optin.attached_feeds` 以只读挂
    # feeds.db):ATTACH 认不认 `file:…?mode=ro` 取决于连接有没有带 SQLITE_OPEN_URI,
    # 显式开,不押在 SQLite 的构建选项上。开了之后主库路径也必须是规范 URI(见 `db_uri`)。
    conn = sqlite3.connect(db_uri(db_path), uri=True, timeout=30,
                           check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    mig.migrate_favorites(conn)
    conn.executescript(_SCHEMA)
    conn.executescript(mig.FAVORITES_DDL)
    conn.executescript(favorite_recovery.DDL)
    conn.executescript(scan_evidence.DDL)
    conn.executescript(_VEC_SCHEMA)
    mig.migrate_entities(conn)
    mig.migrate_promo(conn)
    mig.migrate_no_body(conn)
    mig.migrate_fav_anchor(conn)
    mig.migrate_daily_sig(conn)
    return conn


# ── 写入 ──────────────────────────────────────────────────────────────────────

def doc_needs_reindex(conn: sqlite3.Connection, path: str, content_hash: str) -> bool:
    row = conn.execute(
        "SELECT content_hash FROM documents WHERE path=?", (path,)
    ).fetchone()
    return row is None or row["content_hash"] != content_hash


def observed_document_is_current(conn: sqlite3.Connection, doc) -> bool:
    """相同原文无需重建索引;精确匹配已提交版本时可更新目录凭据。"""
    if doc_needs_reindex(conn, doc.path, doc.content_hash):
        return False
    scan_evidence.remember(conn, doc)
    return True


def promo_tag_wanted(level: str, in_file: bool) -> bool:
    """一次索引重建之后,`flag/软广` 那一行该在不该在 —— 这条规则只有这一份。

    判定是 hard 就有、是 none/soft 就没有,还没判过(`''`)就跟着文件(那时 md 那行
    是唯一记录,索引不去覆盖它)。
    消费方:`_align_promo_tag`(它是这条规则的 SQL 实现,两边要一起改)和
    `kb.doc_rewrite.index_projection_matches`。
    """
    if level == "hard":
        return True
    if level in ("none", "soft"):
        return False
    return in_file


def _align_promo_tag(conn: sqlite3.Connection, path: str) -> None:
    """重建 doc_tags 时,`flag/软广` 那一行按库里的判定定,不按 frontmatter。

    `promo_tag_wanted` 的 SQL 实现,两边要一起改。md 那行可能过时(回写失败、手工
    改过),所以判据只能是落库的那份判定:明确不是 hard 就摘掉,明确是 hard 就补上。
    `promo_level = ''`(还没判过)两样都不做:那时 md 那行是唯一记录,摘掉等于丢数据。
    判据待在两条写语句自己的 WHERE 里,口径同 `kb.extract_promo.save_promo`。
    """
    from kb.extract_promo import PROMO_TAG

    conn.execute(
        "DELETE FROM doc_tags WHERE path=? AND tag=?"
        " AND (SELECT promo_level FROM documents WHERE path=?) IN ('none','soft')",
        (path, PROMO_TAG, path))
    conn.execute(
        "INSERT OR IGNORE INTO doc_tags (path, tag)"
        " SELECT ?, ? WHERE"
        " (SELECT promo_level FROM documents WHERE path=?) = 'hard'",
        (path, PROMO_TAG, path))


def upsert_document(conn: sqlite3.Connection, doc, chunks, now: str) -> None:
    """文档、派生索引与该版本的目录凭据同事务交付,任一步失败都撤回本篇。"""
    with scan_evidence.document_write(conn):
        _upsert_document(conn, doc, chunks, now)
        scan_evidence.remember(conn, doc, replace=True)


def _upsert_document(conn: sqlite3.Connection, doc, chunks, now: str) -> None:
    """写入/更新一篇文档及其 chunk 与 FTS。旧 chunk(含向量)全部删除重建。"""
    # 老 chunk 的向量一并清掉(chunk_id 会变)
    old_ids = [r["id"] for r in conn.execute(
        "SELECT id FROM chunks WHERE path=?", (doc.path,)
    ).fetchall()]
    if old_ids:
        ph = ",".join("?" * len(old_ids))
        conn.execute(f"DELETE FROM chunk_vec WHERE chunk_id IN ({ph})", old_ids)
        conn.execute(f"DELETE FROM chunks_fts WHERE chunk_id IN ({ph})", old_ids)
    conn.execute("DELETE FROM chunks WHERE path=?", (doc.path,))

    conn.execute(
        """
        INSERT INTO documents (path, source, title, account, published, url,
                               content_hash, indexed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
          source=excluded.source, title=excluded.title, account=excluded.account,
          published=excluded.published, url=excluded.url,
          content_hash=excluded.content_hash, indexed_at=excluded.indexed_at
        """,
        (doc.path, doc.source, doc.title, doc.account, doc.published,
         doc.url, doc.content_hash, now),
    )
    favorite_recovery.restore(conn, doc)

    conn.execute("DELETE FROM doc_tags WHERE path=?", (doc.path,))
    conn.executemany(
        "INSERT OR IGNORE INTO doc_tags (path, tag) VALUES (?, ?)",
        [(doc.path, t) for t in doc.tags],
    )
    _align_promo_tag(conn, doc.path)

    title_tok = tokenize(doc.title)
    for ch in chunks:
        cur = conn.execute(
            "INSERT INTO chunks (path, seq, heading, text) VALUES (?, ?, ?, ?)",
            (doc.path, ch.seq, ch.heading, ch.text),
        )
        conn.execute(
            "INSERT INTO chunks_fts (chunk_id, title_tok, text_tok) VALUES (?, ?, ?)",
            (cur.lastrowid, title_tok, tokenize(ch.heading + " " + ch.text)),
        )


def remove_missing_documents(conn: sqlite3.Connection, report: ScanReport) -> int:
    """只清理完整扫描已证明缺失的文档,并保留同一原文的可撤销关联。

    普通路径集合、未消费完的扫描都没有删除授权。异常/停用/排除/未覆盖的
    范围全部保留;显式永久删除与历史清理应直接调用 remove_documents。
    """
    if not isinstance(report, ScanReport):
        raise TypeError("清理缺失文档需要 ScanReport,路径集合不是删除授权")
    report.validate()
    off = {s.name for s in config.sources() if not s.enabled}
    rows = conn.execute("SELECT path, source, content_hash FROM documents").fetchall()
    report.check_history(conn, rows)
    report.check_document_evidence(conn, rows)
    candidates = [row for row in rows if row['source'] not in off
                  and report.allows_missing(row['path'], row['source'])]
    missing = [row for row in candidates if report.probe_missing(row['path'])]
    report.validate()
    dead = tuple(row['path'] for row in missing
                 if report.allows_missing(row['path'], row['source']))
    report.remember_directories(conn)
    return remove_documents(conn, dead, recoverable=True)


def remove_documents(conn: sqlite3.Connection, paths, *, recoverable: bool = False) -> int:
    removed = 0
    for path in paths:
        favorite_recovery.remember(conn, path, recoverable=recoverable)
        ids = [row["id"] for row in conn.execute(
            "SELECT id FROM chunks WHERE path=?", (path,)
        ).fetchall()]
        if ids:
            ph = ",".join("?" * len(ids))
            conn.execute(f"DELETE FROM chunk_vec WHERE chunk_id IN ({ph})", ids)
            conn.execute(f"DELETE FROM chunks_fts WHERE chunk_id IN ({ph})", ids)
        removed += conn.execute("DELETE FROM documents WHERE path=?", (path,)).rowcount
    return removed


def chunks_without_vectors(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT c.id, c.text, d.title
        FROM chunks c JOIN documents d ON d.path = c.path
        WHERE c.id NOT IN (SELECT chunk_id FROM chunk_vec)
        ORDER BY c.id
        """
    ).fetchall()


def insert_vectors(conn: sqlite3.Connection, ids: list[int], vecs) -> None:
    """vecs 每项可以是 float 列表,也可以是已经打好包的 float32 裸字节
    (子进程编码回来的就是裸字节,见 kb/embedder.py)。"""
    import struct
    for cid, v in zip(ids, vecs):
        blob = (bytes(v) if isinstance(v, (bytes, bytearray, memoryview))
                else struct.pack(f"{len(v)}f", *v))
        conn.execute(
            "INSERT OR REPLACE INTO chunk_vec (chunk_id, embedding) VALUES (?, ?)",
            (cid, blob),
        )


# ── 读取 ──────────────────────────────────────────────────────────────────────

def doc_body(conn: sqlite3.Connection, path: str) -> str:
    """把一篇文章的 chunk 按正文顺序拼回全文。

    ORDER BY 必须写在子查询里:group_concat 的拼接顺序取决于聚合看到行的顺序,
    外层 ORDER BY 约束不到聚合输入。
    """
    row = conn.execute(
        "SELECT group_concat(text, char(10)) AS body FROM "
        "(SELECT text FROM chunks WHERE path=? ORDER BY seq)",
        (path,),
    ).fetchone()
    return (row["body"] if row and row["body"] else "") or ""


def doc_input_snapshot(conn: sqlite3.Connection, path: str) -> dict | None:
    """一篇文章喂给模型的那组输入 + 它所属的那一版,一条语句一个快照。

    title / account / 正文 / 版本号必须同属一版:拆成几句读的话,中间另一条连接的索引
    可以把这一篇换版(提取不持维护锁),读到的就是旧标题配新正文。「这一版还是不是
    当前那一版」由写入侧回答(见 kb/extract.py 的 `mark_no_body` 与
    `kb/extract_promo.py` 的 `commit_promo`)。

    没有这一行文档时返回 None。chunks 一条都没有时 body 是空串(不是 None)。
    """
    row = conn.execute(
        "SELECT (SELECT title FROM documents WHERE path=?) AS title,"
        " (SELECT account FROM documents WHERE path=?) AS account,"
        " (SELECT content_hash FROM documents WHERE path=?) AS version,"
        " (SELECT count(*) FROM documents WHERE path=?) AS alive,"
        " group_concat(text, char(10)) AS body FROM "
        "(SELECT text FROM chunks WHERE path=? ORDER BY seq)",
        (path, path, path, path, path),
    ).fetchone()
    if row is None or not row["alive"]:
        return None
    return {"path": path, "title": row["title"] or "",
            "account": row["account"] or "",
            "version": row["version"] or "", "body": row["body"] or ""}
