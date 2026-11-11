# -*- coding: utf-8 -*-
"""entity/topic/summary/软广 提取。

软广与「正文空」两道判定的硬约束在 `docs/decisions/promo.md` / `body-gap.md` 第一节;提取结果
与正文版本绑定那条在 `fulltext.md` —— 改这块之前先读。

两条路:
- pre_tagged 来源(dr-youtube-dig):frontmatter 里已有 entity/xxx、topic/xxx 标签,
  直接解析进 entities 表。
- 其他来源:调 LLM API 读正文提取,结果进 DB;--writeback 时同步回写 md frontmatter 的 tags。

软广判定搭在提取这一步,不单开一次调用。结果落 documents.promo_level,下游(条目化
gate、检索、wiki)一律读这一列。

回写写的是 vault 文件(只动 frontmatter 的 tags),所以整段在 `kb.maintenance` 的维护锁里,
且锁内先确认这一篇还在(见 `writeback_extraction`)。
"""

from __future__ import annotations

import re
from datetime import datetime

from kb import config
from kb.norm import entity_norm, kind_norm

# 用哪个模型由设置面板「管道 · 提取打标」阶段决定(kb.llm_stages 的 "extract"),
# 别在这里写死字面量。

# 下面几组都是原样再导出,不许删:调用方按 `extract.xxx` 取这些名字,本文件里的调用
# 走的也是这些全局名。提示词、正文截断、调模型与回包归一在 `kb/extract_llm.py`。
from kb.extract_llm import (  # noqa: F401  (原样再导出,见上面那段)
    BODY_HEAD, BODY_TAIL, PROMO_HEAD, PROMO_LEVELS, PROMO_TAIL, clip_body,
    extract_with_llm, judge_promo, normalize_promo)

# feeds 来源那道「要不要买提取」的闸用到的零件;判据本身在下面的 `pending_docs`(唯一口径)。
from kb.extract_optin import (  # noqa: F401  (原样再导出)
    FEEDS_ALIAS as _FEEDS_ALIAS, FEED_DOC_PATH as _FEED_DOC_PATH,
    attached_feeds as _attached_feeds, feed_kinds as _feed_kinds)

# 软广那一族的落库与交付在 `extract_promo`,回写碰 md 文件的那三件事在 `extract_writeback`;
# 协调(取锁、确认这一篇还在、按判定对齐软广那行)留在本文件的 `writeback_extraction`。
from kb.extract_writeback import (  # noqa: F401  (原样再导出)
    refresh_content_hash, remove_writeback_tag, writeback_tags)
# 输入版本判据那一族。
from kb.extract_version import (  # noqa: F401  (原样再导出)
    StaleBody, _input_moved, _require_current_input, _still_indexed,
    body_fingerprint, input_fingerprint, model_input)
from kb.extract_promo import (  # noqa: F401  (原样再导出)
    PROMO_TAG, PromoTagNotAligned, align_promo_tag, commit_promo,
    disk_input_indexed, mark_promo_tag_pending, promo_tag_in_md,
    promo_tag_owed, promo_tag_pending_docs, save_promo, sync_promo_tag)


def _tag_slug(name: str) -> str:
    s = re.sub(r"\s+", "-", name.strip().lower())
    return re.sub(r"[#,\[\]{}|^]", "", s)


def _topic_slug(name: str) -> str:
    """主题词的 slug:比实体多吃掉斜杠。

    `topic/` 之后那一段会被 wiki 层当成页面文件名,斜杠在那里是目录分隔符。
    实体名里的斜杠是正当的(`shadcn/ui` 这类仓库名),所以只收紧主题这一侧。"""
    return re.sub(r"[/\\]+", "-", _tag_slug(name)).strip("-")


def parse_pretagged(doc) -> dict | None:
    """从已有 tags 解析 entity/topic(pre_tagged 来源的管线产物)。

    条目化来源(dr-video-projects / dr-gzh-projects)的 frontmatter 还带
    project/kind/summary:主实体的 kind、文档 summary 一并取用。"""
    entities, topics = [], []
    meta = getattr(doc, "meta", None) or {}
    proj = str(meta.get("project") or "").strip()
    proj_norm = entity_norm(proj) if proj else None
    proj_kind = kind_norm(str(meta.get("kind") or "")) if meta.get("kind") else None
    for t in doc.tags:
        if t.startswith("entity/"):
            name = t.split("/", 1)[1]
            kind = "other"
            if proj_norm and proj_kind and entity_norm(name) == proj_norm:
                kind = proj_kind
            entities.append({"name": name, "kind": kind})
        elif t.startswith("topic/"):
            topics.append(t.split("/", 1)[1])
    if not entities and not topics:
        return None
    return {"entities": entities, "topics": topics,
            "summary": str(meta.get("summary") or "")}


def save_extraction(conn, path: str, data: dict,
                    input_seen: str | None = None) -> None:
    """把一篇的提取结果落库。`input_seen` 给了就先校验模型输入,对不上整份丢掉(见 `StaleBody`)。

    正文在等模型的那段时间里可能整篇换掉,而落库会设上 `extracted_at`:旧结论一旦落下,
    这一篇就再也不进 `pending_docs`。校验和写入之间的窗口由 `commit_extraction` 关掉,
    读正文的提取路径一律走它,不要在外面自己拼。`input_seen=None` 只给不读索引正文的路
    (`parse_pretagged`;软广补判走 `commit_promo`)。
    """
    if input_seen is not None:
        _require_current_input(conn, path, input_seen)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("DELETE FROM entities WHERE path=?", (path,))
    for e in data["entities"]:
        name = str(e.get("name") or "").strip()
        if name:
            conn.execute(
                "INSERT OR IGNORE INTO entities (path, entity, kind, norm)"
                " VALUES (?, ?, ?, ?)",
                (path, name, kind_norm(str(e.get("kind") or "")), entity_norm(name)),
            )
    # topic 以 tag 形式统一存(和 pre_tagged 来源对齐)
    for t in data["topics"]:
        t = str(t).strip()
        if t and _topic_slug(t):
            conn.execute(
                "INSERT OR IGNORE INTO doc_tags (path, tag) VALUES (?, ?)",
                (path, f"topic/{_topic_slug(t)}"),
            )
    for e in data["entities"]:
        name = str(e.get("name") or "").strip()
        if name:
            conn.execute(
                "INSERT OR IGNORE INTO doc_tags (path, tag) VALUES (?, ?)",
                (path, f"entity/{_tag_slug(name)}"),
            )
    conn.execute(
        "UPDATE documents SET extracted_at=?, summary=? WHERE path=?",
        (now, str(data.get("summary") or ""), path),
    )
    # promo 单独一条 UPDATE:pre_tagged 来源的产物里没有 promo 字段,一并写会把判过的结果盖成空。
    promo = data.get("promo")
    if isinstance(promo, dict):
        if promo.get("level"):
            # 不传 version_seen:正文版本由 commit_extraction 在维护锁 + 写事务里校验。
            save_promo(conn, path, promo, now)
        # 待办不看「这次写进去了没有」,只看「接下来要对齐、而库里有明确判定」(`save_promo`
        # 返回 False 的两档库里也留着要对齐的判定)。登记在提取那个事务里,进程死在写 md
        # 之前也留得住;对齐成功后由 `align_promo_tag` 清掉。多登记幂等,漏登记没人补。
        if promo_tag_owed(conn, path):
            mark_promo_tag_pending(conn, path, True)


def extraction_tags(data: dict) -> list[str]:
    """一篇提取结果该回写进 frontmatter 的 tag(topic/entity,判 hard 再加软广)。

    slug 必须和 save_extraction 写 doc_tags 用的是同一对函数:重索引按 frontmatter 重建
    doc_tags,两侧不一致的话带斜杠的主题会回到库里。slug 完为空的主题直接丢掉。
    PROMO_TAG 在 slug 之后追加:它本身就是最终形态,不许再过 slug。
    """
    tags = [f"topic/{_topic_slug(t)}" for t in data.get("topics") or []
            if _topic_slug(str(t))]
    tags += [f"entity/{_tag_slug(e['name'])}" for e in data.get("entities") or []
             if e.get("name")]
    if (data.get("promo") or {}).get("level") == "hard":
        tags.append(PROMO_TAG)
    return tags


def writeback_extraction(conn, doc_path: str, data: dict,
                         input_seen: str | None = None) -> bool:
    """把提取结果的 tag 对齐到 md frontmatter,改了文件就刷新 content_hash。

    各条提取路径和软广补判都过这一份,口径不许各写各的。

    - 读文件 → 改 → 写回 → 刷 hash 整段在维护锁里(模型请求留在锁外):`writeback_tags` 是
      读快照再整份写回,清理在这中间删掉这一篇的话,写回会把文件重新创建出来。
    - 取锁之前先把调用方那个写事务提交掉(见下面 `conn.in_transaction` 那段)。
    - 锁内先确认这一篇还在(`_still_indexed`),不在就返回 False、不抛:文章是用户清理掉的,
      不该记成提取失败。
    - 给了 `input_seen` 就在锁内再核一次输入没换(`_input_moved`),换了同样返回 False:
      旧 tag 写进新全文就摘不掉了(`writeback_tags` 只追加)。
    """
    tags = extraction_tags(data)
    # 带着 promo 结论来的,那行 flag 按库里的判定对齐一次,不看这次或上次判的是哪一档
    # (`extract_promo.align_promo_tag`)。pre_tagged 的产物没有 promo 字段,不碰这一行。
    has_promo = isinstance(data.get("promo"), dict)
    if not tags and not has_promo:
        return False     # 没什么要写的,不必为此读一遍文件
    if conn.in_transaction:
        # 取锁之前把调用方手里的写事务落盘,由这里负责、不靠调用方自觉:SQLite 的写锁
        # 不认维护锁,攥着它等锁会让持锁的清理卡在自己的 DELETE 上,互等到 busy 超时。
        conn.commit()
    from kb.maintenance import maintenance_lock

    with maintenance_lock():
        if not _still_indexed(conn, doc_path):
            return False
        if input_seen is not None and _input_moved(conn, doc_path, input_seen):
            return False            # 见 docstring:旧 tag 贴到新全文上就摘不掉了
        try:
            # 留着原文,不只留它的 hash:登记那道边界要拿它判「文件自己那几句话动没动」。
            before: str | None = (config.vault_root() / doc_path).read_text(
                encoding="utf-8")
        except OSError:
            # 读不出来就交 None:登记那边一律拒绝,不会替谁签一张「已索引」的收据。
            before = None
        # 记住最后一次真正写出去的那一份整文,登记要它当凭据(`doc_rewrite.register_written`);
        # 事后再读磁盘不行(可能已经是别人的了)。两步都可能写文件,后写的往后盖。
        written: str | None = None
        try:
            if tags:
                written = writeback_tags(doc_path, tags)
            if has_promo:
                written = align_promo_tag(conn, doc_path) or written
        except (OSError, PromoTagNotAligned):
            # 待办不在这里记(判定那个事务里已经落下),这里只让异常飞出去。两步一起圈进
            # 这个 try:`writeback_tags` 抛的时候 md 里同样缺着 promo 那行,待办不许被清。
            raise
        finally:
            # 先把已经改掉的文件登记上,再让异常飞出去(漏刷 hash 才是坏的)。
            if written is not None:
                reason = refresh_content_hash(conn, doc_path, before,
                                              written)
                if reason:
                    # 没登记上要出声:文件留着「待索引」、下一轮重建就补上,但这一轮得说一句。
                    print(f"回写: {doc_path} 改完没登记已索引({reason}),"
                          f"留待下一轮重建")
                # 在锁里提交:攥着 SQLite 写事务走出锁,下一个拿到维护锁的清理会卡在它的 DELETE 上。
                conn.commit()
        return written is not None


def commit_extraction(conn, path: str, data: dict, input_seen: str, *,
                      writeback: bool = True, on_error=None) -> bool:
    """交付一次提取的结果:校验模型输入 → 落库 → 提交 → 回写 md,整段在
    「维护锁 → kb.db 写锁」里。返回回写有没有改文件。

    校验到写入、落库到回写各有一个窗口,而换正文的那条路全程持着同一把维护锁;不圈进
    这个区间,就会出现新全文配旧结论且 `extracted_at` 非空(再同步也不变),或旧 tag
    被写进新全文。

    - 锁序是维护锁 → SQLite 写锁,不许反过来:进锁之前先 flush,进锁之后才 `BEGIN IMMEDIATE`。
    - 模型请求留在锁外,每篇各取一次锁。
    - 锁内先确认这一篇还在(`_still_indexed`):清理删掉它之后落库会撞外键。安静返回
      False,什么都不写。

    `writeback=False` 给 `kb extract` 不带 `--writeback` 的那条路。`on_error` 收回写阶段的
    异常(判定已经落库,单篇回写失败不该记成提取失败);不给就原样抛出去。
    """
    from kb.maintenance import maintenance_lock

    if conn.in_transaction:
        conn.commit()           # 取维护锁之前先落盘,理由同 writeback_extraction
    with maintenance_lock():
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _still_indexed(conn, path):
                return False    # 见 docstring:等锁期间清理把这一篇删掉了
            save_extraction(conn, path, data, input_seen)
            conn.commit()
        finally:
            if conn.in_transaction:
                conn.rollback()
        if not writeback:
            return False
        try:
            return writeback_extraction(conn, path, data,
                                        input_seen=input_seen)
        except Exception as e:
            if on_error is None:
                raise
            on_error(e)
            return False


# ── 「这一篇没有正文」的两档 ────────────────────────────────────────────────────
# 都是 store.doc_body() 返回空串,但下一步不同,不能合成一句话:
#   NO_BODY_EMPTY   md 正文自己就是空的(抓取失败/转载 stub 留下的壳),重抓有机会补上,
#                   该进「需回填」清单。
#   NO_BODY_NO_TEXT md 正文有内容但一个文字都没有(长海报图、图里套表格、纯嵌入块),
#                   chunker 剥完不剩字。回填救不了它:重抓回来还是同一张图。
NO_BODY_EMPTY = "empty"
NO_BODY_NO_TEXT = "no_text"


def body_gap(path: str, body: str) -> str:
    """正文为空时回答「空成哪一档」;正文非空返回空串。

    判据是「md 正文照 chunker 那套规则剥完还剩不剩字」,用的就是 chunker 自己的
    strip_markup(另写一份必然漂);不按「md 是不是空的」或「有没有图片」判。
    剥完还剩字却一个 chunk 都没有、读不到文件,都按最保守的 EMPTY 办(落终态等于从此
    不再提取)。

    只认 normalize_body 之后那份正文(索引看到的就是它):`wikilib.linkify_doc` 对空壳也
    追加图谱尾区,拿装饰前的原文判会把真空的文章顶成 no_text 终态。
    """
    if body.strip():
        return ""
    from kb.chunker import strip_markup
    from kb.scanner import normalize_body, parse_frontmatter
    try:
        raw = (config.vault_root() / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return NO_BODY_EMPTY
    _fm, md_body = parse_frontmatter(raw)
    md_body = normalize_body(md_body)              # 先剥双链与图谱尾区
    if not md_body.strip():
        return NO_BODY_EMPTY                       # 真的什么都没有
    return NO_BODY_EMPTY if strip_markup(md_body).strip() else NO_BODY_NO_TEXT


def mark_no_body(conn, path: str, version: str) -> bool:
    """记下「这一版内容确认没有可提取的文字」,让它离开提取队列。

    存的是判定时读到的那份 content_hash,不是永久封死:内容一变,下一轮 pending_docs
    又选得到它。判据待在 UPDATE 自己的 WHERE 里,不许在 Python 那边先读再比:判定和落
    终态之间索引可能换了一版有正文的内容,无条件写会把终态盖到新版上。

    返回「写进去了没有」:0 行 = 这期间内容换版了,这一轮不记终态,下一轮按新版重判。
    """
    cur = conn.execute(
        "UPDATE documents SET no_body_hash = ? WHERE path = ? AND content_hash = ?",
        (version, path, version))
    return cur.rowcount > 0


def pending_docs(conn, limit: int = 0) -> list:
    """还没提取过的、需要走 LLM 的文档(pre_tagged 来源除外)。

    唯一口径:提取队列和面板「当前待处理 N 项」(`pipeline.pending_counts`)数的都是它。

    - 排掉「这一版内容已经确认没有文字可提取」的(见 mark_no_body)。`no_body_hash <> ''`
      不能省:否则 content_hash 也是空串的会被排掉。
    - feeds 那几类来源(rss/social/web/digest)默认不提取,只放行显式开了
      `subscriptions.extract` 的订阅(`docs/decisions/extract-optin.md`);一个条目属于
      几条订阅时任一开着就提取。别的来源不过这道闸。
    - feeds.db 读不到时抛,不静默放行也不静默拦死。只有候选里没有 feeds 来源的文档时
      不碰 feeds.db(纯绿泡泡的库本来就没有那个文件)。
    """
    pre_tagged_sources = {s.name for s in config.sources() if s.pre_tagged}
    ph = ",".join("?" * len(pre_tagged_sources))
    base = f"""
        FROM documents
        WHERE extracted_at IS NULL AND source NOT IN ({ph})
          AND NOT (no_body_hash <> '' AND no_body_hash = content_hash)
    """
    args = list(pre_tagged_sources)
    feed_kinds = sorted(_feed_kinds())
    kph = ",".join("?" * len(feed_kinds))
    # 先问「这一批候选里有没有 feeds 来源的」,有才去碰 feeds.db(这个函数在面板每次刷新的路上)。
    has_feed = feed_kinds and conn.execute(
        f"SELECT 1 {base} AND source IN ({kph}) LIMIT 1", args + feed_kinds).fetchone()
    gate = ""
    if has_feed:
        gate = f"""
          AND (source NOT IN ({kph}) OR path IN (
                SELECT {_FEED_DOC_PATH}
                FROM {_FEEDS_ALIAS}.subscriptions s
                JOIN {_FEEDS_ALIAS}.subscription_items si ON si.subscription_id = s.id
                WHERE s.extract = 1))
        """
        args = args + feed_kinds
    sql = f"SELECT path, source, title, account, url {base} {gate} ORDER BY published DESC"
    if not has_feed:
        rows = conn.execute(sql, args).fetchall()
    else:
        with _attached_feeds(conn):
            rows = conn.execute(sql, args).fetchall()
    return rows[:limit] if limit > 0 else rows


def pending_promo_docs(conn, sources: list[str], limit: int = 0,
                       accounts: list[str] | None = None,
                       recheck: bool = False) -> list:
    """已提取过、但还没做软广判定的文档(存量补判用)。

    `recheck=True` 时连已判过的一起捞(判定口径改了之后让存量跟上)。它会覆盖已有的
    promo_level,所以默认关,调用方(补判脚本)还要求必须同时给 `accounts`。
    `accounts` 空列表当没给:解释成「哪个号都不要」会让一次参数失误静默变成「一篇都不判」。
    """
    where = [f"source IN ({','.join('?' * len(sources))})"]
    args = list(sources)
    if not recheck:
        where.append("promo_level = ''")
    if accounts:
        where.append(f"account IN ({','.join('?' * len(accounts))})")
        args += list(accounts)
    sql = (f"SELECT path, title, account FROM documents"
           f" WHERE {' AND '.join(where)} ORDER BY published DESC")
    rows = conn.execute(sql, args).fetchall()
    return rows[:limit] if limit > 0 else rows
