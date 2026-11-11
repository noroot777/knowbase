# -*- coding: utf-8 -*-
"""把日常浏览器里的 X 登录态搬进独立 profile —— 一次点击,之后无人值守。

硬约束见 `docs/decisions/x-channels.md` 第一节,改这块之前先读。

- **只搬 x.com 的 cookie**(`SCOPE`),扩域必须由用户点名;不拷 profile 目录,读的是活着的
  浏览器已经解密好的那一份。
- 两侧的读法写在两个函数里,不许互相借用:日常浏览器由浏览器卡范围(`read_scoped`),
  我们自己的 profile 整杯读(`read_all`)。
- 对外承诺的是「下次还在」,不是「当场能用」(`install`);账本永远不比 profile 旧
  (`_run_import`);`ledger()` 只回答「什么时候搬的」,不回答「还能不能用」。
"""

from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from kb import filelock
from kb import config
from kb.config import ScheduleUnreadable, read_config_file, write_config_file
from kb.feeds.x_cdp import CdpError
# 文案层(结论码 → 人话)在隔壁 `x_login_words`。
from kb.feeds.x_login_words import _detail, _VERDICT_TAIL

#: 允许搬的 cookie 域。**一个别的站点都不碰**(见模块注释),扩域要用户点名。
SCOPE = ('x.com',)
#: 交给 `Network.getCookies` 的 `urls` —— 射程的执行点。验证页那个地址必须在里面:
#: `getCookies` 按地址(含路径)筛,路径受限的条目(`ct0@/home`)在根 URL 下不出现。
#: 路径枚举不完,看不见的那部分由 `install` 收尾的重开真验兜住。
VERIFY_URL = 'https://x.com/home'
_SCOPE_URLS = ('https://x.com/', 'https://www.x.com/', VERIFY_URL)
#: 没有它们就等于没搬到登录态:`auth_token` 是会话本身(httpOnly),`ct0` 是配套的 CSRF 令牌,
#: 少了它页面会在第一次 XHR 上掉回登录页。
ESSENTIAL = ('auth_token', 'ct0')
#: 往目标 profile 写的时候交哪几个字段。白名单:`getCookies` 多给的字段不是合法的
#: `CookieParam`,带上会让整条命令失败;`partitionKey` 必须带(省掉会把分区 cookie 改写成
#: 非分区的)。这张表同时是核验的投影(`_PRINT_FIELDS` 由它派生)。
_PARAMS = ('name', 'value', 'domain', 'path', 'secure', 'httpOnly', 'sameSite',
           'partitionKey')
#: 什么时候搬的。**它只回答「什么时候」,不回答「还能不能用」**(见模块注释)。
def ledger() -> Path:
    return config.data_dir() / 'x-login-import.json'


_SHANGHAI = ZoneInfo('Asia/Shanghai')
#: 读 cookie 那一下的上限。一条命令,本机 loopback,慢只可能是浏览器卡住。
_READ_TIMEOUT = 30.0
#: 写 cookie 那一下的上限。一批几个到几十个,一条命令发完。
_WRITE_TIMEOUT = 60.0


def in_scope(domain: str) -> bool:
    """这个 cookie 域在射程里吗。子域算,同名后缀不算(`notx.com`、`x.com.evil.com` 都不算)。

    这是第二道:真正卡范围的是 `read_scoped` 交给浏览器的 `urls`,这里兜底。
    """
    host = (domain or '').lstrip('.').lower()
    return any(host == d or host.endswith('.' + d) for d in SCOPE)


def _param(cookie: dict) -> dict:
    """一条 `getCookies` 的结果 → 一条合法的 `CookieParam`。"""
    out = {k: cookie[k] for k in _PARAMS if k in cookie}
    # 会话 cookie 的 `expires` 是 -1,原样交回去 Chrome 会当场丢掉它;省掉这个字段才是会话语义。
    # 不许替它编一个未来的时刻:那是把会话 cookie 悄悄变成永久凭证。
    expires = cookie.get('expires')
    if isinstance(expires, (int, float)) and expires > 0:
        out['expires'] = expires
    return out


#: 指纹用的字段 = `_PARAMS` + 持久语义(`expires`、`session`),不许另手写一张清单:写进去
#: 却不核验的字段会让「没存上」静默判成「存上了」。身份、值、有效期、读写属性都决定这条
#: cookie 下一次还能不能用,而且经「写 → 关 → 重开读」原样往返。不混进 `size`、`priority`
#: 这类会被 Chrome 规范化的元数据(否则永远判「没存上」)。
_PRINT_FIELDS = (*_PARAMS, 'expires', 'session')
#: 没有这个字段时在指纹里占的位。不能用空串,也不能让 `str()` 去统一:`sameSite` 的合法取值里
#: 正好有一个叫 `None`,「没指定」和「显式 None」必须分开。cookie 属性里出不来这个控制字符。
_MISSING = '\x01'


def fingerprint(cookie: dict) -> str:
    """一条 cookie 的「哪一条 + 哪一代」指纹。**只活在内存里,绝不落盘。**

    「这一代凭证已经持久化」只能靠它核验:只比名字的话,盘上躺着的同名旧凭证会让一次什么都
    没存进去的重导入照旧放行。取摘要而不留值:万一被写进日志,漏出去的也只是摘要。
    """
    parts = [_MISSING if (v := cookie.get(k)) is None else str(v)
             for k in _PRINT_FIELDS]
    return hashlib.sha256('\x00'.join(parts).encode('utf-8')).hexdigest()[:32]


def read_scoped(session) -> list[dict]:
    """读用户日常那个浏览器的唯一一处。范围由浏览器卡,不由我们过滤。

    `session` 要已经开好一张页面(`open_page`):`Network.getCookies` 是页面域的命令,只有它收
    `urls`;browser 级的 `Storage.getCookies` 没有按域筛选的参数,一开口就是整杯,这一侧不许用。
    """
    got = session.call('Network.getCookies', {'urls': list(_SCOPE_URLS)},
                       session_id(session), timeout=_READ_TIMEOUT)
    # `in_scope` 是第二道:浏览器已经按 `urls` 筛过了,这里只拦「万一」。
    return [c for c in (got.get('cookies') or []) if in_scope(c.get('domain', ''))]


def read_all(page) -> list[dict]:
    """读我们自己那个 profile 的唯一一处:整杯读出来,再按射程筛。

    不用 `read_scoped`:按地址读看不见路径受限的条目(如 `ct0@/i/api`),而两次读同时漏掉的
    东西,集合相等证明不了它还在。**只许用在我们自己起的那个 profile 上**,日常浏览器那一侧
    别放宽(见 `read_scoped`);下面那道闸拦的是后台标签页(`_BACKGROUND`)和不是我们起的会话。
    """
    if getattr(page, '_BACKGROUND', False) or not getattr(page, 'profile', ''):
        raise CdpError('整杯读只许用在我们自己起的那个 profile 上')
    got = page.call('Storage.getCookies', {}, timeout=_READ_TIMEOUT)
    return [c for c in (got.get('cookies') or []) if in_scope(c.get('domain', ''))]


def session_id(session) -> str:
    """那张页面的 sessionId。`open_page` 把它存在 `_sid` 上。"""
    return getattr(session, '_sid', '') or ''


def read_from_daily_browser(*, endpoint=None, timeout: float = 0.0) -> list[dict]:
    """从用户日常那个浏览器里读出射程内的 cookie。

    只开一张隐藏的后台标签页(`about:blank`,不发网络请求),不碰用户已有的任何标签页。
    连接会让那个浏览器弹一次授权,所以这一步只许由用户点出来,不许挂在任何自动路径上。
    """
    from kb.feeds.cdp_attach import ATTACH_TIMEOUT, Attached
    with Attached(endpoint, timeout=timeout or ATTACH_TIMEOUT) as browser:
        browser.open_page('about:blank')
        return read_scoped(browser)


def install(cookies: list[dict], profile: str,
            chrome_path: str = '') -> tuple[str, dict]:
    """把这批 cookie 写进独立 profile,验一次,再重开一次确认它真落盘了。

    返回 (结论码, 最后那份状态)。`unsaved`(写进去了但下次启动时不在)、`relogin`(重开之后
    X 又判未登录)、`unconfirmed`(重开那一次没验成)是这一步自己的,只从 `ok` 来;其余沿用
    `verify_timeline` 的结论。

    - 写和当场验在同一个会话里:两件事必须说的是同一份 profile 状态。
    - 收尾怎么失败都不往外抛,所以判据不押在 `closed_cleanly` 上,而是重开比指纹(`fingerprint`)。
    - 比的是「验证结束那一刻浏览器里的状态」,不是交进去的输入:Chrome 会改写输入(有效期
      削到 400 天),站点在验证期间也会换发凭证。两次读都是整杯(`read_all`)。
    """
    from kb.feeds.x_browser import navigate, verify_timeline
    from kb.feeds.x_cdp import Chrome
    with Chrome(profile, headless=True, chrome_path=chrome_path) as page:
        # 先灌 cookie 再开页面:第一次导航就带着它们,随后那次验证读到的就是最终状态。
        page.call('Storage.setCookies',
                  {'cookies': [_param(c) for c in cookies]}, timeout=_WRITE_TIMEOUT)
        page.open_page('about:blank')
        navigate(page, VERIFY_URL)
        verdict, last = verify_timeline(page)
        # 快照读的是浏览器,不是我们的输入;整杯读,路径受限的条目也要进判据(见 `read_all`)。
        verified = read_all(page)
    # `with` 已经收尾:现在问的是磁盘上的那一份,外加「重开之后 X 还认不认」。
    seen = _reopened(profile, chrome_path)
    gap = _persistence_gap(verified, seen['disk'])
    if gap:
        last = dict(last, closed_cleanly=bool(page.closed_cleanly), **gap)
    # 验证本来就没过的话那才是主结论,不许改成 `unsaved`:「X 判未登录」和「没存上」的下一步
    # 不一样。保存差异照旧带在 `last` 里。
    if verdict != 'ok':
        return verdict, last
    if gap:
        return 'unsaved', last
    # 三道判据各管一边,都过了才算成功(这一处是整条流程的提交边界):
    # 快照那道管「将来还一样吗」(有效期、属性、同名多条 —— 重开那一刻真验看不出来);
    # 真验那道管「站点还认不认」(盘上指纹相等不等于 X 还认它);
    # 第三道(下面那个 `_settled`)管「被证明的那一份,是不是最后留下的那一份」。
    if (again := seen['verdict']) != 'ok':
        last = dict(last, again=again)
        # X 明确说未登录 = 当场能用那一份没完整留下;没验成(限流、首页没加载完)= 判不准:
        # 不许宣布成功,也不许说成「没存上」。
        return ('relogin' if again == 'login' else 'unconfirmed'), last
    # 第三道:重开那次导航自己就是写者(站点可以在那一下换发凭证,比如把 `ct0` 换成会话
    # cookie),换来的那一份才是下一次采集要用的。所以比「验完那一刻浏览器里的」对「这一次
    # 关掉之后盘上的」;读盘那次不许再导航(见 `_settled`)。
    if final := _persistence_gap(seen['live'], _settled(profile, chrome_path)):
        return 'unsaved', dict(last, final=True, closed_cleanly=seen['clean'], **final)
    return 'ok', last


def _persistence_gap(verified: list[dict], back: list[dict]) -> dict:
    """验证结束那一刻的关键凭证状态,重开之后还完整在不在。空 dict = 在。

    判据是两边集合相等:同名的每一条都要在(domain/path/分区任一不同就是另一条);盘上也
    不许多出验证时没有的同名条目(`setCookies` 不清旧路径上的,它们会不会被选中答不了)。

    四档缺法的下一步各不一样,所以分开记:
    - `vanished`:验证刚结束时浏览器里就没有它了(站点在那一刻把它删了)。
    - `absent`:盘上压根没有这个名字 —— 多半是会话 cookie,关掉浏览器就失效。
    - `stale`:盘上有同名的,但不是验证结束时那一份(旧值、旧有效期、属性变了,或者少了一条)。
    - `extra`:验证那一组都在,但盘上还多出同名的别的条目。
    """
    there = {str(c.get('name') or '') for c in back}
    vanished, absent, stale, extra = [], [], [], []
    for name in ESSENTIAL:
        mine = {fingerprint(c) for c in verified
                if str(c.get('name') or '') == name}
        disk = {fingerprint(c) for c in back
                if str(c.get('name') or '') == name}
        if not mine:
            vanished.append(name)
        elif mine - disk:                  # 差一条就算没存上
            (stale if name in there else absent).append(name)
        elif disk - mine:
            extra.append(name)
    if not (vanished or absent or stale or extra):
        return {}
    return {'vanished': vanished, 'absent': absent, 'stale': stale, 'extra': extra}


def _reopened(profile: str, chrome_path: str = '') -> dict:
    """重开这个 profile:先读盘、再真验一次、验完再读一次浏览器。

    返回 `{'disk': 盘上那一份, 'verdict': 验证结论码, 'live': 验完浏览器里那一份,
    'clean': 这次关闭成没成}`(cookie 是整条,判据比指纹)。读不出来 / 起不来返回一份空的
    (`verdict` 是空串),按「没留下」算。

    - 读盘必须在导航之前:导航那一下 X 会下新 cookie,读在它之后会把合法的换发判成 `stale`。
    - 真验一次:指纹相等不等于站点还认。验完再读一次(`live`):这次导航本身是个写者,
      下一次采集要用的是这一份,由 `install` 收尾那道 `_settled` 比完。
    """
    from kb.feeds.x_browser import navigate, verify_timeline
    from kb.feeds.x_cdp import Chrome
    out: dict = {'disk': [], 'verdict': '', 'live': [], 'clean': False}
    try:
        with Chrome(profile, headless=True, chrome_path=chrome_path) as page:
            page.open_page('about:blank')
            out['disk'] = read_all(page)       # 盘上那一份:还没被这次加载改过
            navigate(page, VERIFY_URL)
            out['verdict'], _last = verify_timeline(page)
            out['live'] = read_all(page)       # 这次加载之后:下一次采集要用的那一份
        out['clean'] = bool(page.closed_cleanly)
    except (CdpError, EOFError, OSError):
        return out
    return out


def _settled(profile: str, chrome_path: str = '') -> list[dict]:
    """最后一次开机:只读盘,一步都不导航。读不出来返回 `[]`(按「没留下」算)。

    不碰网络是判据的一部分:再导航一次就又多一个写者,同一个缺口只是被推到下一次关闭之后。
    """
    from kb.feeds.x_cdp import Chrome
    try:
        with Chrome(profile, headless=True, chrome_path=chrome_path) as page:
            page.open_page('about:blank')
            return read_all(page)
    except (CdpError, EOFError, OSError):
        return []


@contextmanager
def _installing(profile: str):
    """把「改 profile」和「记这一轮的结论」圈成一件事,同一时间只许一个。

    `profile_busy` 只是早一道:profile 的 OS 独占锁在 `install` 返回时就松了,而账还没落。
    拿不到锁不等。yield 空串 = 拿到了;非空 = 不能继续的原因(成品文案),「锁被别人占着」
    和「锁建不起来」要分开说。
    """
    path = Path(str(ledger()) + '.lock')
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        yield f'建不了导入锁文件({e})—— 看一下 {path.parent} 还写得进去吗'
        return
    try:
        try:
            filelock.flock(fd, filelock.LOCK_EX | filelock.LOCK_NB)
        except BlockingIOError:
            # 这一档才是真的「有人在跑」(`EWOULDBLOCK`/`EAGAIN`)。
            yield '另一次导入正在进行中 —— 等它结束再试'
            return
        except OSError as e:
            # 别的 `OSError`:不支持锁、I/O 错误、锁资源耗尽 —— 都不是并发。
            yield (f'拿不到导入锁({e})—— {path} 所在的文件系统'
                   f'可能不支持文件锁')
            return
        try:
            yield ''
        finally:
            # 收尾自己抛错不许盖掉业务结果:`finally` 里冒出来的异常会替换掉调用方那条
            # `return`。锁和 fd 进程退出时内核会收走,所以都试一次、失败咽下去。
            try:
                filelock.flock(fd, filelock.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _write_ledger(verdict: str, count: int, names: list[str]) -> str:
    """留痕。返回写失败的原因(成功是空串)。

    **只记名字,不记值**:cookie 值就是登录凭证本身,不许落进明文 JSON。
    """
    try:
        write_config_file(ledger(), {
            'at': datetime.now(_SHANGHAI).strftime('%Y-%m-%d %H:%M:%S'),
            'verdict': verdict, 'cookies': count, 'names': sorted(names)})
    except OSError as e:
        return f'导入记录没写进磁盘({e})'
    return ''


def state() -> dict:
    """那行字的原料。三档要分清,最后一档不许降级成第一档。

    - 从没导过(文件不在):`{'known': True, 'at': ''}`。
    - 导过:带上时刻、当场验成什么样、搬了几个。
    - 记录读不出来(权限、写坏、不是 JSON):`{'known': False, 'problem': ...}` ——
      读不出来的答案是「不知道」,不是「从没导过」。
    """
    try:
        data = read_config_file(ledger(), '登录态导入记录')
    except ScheduleUnreadable as e:
        return {'known': False, 'problem': str(e)}
    count = data.get('cookies')
    return {'known': True, 'at': str(data.get('at') or ''),
            'verdict': str(data.get('verdict') or ''),
            'cookies': count if isinstance(count, int) else 0}




def summary() -> str:
    """面板上那一行人话。空串 = 没什么可说的(从没导过)。

    文案在服务端拼:结论码是这一块自己的词汇表,前端不许照着它另写一张表。
    """
    got = state()
    if not got['known']:
        return got['problem']
    if not got['at']:
        return ''
    tail = _VERDICT_TAIL.get(got['verdict'], '')
    body = f"上次从日常浏览器导入：{got['at']}"
    if got['cookies']:
        body += f"，{got['cookies']} 个 cookie"
    return f'{body}（{tail}）' if tail else body


def import_login_state(profile: str, chrome_path: str = '') -> tuple[bool, str]:
    """整条流程:前置检查 → 读 → 登记 → 写 → 当场验 → 重开核验 → 落账。

    返回 (验成了没有, 成品文案),不抛:每一档失败都有自己该说的下一步。
    `True` 只代表「验证通过、而且确认落盘了」。
    """
    with _installing(profile) as blocked:
        if blocked:
            return False, blocked
        return _run_import(profile, chrome_path)


def _run_import(profile: str, chrome_path: str) -> tuple[bool, str]:
    """`import_login_state` 的本体,锁已经在手上。"""
    from kb.feeds import cdp_attach
    from kb.feeds.x_cdp import profile_busy
    # 两道前置检查:读得到吗(日常浏览器开着调试开关没有)、写得进吗(独立 profile 有没有被
    # 占着)。少一道都是跑到一半才失败,而那时用户已经点过授权弹窗了。
    if cdp_attach.discover() is None:
        if problem := cdp_attach.explicit_problem():
            return False, f'{problem}。{cdp_attach.ENDPOINT_HINT}'
        return False, ('没有发现开着远程调试的浏览器 —— 这一步要从它里面读登录态。'
                       + cdp_attach.ENABLE_HINT)
    if profile_busy(profile):
        return False, ('独立 profile 正被另一个窗口占着（登录窗口还开着？'
                       '或者正在同步）。关掉它、等这一轮同步结束再试')
    try:
        cookies = read_from_daily_browser()
    except CdpError as e:
        return False, str(e)
    except (EOFError, OSError) as e:
        return False, f'读登录态时浏览器会话中断：{e}'
    names = {str(c.get('name') or '') for c in cookies}
    if missing := [n for n in ESSENTIAL if n not in names]:
        # 拿到了东西却没有那几个关键的 → 一个字都不往 profile 里写:残缺的登录态会覆盖掉
        # 原来那份可能好着的,而 `readiness` 看到 Cookies 文件照旧报「登录过」。
        return False, (f'那个浏览器里没有 X 的登录态（{"、".join(missing)} 都没拿到）'
                       f'—— 先在它里面打开 x.com 登录一次，再回来导入')
    # 动 profile 之前先登记这一轮:中途抛异常时,账本不能还停在上一轮的结论上。
    if note := _write_ledger('writing', len(cookies), list(names)):
        # 登记不上就不动 profile:「账本不比 profile 旧」在磁盘坏掉时也要成立。
        return False, f'{note} —— 记录写不进去就不动 profile，先腾出磁盘空间再试'
    try:
        verdict, last = install(cookies, profile, chrome_path)
    except (CdpError, EOFError, OSError) as e:
        # profile 可能已经被改了一半(`setCookies` 抛异常不等于一个都没写进去):
        # 不许说「原样没动」,账本留在 `writing` 那一档。
        broke = '浏览器会话中断' if isinstance(e, (EOFError, OSError)) else '出错'
        return False, (f'写进独立 profile 时{broke}：{e}。'
                       f'这一轮没走完，profile 里那份登录态状态不确定，再导入一次')
    note = _write_ledger(verdict, len(cookies), list(names))
    return verdict == 'ok', _detail(verdict, len(cookies), last, note)
