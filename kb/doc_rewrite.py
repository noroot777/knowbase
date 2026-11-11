# -*- coding: utf-8 -*-
"""改一篇已索引 md 的展示层,再登记「它还是索引过的那一份」—— 整段一把锁。

硬约束见 `docs/decisions/maintenance-lock.md` 第一节,动这块之前先读。

`documents.content_hash` 是「这份文件已经索引过了」的收据(索引判「要不要重建」只看它)。
签错不可恢复:别人那份没索引的改动从此进不了 chunks。所以登记只走 `register_written`
一个边界(三样证明见那里),**不许**在调用者里自证。

整段在维护锁里(读 → 变换 → 写回 → 登记 → 提交),全程一份锁内快照;那三样证明管的是
不认这把锁的写入(手工编辑、外部工具)。

异常契约:只保证「不把失败说成成功」,不保证不抛。判据不符走返回值;SQL、`commit`、
读磁盘的 UTF-8 解码失败原样抛(读失败只捕获 `OSError`),收尾时抛的会盖掉写回抛的。
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from kb import config


def md_index_input(text: str, md_path: Path) -> str:
    """一份 md 文本在索引眼里那组模型输入的指纹(标题 / 账号 / 分块正文),读法同索引。

    只够判「能不能固化一个判定」(软广补判),**不许拿它签「已索引」的收据**:索引还写
    doc_tags / url / published / source / chunk.heading,且拼接正文看不出分块边界。
    那张收据的判据是 `index_projection_matches`。
    """
    from kb.chunker import split_chunks
    from kb.extract import input_fingerprint
    from kb.scanner import (frontmatter_input, normalize_body,
                            parse_frontmatter)

    fm, body = parse_frontmatter(text)
    title, account = frontmatter_input(fm, md_path)
    chunked = "\n".join(c.text for c in split_chunks(normalize_body(body)))
    return input_fingerprint(title, account, chunked)


def index_input_matches(conn, doc_path: str, text: str) -> bool:
    """这份文本那组索引输入和索引里此刻那一组相同吗;库里没这一行返回 False。
    只给软广补判用,限制见 `md_index_input`。"""
    from kb import store
    from kb.extract import input_fingerprint

    snap = store.doc_input_snapshot(conn, doc_path)
    if snap is None:
        return False
    return (md_index_input(text, config.vault_root() / doc_path)
            == input_fingerprint(snap["title"], snap["account"], snap["body"]))


def source_name_of(doc_path: str, fallback: str) -> str:
    """这篇 md 所属来源的 `src.name`:按路径认(`source/<name>/...`),认不出来才用 `fallback`。

    `doc_from_text` 只在 frontmatter 没写 `source` 时用它兜底。推不出来就退回库里那个
    值,不许一律判成不一致:那会把合法回写永久拦掉。
    """
    parts = doc_path.split("/")
    return parts[1] if len(parts) > 2 and parts[0] == "source" else fallback


def _extraction_claims(doc) -> dict:
    """这一份 md 自己声明了什么:索引在 upsert 之后那一步(`parse_pretagged` →
    `save_extraction`)会写进 `documents.summary` 和 `entities` 的那几样。

    一律读 frontmatter 和标签本身,不看 `parse_pretagged` 激活没激活(单独放在 `active`):
    它的输出在第一次回写补上标签时会从无到有,按它比前后快照会拒掉正常的提取交付,
    下一轮重建就按文件盖掉模型给的 summary 和 kind。
    `entities` 是成员(norm → 原始名),kind 由 `_kind_for()` 算。
    """
    from kb.extract import parse_pretagged
    from kb.norm import entity_norm, kind_norm

    meta = getattr(doc, "meta", None) or {}
    proj = str(meta.get("project") or "").strip()
    kind = str(meta.get("kind") or "").strip()
    names = [t.split("/", 1)[1] for t in doc.tags if t.startswith("entity/")]
    return {
        # 激活与否只有 `parse_pretagged` 一份口径,不在这儿另判一次
        "active": parse_pretagged(doc) is not None,
        "summary": str(meta.get("summary") or ""),
        # 两样都写了才算一句话(同 `parse_pretagged`,缺一样它就按 "other" 走)
        "project": (entity_norm(proj), kind_norm(kind)) if proj and kind
                   else None,
        "entities": {entity_norm(n): n for n in names if n},
    }


def _kind_for(claims: dict, norm: str) -> str:
    """索引会给这个实体派哪个 kind,规则同 `extract.parse_pretagged`:project 和 kind
    都写了、且这个实体归一后正好等于 project 才拿到那个 kind,其余一律 `other`。
    """
    proj = claims["project"]
    return proj[1] if proj and proj[0] == norm else "other"


def index_projection_matches(conn, doc_path: str, before: str | None,
                             text: str) -> str:
    """`text` 现在重新索引一次,库里那些从文件来的东西会变吗。空串 = 不会。

    登记 `content_hash` 的判据。`before` 是索引消费的那一份原文(调用方锁内读到的快照)。
    比的是索引从这份文件派生的每一样,投影用 `scanner.doc_from_text`(和索引同一个函数):

    - `upsert_document` 直接写的(documents 五列、doc_tags、逐块的 seq/heading/text):
      和磁盘这一份直接比;标签的规则见行内注释。
    - upsert 之后那一步写的 summary / entities:库里可能是模型给的,「和文件不等」是
      常态,只问「文件自己声明的那句话动没动,动了库里跟上了吗」。

    不能拿「库里和文件不等」当拒绝理由:拒绝 = 下一轮重建,重建会按文件盖掉模型给的
    summary / entities、`DELETE` 掉库里专有的提取标签,且不会重提。

    读和随后的条件 UPDATE 同属一个 `BEGIN IMMEDIATE` 事务;锁序维护锁 → SQLite 写锁。
    """
    from kb.chunker import split_chunks
    from kb.config import Source
    from kb.extract_promo import PROMO_TAG
    from kb.scanner import doc_from_text
    from kb.store import promo_tag_wanted

    row = conn.execute(
        "SELECT source, title, account, published, url, promo_level, summary"
        " FROM documents WHERE path=?", (doc_path,)).fetchone()
    if row is None:
        return "库里压根没有这一行,谈不上「已索引」"
    if before is None:
        # 调用方连动手之前那一份都没读到:下面「文件这句话动没动」无从判断,
        # 随后的条件 UPDATE 也必然 0 行。
        return "拿不出动手之前那一份,证不出索引消费的是哪一份"

    src = Source(name=source_name_of(doc_path, row["source"] or ""),
                 root=config.vault_root())
    doc = doc_from_text(text, config.vault_root() / doc_path, src, rel_path=doc_path)
    was = doc_from_text(before, config.vault_root() / doc_path, src, rel_path=doc_path)
    for col in ("source", "title", "account", "published", "url"):
        if (row[col] or "") != getattr(doc, col):
            return f"磁盘上的 {col} 和索引里那一个不一样了"

    in_file, in_was = set(doc.tags), set(was.tags)
    in_db = {r["tag"] for r in conn.execute(
        "SELECT tag FROM doc_tags WHERE path=?", (doc_path,))}
    # 普通标签不比集合相等,两个方向各问一句:文件上有的库里得有;文件上刚删掉的
    # (`before` 有、`text` 没有)库里得也没了。库里专有的提取标签(`kb extract` 不带
    # `--writeback` 的合法末态)两句都不碰。
    if (in_file - {PROMO_TAG}) - in_db:
        return "磁盘上那组标签还没进 doc_tags"
    if ((in_was - in_file) - {PROMO_TAG}) & in_db:
        return "磁盘上删掉的那行标签还留在 doc_tags 里"
    # `flag/软广` 按落库的判定归一(`store.promo_tag_wanted`):hard 该有、none/soft
    # 该没有、还没判过就跟着文件。
    level = row["promo_level"] or ""
    if promo_tag_wanted(level, PROMO_TAG in in_file) != (PROMO_TAG in in_db):
        return "磁盘上那行软广标记和索引重建之后该有的对不上"

    # upsert 之后那一步派生的那几样:三句分开判,不许混。
    claims, was_claims = _extraction_claims(doc), _extraction_claims(was)

    # ① summary:改了(含撤回)才要求库里跟上;没有 topic/entity 标签的 md,
    # 索引不读它这一行。
    if (claims["active"] and claims["summary"] != was_claims["summary"]
            and claims["summary"] != (row["summary"] or "")):
        return "磁盘上那句 summary 还没进 documents.summary"

    # ② 实体成员:只问在不在,不问 kind(主回写补 `entity/*` 的同一次交付里,库里
    # 那行是模型给的 kind)。直接查 entities,不拿 doc_tags 当证明:`save_extraction`
    # 对 doc_tags 只增不删、对 entities 先删再建,「标签还在、实体行没了」是常规状态。
    for norm in set(claims["entities"]) ^ set(was_claims["entities"]):
        landed = conn.execute(
            "SELECT 1 FROM entities WHERE path=? AND norm=?",
            (doc_path, norm)).fetchone() is not None
        if norm in claims["entities"] and not landed:
            return "磁盘上那个实体还没进 entities"
        if norm not in claims["entities"] and landed:
            return "磁盘上删掉的那个实体还留在 entities 里"

    # ③ project/kind:它自己改了才要求 kind 跟上;只问文件现在还声明着的那个实体
    # (没有这个 `entity/*` 标签时索引不会给它写行)。
    if claims["project"] != was_claims["project"]:
        for norm in {p[0] for p in (claims["project"], was_claims["project"])
                     if p}:
            if norm not in claims["entities"]:
                continue
            want = _kind_for(claims, norm)
            kinds = [r["kind"] for r in conn.execute(
                "SELECT kind FROM entities WHERE path=? AND norm=?",
                (doc_path, norm))]
            if not kinds or any(k != want for k in kinds):
                return "磁盘上那句 project/kind 定的实体类型还没进 entities"

    chunks = [(c.seq, c.heading, c.text) for c in split_chunks(doc.body)]
    indexed = [(r["seq"], r["heading"], r["text"]) for r in conn.execute(
        "SELECT seq, heading, text FROM chunks WHERE path=? ORDER BY seq",
        (doc_path,))]
    if chunks != indexed:
        return "磁盘上那组分块(小节标题或正文)和索引里那一组不一样了"
    return ""


def register_written(conn, doc_path: str, before: str | None,
                     written: str) -> str:
    """登记「磁盘上这一份已经索引过了」。空串 = 登记了,非空 = 没登记的原因。

    所有登记必经这里,三样一起证:
    ① 磁盘上此刻还是 `written` —— 它必须是调用方本次真正写出去的那一份,**不许是事后
       重读磁盘的**(「刚读到」证明不了「刚写出」)。管「别人插进来改了文件」。
    ② `written` 重新索引一次库里不会变(`index_projection_matches`)。管「变换自己越界
       改了索引看得见的东西」。①② 各有独有的射程,哪一道都不能拿掉。
    ③ 库里记的还是 `hash(before)`(条件 UPDATE 自己的 WHERE)。传原文、hash 在这里算:
       ② 和 ③ 必须按同一份原文判。

    登记的 hash 取自 `written`、不取磁盘那一份(否则登记的是别人那份的 hash)。
    判据不符走返回值、不抛:0 行正是想要的末态,这一篇留着「待索引」等下一轮重建。
    """
    from kb.scanner import file_hash

    try:
        on_disk = (config.vault_root() / doc_path).read_text(encoding="utf-8")
    except OSError as e:
        return f"写回之后读不出来({e})"
    if on_disk != written:
        # 两档都在这儿:别人在这之后改了它,或者那次写回自己抛在了半路。
        return "磁盘上不是本次写回的那一份(写回没成,或被改了)"
    if not conn.in_transaction:
        # 读几张表 + 条件 UPDATE 同属一个事务、一个快照。调用方已经在写事务里时
        # 沿用它那一个(早就持着写锁),再 BEGIN 会抛。
        conn.execute("BEGIN IMMEDIATE")
    reason = index_projection_matches(conn, doc_path, before, written)
    if reason:
        return reason
    cur = conn.execute(
        "UPDATE documents SET content_hash=? WHERE path=? AND content_hash=?",
        (file_hash(written), doc_path, file_hash(before)))
    if cur.rowcount != 1:
        return "库里记的已经不是我动手之前那一份 content_hash 了"
    return ""


class Rewriting:
    """一个协调区间里的一篇 md。`rewriting()` 造它,调用方只读几个字段 + `write()`。

    `text` 是锁内读到的那一份快照(这一篇已经不在了、或者读不出来时是 None,原因在
    `reason` 里);`changed` / `indexed` / `reason` 在退出协调区间之后才是末态。
    """

    __slots__ = ("path", "full", "text", "new_text",
                 "changed", "indexed", "reason")

    def __init__(self, doc_path: str, full: Path):
        self.path, self.full = doc_path, full
        self.text: str | None = None
        self.new_text: str | None = None
        self.changed = False       # 文件真的被改写了
        self.indexed = False       # content_hash 登记成功(= 这一份已索引)
        self.reason = ""           # 跳过或没登记的原因

    def write(self, new_text: str) -> None:
        """把变换后的整份文本写回,只许真写回一次(登记只证明得了最后那一份)。
        和原文逐字相同时什么都不做,也不算用掉那一次。"""
        if self.text is None:
            raise RuntimeError(f"锁内读不出来,没有可变换的快照:{self.path}")
        if self.new_text is not None:
            raise RuntimeError(f"一个协调区间只许写回一次:{self.path}")
        if new_text == self.text:
            return
        # 先记下要写的那一份再写:写回抛在半路时,收尾才会发现对不上、留着「待索引」。
        self.new_text = new_text
        # 原子替换(口径只有 `extract_writeback.replace_md`),不就地截断:这条路没有待办,
        # 截空之后进程没了正文就永久没了。函数内 import 是因为那个模块反过来用本模块。
        from kb.extract_writeback import replace_md
        replace_md(self.full, new_text)
        self.changed = True

    def _settle(self, conn) -> None:
        """收尾:登记 + 在锁里提交。判据不符不抛(走 `reason`):调用方的异常正往外飞
        时也会走到这里,已经改掉的文件要先登记上。它自己可能抛,见模块说明的异常契约。"""
        if self.new_text is not None:
            # 三样证明全在 `register_written` 里,这里不自己判。
            self.reason = register_written(
                conn, self.path, self.text, self.new_text)
            self.indexed = not self.reason
        # 在锁里提交:攥着 SQLite 写事务走出锁的话,下一个拿到维护锁的清理会卡在
        # 它自己的 DELETE 上。调用方在区间里顺手写的别的列跟着这一次落盘。
        conn.commit()


def _default_on_wait(waited: float) -> None:
    """等维护锁时默认出声(节奏由锁那边定):最长要等 `KB_MAINT_LOCK_WAIT`,
    一声不出地等和卡死分不开。"""
    print(f"[rewrite] 等维护锁:另一个 kb.db 维护任务正在跑(已等 {int(waited)} 秒)",
          flush=True)


@contextmanager
def rewriting(conn, doc_path: str, on_wait=_default_on_wait):
    """协调一次「只改展示层」的改写:整段在维护锁里,全程同一份快照。

        with rewriting(conn, path) as doc:
            if doc.text is None:
                continue                      # 这一篇已经不在了,或者读不出来
            new_text = 变换(doc.text)          # 只许改不进索引的那些东西
            if new_text is not None:
                doc.write(new_text)
        # 到这儿 doc.changed / doc.indexed / doc.reason 已经是末态

    - 拿到锁先确认这一篇还在(`extract._still_indexed`):等锁期间它可能被存量清理删了,
      整份写回会把 md 重新创建出来。不在了不抛,原因写进 `doc.reason`。
    - 退出时登记 `content_hash`(`register_written`),不满足就保留待索引并写 `doc.reason`。
    - 取锁之前先把调用方手里的写事务落盘,退出时在锁里提交:锁序是维护锁 → SQLite
      写锁,反过来持锁的清理会卡在它自己的 DELETE 上。
    - 等不到锁时 `LockBusy` 原样抛,这篇一个字节都没动过(连读都在锁里)。
    """
    from kb.extract import _still_indexed
    from kb.maintenance import maintenance_lock

    if conn.in_transaction:
        conn.commit()                 # 锁序:见 docstring,这件事由这里负责
    doc = Rewriting(doc_path, config.vault_root() / doc_path)
    with maintenance_lock(on_wait=on_wait):
        if not _still_indexed(conn, doc_path):
            doc.reason = "这一篇已经不在库里或 vault 里了"
        else:
            try:
                doc.text = doc.full.read_text(encoding="utf-8")
            except OSError as e:
                doc.reason = f"读不出来({e})"
        try:
            yield doc
        finally:
            doc._settle(conn)
