# -*- coding: utf-8 -*-
"""绿泡泡公众号正文：抓取 rich_media_content 的纯文本与 HTML。"""

from __future__ import annotations

import re
import random
import time
from typing import Any
from html import unescape as html_unescape

import requests
from lxml import etree

from src.utils.helpers import message_unavailable

# 抓取失败的两种哨兵:FETCH_ERROR 是临时故障(网络、反爬、解析不出正文),
# 其余字符串都是页面给出的「这篇永远读不到了」的原因原话。调用方一律用
# body_unavailable() 区分,不许拿 text == "已删除" 比:不可用的措辞不止一种
# (见 helpers._UNAVAILABLE_HINTS)。
FETCH_ERROR = "请求错误"

# 本体只有一张分享卡片的图文:正文容器是空的,真内容在卡片指向的原文里。
# 原文读不到时归到「不可用」按周复查,不当临时故障每天重试(下次还是同一个空节点)。
SHARE_ONLY_HINT = "这是一篇分享，卡片指向的原文读不到"


def body_unavailable(text: Any) -> str:
    """抓取返回值 → 原文不可用的原因;空串表示「不是这种失败」。

    正常正文是 list[str];字符串只有两类,FETCH_ERROR 之外都是不可用原因。
    """
    return text if isinstance(text, str) and text != FETCH_ERROR else ""


_RICH_MEDIA_XPATHS = (
    '//div[@class="rich_media_content js_underline_content\n                       autoTypeSetting24psection\n            "]',
    '//div[@class="rich_media_content js_underline_content\n                       defaultNoSetting\n            "]',
    '//div[contains(@class, "rich_media_content")]',
)

_MP_ORIGIN = "https://mp.weixin.qq.com/"
# 公众号文章页匿名就能抓,不需要凭证或 Cookie。UA 要像浏览器(默认的
# python-requests 会被挡);Referer 指回站内,少一些风控。
_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/86.0.4240.198 Safari/537.36")


def _request_headers() -> dict[str, str]:
    return {"User-Agent": _BROWSER_UA, "Referer": _MP_ORIGIN}


def _find_rich_media_div(tree: etree._Element) -> list:
    for xp in _RICH_MEDIA_XPATHS:
        div = tree.xpath(xp)
        if div:
            return div
    return []


def _fetch_page(url: str) -> tuple[str, etree._Element | None, bool]:
    """返回 (最后一次拿到的 HTML, 正文 div, 是不是「只有分享卡片」的图文)。

    第三个值只在「本体没有正文、顺着卡片去抓原文也没抓到」时为真。它跟
    div is None 不是一回事:普通文章抓失败下次还能成,而这一种本体永远是空的
    (正文容器由前端渲染,服务端只回空节点),重试多少次都是同一个结果。
    """
    response = requests.get(url, headers=_request_headers(), timeout=20).text
    tree = etree.HTML(response, parser=etree.HTMLParser(encoding="utf-8"))
    if tree is None:
        return response, None, False
    div = _find_rich_media_div(tree)
    if div:
        return response, div[0], False
    # 有这个卡片说明本体是一篇分享,正文去卡片指向的原文里取
    # (普通转载文章自己带 rich_media_content,走不到这儿)。
    data_url = tree.xpath('//div[@class="original_panel_tool"]/span/@data-url')
    if data_url:
        response = requests.get(data_url[0], headers=_request_headers(), timeout=20).text
        tree = etree.HTML(response, parser=etree.HTMLParser(encoding="utf-8"))
        if tree is not None:
            div = _find_rich_media_div(tree)
            if div:
                return response, div[0], False
        return response, None, True
    return response, None, False


def _div_to_text_list(div: etree._Element) -> list[str]:
    s_p = [p for p in div.iter() if p.tag in ("section", "p")]
    text_list: list[str] = []
    tag: list[Any] = []
    filter_char = ["\xa0", "\u200d", "&nbsp;", "■", " "]
    pattern = "|".join(filter_char)
    for s in s_p:
        text = "".join(
            re.sub(pattern, "", i) for i in s.xpath(".//text()") if i != "\u200d"
        )
        if not text:
            continue
        if text_list and text in text_list[-1]:
            parent_tag = []
            tmp = s
            while tmp.tag != "div":
                tmp = tmp.getparent()
                parent_tag.append(tmp)
            if tag[-1] in parent_tag:
                del text_list[-1]
        tag.append(s)
        text_list.append(text)
    return text_list


def _div_to_html(div: etree._Element) -> str:
    parts = []
    for child in div:
        parts.append(etree.tostring(child, encoding="unicode", method="html"))
    html = "".join(parts)
    # 去掉正文里的 script / iframe
    wrapper = etree.HTML(
        f'<div id="wx-root">{html}</div>',
        parser=etree.HTMLParser(encoding="utf-8"),
    )
    if wrapper is None:
        return html
    root = wrapper.xpath('//div[@id="wx-root"]')
    if not root:
        return html
    node = root[0]
    for bad in node.xpath(".//script | .//iframe"):
        parent = bad.getparent()
        if parent is not None:
            parent.remove(bad)
    for img in node.xpath(".//img"):
        src = (img.get("data-src") or img.get("src") or "").strip()
        if src:
            img.set("src", src)
        for attr in ("data-src", "data-s", "data-type"):
            if attr in img.attrib:
                del img.attrib[attr]
        img.set("loading", "lazy")
        img.set("referrerpolicy", "no-referrer")
    return "".join(
        etree.tostring(c, encoding="unicode", method="html") for c in node
    )


# 正文页里公众号当前昵称的位置,按可靠度排序:
# - `var nickname = htmlDecode("…")` 是页面给本号用的;
# - `id="js_name"` 是页头的署名链接,同样只指本号;
# - 不许用裸的 `nickname: '…'`:页里还塞着推荐位/关联号的昵称,会抓到别人家的号。
_NICKNAME_PATTERNS = (
    r'var\s+nickname\s*=\s*htmlDecode\(\s*(["\'])(?P<v>.*?)\1\s*\)',
    r'var\s+nickname\s*=\s*(["\'])(?P<v>.*?)\1',
    r'id=["\']js_name["\'][^>]*>\s*(?P<v>[^<]{1,64}?)\s*<',
)


def extract_account_nickname(raw_html: str) -> str:
    """从正文页里读出这篇文章所属公众号的当前昵称。读不到返回空串。"""
    if not raw_html:
        return ""
    for pattern in _NICKNAME_PATTERNS:
        m = re.search(pattern, raw_html, re.S)
        if m:
            value = html_unescape(m.group("v")).strip()
            if value:
                return value
    return ""


def fetch_article_body_full(url: str, num: int = 0) -> tuple[Any, str | None, str]:
    """一次请求解析纯文本、HTML 和公众号当前昵称。

    返回 (text, html, nickname):
    - text: list[str];失败时是 FETCH_ERROR 或页面给出的不可用原因
    - html: 正文 HTML；失败时为 None
    - nickname: 公众号当前昵称；读不到为空串
    """
    try:
        response, div, share_only = _fetch_page(url)
    except Exception:
        if num >= 3:
            return FETCH_ERROR, None, ""
        time.sleep(random.uniform(2.5, 4.0))
        return fetch_article_body_full(url, num=num + 1)

    nickname = extract_account_nickname(response)
    if div is None:
        # response 此时可能已是卡片原文那一页,所以删除/违规这类提示优先于
        # 笼统的「分享读不到」。
        reason = message_unavailable(response=response) or (
            SHARE_ONLY_HINT if share_only else "")
        if reason:
            return reason, None, nickname
        if num >= 3:
            return FETCH_ERROR, None, nickname
        time.sleep(random.uniform(2.5, 4.0))
        return fetch_article_body_full(url, num=num + 1)

    return _div_to_text_list(div), _div_to_html(div), nickname


def fetch_article_body(url: str, num: int = 0) -> tuple[Any, str | None]:
    """
    一次请求同时解析纯文本与 HTML。

    返回 (text, html):
    - text: list[str];失败时是 FETCH_ERROR 或页面给出的不可用原因
    - html: 正文 HTML；失败时为 None
    """
    text, body_html, _nickname = fetch_article_body_full(url, num=num)
    return text, body_html
