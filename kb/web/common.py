# -*- coding: utf-8 -*-
"""HTTP 层的公共小工具:静态目录、vault 名、时间戳。

各 router 模块共用,单独拎出来避免互相 import 成环。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import HTTPException

from kb import config
from kb.config import ScheduleUnreadable
from kb.scanner import body_version, file_hash, read_md_text

_STATIC = Path(__file__).resolve().parent.parent / "static"

# obsidian://open 深链需要 vault 名(obs 目录名)
def vault_name() -> str:
    return config.vault_root().name


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def read_doc_text(path: str) -> str:
    """读 vault 里那一篇 md 的文本;读不出来按 HTTP 抛:404 = 文件不在了,503 = 暂时读不出来。

    「不在了」和「读不出来」要分开报:后者报成 404 会让调用方把一次暂时的失败当成已证明的结论。
    口径只有这一份,`/api/doc` 和片段落库前(`favorites_api`)都过它,前端按状态码决定退回
    哪一档。解码口径见 `scanner.read_md_text`;另见 `docs/decisions/fav-snippets.md`。
    """
    try:
        return read_md_text(config.vault_root() / path)
    except FileNotFoundError:
        raise HTTPException(404, "文件不在了(可能已移动)")
    except OSError as e:
        raise HTTPException(503, f"原文暂时读不出来:{e.strerror or e}")


def indexed_doc_version(path: str, indexed_hash: str) -> str:
    """盘上那一篇此刻的正文版本号,只在它还是建索引时那一份时才报,否则空串。

    给检索命中用:搜索卡摊的那一截(`best_chunk`)是建索引那一刻切下来的,版本号必须和它同源。
    `documents.content_hash`(`scanner.file_hash`)和此刻盘上这一份相等,才说明那一截出自现在
    这份正文;不许拿响应这一刻读盘算出来的版本号冒充(收藏那头的口径在 `snip.js` 的
    `sameCorpus`)。

    索引落后、文件读不出来、`indexed_hash` 为空都回空串,不抛异常(一页几十条,其中一篇刚移走
    是常态)。
    """
    if not path or not indexed_hash:
        return ""
    try:
        text = read_md_text(config.vault_root() / path)
    except OSError:
        return ""
    return body_version(text) if file_hash(text) == indexed_hash else ""


def unreadable_config(e: ScheduleUnreadable) -> HTTPException:
    """读不出配置 → 503 + 原因。不许回 200 带一份缺省值:界面会分不开「读不出来」和
    「用户关掉了」。两条定时(日报和页头)共用这一句措辞。
    """
    return HTTPException(503, f'{e}。修好或删掉这个文件之后再试。')
