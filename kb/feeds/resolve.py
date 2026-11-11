# -*- coding: utf-8 -*-
"""「这个域名住在哪」—— 可选地改问一台可信的 DoH 解析器,而不是本机那一台。

本机解析可以是假的,而症状会伪装成对方的问题。动这一族代码之前先读
`docs/decisions/dns-egress.md`。

- 它只换「地址从哪来」这一步:`fetching.public_addresses` 后面的公网过滤、去重、钉数字 IP +
  `Host` + SNI 都不变。默认关(端点为空,走 `socket.getaddrinfo`)。端点、预算、代理一律问
  `kb.feeds.egress`,这里不许自己读环境变量。
- 不是 DNS 名字的东西不许送进来问(规范化在 `fetching` 里一次做完,两条路共用);
  不做「哪些域名走 DoH」的名单(会静默过期)。
- 问端点这一跳刻意不过 `public_addresses`:用主机名 + 和抓取同一份出口配置让代理去解析。
  端点是用户写死的常量;**订阅 URL 本身绝不许绕过 `public_addresses`。**
  已知限制:没有代理时端点域名仍走本机解析。
- 答案当不可信输入解析:`Status` 只认 0 和 3;只取 type 1/28,CNAME 忽略;每条 `data` 必过
  `ipaddress.ip_address`;响应体有大小闸。
- **「答得不对」绝不许说成「确定没有」**:答得不对、或者一个地址都没有而又有一个族没问到,
  抛 `Unavailable`(我们这一侧的事);拿到明确答案、确实没有地址记录才是 `Unknown`(对方明确
  答了)。只有 CNAME 没有 A/AAAA 是正常答案。面板文案由 `fetching` 给,这里只给类型和原因。
- 缓存按域名(重定向换了域名就是另一个键);失败不进缓存;锁不包 HTTP 等待;缓存的是
  `keep` 留下来的那些,不是端点给的原样(否则被 SSRF 拒掉的答案会把这个域名钉死到过期)。
- 预算由调用方给(`seconds`),不自带一份。
"""
from __future__ import annotations

import ipaddress
import threading
import time
from typing import Callable, Iterable

import httpx

from kb.feeds import egress

#: 响应体上限。DNS JSON 正常是几百字节;给够余量,又不让异常端点撑爆内存。
MAX_BYTES = 256 * 1024
#: 缓存按答案自己的 TTL 过期,夹在这两条线之间(对方给的极端值不照抄)。
TTL_MIN, TTL_MAX = 60.0, 600.0
_A, _AAAA = 1, 28

_cache: dict[tuple[str, str], tuple[float, tuple[str, ...]]] = {}
_lock = threading.Lock()


class Unavailable(Exception):
    """**我们这一侧没出口,或者对方答得不对**:连不上、超时、代理没配、SERVFAIL、
    不是 DNS JSON、地址记录解析不动、预算没跑完。一律**不许**当成「这个域名不存在」。"""


class Unknown(Exception):
    """**对方明确答了**:这个域名没有地址记录(NXDOMAIN,或两个族都只有 CNAME)。"""


def forget() -> None:
    """清缓存。给测试,也给「换了端点想立刻生效」留一个出口。"""
    with _lock:
        _cache.clear()


#: 面板上那几颗一键填入的端点。只许放认 `_read` 发的这一种请求的:`?name=&type=` 查询串 +
#: `accept: application/dns-json`(JSON API)。DoH 的另一种协议 RFC8484 wireformat
#: (`?dns=`)走同一个 `/dns-query` 路径、这一层不会说 —— 「看着像个 DoH 地址」不是判据。
#: 名单待在这儿、不在前端(协议归这一份管),页面通过 `egress.view()['presets']` 拿。
JSON_API_PRESETS = (
    {'name': 'Cloudflare', 'url': 'https://cloudflare-dns.com/dns-query'},
    {'name': 'Google', 'url': 'https://dns.google/resolve'},
    {'name': '关掉', 'url': ''},
)


def _read(client: httpx.Client, url: str, host: str, rtype: int):
    """发一次请求并读回响应体,**读到上限就停**。"""
    with client.stream('GET', url, params={'name': host, 'type': rtype},
                       headers={'accept': 'application/dns-json'}) as response:
        if 300 <= response.status_code < 400:
            # 端点写成 http:// 时常见。单独说一句 —— 「我们没出口」指不到该改什么。
            raise Unavailable(f'HTTP {response.status_code}:端点要写成 https 的直连地址')
        if response.status_code != 200:
            raise Unavailable(f'HTTP {response.status_code}')
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > MAX_BYTES:
                raise Unavailable(f'响应超过 {MAX_BYTES} 字节')
            chunks.append(chunk)
    return b''.join(chunks)


def _ask(url: str, host: str, rtype: int, seconds: float) -> tuple[list[str], list[float]]:
    """问一次(一种记录类型),返回 `(地址串, 各条 TTL)`。答不上一律抛 `Unavailable`。"""
    import json
    try:
        with httpx.Client(follow_redirects=False, timeout=seconds,
                          **egress.client_kwargs()) as client:
            raw = _read(client, url, host, rtype)
        answer = json.loads(raw)
    except Unavailable:
        raise
    except Exception as exc:  # 连不上、超时、不是 JSON —— 一律「没答上」,不是「没有这个域名」
        raise Unavailable(str(exc) or type(exc).__name__) from None
    if not isinstance(answer, dict):
        raise Unavailable('响应不是 DNS JSON')
    status = answer.get('Status')
    if status == 3:  # NXDOMAIN:对方明确说没有这个名字
        return [], []
    if status != 0:  # SERVFAIL / REFUSED 这些说的是解析器自己的事
        raise Unavailable(f'DNS Status {status}')
    records = answer.get('Answer')
    if records is None:
        # 只有「这一栏根本没出现」才是合法的空答案。不许写成 `or []`:那样 `{}`、`""`、`0`
        # 这些出现了但不是列表的值会被当成空,绕过下面那道判断。
        records = []
    if not isinstance(records, list):
        # 「答案栏目不是个列表」是答得不对,不是「这个域名没有地址」。
        raise Unavailable('Answer 不是记录列表')
    found: list[str] = []
    ttls: list[float] = []
    address_records = 0
    for record in records:
        if not isinstance(record, dict):
            # 列表里混着不是记录的东西同样是答得不对:跳过它等于替端点断言「这里没有地址」。
            raise Unavailable('Answer 里混着不是记录的东西')
        rtype = record.get('type')
        if not isinstance(rtype, int) or isinstance(rtype, bool):
            # type 认不出来也是答得不对,不能写成 `continue`(那是把「不知道是什么」说成
            # 「不是地址」)。bool 要单独挡掉:`True == 1`、`1.0 == 1`,写成
            # `rtype not in (_A, _AAAA)` 的话 `type: true` 会被当成 A 记录用。
            raise Unavailable(f'Answer 记录的 type 不是整数:{rtype!r}')
        if rtype not in (_A, _AAAA):
            continue  # CNAME(5)、SOA 等一律忽略,不许当地址
        address_records += 1
        try:
            address = ipaddress.ip_address(str(record.get('data', '')).strip())
        except ValueError:
            continue  # 畸形的那一条跳过,不带掉整轮
        found.append(str(address))
        ttl = record.get('TTL')
        if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > 0:
            ttls.append(float(ttl))
    if address_records and not found:
        # 有地址记录、但每条 data 都解析不动 = 答得不对。和「只有 CNAME」分开:
        # 那种 address_records 本来就是 0,照旧返回空集交给另一个族。
        raise Unavailable('地址记录都解析不动')
    return found, ttls


def addresses(host: str, *, seconds: float,
              keep: Callable[[Iterable[str]], list[str]]) -> list[str]:
    """这个域名**留得下来**的地址(`keep` 就是调用方那道判据,见模块 docstring)。"""
    url = egress.endpoint()
    key = (url, host)
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
    if hit is not None and hit[0] > now:
        return list(hit[1])
    stop = now + max(0.0, seconds)
    single = egress.seconds()
    found: list[str] = []
    ttls: list[float] = []
    why: list[str] = []
    answered = 0
    # A 在前:`request` 是按顺序试、连不上才换下一个,而 IPv4 的可用面更大。
    for rtype in (_A, _AAAA):
        budget = stop - time.monotonic()
        if budget <= 0:
            why.append('预算用尽')
            continue
        try:
            got, ttl = _ask(url, host, rtype, min(single, budget))
        except Unavailable as exc:
            # 原因留着带回去:HTTP 400、301、响应超限、超时要改的东西完全不同,
            # 面板上不能只剩同一句「解析服务不可用」。
            why.append(str(exc))
            continue
        answered += 1
        found += got
        ttls += ttl
    if not found:
        # 拿到地址了就用,哪怕只问到一个族(另一族连不上是常事)。
        # 一个地址都没有时,两个族都拿到明确答案才有资格说「这个域名没有地址」:
        # 没问到的那一半可能正好有。
        if answered < 2:
            raise Unavailable('；'.join(why) or '端点一个族都没答上')
        raise Unknown('解析器说这个域名没有地址')
    kept = keep(found)
    if kept:
        ttl = min(ttls) if ttls else TTL_MIN
        with _lock:
            _cache[key] = (time.monotonic() + min(max(ttl, TTL_MIN), TTL_MAX), tuple(kept))
    return kept
