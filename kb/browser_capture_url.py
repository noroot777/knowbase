"""文章网址的唯一规范形,和「这一页在库里可能长什么样」那两份候选。

纯函数层(不碰库、不碰待办池)。判据只有这一份:`browser_capture` 把这两个名字原样
再导出,调用方照旧写 `capture.page_url(...)`。
硬约束在 `docs/decisions/browser-capture.md` 的 `page_url()` 那两条。
"""

from __future__ import annotations

from urllib.parse import quote, urlsplit, urlunsplit

_DEFAULT_PORTS = {'http': 80, 'https': 443}
#: WHATWG 的 path / query 百分号编码集之外的可打印 ASCII。`%` 留在里面是关键:
#: 已经编好的转义原样透过,所以 `/文章` 和 `/%E6%96%87%E7%AB%A0` 规范化到同一份。
_PATH_SAFE = "!$%&'()*+,-./:;=@[\\]^_|~"
_QUERY_SAFE = "!$%&()*+,-./:;=?@[\\]^_`{|}~"


def _without_dots(path: str) -> str:
    """去掉 `.` / `..` 段(RFC 3986 5.2.4,浏览器的 `new URL()` 也这么做)。

    末段是 `.` 或 `..` 时补一个空段 —— `/a/.` 在浏览器里是 `/a/`,不是 `/a`。
    """
    out: list[str] = []
    parts = path.removeprefix('/').split('/')
    for index, part in enumerate(parts):
        if part == '..' and out:
            out.pop()
        if part in ('.', '..'):
            if index == len(parts) - 1:
                out.append('')
        else:
            out.append(part)
    return '/' + '/'.join(out)


def page_url(value: str) -> str:
    """文章网址的唯一规范形 —— 「这两个地址是不是同一页」只认它。

    口径跟着浏览器的 `new URL().href`(扩展交回来的 `location.href` 就是那一份):
    scheme / 主机小写、非 ASCII 主机转 punycode、默认端口去掉、非 ASCII 与不安全
    字符百分号编码、已有转义原样透过、点段折叠、片段丢掉。空 query 两边都丢(比
    浏览器宽一格,宽的那头只会多认一个同页地址,不会把另一篇认成这一篇)。

    判据不许在扩展里再写一份:两边各比各的,带中文路径、`:443`、空格、末尾 `?` 的地址
    就会对不上。`%2e` 这种编码过的点段不折叠(浏览器会),后果止于读之前被告知网址不同。
    """
    try:
        parts = urlsplit(value.strip())
        if (parts.scheme not in _DEFAULT_PORTS or not parts.hostname
                or parts.username is not None or parts.password is not None):
            raise ValueError
        host = parts.hostname
        if not host.isascii():
            host = host.encode('idna').decode()
        if ':' in host:
            host = f'[{host}]'
        port = parts.port
        netloc = host if port in (None, _DEFAULT_PORTS[parts.scheme]) else f'{host}:{port}'
        path = quote(_without_dots(parts.path), safe=_PATH_SAFE)
        return urlunsplit((parts.scheme, netloc, path, quote(parts.query, safe=_QUERY_SAFE), ''))
    except ValueError:
        raise ValueError('请使用不含账号密码的完整 HTTP / HTTPS 文章网址') from None


def _page_aliases(raw: str) -> list[str]:
    """这一页在库里可能长什么样 —— 两份规范形,都由同一页推出来。

    库里那一行的 `url` 是收它的那条路存下来的:订阅类来源是 `page_url` 的口径,手动收录
    是 `grab.normalize`(去掉跟踪参数、收拢推文地址)。只按一份问,另一条路收的那一半
    会答「不在库里」,同一篇文章就被再收一遍。

    这不是模糊匹配:两个候选都是这一页自己的规范形。绝不在这里剥语言前缀、也不读网页
    自报的 canonical(剥错一次就是把另一篇的正文写进这一条);站点按语言跳转的那一类
    由 `here()` 把待办交回去让人改用这一页。
    """
    names = [page_url(raw)]
    try:
        from kb.feeds.grab import normalize
        alias = normalize(raw)
    except Exception:
        alias = ''
    if alias and alias not in names:
        names.append(alias)
    return names
