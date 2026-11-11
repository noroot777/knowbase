# -*- coding: utf-8 -*-
"""回写:把 tag 写进 md frontmatter、把 content_hash 刷到当前那一份。

这里只有碰 md 文件的那三件:加一行 tag、摘一行 tag、刷 `documents.content_hash`。
协调(取维护锁、确认这一篇还在、按判定对齐软广那行)在
`kb.extract.writeback_extraction`。
"""
import os
import re
import tempfile
from pathlib import Path

from kb import config


def replace_md(full: Path, text: str) -> None:
    """把一份 md 整份换成 `text`:同目录临时文件 + 原子替换,不就地截断(截断后进程
    没了原文就永久丢了,维护锁防不了这一档)。

    临时文件要和目标同目录、写完 `fsync` 再 replace、失败就清掉;后缀是 `.tmp` 不是
    `.md`(索引扫 `*.md`);权限位沿用原文件的(`mkstemp` 给的是 0600)。
    """
    try:
        mode = full.stat().st_mode & 0o777
    except OSError:
        mode = None                 # 原来不在就按新建算,交给 umask
    fd, tmp = tempfile.mkstemp(dir=full.parent, prefix=f".{full.name}.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())    # 元数据落盘前被打断也不要留半份新内容
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, full)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def writeback_tags(doc_path: str, new_tags: list[str]) -> str | None:
    """把新 tag 合并进 md 的 frontmatter tags 列表,不碰正文。返回写出去的那一份整文
    (登记 content_hash 要用它,见 `kb.doc_rewrite.register_written`),没改文件返回 None。"""

    full = config.vault_root() / doc_path
    text = full.read_text(encoding="utf-8")
    m = re.match(r"\A(---\n.*?\n---\n)", text, re.S)
    if not m:
        return None
    fm_block, body = m.group(1), text[m.end():]

    existing = set(re.findall(r"^\s*-\s+(\S+)\s*$", fm_block, re.M))
    to_add = [t for t in new_tags if t not in existing]
    if not to_add:
        return None

    add_lines = "".join(f"  - {t}\n" for t in to_add)
    if re.search(r"^tags:\s*$", fm_block, re.M):
        # 已有 tags: 列表 → 追加到列表末尾(即 frontmatter 结束线前)
        new_fm = re.sub(r"\n---\n\Z", f"\n{add_lines}---\n", fm_block)
    else:
        new_fm = re.sub(r"\n---\n\Z", f"\ntags:\n{add_lines}---\n", fm_block)
    written = new_fm + body
    replace_md(full, written)
    return written


def remove_writeback_tag(doc_path: str, tag: str) -> str | None:
    """从 md frontmatter 的 tags 列表里摘掉一个 tag,其余一个字节不碰。改了返回写出去
    的整文;没有 frontmatter、本来就没这个 tag 返回 None。

    读不出来不吞(`OSError` 原样抛,否则和「本来就没有」分不开)。带不带引号都摘;
    flow-style 写法摘不到,由调用方回读确认兜住(`extract_promo.align_promo_tag`)。
    """

    full = config.vault_root() / doc_path
    text = full.read_text(encoding="utf-8")
    m = re.match(r"\A(---\n.*?\n---\n)", text, re.S)
    if not m:
        return None
    fm_block, body = m.group(1), text[m.end():]
    new_fm = re.sub(
        rf"""^[ \t]*-[ \t]+(?P<q>["']?){re.escape(tag)}(?P=q)[ \t]*\n""", "",
        fm_block, flags=re.M)
    if new_fm == fm_block:
        return None
    written = new_fm + body
    replace_md(full, written)
    return written


def refresh_content_hash(conn, doc_path: str, before: str | None,
                         written: str) -> str:
    """writeback 改了 frontmatter 后刷新库里的 hash,避免下次 index 无谓重建。
    返回空串 = 刷了,非空 = 没刷的原因。判据在 `kb.doc_rewrite.register_written`。

    - `before`:索引消费的那一份原文(不是 hash);读不出来交 None,登记一律拒绝。
    - `written`:必须是本次真正写出去的那一份,不许在这里读磁盘充当。
    """
    from kb.doc_rewrite import register_written

    return register_written(conn, doc_path, before, written)
