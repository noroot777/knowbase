"""Keep source code and ASCII diagrams out of model translation requests."""
from __future__ import annotations

import re
from uuid import uuid4

from markdown_it import MarkdownIt


class Unusable(RuntimeError):
    """模型把回复交回来了,拿它当这一条的译文却用不了:空的、缺标题、代码块标记没守住,
    或者这一条压根没法保真地送去译。

    翻译那边(`kb.feeds.translate`)只把这一类、和模型服务指名按内容拒掉的那一类算在内容
    头上;放在这里是因为这个模块在最底下,两边都够得着。
    """


def prepare(body: str, limit: int) -> tuple[str, dict[str, str], int]:
    offsets = [0]
    for boundary in re.finditer(r'\r\n|\r|\n|$', body):
        offsets.append(boundary.end())
    spans = [(offsets[token.map[0]], offsets[token.map[1]])
             for token in MarkdownIt('commonmark').parse(body)
             if token.type in ('fence', 'code_block') and token.map]
    cutoff = min(len(body), limit)
    for start, end in spans:
        if start < cutoff < end:
            cutoff = start
            break
    prefix = 'KB_PRESERVE_' + uuid4().hex + '_'
    protected = {}
    text = body[:cutoff]
    for start, end in reversed(spans):
        if end > cutoff:
            continue
        marker = prefix + str(len(protected)) + '_END'
        protected[marker] = body[start:end]
        text = text[:start] + '\n\n' + marker + '\n\n' + text[end:]
    return text, protected, cutoff


def restore(text: str, protected: dict[str, str]) -> str:
    positions = [text.find(marker) for marker in reversed(protected)]
    if positions != sorted(positions):
        raise Unusable('译文打乱了代码块顺序，本次结果不保存，请重试')
    for marker, original in protected.items():
        pattern = re.compile(r'(?m)^[ \t]*' + re.escape(marker) + r'[ \t]*$')
        if text.count(marker) != 1 or len(pattern.findall(text)) != 1:
            raise Unusable('译文未完整保留代码块标记，本次结果不保存，请重试')
        text = pattern.sub(lambda match: original.rstrip('\n'), text)
    return text
