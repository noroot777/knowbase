# -*- coding: utf-8 -*-
"""日报那一页的 markdown:素材清单怎么写出来、怎么读回来。

只认字符串,不碰库、不碰 vault:一半是写那一页时的转义(`md_dest` / `md_text` /
`md_title`),另一半是从一份已有日报里把「它实际带走了哪些素材」读回来(`carried_keys`)。
两半必须待在一起:读回来那一侧比的就是写出去的那串字符(`doc_key` 拿 `md_dest` 归一)。
"""

from __future__ import annotations

import re

# 素材清单里「标题」和「来源·账号」之间的分隔符。拼装(`_page`)和读回来
# (`carried_keys`)共用这一份。
REF_SEP = ' — '


def queue_tail(*, docs: int, total: int, late: int, late_total: int) -> str:
    """生成器与展示读取共用的限量说明，数量只来自这份日报的取材快照。"""
    more = []
    if total > docs:
        more.append(f'窗口内共 {total} 条,以上列出最新的 {docs} 条。')
    if late_total > late:
        more.append(f'补录共 {late_total} 条,以上列出 {late} 条。')
    if more:
        more.append('没列出的留在队列里,下一份日报接着带。')
    return ('\n\n> ' + ' '.join(more)) if more else ''


def md_dest(url: str) -> str:
    r"""markdown 链接的目标一律用尖括号包起来。

    url 可能带圆括号,裸写进 `](…)` 会在第一个 `)` 处提前收尾。尖括号里不能裸出现的
    `<` `>` 转义掉。`|` 也得编码:GFM 先按行拆单元格再解析 inline,尖括号拦不住它;
    用 `%7C` 而不是 `\|`,在非 markdown 场景下也对。
    """
    return ('<' + ' '.join(str(url or '').split())
            .replace('<', '%3C').replace('>', '%3E').replace('|', '%7C') + '>')


def md_text(text: str) -> str:
    """链接文字里的方括号一律转义:落单一个就能把素材清单那条链接从中间截断。"""
    return (str(text or '').replace('\\', '\\\\')
            .replace('[', '\\[').replace(']', '\\]'))


def md_title(text: str) -> str:
    """链接标题里的 `|` 要转义:GFM 先拆单元格再解析 inline,裸 `|` 会把那一格劈开。"""
    return (' '.join(str(text or '').split())
            .replace('\\', '\\\\').replace('"', '\\"').replace('|', '\\|'))


# 「素材清单」那一节(`_page` 写的):每一份日报自己记着它带走了哪些条目,迁移盖章只认
# 这一份证据。下面这几个和 `_page` 里拼 `refs` 那几行是一对,改那边的格式要跟着改这边。
# 认不出来的行当成「没有证据」,不盖章(多报一遍,不写死)。
_MATERIAL_HEAD = '## 素材清单'
# 真正的清单抬头:行首 + 带着条数。这四个字在正文里到处都可能出现(要点里提一句、
# 素材标题或贴进来的模板里带着),所以起点不能只按字样找(选哪一个见 `_rows`)。
_HEAD_LINE = re.compile(r'^## 素材清单[(\uff08](\d+)\s*条', re.M)
_MATERIAL_ROW = re.compile(r'^\s*(\d+)\.\s+(.+)$')
# 链接那一支要同时顶住几种写法:①目标可以是裸 `(url)`,不只尖括号;②账号名里带圆括号
# —— 不能贪婪吃到最后一个 `)`,靠「右括号后面紧跟分隔符或行尾」这个锚点;③url 自己带
# 圆括号 —— 非贪婪在锚点不成立时往后退;④匹配到分隔符就收工,不要求吃到字符串末尾
# (清单末尾那句引用块会并进最后一条);⑤方括号转没转义按连续反斜杠的奇偶数判
# (`md_text` 会写出成对的反斜杠)。
_MATERIAL_LINK = re.compile(
    r'^\[[\s\S]*?(?<!\\)(?:\\\\)*\]\((.+?)\)(?:' + REF_SEP + r'|$)', re.M)
# 「— 来源·账号」那半截:一条素材的收尾。光看有没有 `REF_SEP` 不够(推文正文里自带
# ` — ` 很平常),真正的收尾后面一定紧跟着 `来源·账号`。
_ENTRY_TAIL = re.compile(REF_SEP + r'[^\n\u00b7]*\u00b7')


def doc_key(url, title) -> str:
    """一条素材在日报「素材清单」里的身份。盖章和读清单两侧共用这一份口径。

    有 url 就按 url、没有的按标题。url 一律过一遍 `md_dest` 归一(它幂等),裸写法和
    尖括号写法、库里的原值和文件里那串字符才落到同一个键上;标题压掉空白。
    """
    return (md_dest(url) if str(url or '').strip()
            else '题:' + ' '.join(str(title or '').split()))


def _closed(text: str) -> bool:
    """这一条素材读完了吗 —— 决定下一行的编号开头算不算新的一条。

    推文正文里常自带有序列表,所以光看「是不是 `N. ` 开头」不够。两种结束写法都算数,
    不许按「是不是 `[` 开头」二选一:没有 url 的那一支标题是裸写的,也可能以 `[` 开头。
    第二支认整个收尾结构(`_ENTRY_TAIL`)而不是只认 `REF_SEP`,而且只在最后一行上问
    (跨行标题中间那些行不作数)。
    """
    return (_MATERIAL_LINK.match(text) is not None
            or _ENTRY_TAIL.search(text.rsplit('\n', 1)[-1]) is not None)


def _ref_key(text: str) -> str:
    """素材清单里一条(可能跨行)的身份。"""
    link = _MATERIAL_LINK.match(text)
    if not link:
        # 没有链接的那一支:尾巴上的「— 来源·账号」摘掉,剩下的是原样写进去的标题
        return doc_key('', text.rsplit(REF_SEP, 1)[0])
    dest = link.group(1).strip()
    # 括号里那一截交给 `doc_key` 归一,这里只剥掉尖括号那层壳
    return doc_key(dest[1:-1] if dest[:1] == '<' and dest[-1:] == '>' else dest, '')


def flat(text) -> str:
    """归一成"能和清单原文逐字比"的样子:去掉转义留下的反斜杠,空白一律压平。

    同一个标题在清单里有转义过和裸写两种写法,库里和文件里的空白也对不上;两边各过
    一遍这个函数,写法差异就不参与判断。
    """
    return ' '.join(str(text or '').replace('\\', '').split())


def material_text(body: str) -> str:
    """整份日报正文(归一过)。兜底里按 url 找的那一支用它。

    不能共用 `carried_keys` 切好的条目:起点选错时切分跟着错,而整份正文不依赖任何
    切分。url 是强身份,在要点的出处链接里找到同样算「这一份带走过它」。
    """
    return flat(body)


def material_rows(body: str) -> tuple[str, ...]:
    """这一份日报的素材清单,一条一条(归一过),用来回答"这一篇露过面吗"。

    兜底用:解析没读出身份的条目,只要在清单原文里露过面,就不许判成「链条之前的历史
    存量」(`#seed` 是永久写死的终态)。代价是多报一遍。
    只用来否决这个终态,不许拿标题去盖归属(同名文章会被当成报过了,不可恢复)。
    """
    # 兜底这一侧不要求切得准(不验条数):严格那一套(`_rows`)认不出来时交空集合是对的,
    # 这里交空集合等于把兜底关掉。
    heads = list(_HEAD_LINE.finditer(body))
    tail = body[heads[0].end():] if heads else body
    return tuple(flat(t) for t in _split(tail))


def carried_keys(body: str) -> set[str]:
    """一份已有日报实际带走了哪些素材 —— 从它自己的素材清单里读回来。

    为什么读清单而不按发布时间推断,见 `daily_carry.ensure_ledger`。读不出来的那一份
    交空集合。

    一条素材可以跨行、中间可以有空行(推文正文):除了编号开头的行,其余一律并回上一条,
    不拿空行当分界。编号开头的行要过两道才算新的一条,缺一不可:①编号接得上(清单从
    `1.` 起逐条加一);②上一条读完了(`_closed`)。
    """
    return {_ref_key(t) for t in _rows(body)}



def _rows(body: str) -> list[str]:
    """把素材清单切成一条一条,每条给它的原文(可能跨好几行)。

    选起点的唯一判据:抬头自己说了有几条,切出来的就得是几条(假抬头可能在真抬头前面
    也可能在后面,按位置挑必错一边)。一条都对不上就交空的:归属宁可读不出(多报一遍),
    不许读出半截(前面几条会被判成 `#seed`,不可恢复)。
    """
    for head in reversed(list(_HEAD_LINE.finditer(body))):
        rows = _split(body[head.end():])
        if len(rows) == int(head.group(1)):
            return rows
    return []


def _split(text: str) -> list[str]:
    """按编号行把一段文字切成一条一条(判据见 `carried_keys`)。"""
    rows: list[list[str]] = []
    for line in text.splitlines():
        m = _MATERIAL_ROW.match(line)
        if (m and int(m.group(1)) == len(rows) + 1
                and (not rows or _closed('\n'.join(rows[-1])))):
            rows.append([m.group(2)])
        elif rows:
            rows[-1].append(line)
    return ['\n'.join(r) for r in rows]
