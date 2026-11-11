# -*- coding: utf-8 -*-
"""导出稿的形状:一条订阅内容写进 vault 那一篇 md,frontmatter 之外长什么样。

两个消费方共用这一份定义:`kb.feeds.sync._export` 真把它写下去,订阅条目面板
(`kb/web/intake_api.py`)按它算正文版本指纹。
"""
from __future__ import annotations

from kb.feeds import translate


def item_body_md(item) -> str:
    """这一行内容导出成 md 之后,frontmatter 之外那一截全文(含打头那个空行)。

    口径只有这一份:导出写下去的就是它(`_export`),面板按它算版本指纹(`list_items` →
    `scanner.body_version_of`)。两头差一个字符,面板上的「收藏此段」就全退成站外原文。
    打头那个换行是正文的一部分:`scanner.parse_frontmatter` 吃掉 `---\\n…---\\n` 之后,
    盘上那一篇拆出来的正文逐字就是本函数的返回值。
    """
    title, body = translate.display(item)
    # 标题被译了也算「这一篇是译文」(`_export` 写 frontmatter 时同款判断)
    is_zh = body != item['body'] or title != item['title']
    notice = '\n> 以下为订阅源提供的摘要；完整内容请打开原文。\n' if item['content_kind'] == 'summary' else ''
    if is_zh:
        notice += '\n' + translate.NOTE + '\n'
    return '\n# ' + title + '\n' + notice + '\n' + body + '\n'
