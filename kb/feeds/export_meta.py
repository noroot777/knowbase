# -*- coding: utf-8 -*-
"""导出那一步的两个零件:frontmatter 里哪些键归谁、以及本轮新失败怎么数。

两个名字在 `sync` 那边原地再导出(`sync._kept_meta` / `sync._new_failures`)。两个零件都不读
模块全局:`_kept_meta` 收一个 path,`_new_failures` 收调用方的连接和 SQL 片段。
"""
from __future__ import annotations

from pathlib import Path

from kb.scanner import parse_frontmatter


# export 自己产出的 frontmatter 字段:每一轮都按 registry 里的当前事实重写。这张表之外的键
# 都是别人写进这篇 md 的(提取回写的 tags),重导出时必须原样留下。
_OWNED_META = ('source', 'title', 'account', 'published', 'url', 'fetched_at',
               'content_kind', 'lang', 'translated_from', 'original_title')


def _kept_meta(path: Path) -> dict:
    """旧文件里那些不属于 export 的 frontmatter 字段。

    重导出是整份重写这篇 md,不留下的话提取阶段回写的 `tags` 会被抹掉:索引按 frontmatter
    重建 doc_tags,而 `documents.extracted_at` 还在、提取不会再做,这篇从此按话题搜不到。
    保留而不重做提取,是因为内容还是同一篇(只是换了语言),标签口径没变。
    """
    try:
        meta, _ = parse_frontmatter(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError):
        return {}                     # 还没导出过(或者读不了),没什么可留的
    return {k: v for k, v in meta.items() if k not in _OWNED_META}


def _new_failures(conn, queue: str, cond: str, args: list, extra: list,
                  keys: list[str], column: str = 'translate_error') -> tuple[int, int]:
    """这一轮刚失败、而且还排在队列里的那些,按"入没入过库"分两档。

    返回 `(未入库的, 已入库的)`。`keys` 是这一轮真失败的那几个条目;空列表(这一轮没跑那
    一步)时两档都是 0。

    翻译和正文补抓共用这一份(`column` 选哪一列的错误,`cond`/`extra` 给各自的队列判据):
    两边的出口规则(试满 MAX_TRIES 就离开队列、不该判红)相同。`column` 直接拼进 SQL,
    调用方只传字面量。
    """
    if not keys:
        return 0, 0
    fresh = shipped = 0
    ph = ','.join('?' * len(keys))
    for t in conn.execute(
            f"SELECT exported_hash='' AS fresh, count(*) AS n {queue} AND ({cond})"
            f" AND {column}<>'' AND key IN ({ph}) GROUP BY fresh",
            (*args, *extra, *keys)):
        if t['fresh']:
            fresh = t['n']
        else:
            shipped = t['n']
    return fresh, shipped
