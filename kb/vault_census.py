# -*- coding: utf-8 -*-
"""给待处理数用的 vault 清点:现在有哪几篇、各是哪个来源、指纹是多少。只读。

按文件的 stat 签名(`scan_status.stat_signature`,含 inode、大小、mtime_ns、ctime_ns)
记住上一次读出来的结果:签名没变的直接用上次那一条,变了的、新出现的才重新读(任何
一次写都会动 ctime,所以签名相同可以当作内容相同)。读不出来的那篇跟 `scan_all` 一样
当作不在(`scanner.READ_ERRORS`),而且不记住。

记忆只在进程内。签名取在读之前:读的期间文件又被改了的话,下一次签名对不上、照样重读。

只给计数用。索引、清理要的是带完整凭据的那份扫描(`scan_all` 的 report),别拿这一份代替。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from kb import scanner
from kb.scan_status import stat_signature


@dataclass(frozen=True)
class Entry:
    path: str            # 相对 vault 根,同 `Doc.path`
    source: str          # 同 `Doc.source`
    content_hash: str    # 同 `Doc.content_hash`


_lock = threading.Lock()
_memo: dict[tuple[str, str], tuple[tuple[int, ...], Entry]] = {}


def census() -> list[Entry]:
    """vault 里此刻读得出来的每一篇。并发调用排队:后来的那次基本全是命中。"""
    with _lock:
        seen: dict[tuple[str, str], tuple[tuple[int, ...], Entry]] = {}
        for src, md_path in scanner.iter_md():
            key = (str(md_path), src.name)
            try:
                signature = stat_signature(md_path.stat())
            except OSError:
                continue
            hit = _memo.get(key)
            if hit is not None and hit[0] == signature:
                seen[key] = hit
                continue
            try:
                doc = scanner._doc_from_file(md_path, src)
            except scanner.READ_ERRORS:
                continue
            seen[key] = (signature, Entry(doc.path, doc.source, doc.content_hash))
        # 整份换掉:已经不在的那些篇一并忘掉
        _memo.clear()
        _memo.update(seen)
        return [entry for _signature, entry in seen.values()]
