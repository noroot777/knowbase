# -*- coding: utf-8 -*-
"""长文回包的结构判定,外加 Draft.js 块转 markdown 的那几个零件。`x_article` 把这里的
名字原样 import 回自己的模块全局。

这一族回答同一个问题:第三方回包在这个位置给的东西合不合格。两档,判据是「这一处是
正文,还是装饰」:
- 可选(图片地址、entityMap 的行、media 表的行)—— 认不出来就地降级:那张图、那一块
  跳过,整篇正文照旧补得到(`_rows` / `_media_urls` / `_entity_image` / `_entities`);
- 必需(正文块本身、块里的文字和类型)—— 认不出来一律抛 `ArticleUnavailable`
  (`_must_block` / `_must_text`):丢掉它们之后剩下的块会拼出一段非空的残缺正文,
  而 `put_items` 是 `ON CONFLICT DO NOTHING`,落了库就纠不回来。

抛出去只是扣留:手里有浏览器的通道接着走后路,没有就本轮不入库、水位留在原处、下一轮重试。
"""

from __future__ import annotations

import re

class ArticleUnavailable(RuntimeError):
    """没问到。message 是成品文案。和「它没有长文」是两回事 —— 后者返回 None。"""


def _rows(value) -> list:
    """上游给的「一串东西」。非列表一律当空。

    `for x in <标量>` 抛的 `TypeError` 会漏出账号隔离(那几层只认 `ArticleUnavailable` /
    `XBrowserError` / `CdpError`),后面的账号一个都不同步。
    """
    return value if isinstance(value, list) else []


def _media_urls(article: dict) -> dict[str, str]:
    """`media_id` → 图片地址。文章里的图是按 id 引用的,地址在另一张表里。

    每一层都明确判类型,不靠 `or {}` 兜底(它只对假值生效,挡不住非空的错类型)。
    认不出的那一条跳过。
    """
    out = {}
    for media in _rows(article.get('media_entities')):
        if not isinstance(media, dict):
            continue
        info = media.get('media_info')
        if not isinstance(info, dict):
            continue
        raw = info.get('original_img_url')
        url = raw.strip() if isinstance(raw, str) else ''
        if url and (mid := str(media.get('media_id') or '')):
            out[mid] = url
    return out


def _entity_image(block: dict, entities: dict, media: dict) -> str:
    """atomic 块指向的那张图。认不出来就返回空串(这一块整个跳过)。

    三层嵌套各判一次类型,理由同 `_media_urls`。
    """
    ranges = _rows(block.get('entityRanges'))
    if not ranges or not isinstance(ranges[0], dict):
        return ''
    value = entities.get(str(ranges[0].get('key')))
    if not isinstance(value, dict) or value.get('type') != 'MEDIA':
        return ''
    data = value.get('data')
    if not isinstance(data, dict):
        return ''
    for item in _rows(data.get('mediaItems')):
        if not isinstance(item, dict):
            continue
        if url := media.get(str(item.get('mediaId') or '')):
            return url
    return ''


def _entities(content: dict) -> dict:
    """`entityMap`。上游给的是列表 `[{key, value}, …]` 而不是字典,而块里的
    `entityRanges[].key` 是数字,所以键一律按字符串比。"""
    raw = content.get('entityMap')
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items()}
    out = {}
    for row in _rows(raw):
        if isinstance(row, dict) and 'key' in row:
            out[str(row['key'])] = row.get('value')
    return out


def _must_text(block: dict, field: str) -> str:
    """块的必需文字字段。缺失或 null 当空串,其余非字符串一律抛。

    不许 `str()` 强转:`{'text': '原文'}` 强转出来是非空字符串,会被当成正文永久落库
    (`put_items` 是 `DO NOTHING`,空正文回填也不选它)。强转不抛异常,`fetch` 的兜底
    接不住,所以这一道自己承重。只对必需的块结构这么严(可选数据见 `_media_urls`)。
    """
    value = block.get(field)
    if value is None:
        return ''
    if isinstance(value, str):
        return value
    raise ArticleUnavailable(
        f'长文接口给的块 {field} 不是文字:{type(value).__name__}')


def _must_block(row) -> dict | None:
    """正文块列表的成员。空值当「这里没东西」跳过,非空的错类型一律抛。

    和 `_must_text` 是同一条口径的两半。整个成员不符合格式时不许 `continue`:剩下的
    正常块照样拼出一段非空正文,这篇文章就永久少一段(是「残缺」不是「空」,`fetch`
    那道「正文为空就抛」接不住)。
    空值(`None` / `''` / `0` / `[]` / `False`)跳过:它们携带不了内容线索,真的空块是 `{}`。
    """
    if isinstance(row, dict):
        return row
    if row:
        raise ArticleUnavailable(
            f'长文接口给的正文块不是对象:{type(row).__name__}')
    return None


def _code_body(lines: list[str]) -> str:
    """把攒起来的代码行拼成围栏内容。行内容一律原样,一个字节都不改。

    行尾空白可能正是数据(多行字符串、定宽文本),不许逐行 `rstrip`。只在整组边界削
    完全空的行:纯空格的行和代码中间的空行都原样留着。
    """
    rows = '\n'.join(lines).split('\n')
    a, b = 0, len(rows)
    while a < b and not rows[a]:
        a += 1
    while b > a and not rows[b - 1]:
        b -= 1
    body = '\n'.join(rows[a:b])
    return body if body.strip() else ''


def _fence(code: str) -> str:
    """把一段代码包成 markdown 代码围栏(只有围栏能原样留住换行和缩进)。

    围栏长度避开代码里已有的反引号串,否则内容里一行 ``` 就把围栏提前收尾。
    """
    n = max([3] + [len(t) + 1 for t in re.findall(r'`{3,}', code)])
    bar = '`' * n
    return f'{bar}\n{code}\n{bar}'
