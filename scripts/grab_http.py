# -*- coding: utf-8 -*-
"""手动收录那条命令行入口的通道层:打那几个接口、把失败分成两档(`ApiRefused` / `ApiDown`,
两档的下一步完全不同,见各自的说明)。

只有纯 IO:关于收录的判断一个字都不在这里(在服务端 `kb/web/grab_api.py`,收敛在
`grab_cli.py`)。失败的归一化只在 `_request` 这一层做(四条路共用它)。纯标准库,同
`grab_cli.py`。
"""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request

#: 默认服务地址。`kb.sh` 总会显式传 `--api`(它知道 `KB_WEB_PORT`);这个默认值
#: 是给「手里只有这个脚本」的调用方的。
API_DEFAULT = 'http://127.0.0.1:8787'
#: 一次收录请求等多久。服务端自己的墙钟上限是 40 秒(`grab.GRAB_SECONDS`),这里留出
#: 起管道和回包的余量 —— 比它短会把一次正在成功的抓取说成超时。
GRAB_HTTP_SECONDS = 70
#: 只读那两个接口给得紧:它们一读内存/一读库就有答案。
READ_HTTP_SECONDS = 15


class ApiDown(RuntimeError):
    """打不通 kb-web(连不上、超时、或者它自己 5xx 了)。

    说的是通道,不是这条链接:保存排在起管道之前,这一档里内容可能已经存下了,
    不许说成「没收下」。
    """


class ApiRefused(RuntimeError):
    """服务明确拒绝了这一条(4xx)。消息就是「为什么没收下 + 下一步」。

    只有这一档说得出「没收下」:准入在写库之前过,拒了就一个字节都没写。

    带上状态码:404(这台服务没有这条路 —— 它比代码旧,下一步是重启)和 409(此刻没有
    可恢复的条目,下一步是重投)要分得开。
    """

    def __init__(self, why: str, code: int = 0):
        super().__init__(why)
        self.code = code


#: 本机请求一律不走代理:环境里设了 `*_proxy` 时 urllib 会把 127.0.0.1 也交给代理,
#: 拿回一个跟知识库无关的 502。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _detail_of(raw: bytes) -> str:
    """错误回包里那句面向用户的话。

    不许用 `json.loads(...)['detail']` 一步到底:未捕获异常时 Starlette 回的是纯文本 500,
    那一步会抛,真因就被吞掉了。
    """
    text = (raw or b'').decode('utf-8', 'replace').strip()
    try:
        data = json.loads(text)
    except ValueError:
        return text[:500]
    if isinstance(data, dict) and isinstance(data.get('detail'), str):
        return data['detail']
    return text[:500]


#: 读 HTTP 会在几个层面上断,这一层要归成同一档:网络层是 `URLError`/`OSError`/
#: `TimeoutError`,正文读到一半对方关连接是 `http.client.IncompleteRead`(`HTTPException`
#: 的子类,不是 OSError)—— 漏掉它异常会一路穿透到 `main`,一次核实都不发。
_READ_BROKEN = (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException)


def _request(api: str, path: str, *, payload: dict | None = None,
             timeout: float = READ_HTTP_SECONDS) -> dict:
    """打一次接口。返回解析好的 JSON。

    4xx → `ApiRefused`;5xx、连不上、读到一半断、回的不是 JSON → `ApiDown`。归一化只在
    这一层做,四条路(`/api/grab`、`/api/grab/restore`、`/api/grab/state`、
    `/api/pipeline/status`)共用它。这条路不打 `/api/pipeline/run`:起哪一轮由服务端按
    条目的归属定(见 `grab_cli.renew`)。

    请求的构造和发送也在保护里:地址的毛病该由 `bad_api` 在参数层拦掉,这一道是兜底。
    归到 `ApiDown` 而不是 `ApiRefused`:请求没发出去,但不许就此断言「这条没收下」。
    """
    try:
        base = normalize_api(api)
        req = urllib.request.Request(base + path, method='GET')
        if payload is not None:
            req = urllib.request.Request(
                base + path, method='POST',
                data=json.dumps(payload).encode(),
                headers={'Content-Type': 'application/json'})
    except (UnicodeError, ValueError, TypeError) as e:
        raise ApiDown(f'这个地址组不成一个请求({e})') from None
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        # 错误回包的正文同样会断在半路,所以 `e.read()` 也在保护里。
        try:
            raw = e.read()
        except _READ_BROKEN:
            raw = b''
        why = _detail_of(raw) or f'HTTP {e.code}'
        # 5xx 不是「这条没收下」:服务端在保存之后的任何一步抛出都是 500。
        # 归通道那一档,由调用方去问事实。
        if e.code >= 500:
            raise ApiDown(why) from None
        raise ApiRefused(why, e.code) from None
    except UnicodeError as e:
        # 发送那一步也会因为编码炸(请求行是 ASCII 的),同样归通道那一档。
        raise ApiDown(f'这个地址发不出去({e})') from None
    except _READ_BROKEN as e:
        why = str(getattr(e, 'reason', None) or e) or type(e).__name__
        if isinstance(e, http.client.IncompleteRead):
            # 前面先用人话说清发生了什么,底层那句留在括号里给排查用。
            why = f'回包读到一半断了({why})'
        raise ApiDown(why) from None
    try:
        return json.loads(body.decode('utf-8', 'replace'))
    except ValueError:
        # 回的不是 JSON = 服务那边不正常(反代插了一页、进程半死),同 5xx 一档。
        raise ApiDown('回的不是 JSON:' + body[:200].decode('utf-8', 'replace')) from None


#: 四个端点各自承重的那几个键和它们的类型:少一个或类型不对,这份回包就下不了业务结论
#: (见 `_checked`)。取的是端点所有分支都给的那几个。
_GRAB_NEED = (('url', str), ('added', int), ('duplicate', bool),
              ('done', bool), ('content_ok', bool))
_STATE_NEED = (('url', str), ('known', bool), ('done', bool), ('content_ok', bool))
_RUN_NEED = (('running', bool),)
#: 出现时才校验的那几个:只在某些分支带,但一旦带就必须是那个类型。清单按「归并层实际
#: 消费哪几个键」列:
#: - `replaced` 要真布尔 —— 归并层对它做三态判断(`is False` / `is not None`)。
#: - 其余几个是拼在人读的那句话里的,类型不对会在拼接处抛、整批到不了输出。不许只在
#:   拼接处补 `str()` 兜底:回包可不可信只在这里判一次,判不准归 `ApiDown`。
#:
#: `pipeline` / `exported` / `stored` / `indexed` 故意不在这儿:前者只被当真值读;后三个
#: 原样进 `--json`、不参与运算,而且在库里是 0/1,校验成布尔会把正常回包判成坏的。
_TEXT_MAYBE = (('detail', str), ('title', str), ('kind', str), ('owing', str),
               ('resume', str))
_GRAB_MAYBE = (('replaced', bool),) + _TEXT_MAYBE
_STATE_MAYBE = _TEXT_MAYBE


def _typed(value, kind) -> bool:
    """这个值是不是那个类型。`isinstance` 在这儿不够:`True` 是 `int` 的实例,而
    `added: true` 不是一个计数;反过来 `1` 也不是一个「是/否」。
    """
    if kind is bool:
        return value is True or value is False
    if kind is int:
        return type(value) is int
    return isinstance(value, kind)


def _checked(data, why: str, need=(), maybe=(), *, ok: bool = True) -> dict:
    """回包得是这个服务对这条路径的回答,不只是一段合法 JSON。

    语法有效 ≠ 接口有效:缺了承重的键时 `.get()` 一路拿到 `None`、每一档都读得下去,
    一个不相干的服务(`--api` 指错、反代插了一页)就替我们发布了结论,包括「确定没有」。
    判不准一律归 `ApiDown`(那一档会去问事实、如实停在 `unknown`),不在各调用点补兜底。

    `ok=False` 给 `/api/pipeline/status` 用:那条路的回包是管道状态本体,没有 `ok` 键。
    """
    bad = ''
    if not isinstance(data, dict):
        bad = '不是一个对象'
    elif ok and data.get('ok') is not True:
        bad = '没有 ok=true'
    else:
        for key, kind in need:
            if not _typed(data.get(key), kind):
                bad = f'{key} 这个键缺了、或者类型不对'
                break
        else:
            for key, kind in maybe:
                if key in data and not _typed(data[key], kind):
                    bad = f'{key} 这个键的类型不对'
                    break
    if bad:
        raise ApiDown(f'{why}回的不像这个服务的回答({bad}):'
                      + repr(data)[:200].replace('\n', ' '))
    return data


def bad_api(api: str) -> str:
    """`--api` 给的不是一个打得通的地址时,那句话(没问题就空串)。

    在参数层拦掉,不等到发请求:这些毛病在 `_request` 的归一化之前就会抛,而且是参数错
    (调用方退出 2、一个请求都不发),不是「投出去了而结果未知」。

    只看这几件事:整串能编码成 URI(请求行是 ASCII;不替用户编码 —— 编码前后在反代后面
    可能是两条路由)、协议是 http(s)、有主机名、端口是数字、没有查询串和锚点(`_request`
    是 `base + path`,带着它们拼出来的是另一条路径;路径前缀照旧支持)。不判它通不通:
    服务没起归 `ApiDown`。
    """
    # `urlsplit` 自己也会抛(非法 IPv6 写法),和取端口那一步一起包起来:
    # 打错的地址只有「一句话」这一个出口。
    try:
        api.encode('ascii')
    except UnicodeEncodeError:
        return ('--api 里有没编码的非 ASCII 字符（请求行只能是 ASCII），'
                f'先按百分号编码写出来:{api!r}')
    try:
        parts = urllib.parse.urlsplit(api)
        host, scheme = parts.hostname, parts.scheme
        _ = parts.port                     # 端口不是数字时这一步才抛
    except ValueError as e:
        return f'--api 不是一个能打的地址({e}):{api!r}'
    if scheme not in ('http', 'https') or not host:
        return ('--api 要写成 http://主机:端口 这种形式(协议名不能省)，'
                f'收到 {api!r}')
    if parts.query or parts.fragment:
        return ('--api 不能带查询串或锚点(接口路径会拼在它后面，拼出来就不是'
                f'我们要打的那一条了):{api!r}')
    return ''


def normalize_api(api: str) -> str:
    """`--api` 收到的那一串 → 真正会被请求的那个地址。协议名小写、去掉尾斜杠。

    装配口径只有一份:`_request` 和 `--parse-only` 都用它。协议名要小写是因为 `kb.sh`
    那道 `case http://*|https://*` 大小写敏感,回传原串(`HTTP://…`)会让它误当成本机
    服务、多起一份守护进程。
    """
    parts = urllib.parse.urlsplit(api)
    # 查询串和锚点不带进来(`base + path` 会拼成另一条路径):`bad_api` 已经拦过,
    # 这里给绕过参数校验的调用方再落实一次。
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), parts.netloc, parts.path.rstrip('/'), '', ''))


def post_grab(api: str, url: str, refetch: bool, *,
              timeout: float = GRAB_HTTP_SECONDS) -> dict:
    """投一条:在就查重/恢复,不在就抓一篇新的 —— `/api/grab` 的公开契约。

    「只恢复、不许创建」不在这里加字段,它是 `post_restore` 那条独立路径。
    """
    return _checked(_request(api, '/api/grab', timeout=timeout,
                             payload={'url': url, 'refetch': bool(refetch)}),
                    '收录', _GRAB_NEED, _GRAB_MAYBE)


def post_restore(api: str, url: str, *, timeout: float = GRAB_HTTP_SECONDS) -> dict:
    """求服务端「只把这一条欠的那一步补上」—— `POST /api/grab/restore`。
    独立路径而不是 `/api/grab` 上的一个字段,理由见 `grab_cli.renew`。"""
    return _checked(_request(api, '/api/grab/restore', timeout=timeout,
                             payload={'url': url}), '恢复', _GRAB_NEED, _GRAB_MAYBE)


def get_state(api: str, url: str, *, timeout: float = READ_HTTP_SECONDS) -> dict:
    """库里那一篇此刻的样子。`known` 是「在不在」的唯一依据,缺了不许当成「不在」
    (照那个结论重投会原地再抓一遍),归 `ApiDown`。
    """
    return _checked(
        _request(api, '/api/grab/state?url=' + urllib.parse.quote(url, safe=''),
                 timeout=timeout), '查状态', _STATE_NEED, _STATE_MAYBE)


def pipeline_idle(api: str, *, timeout: float = READ_HTTP_SECONDS) -> bool | None:
    """管道此刻空着吗。`None` = 问不出来(那时**不许**当成空着去起一轮)。

    `source=false`:来源探测冷缓存时要几十秒,而「在不在跑」一读内存就有。它也吃等待预算。
    """
    try:
        # `running` 缺了不许当成「空着」(`not None` 是真,会让我们去起一轮同步)。
        return not _checked(_request(api, '/api/pipeline/status?source=false',
                                     timeout=timeout),
                            '查管道', _RUN_NEED, ok=False)['running']
    except RuntimeError:
        return None
