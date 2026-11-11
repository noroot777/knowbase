# -*- coding: utf-8 -*-
"""日报正文里那些出处,哪几条在本地读得到中文译文(口径见 `docs/decisions/translate.md`)。

判据只有一个:vault md 的 frontmatter 里 `translated_from` 非空(`kb.feeds.sync.export`
落盘时写的,和文件里那份正文同真同假)。不问 feeds 库的 `translated_at`:公众号、视频
不在那张表里,而且这里问的是文件是不是译文。

判不出来一律当成没有(文件读不出来、frontmatter 坏了、url 在库里对不上):少一个入口
而已,反过来是在界面上说假话。认错篇更坏(点「译」打开的是另一篇),口径见 `_as_href`。
"""

from __future__ import annotations

from urllib.parse import quote

from kb import store
from kb import config
from kb.config import PRIMARY_SOURCE_NAMES
from kb.scanner import parse_frontmatter, read_md_text

# 页面上那个 href 是 marked 写出来的(`cleanUrl`:`encodeURI(href).replace(/%25/g, '%')`),
# 所以比对只有一个方向:按页面那条规则把库里那份算成 href 再比。不许反过来解码:
# `unquote(整个 url)` 不是文章身份,查询串里的 `%26`、`%3D` 会被还原成分隔符,两篇不同的
# 文章解出同一个键。
# safe 这一串就是 encodeURI 的不编码集合(`;/?:@&=+$,` + `-_.!~*'()` + `#` + 字母数字),
# 外加 `%`(marked 把 `%25` 又换了回去,等于 `%` 原样保留)。
_HREF_SAFE = "!#$&'()*+,/:;=?@~%"


def _as_href(url: str) -> str:
    """库里这个 url 渲染到页面上会写成什么(marked 的 `cleanUrl`)。"""
    return quote(url, safe=_HREF_SAFE)


# 一次最多问多少条:防着调用方乱传,不是业务上的分档(一份日报的素材上限是
# `daily.MAX_ITEMS`)。超出的直接不看:少几个入口是良性的,而每一条都要开一个文件。
MAX_URLS = 500


def _translated(path: str) -> dict | None:
    """vault 里这一篇是不是译文?是就连它的原标题一起给出来。原标题只在标题也跟着译了时
    才写进 frontmatter(见 `sync.export`),可能是空的 —— 空就不显示,不编一个出来。"""
    try:
        meta, _ = parse_frontmatter(read_md_text(config.vault_root() / path))
    except OSError:
        return None                   # 文件不在了 / 网盘没挂上:这一条就当没有
    if not str(meta.get('translated_from') or '').strip():
        return None
    return {'original_title': str(meta.get('original_title') or '').strip()}


def translations(urls) -> dict[str, dict]:
    """这批原文地址里,哪几条在本地有中文译文(url → 那一篇)。回包的键是调用方传进来的
    那个字符串原样,不是库里存的那一份:下面的宽松匹配会让两者不逐字相同,前端对不上号。"""
    want: list[str] = []
    for u in urls or ():
        u = str(u or '').strip()
        if u and u not in want:
            want.append(u)
        if len(want) >= MAX_URLS:
            break
    if not want:
        return {}

    # 同一个地址可能挂着好几篇(同一篇文章被两条订阅各抓一次,url 还可能一份存编码
    # 形式一份存原样),所以收的是列表:先把所有渲染到这个 href 的候选收齐,再逐篇问
    # 「是不是译文」,问到一篇是就用它。只挑第一篇会把有译文的地址判成没有。
    found: dict[str, list] = {}
    seen: dict[str, set[str]] = {}    # href → 已经收进去的 path,两个阶段去重用
    conn = store.connect()
    try:
        src = ','.join('?' * len(PRIMARY_SOURCE_NAMES))
        ph = ','.join('?' * len(want))
        # 衍生来源(条目化产物)挡在外面:它和原文共享同一个 url,但那是提取出来的
        # 条目、不是文章本身 —— 日报素材也是按这个范围取的(`daily._scope`)。
        rows = conn.execute(
            f'SELECT path,title,url FROM documents'
            f' WHERE url IN ({ph}) AND source IN ({src}) ORDER BY path',
            (*want, *PRIMARY_SOURCE_NAMES)).fetchall()
        for r in rows:
            found.setdefault(r['url'], []).append(r)
            seen.setdefault(r['url'], set()).add(r['path'])
        # 地址里带 `%` 的那些再扫一遍:把库里那一份按 `_as_href` 算成 href,等于手上这个
        # 就是同一篇。只对带 `%` 的做(`_as_href` 只会产生 `%xx`,不含 `%` 的上面那条
        # `url IN (...)` 已经收干净了);有一条带 `%` 的就扫一遍 documents,不随条数涨。
        # - 上面有没有字面命中不许决定这一遍扫不扫:字面命中的那一行既不保证是译文、
        #   也不保证文件还在,候选要收齐再挑。
        # - 两个阶段都往 `found[u]` 里塞,按 path 去重;字面命中的排在前面,不许两批混在
        #   一起按 path 重排。
        # - 收的是集合,不是「归一键 → 请求地址」的单值映射(同一批里会互相覆盖)。
        encoded = {u for u in want if '%' in u}
        if encoded:
            for r in conn.execute(
                    f"SELECT path,title,url FROM documents"
                    f" WHERE url<>'' AND source IN ({src}) ORDER BY path",
                    PRIMARY_SOURCE_NAMES):
                u = _as_href(r['url'])
                if u not in encoded or r['path'] in seen.setdefault(u, set()):
                    continue
                found.setdefault(u, []).append(r)
                seen[u].add(r['path'])
    finally:
        conn.close()

    out: dict[str, dict] = {}
    for u, rows in found.items():
        for r in rows:
            zh = _translated(r['path'])
            if zh is not None:
                out[u] = {'path': r['path'], 'title': r['title'], **zh}
                break
    return out
