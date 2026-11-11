# -*- coding: utf-8 -*-
"""X 文章地址的识别,和把它从推文正文里摘掉。

只回答两个问题:①这一条要不要去问一次长文(`needs_article`);②问到之后,正文开头留什么
(`lead_text`,连同它的对偶 `quote_lines` —— 收回 `lead_text` 滤掉的那几行转推上下文)。
两个问题共用同一份地址识别(两条正则 + 起点闸 + 尾巴),必须待在一起:各写一份必然漂,
而后果是空正文或者作者的字永久消失(`put_items` 是 `ON CONFLICT(key) DO NOTHING`)。
起点闸那一族在 `x_article_nest`,下面原样再导出。

两个消费方的方向正好相反,每一条规则的取舍都按它算:`needs_article` 是 `search`(漏认 =
空正文永久固定,宁可认宽),`lead_text` 是 `sub`(多删 = 作者写的字永久消失,宁可少删)。

`x_article` 原样再导出这里的名字。
"""

from __future__ import annotations

import re

# 起点判据(「这个位置算不算一条新 URL 的起点」)住在 `x_article_nest`,这里再导出。
from kb.feeds.x_article_nest import (  # noqa: F401  (re-export)
    _nested, _OUTER_START, _SEPARATORS, _target_closed, _text_closed, _URL_RUN)

# 一条 URL 写在推文正文里时,它从哪儿起算。两条正则里的 `x.com` / `twitter.com` / `t.co`
# 只是一段字符,不要求它是主机名:不加起点判据,`https://fxtwitter.com/…`、
# `https://help.x.com/…`、`https://example.org/docs/x.com/…` 这类外部地址会从中间被当成
# 起点、后半截被 `sub` 掉,而 `DO NOTHING` 让这种删除永久固定。
#
# 判据按候选自己带不带 scheme 分成两档(合成一档会把省略号、波浪号紧贴的真地址拒掉 ——
# `.` `~` 既是域名的一部分,也是作者的标点):
# ①自带 scheme 的候选:起点那一头在正则里一个字符都不限,全交给 `_nested` 按上下文判
#   (`https://` 本身就宣告一条新 URL 开始,要排的只有"它嵌在另一条 URL 里")。
# ②裸域名的候选(`_BARE_HEAD`):起点就是主机名的第一个字符,域名后缀和路径嵌套都要排,
#   禁止集是 `_URL_CHARS`。代价是"标点 + 裸域名"一律被拒,取舍是故意的:裸写法不是 X
#   展开出来的形态,而域名后缀误认会把别人的文章记成这条推文的内容。
#   `_nested` 对两档一视同仁地跑(判据只有一份),在这一档上只可能多拒。
#
# - 禁止集必须逐个列出 ASCII,**不许写 `\w`**:str 模式下它是 Unicode 的,真地址会被自己
#   前面那个汉字挡住(漏认 = 空正文永久固定)。
# - `:` 两档都放行:`参考:https://x.com/…/article/1` 里那条地址是真的。
# - 不改成「先切出 URL 再 `urlsplit` 校验主机名」:那只是把同一个边界问题挪到切分那一步。
# - `_URL_CHARS` 和 `x_article_nest._URL_RUN` 管的不是一件事,不许合并(见那边的注释)。
_URL_CHARS = r'A-Za-z0-9._~%+/=&?#@\-'
_BARE_HEAD = r'(?<![' + _URL_CHARS + r'])'
_URL_HOST = r'(?:https?://|' + _BARE_HEAD + r')'
# 一条 URL 写在推文正文里时,它的尾巴能长到哪儿(查询串、片段、尾斜杠)。两条正则都拿去
# `sub`,所以这里多认一个字符就是把作者写的字永久删掉一个。两道各挡一类,缺一不可:
# ①字符类只收 URL 的 ASCII 合法字符,中文天然落在外面。**不许写 `\S` 或 `\w`**(str 模式下
#   `\w` 也是 Unicode 的)。
# ②结尾必须落在"不像句读"的那一档(窄集比宽集少了 `.` `,` `;` `:` `!` `?` 和闭括号):
#   这些字符在 URL 中间算数,贴在尾巴上的那一个是作者的标点。
# `[/?#]` 后面要求至少一个字符(尾斜杠那一支单列),否则 `Did you read <url>?` 句末那个
# 问号会被当成空查询串吞掉。
_URL_TAIL = r'(?:[/?#][A-Za-z0-9_\-=&%.~+/?#:;,!]*[A-Za-z0-9_\-=&%~+/]|/)?'
# 正文里那条指向长文的裸链接(feedgrab 的产物正文就是它)。两种路径形式都要认:
# `/i/article/<article_id>`(t.co 展开出来的)和 `/<handle>/article/<tweet_id>`(X 自己 302
# 到的规范形式,也是 `article_page()` 生成的地址)—— 展开成哪一种由上游和 X 说了算,漏认
# 一种时那条链接本身会被当成正文入库,永久改不回来。
# - 地址主体宁可认宽(多认 = 最坏一次白跑的询问),但 handle 的字符类不许放宽(同
#   `_STATUS` / `_ARTICLE_PATH` 的 `[A-Za-z0-9_]{1,20}`):这条正则在 `lead_text` 里是拿去
#   `sub` 的,认宽了会把推文里真实的字删掉。
# - 尾巴反过来要收窄(`_URL_TAIL`):它只影响 `sub`,对 `search` 的真假没有影响。
# - 起点那一头(`_URL_HOST` + `_nested`)两个消费方一起收窄:被排掉的本来就不是这条推文
#   自己写的地址。但不能是"禁掉某几个字符紧贴"(省略号、句末问号、等号都会挡住真地址),
#   所以①档的起点在正则里不限,全交给 `_nested`。
_ARTICLE_LINK = re.compile(
    _URL_HOST + r'(?:x|twitter)\.com/[A-Za-z0-9_]{1,20}/article/\d+' + _URL_TAIL)
# t.co 短链:浏览器通道偶尔把它留在正文里。短码只有 ASCII,不许写 `\w+`(会把紧跟的中文
# 说明整段吞掉)。
_TCO = re.compile(r'https?://t\.co/[A-Za-z0-9_]+' + _URL_TAIL)

# 文章页的地址 = 推文地址把 `/status/` 换成 `/article/`,这是 X 自己的规范形式
# (`/i/article/<article_id>` 会 302 到它)。后路靠它成立:`article_id` 只出现在接口回包里,
# 而后路要在接口不可用时跑,手里只有推文 URL。
_ARTICLE_PATH = re.compile(r'^(https://(?:x|twitter)\.com/[A-Za-z0-9_]{1,20})/status/(\d+)')


def _first(pat: re.Pattern, text: str) -> re.Match | None:
    """第一个不是嵌在别人 URL 里的匹配。`needs_article` 判据① 的入口。"""
    return next((m for m in pat.finditer(text) if not _nested(m)), None)


def _drop(pat: re.Pattern, text: str) -> str:
    """只摘掉不是嵌在别人 URL 里的那些匹配,别人的地址一个字不动。

    和 `_first` 共用 `_nested`:"这个起点算不算一条新 URL 的起点"只能有一份口径。
    """
    return pat.sub(lambda m: ' ' if not _nested(m) else m.group(0), text)


def lead_text(body: str) -> str:
    """把正文里「这条推文自己说的话」摘出来:去掉转推上下文那行和光秃秃的链接。

    三样东西不算"说了话":转推的那行 `> 上下文`、指向长文的裸链接、t.co 短链。剩下的决定
    这一条要不要去补正文,补到之后也作为开头留在正文里。

    - 「指向长文的裸链接」和 `needs_article` 判据① 是同一条正则(`_ARTICLE_LINK`):少认
      一种形式,那条地址会原样留在正文开头。
    - 摘掉的只能是那条地址本身,紧挨着它的标点和文字一个都不许动(尾巴的口径在
      `_URL_TAIL`;中文不带空格,"吃到下一个空白为止"会把整句删掉)。
    - 左边同理:起点必须是一条 URL 的起点(`_URL_HOST` + `_nested`)。别人家的地址、整条
      嵌在别人查询串/片段里的地址一个字不动;句末问号紧贴的那条是作者自己的地址,照摘。
    """
    lines = [ln for ln in (body or '').splitlines() if not ln.lstrip().startswith('>')]
    return _drop(_TCO, _drop(_ARTICLE_LINK, '\n'.join(lines))).strip()


def quote_lines(body: str) -> str:
    """把正文里的转推/引用上下文摘出来 —— 就是 `lead_text` 滤掉的那几行 `> …`。

    那一行是「谁转发了这篇文章」的唯一记录(`x_browser._entry` 把它放在正文开头,它决定
    这一条是不是本人的观点),补完文章正文不能把它丢掉(`DO NOTHING` 之下缺了补不回来)。
    两半各摘各的,再和文章正文按原顺序合并:上下文 → 介绍 → 正文。
    """
    keep = [ln for ln in (body or '').splitlines() if ln.lstrip().startswith('>')]
    return '\n'.join(keep).strip()


def article_page(url: str) -> str:
    """推文 URL → 文章页 URL。认不出来返回空串。"""
    m = _ARTICLE_PATH.match((url or '').strip())
    return f'{m.group(1)}/article/{m.group(2)}' if m else ''


# 时间线采集给这条推文挂的「它带着一张长文卡片」信号(`x_browser._COLLECT_JS` 从 DOM 里读)。
# 它只是信号,地址不用它:文章页地址由推文自己的 URL 推出来(见 `article_page`),"有没有
# 长文"由接口/页面那一侧给。所以信号误判的代价只是一次白跑的询问,不会把别人的文章记到
# 这条推文头上。
HINT = 'article_hint'


def _strip_hint(entry: dict) -> dict:
    """摘掉那个内部信号键 —— 它不进 `feed_items`:`put_items` 把整份条目哈希成
    `content_hash`,多一个只有采集期间才有意义的键会让同一条推文在两条通道上算出不同的
    哈希。"""
    return {k: v for k, v in entry.items() if k != HINT} if HINT in entry else entry


def needs_article(entry: dict) -> bool:
    """这一条要不要去问一次长文。三条,各管一种形态:

    ①正文里明写着一条文章地址(确定的信号,哪怕作者还写了别的话)。两种路径形式都算
      (见 `_ARTICLE_LINK`);紧贴在它前面的标点一个都不许挡住它(口径在 `_URL_HOST` 和
      `_nested`);整条嵌在别人 URL 里的不算 —— 那是别人的文章。
    ②时间线上看见了那张长文卡片(`HINT`):浏览器通道上 X 把链接改渲染成卡片,「一句介绍
      + 一张卡片」的推文正文非空,没有别的信号。
    ③推文自己一个字都没说:卡片那条路上作者没写介绍。纯图、纯视频推文也满足它,这是
      故意的 —— 问一次的答复正好把它们分开(返回 None = 它没有长文)。

    不拿「正文里有 t.co 短链」当信号:那可能是图片、引用推、任意外链,等于给一大半推文
    各买一次调用。
    """
    if not entry.get('url'):
        return False
    body = entry.get('body') or ''
    if _first(_ARTICLE_LINK, body):
        return True
    return bool(entry.get(HINT)) or not lead_text(body)
