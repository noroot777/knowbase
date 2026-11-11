# -*- coding: utf-8 -*-
"""出口配置:抓取走哪个代理、域名改问谁。这一族的口径只有这一份。

为什么要这一块,见 `docs/decisions/dns-egress.md`(**动这一族之前先读那一份**)。

- 设置优先,环境变量兜底(只在设置里没填时起作用,给容器和 CI 留路)。和 `kb.llm` 的
  key / base_url 方向相反,这是知情的:出口这几项是人在页面上随手调的,页面说了得算。
- 每次取值都读一遍盘,不在进程里固化:保存即生效,不用重启。保存那一侧要顺手清解析缓存
  (`invalidate()`),否则旧答案还会粘一阵。
- 代理在设置里配了就显式传给 httpx(`client_kwargs()`),没配就逐字维持 `trust_env=True`。
- 凭证只脱敏密码位:读接口回传 `http://user:***@host:port`,写回来带着 `***` 就按「这一位
  没改」处理(`merge_proxy`)。端点完整回传。
"""
from __future__ import annotations

import contextlib
import os
from contextvars import ContextVar
from urllib.parse import urlsplit, urlunsplit

from kb import llm

#: secrets.json 里的那一段。
SECTION = 'egress'
#: 设置里没填时兜底的环境变量名(和 `scripts/web_env.sh` 透传的是同一族)。
ENV_ENDPOINT = 'KB_FEED_DOH'
ENV_SECONDS = 'KB_FEED_DOH_SECONDS'
#: 代理的兜底不止一个名字,按 httpx / curl 的习惯顺序看。
ENV_PROXY = ('HTTPS_PROXY', 'https_proxy', 'ALL_PROXY', 'all_proxy')
#: 各项的兜底变量名 —— **只有这一份**,`source()` 和 `_where()` 都问它。
ENV_NAMES = {'endpoint': (ENV_ENDPOINT,), 'seconds': (ENV_SECONDS,), 'proxy': ENV_PROXY}
DEFAULT_SECONDS = 8.0
#: 回传给页面时占住密码那一位的字样。写回来还是它 = 这一位没改。
MASK = '***'


class BadValue(Exception):
    """配置本身写错了(端点不是 http(s)、秒数不是正数)。面板上就地红字。

    `field` 是哪一项:面板要把这句话写在对应那个输入框下面。
    """

    def __init__(self, message: str, field: str = ''):
        super().__init__(message)
        self.field = field


def _section() -> dict:
    value = llm.read_settings().get(SECTION)
    return value if isinstance(value, dict) else {}


#: 「测一下」用的临时覆盖。ContextVar 而不是模块级变量 —— 见 `using()`。
_override: ContextVar[dict | None] = ContextVar('egress_override', default=None)


def _stored(name: str) -> str:
    over = _override.get()
    if over is not None:
        value = over.get(name)
        return value.strip() if isinstance(value, str) else ''
    value = _section().get(name)
    return value.strip() if isinstance(value, str) else ''


@contextlib.contextmanager
def using(**fields: str):
    """临时按这几项取值。只给面板上的「测一下」。

    用 ContextVar 不用模块级变量:作用域是当前线程/任务,换不走正在跑的那一轮采集。
    进出各清一次解析缓存:缓存键里只有端点和域名,代理不在里面,不清的话用代理测出来的
    地址会被随后不走代理的抓取拿去用,反过来也一样。
    """
    invalidate()
    token = _override.set({k: (v or '') for k, v in fields.items()})
    try:
        yield
    finally:
        _override.reset(token)
        invalidate()


def _env(name: str) -> tuple[str, str]:
    """环境变量里这一项的值和它的变量名(都没有就两个空串)。

    「有没有兜底」和「现在谁说话算数」是两个问题:页面那句「留空 = 关」只在环境变量里也
    没有时才成立,不能从 `sources` 推出来,所以 `view()` 另给一项 `fallbacks`,口径是这一份。
    """
    for env in ENV_NAMES.get(name, ()):
        got = os.environ.get(env, '').strip()
        if got:
            return got, env
    return '', ''


def _effective(name: str) -> tuple[str, str]:
    """这一项最终生效的值,以及它的出处:`'settings'` / 环境变量名 / `''`(都没有)。

    「谁说了算」的口径只有这一份:取值、来源分类、出处文案、交给 httpx、合并密码位都问它。
    各自再判一遍会判错出处,或者在代理来自环境变量时把密码位抹成空串存进 `secrets.json`。
    """
    value = _stored(name)
    if value:
        return value, 'settings'
    return _env(name)


def endpoint() -> str:
    """DoH 端点。空 = 关(走系统解析)。"""
    return _effective('endpoint')[0]


def configured() -> bool:
    return bool(endpoint())


def seconds() -> float:
    """单次 DoH 查询等多久。坏值在用到它的时候报,不在 import 的时候崩。"""
    raw = _effective('seconds')[0]
    if not raw:
        return DEFAULT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        raise BadValue(f'单次上限不是数字:{raw!r}', 'seconds') from None
    if not value > 0:
        raise BadValue(f'单次上限要是正数:{raw!r}', 'seconds')
    return value


def proxy() -> str | None:
    """抓取走的代理。None = 不显式指定(httpx 的 trust_env 照旧看环境和系统设置)。"""
    return _effective('proxy')[0] or None


def client_kwargs() -> dict:
    """给 `httpx.Client(**...)`:设置里填的显式传,其余逐字维持原样。

    环境变量来的那份照旧交给 `trust_env`,不许改成显式传:显式 `proxy=` 是「所有主机都走
    它」,会作废人家配的 `NO_PROXY`(内网订阅会突然开始走代理)。
    """
    url, origin = _effective('proxy')
    if url and origin == 'settings':
        return {'proxy': url}
    return {'trust_env': True}


def source(name: str) -> str:
    """这一项当前由谁说话算数 —— 页面要能说清「你看到的值从哪来」。"""
    origin = _effective(name)[1]
    return 'settings' if origin == 'settings' else ('env' if origin else 'none')


def _where(name: str) -> str:
    """这一项的出处,写给人看。环境变量要带上到底是哪一个名字(代理那一族有四个)。"""
    origin = _effective(name)[1]
    if origin == 'settings':
        return '来自设置页'
    return f'来自环境变量 {origin}' if origin else ''


def _split(url: str):
    """宽松解析:解析不动就返回 None,一个字都不抛。

    `urlsplit` 有两处会抛 `ValueError`:方括号没闭合时当场抛,端口不合法时要等读 `.port`
    才抛。这一族有一半跑在显示路径上,抛出去就是设置页打不开。判对错走 `check_url`
    (抛 `BadValue`),显示一律走这一份。
    """
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 —— property,不读它端口就没被校验过
    except ValueError:
        return None
    return parts


def _parsed(url: str):
    """解析得动、而且真解析出了主机名的那一份;否则 None。

    `urlsplit` 没报错不等于结果能信:不带协议头的 `me:s3cret@127.0.0.1:7897` 被读成 scheme
    + path,`parts.password` 是 None,而密码就在 path 里。凡是要按结构取东西的地方都过这
    一份(否则脱敏会漏),`_split` 只回答「会不会抛」。
    """
    parts = _split(url)
    return parts if parts is not None and parts.hostname else None


def _netloc(parts) -> str:
    """从解析结果拼回 `host[:port]`。这一族只有这一份拼法。

    IPv6 要带方括号(`parts.hostname` 给的是去过壳的);端口 0 要留着(判 `is not None`,
    不判真假),否则那个不合法的端口在显示里凭空消失。
    """
    host = parts.hostname or ''
    if ':' in host:
        host = f'[{host}]'
    if parts.port is not None:
        host = f'{host}:{parts.port}'
    return host


#: 各项允许的协议头。**端点只认 http(s)** —— DoH 是 HTTP 上的协议,socks5 端点连不出去;
#: 代理那边 socks5 是正经选项。
SCHEMES = {'endpoint': ('http', 'https'), 'proxy': ('http', 'https', 'socks5', 'socks5h')}
LABELS = {'endpoint': 'DoH 端点', 'proxy': '代理地址'}


def check_url(field: str, url: str) -> None:
    """一个地址判完整:解析得动吗、协议对吗、有主机名吗、端口在范围里吗。

    端点和代理共用这一份,只有协议名单不同。必须拒在这里:坏端口存进去之后,
    `httpx.Client(proxy=...)` 抛的 `httpx.InvalidURL` 不是 `httpx.HTTPError` 的子类,
    `fetching` 接不住,整轮同步 500。
    """
    if not url:
        return
    label = LABELS[field]
    parts = _split(url)
    if parts is None:
        raise BadValue(f'{label}不是个能用的地址(方括号没闭合,或者端口不是 1-65535)', field)
    if parts.scheme not in SCHEMES[field]:
        heads = ' '.join(f'{s}://' for s in SCHEMES[field])
        raise BadValue(f'{label}要以 {heads} 开头', field)
    if not parts.hostname:
        raise BadValue(f'{label}里没有主机名', field)
    if parts.port is not None and not 1 <= parts.port <= 65535:
        # 0 要显式拒:上面那道只拦得住 `urlsplit` 自己会抛的,而 0 是个合法整数。
        raise BadValue(f'{label}的端口要在 1-65535 之间:{parts.port}', field)


def mask_proxy(url: str) -> str:
    """把 `user:pass@` 里的密码换成 MASK,主机端口照旧看得见。坏值不许抛(页面正要把它
    显示出来让人改)。"""
    url = (url or '').strip()
    if not url:
        return ''
    parts = _parsed(url)
    if parts is None:
        # 解析不动、或者解析出来信不过的值里照样可能有密码(见 `_parsed`):整段 userinfo
        # 一起盖掉,不猜它的结构。
        head, sep, tail = url.rpartition('@')
        if not sep:
            return url
        scheme = head.split('://', 1)[0] + '://' if '://' in head else ''
        return f'{scheme}{MASK}@{tail}'
    if not parts.password:
        return url
    return urlunsplit(parts._replace(netloc=f'{parts.username}:{MASK}@{_netloc(parts)}'))


def merge_proxy(incoming: str) -> str:
    """页面传回来的代理:密码位还是 MASK 就沿用当前生效的那一份。

    沿用的是 `_effective` 那一份,不是设置里那一份(代理来自环境变量时设置里是空的)。
    真的没有旧值可沿用就拒,不许猜着把 MASK 抹成空串 —— 那存下去是一条连不上的代理。
    """
    incoming = (incoming or '').strip()
    if MASK not in incoming:
        return incoming
    kept = _effective('proxy')[0]
    if kept and mask_proxy(kept) == incoming:
        # 我们给它什么、它原样交回来,就是「这一位没改」。这条先判:脱敏值未必拆得开
        # (存量里不带协议头的、IPv6 的),不先认出来的话那些机器上只改端点都保存不了。
        return kept
    old, new = _parsed(kept), _parsed(incoming)
    if new is None:
        return incoming
    # 我们盖出来的是两种形态,都得认:盖掉密码位(`user:***@h`),和存着的那条解析不动时
    # 整段 userinfo 一起盖(`***@h`,见 `mask_proxy`)。只认前一种的话,后一种交回来会把
    # `***` 三个字当成真密码存进去。
    masked_password = new.password == MASK
    masked_userinfo = new.password is None and new.username == MASK
    if not (masked_password or masked_userinfo):
        return incoming  # MASK 出现在别处(主机名、路径、或他自己输的用户名)
    if old is None:
        # 存着的那条解析不动,拼不出用户名和密码 —— 判不准一律拒。
        raise BadValue('存着的代理地址解析不动,请把完整地址(含密码)重输一遍', 'proxy')
    if not old.password:
        raise BadValue('原来的代理密码已经不在了,请把完整地址重输一遍', 'proxy')
    # 整段被盖过的那一种,用户名也不是人输的,两位都从旧值来。
    user = new.username if masked_password else old.username
    return urlunsplit(new._replace(netloc=f'{user}:{old.password}@{_netloc(new)}'))


def check(endpoint_url: str, seconds_raw: str, proxy_url: str) -> None:
    """保存之前过一遍。**判不准一律拒**,别把坏值写进去等抓取时才炸。"""
    check_url('endpoint', endpoint_url)
    check_url('proxy', proxy_url)
    if seconds_raw:
        try:
            value = float(seconds_raw)
        except ValueError:
            raise BadValue('单次上限不是数字', 'seconds') from None
        if not 0 < value <= 60:
            raise BadValue('单次上限要在 0 到 60 秒之间', 'seconds')


def save(endpoint_url: str, seconds_raw: str, proxy_url: str) -> None:
    """写盘并让它立刻生效。空串 = 清掉这一项(于是环境变量重新成为兜底)。

    代理先过 `merge_proxy` 再 `check`:页面回传的是脱敏过的那一份,直接存密码就真成了 `***`。
    原样回传的兜底值不落盘:页面显示的是生效值,照单全收会把环境变量那份固化进
    `secrets.json`,从此改环境变量不再生效。
    """
    proxy_url = merge_proxy(proxy_url)
    fields = {'endpoint': endpoint_url.strip(), 'seconds': seconds_raw.strip(),
              'proxy': proxy_url.strip()}
    for name, value in list(fields.items()):
        current, origin = _effective(name)
        if origin not in ('settings', '') and value == current:
            fields[name] = ''  # 维持「设置里没填、环境变量兜底」这个末态
    # 先定下这次到底要写哪几项,再校验那几项:环境变量里不合格的值(原样交回来、不会落盘)
    # 不该把整次保存挡掉。
    check(fields['endpoint'], fields['seconds'], fields['proxy'])

    def mutate(data: dict) -> None:
        section = data.get(SECTION)
        if not isinstance(section, dict):
            section = {}
        for name, value in fields.items():
            if value:
                section[name] = value
            else:
                section.pop(name, None)
        if section:
            data[SECTION] = section
        else:
            data.pop(SECTION, None)

    llm.update_settings(mutate)
    invalidate()


def invalidate() -> None:
    """清掉解析缓存 —— 「保存即生效」的另一半。

    延迟 import:`resolve` 要取这里的配置,顶层互相 import 会成环。
    """
    from kb.feeds import resolve
    resolve.forget()


def presets() -> list[dict]:
    """面板上那几颗一键填入的端点。名单归协议那一侧,见 `resolve.JSON_API_PRESETS`。"""
    from kb.feeds import resolve
    return [dict(item) for item in resolve.JSON_API_PRESETS]


def view() -> dict:
    """给页面的那一份:有效值 + 各自来源,代理的密码位脱敏。

    一个字都不许抛:存量里的坏值正是人打开这个面板要来改的东西。
    """
    return {
        'endpoint': endpoint(),
        'seconds': _effective('seconds')[0],
        'proxy': mask_proxy(proxy() or ''),
        'sources': {name: source(name) for name in ('endpoint', 'seconds', 'proxy')},
        # 出处整句给出去,不只给 'env' 这个分类:代理有四个候选变量名,前端猜不出是哪个。
        'where': {name: _where(name) for name in ('endpoint', 'seconds', 'proxy')},
        # 「清空这一项之后还有东西接着生效吗」:页面那句「留空 = 关」照这个判,不照
        # `sources`(见 `_env`)。
        'fallbacks': {name: bool(_env(name)[0])
                      for name in ('endpoint', 'seconds', 'proxy')},
        # 秒数那一格给的是「清空之后真正会用的那个数」:输入框窄,放不下一句话。
        'seconds_when_cleared': _env('seconds')[0] or DEFAULT_SECONDS,
        'default_seconds': DEFAULT_SECONDS,
        'presets': presets(),
    }


def mask_endpoint(url: str) -> str:
    """端点脱敏到 `scheme://host[:port]` —— 只给要落盘的日志用(有人把 token 写在 path 或
    query 里)。页面上照旧完整回传。

    一个字都不从原串上剪,只从解析结果重拼(`netloc` 里可能有 `user:pass@`)。没有协议头的
    也一律补 `//` 按 netloc 读 —— `doh.example?token=s3cret` 这种没有 `/` 的形状按"剪到
    第一个 `/`"会整串漏出去。拼不出主机名就只打 MASK。
    """
    url = (url or '').strip()
    if not url:
        return ''
    head, sep, rest = url.partition('://')
    # 协议头只认不带凭证的那一种:`@` 或 `:` 出现在 `://` 之前时它不是协议头
    # (`u:p@h://x`),整条当 netloc 读,否则凭证会原样打出去。
    scheme, body = (head.strip().lower(), rest) if sep and not set('@:') & set(head) else ('', url)
    parts = _parsed('//' + body.lstrip('/'))
    if parts is None:
        return MASK
    return f'{scheme}://{_netloc(parts)}' if scheme else _netloc(parts)


def _system_proxies() -> dict:
    """环境与系统代理设置里探得到的那几项(httpx 的 `trust_env` 读的就是这一份)。

    去掉 `no`:`getproxies()` 把 `NO_PROXY` 也当一项回来,它不是代理,留着会吃掉「探不到
    代理」那句提示。
    """
    import urllib.request

    return {scheme: value for scheme, value in urllib.request.getproxies().items()
            if scheme != 'no'}


def summary() -> list[str]:
    """给 `scripts/web_env.sh` 在起服务/看状态时打的那两三行。

    口径只有一份:哪一项生效、来自哪里由上面那几个函数说,shell 不自己读 `secrets.json`、
    也不自己判环境变量。
    """
    url = endpoint()
    if url:
        lines = [f'可信解析:开(端点 {mask_endpoint(url)},{_where("endpoint")})']
    else:
        lines = ['可信解析:关(走系统解析;要开:设置里的「出口与解析」)']
    # 代理这一行和端点开没开无关:这几行要回答的是「跑着的那个进程在用什么出口」。
    configured_proxy = proxy()
    if configured_proxy:
        lines.append(f'出口代理:{mask_proxy(configured_proxy)}({_where("proxy")})')
    elif probed := _system_proxies():
        # 探到了、但不在 `ENV_PROXY` 那份名单里(`HTTP_PROXY`、macOS 的系统代理设置)。
        # 名单只收 https/all 是知情的(`HTTP_PROXY` 管不着 https 这一跳),但也要打一行。
        # 按协议逐项陈述,不替 httpx 断言哪一跳会走谁;值照旧脱敏。
        seen = ', '.join(f'{scheme} 走 {mask_proxy(value)}'
                         for scheme, value in sorted(probed.items()))
        lines.append(f'出口代理:设置里没配,抓取照环境与系统代理走({seen})')
    elif url:
        # 这句警告只在端点开着时打(它说的是「DoH 要出得去」;端点关着时没配代理是默认
        # 状态)。陈述我们探到什么,不断言对方连不上。
        lines.append('出口代理:没配,环境变量和系统代理里也探不到'
                     ' —— DoH 端点在墙外时解析会报「域名解析服务不可用」')
    return lines
