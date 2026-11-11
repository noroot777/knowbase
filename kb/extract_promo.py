# -*- coding: utf-8 -*-
"""软广判定的落库与交付。硬约束在 `docs/decisions/promo.md` 第一节,改这块之前先读。

判定怎么下只有 `kb.extract_llm` 那一份口径;这里管判完之后的三件事 —— 落到 kb.db、
对齐 `doc_tags`、对齐 md frontmatter,`commit_promo` 把它们圈进同一个协调区间。

kb.db 的事务管不着 vault 文件,所以三件事各有一道闸:落库是条件写;`doc_tags` 按库里
的判定重建(`kb.store._align_promo_tag`);md 那行做完要回读确认,没对齐就留持久化
待办(`promo_tag_pending`)并如实记成一次没完成的交付。
"""
from datetime import datetime

# hard 软广在 obs 里也标出来。doc_tags 在重索引时按 frontmatter 重建,所以这个 tag
# 要靠 writeback 回写 md 才持久。
PROMO_TAG = "flag/软广"

# 「有明确结论」的那几档。'' = 还没判过;见 normalize_promo 的 fallback 那段。
PROMO_DECIDED = ("none", "soft", "hard")


class PromoTagNotAligned(Exception):
    """md frontmatter 里那行 `flag/软广` 没能对齐到库里的判定。

    只在回读确认之后抛:不是「写文件报错了」(那是 OSError),而是写完再读发现它
    还在/还不在(按行删的正则摘不掉引号项、flow-style 列表这类合法 YAML 写法)。
    不抛就是一次静默失败:索引下一轮照旧按 frontmatter 把它读回 `doc_tags`。
    """


def save_promo(conn, path: str, promo: dict, now: str | None = None,
               version_seen: str | None = None) -> bool:
    """写软广判定,并同步 doc_tags 里的 flag。返回「写进去了没有」。

    False 有两种,都不是故障、都该被调用方如实记成跳过:
      - 这一版正文已经不是我们判的那一份(`version_seen` 对不上);
      - 这次没拿到结论,而这一篇已经有结论了(`promo["fallback"]`)。

    `version_seen` 给了就钉进 UPDATE 自己的 WHERE,不许在 Python 那边先读一次
    `content_hash` 再比:判定和落库之间另一条连接可能把这一篇整篇换掉,无条件覆盖会
    擦掉新结论。0 行 = 换版了,这一轮什么都不写、也不动 tag。

    兜底的 none(`fallback`)不许覆盖已有结论;明确的 none 照旧放行。所有覆盖已有
    判定的路都从这道闸过(全量提取那条路不能开 strict,所以闸设在这里)。
    """
    now = now or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    old = conn.execute("SELECT promo_level FROM documents WHERE path=?",
                       (path,)).fetchone()
    old_level = (old["promo_level"] if old else "") or ""
    if promo.get("fallback") and old_level in PROMO_DECIDED:
        return False               # 见 docstring:兜底的 none 不许盖掉有结论的
    sql = ("UPDATE documents SET promo_level=?, promo_reason=?, promo_at=?"
           " WHERE path=?")
    args = [promo["level"], promo.get("reason") or "", now, path]
    if version_seen is not None:
        sql += " AND content_hash=?"
        args.append(version_seen)
    if conn.execute(sql, args).rowcount == 0:
        return False               # 见 docstring:换版了,tag 也一个都不许动
    if promo["level"] == "hard":
        conn.execute("INSERT OR IGNORE INTO doc_tags (path, tag) VALUES (?, ?)",
                     (path, PROMO_TAG))
    else:
        # 重跑改判时把旧标记摘掉,不然面板上永远挂着
        conn.execute("DELETE FROM doc_tags WHERE path=? AND tag=?",
                     (path, PROMO_TAG))
    # 判定落了,md 那行就欠一次对齐:这条待办和判定同一个事务(见
    # `mark_promo_tag_pending`)。回写对齐成功后由 `align_promo_tag` 清掉;被打断、或者
    # 只落库不回写(`writeback=False`)时留着等 `promo_backfill sync-tags`。
    mark_promo_tag_pending(conn, path, True)
    return True


def promo_tag_owed(conn, path: str) -> bool:
    """库里这一篇有一份明确判定要对齐到 md 那行吗。「欠一次对齐」的判据只有这一份。

    问的是库里现在是什么,不是这一次写进去了什么:`save_promo` 返回 False 的两档,
    库里都仍留着一个明确判定要对齐。
    `promo_level` 还空着(从没判过)时不欠:那时 md 那行是唯一记录,动它等于丢数据
    (口径同 `align_promo_tag`)。
    """
    row = conn.execute("SELECT promo_level FROM documents WHERE path=?",
                       (path,)).fetchone()
    return ((row["promo_level"] if row else "") or "") in PROMO_DECIDED


def promo_tag_in_md(doc_path: str) -> bool:
    """这篇 md 的 frontmatter 里现在有没有 `flag/软广` —— 按索引的读法。

    必须和索引重建 `doc_tags` 用同一份口径(`scanner.parse_frontmatter` +
    `frontmatter_tags`):这道确认问的就是「索引下一轮会不会把它读回库里」。
    读不出来(文件没了、编码坏了)不吞:交给调用方当一次没完成的交付。
    """
    from kb import config
    from kb.scanner import frontmatter_tags, parse_frontmatter

    fm, _ = parse_frontmatter(
        (config.vault_root() / doc_path).read_text(encoding="utf-8"))
    return PROMO_TAG in frontmatter_tags(fm)


def disk_input_indexed(conn, path: str) -> bool:
    """磁盘上这一篇喂给模型的那组输入(标题 / 账号 / 正文)已经进索引了吗。

    `version_seen` 只证明索引记录没换版,证明不了磁盘上那份 md 还是模型读过的内容
    (补判可以插在导出和索引之间)。
    判据是模型输入那三样,不是整个文件的 hash(否则只改别的 frontmatter 字段的合法
    改动也被拦);也不能只比正文(标题单独被换时,旧标题下的判定会固化到新标题上)。
    三样怎么读、怎么比,口径在 `kb.doc_rewrite.index_input_matches`,这里不另拼指纹。
    登记 `content_hash`(声明已索引)那一道用的是更严的 `index_projection_matches`,
    两道射程不同,别互相顶替。读不出来不吞:让调用方记成一次没完成的交付。
    """
    from kb import store
    from kb.doc_rewrite import index_input_matches
    from kb import config
    from kb.scanner import file_hash

    text = (config.vault_root() / path).read_text(encoding="utf-8")
    if not store.doc_needs_reindex(conn, path, file_hash(text)):
        return True                 # 整个文件都对得上,那三样自然对得上
    return index_input_matches(conn, path, text)


def mark_promo_tag_pending(conn, path: str, pending: bool) -> None:
    """落/清「md 那行 flag 还没对齐」这条待办。只发一条 UPDATE,提交点由调用方定。

    落那一次要和判定同一个事务(`save_promo`),清那一次要在回读确认之后。
    它是交付跨两个存储(kb.db 事务、vault 文件)的唯一兜底,所以是「判定提交前的协议」
    而不是「失败之后的记账」:要防的是进程在提交 DB 之后、写 md 之前没了,那时没有
    任何 except 会跑。
    """
    conn.execute("UPDATE documents SET promo_tag_pending=? WHERE path=?",
                 (1 if pending else 0, path))


def promo_tag_pending_docs(conn, accounts: list[str] | None = None) -> list[str]:
    """还留着「md 那行 flag 没对齐」待办的文档路径(`promo_backfill sync-tags`)。

    `accounts` 给了就只看这几个号(空列表当没给,理由同 `pending_promo_docs`)。
    不限 source:哪条来源的文章都能留下待办。
    """
    where = ["promo_tag_pending <> 0"]
    args: list = []
    if accounts:
        where.append(f"account IN ({','.join('?' * len(accounts))})")
        args += list(accounts)
    rows = conn.execute(
        f"SELECT path FROM documents WHERE {' AND '.join(where)}"
        f" ORDER BY promo_at DESC", args).fetchall()
    return [r["path"] for r in rows]


def align_promo_tag(conn, doc_path: str) -> str | None:
    """把 md frontmatter 里那行 flag 对齐到库里的判定,回读确认后才算完。

    返回写出去的那一份整文(没改文件返回 None),调用方交给
    `kb.doc_rewrite.register_written`;没对齐就抛(`OSError` / `PromoTagNotAligned`)。

    目标状态取库里的 `promo_level`,不取这一次判定的结果:按目标状态幂等对齐,失败
    之后再调一次才补得回来。
    `promo_level = ''`(还没判过)两样都不做,口径同 `store._align_promo_tag`。
    """
    from kb.extract import remove_writeback_tag, writeback_tags

    row = conn.execute("SELECT promo_level FROM documents WHERE path=?",
                       (doc_path,)).fetchone()
    level = (row["promo_level"] if row else "") or ""
    if level not in PROMO_DECIDED:
        return None
    want = level == "hard"
    written = (writeback_tags(doc_path, [PROMO_TAG]) if want
               else remove_writeback_tag(doc_path, PROMO_TAG))
    if promo_tag_in_md(doc_path) != want:
        raise PromoTagNotAligned(
            f"{PROMO_TAG} 在 frontmatter 里仍然{'缺着' if want else '挂着'}:"
            f" {doc_path}")
    # 回读确认通过了才清待办,而且清在这个函数里(所有调用路都从这儿过)。
    mark_promo_tag_pending(conn, doc_path, False)
    conn.commit()
    return written


def sync_promo_tag(conn, doc_path: str, level: str) -> None:
    """把 md frontmatter 里的 flag/软广 对齐到当前判定(存量补判走这条)。

    喂给 writeback_extraction 的是一份只有 promo 的结果,口径共用那一份。`level` 只
    表示「这条路带着一个 promo 结论」;要摘还是要补,由它按库里那份判定定(见
    `align_promo_tag`)。

    这条路不往回写传正文指纹:判据在 `commit_promo` 落库之前(`_input_moved`)。
    判定落库之后再在回写这一侧拦,会造出「库里 none、frontmatter 挂着 flag」。
    """
    from kb.extract import writeback_extraction

    writeback_extraction(conn, doc_path, {"promo": {"level": level}})


def commit_promo(conn, path: str, promo: dict, version_seen: str,
                 input_seen: str, *, on_error=None) -> tuple[str, bool]:
    """交付一次软广重判:核对正文版本 → 条件写 → 对齐 `doc_tags` → 提交 →
    对齐 md 里那行,整段在同一把维护锁里。

    返回 `(为什么什么都没写, md 那行对齐了没有)`:
      - `("", True)`  三处一致,这一篇交付完了;
      - `("…", False)` 一个字都没写,原因在第一位,下一轮重判一次就对了;
      - `("", False)` 判定落库了、md 那行没对齐,已经留了持久化待办
        (`promo_tag_pending`),由 `promo_backfill sync-tags` 修。调用方要把这一档和
        成功分开记。

    锁序(维护锁 → SQLite 写锁)、进锁之前先 flush、模型请求留在锁外、锁内先问这一篇
    还在不在,理由同 `kb.extract.commit_extraction`。补判多出来的两条:
    一、`doc_tags` 那行和 md 那行必须在同一个协调区间里对齐:否则中间插进来的一次
    索引会按还没摘的 frontmatter 把 `flag/软广` 重新插回 `doc_tags`,并且永久留着。
    二、「我判的那份输入」必须同时是索引里那份和磁盘上那份才允许固化:锁内、落库
    之前两道一起问(`disk_input_indexed`、`_input_moved` 的 ②)。拦下来就是一个字都
    没写,下一轮等索引跟上再判。

    `on_error` 只用来通知调用方(打日志),不改变行为:认得出的交付失败(写文件报错、
    回读没对齐)一律返回 `("", False)`,别的异常原样抛。
    """
    from kb.extract import _input_moved, _still_indexed
    from kb.maintenance import maintenance_lock

    if conn.in_transaction:
        conn.commit()       # 取维护锁之前先落盘,理由同 commit_extraction
    with maintenance_lock():
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _still_indexed(conn, path):
                # 等锁期间这一篇被清理掉了:照写会撞 `doc_tags` 的外键。
                return "等锁期间这一篇被清理掉了", False
            if not disk_input_indexed(conn, path):
                # 磁盘上是新标题/新正文、库里还是旧的:我们判的是旧那一组。
                return "磁盘上这一篇的标题或正文还没进索引", False
            # 只要 ②(索引里那份正文换过版没有),不要 ①:① 比整个文件的 hash,会把
            # 只改 frontmatter 的合法改动也拦掉(见 `_input_moved` 的 file_must_match)。
            moved = _input_moved(conn, path, input_seen, file_must_match=False)
            if moved:
                return moved, False      # 见 docstring:落库之前就拦住
            written = save_promo(conn, path, promo, version_seen=version_seen)
            conn.commit()
        finally:
            if conn.in_transaction:
                conn.rollback()
        if not written:
            # 换版了,或者这次只有兜底的 none 而这一篇已经有结论。
            return "正文已换版或没拿到可覆盖的结论", False
        try:
            sync_promo_tag(conn, path, promo["level"])
        except (OSError, PromoTagNotAligned) as e:
            # 这里不补记待办:它在 `save_promo` 的事务里已经落下了。
            if on_error is not None:
                on_error(e)
            return "", False
        return "", True
