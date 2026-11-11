# -*- coding: utf-8 -*-
"""把抓回来的正文收成 `article_bodies.body_text` 那一列要的单段文本。"""

from __future__ import annotations

from typing import Any


def normalize_body_text(raw: Any) -> str:
    """段落列表按换行拼成单段 TEXT。

    - `list`:逐个 `str()` 再拼,元素不是字符串也不抛(半截数据也该落库)。
    - `None`:存空串而不是 NULL,「有没有这一行」和「这一行有没有内容」是两个问题。
    - 其它:直接 `str()`。**这里不许 json.dumps**:存量里已有一批 JSON 序列化的
      list,读回那头要兼容,别再添一种格式。
    """
    if raw is None:
        return ""
    if isinstance(raw, list):
        return "\n".join(str(paragraph) for paragraph in raw)
    return str(raw)
