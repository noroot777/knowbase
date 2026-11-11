# -*- coding: utf-8 -*-
"""最小 CDP 客户端:协议层 + 「自己起一个独立 profile 的 Chrome」这条传输。

拿到一个浏览器有两条路,这里是其中一条;另一条是直连用户日常那个浏览器
(`kb/feeds/cdp_attach.py`,CDP over WebSocket)。选哪条是一个设置(`x_channels` 的
`browser` / `attach` 两档):

| | 独立 profile(这里) | 直连日常浏览器(`cdp_attach`) |
|---|---|---|
| 登录态 | 要在这个 profile 里单独登录一次 | 用户浏览器里现成的那一份 |
| 可用性 | 随时能起,不依赖用户在不在 | 只在那个浏览器开着、且开了调试开关时 |
| 传输 | pipe(fork 时继承的 fd 3/4) | WebSocket(本机 loopback) |
| 暴露面 | 除了起它的进程谁也连不上 | 调试开关开着时本机进程都连得上 |

用管道而不是调试端口:浏览器是我们自己 fork 的,管道就在手里,不必多开一个入口。
不引入 playwright:CDP over pipe 就是「JSON + `\\0` 分隔」,而登录态在用户本机 Chrome 的
profile 里,换个内核反而不对。

fd 重映射绕 `/bin/sh`:Chrome 把管道写死成「读 3 / 写 4」,而 `preexec_fn` 里 dup2 到 3
不成立(exec 时 fd 3 是空的)。所以父进程先把两端复制到空闲高位 fd、`pass_fds` 带过去,
再由 shell 的 `exec 3<&N 4>&M` 落到位。高位编号用 `fcntl.F_DUPFD` 现取、不写死:写死的
编号可能 dup2 到本进程别的 fd 头上,静默关掉别人的连接。
"""

from __future__ import annotations

import json
import os
import select
import shutil
import sqlite3
import stat
import subprocess
import time
from urllib.parse import quote

# 这条通道整条是 POSIX 专有的(fd 重映射借 `/bin/sh`,收包靠对管道 `select`)。这里只保证
# 模块 import 得动(它在 `kb.server` 的 import 链上),真正的拦在 `Chrome.__enter__` 第一句;
# 包 try 和那句显式报错两半缺一不可。
# 要的是 `fcntl.F_DUPFD` 不是文件锁,别顺手改成 `kb.filelock`。
try:
    import fcntl
except ImportError:                      # pragma: no cover - Windows
    fcntl = None                         # type: ignore[assignment]

# 写超时两条传输共用一个值(在 `ws_client`):「几 KB 写不进去就是对端卡住了」跟传输无关。
from kb.feeds.ws_client import WRITE_TIMEOUT

# F_DUPFD 的下界:躲开标准流和 Chrome 自己要用的 3/4。
_FD_FLOOR = 10
# Chrome 在 macOS 上的默认位置。装在别处时由设置里的 chrome_path 覆盖。
CHROME_CANDIDATES = (
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Chromium.app/Contents/MacOS/Chromium',
    '/usr/bin/google-chrome',
    '/usr/bin/chromium',
)
# 一次 CDP 调用的上限。整轮抓取另有自己的预算(见 x_browser),这里只是「别永久阻塞」的
# 兜底:读永远带超时,把「挂住」变成「报错重试」。
CALL_TIMEOUT = 45.0


class CdpError(RuntimeError):
    """浏览器侧的失败。message 是成品文案,直接给用户看。"""


class CdpTransportError(CdpError):
    """The shared transport cannot safely send or receive another command."""


class CdpResponseTimeout(CdpError):
    """The command response timed out without a protocol or transport failure."""


class XBudgetExceeded(CdpError):
    """An explicit X collection deadline, not evidence of a broken page."""


def find_chrome(explicit: str = '') -> str:
    """定位 Chrome 可执行文件。找不到时的文案要能指到下一步。"""
    if explicit:
        if not os.access(explicit, os.X_OK):
            raise CdpError(f'指定的 Chrome 路径不可执行:{explicit}')
        return explicit
    for path in CHROME_CANDIDATES:
        if os.access(path, os.X_OK):
            return path
    found = shutil.which('google-chrome') or shutil.which('chromium')
    if found:
        return found
    raise CdpError('没找到 Chrome。请安装 Google Chrome,'
                   '或在浏览器通道设置里填写它的完整路径')


class Session:
    """CDP 协议层 + 页面语义。传输由子类给:`_post` 发一条、`_take` 收一条。

    抽象点落在「一条 JSON 消息」上而不是字节上:两条传输的分帧不同,CDP 这一层只认消息。
    """

    #: 开页面时要不要 `background: true`。直连用户日常浏览器那条必须要,否则新标签页抢前台。
    _BACKGROUND = False
    #: 要不要再加 `hidden: true`(在用户自己的浏览器里干活的那条要):隐藏标签页不进
    #: 标签栏,生命周期跟着这条连接。协议规定它只能和 `background: true` 同时给。
    _HIDDEN = False

    def __init__(self) -> None:
        self._seq, self._sid, self._target = 0, '', ''
        self._event_observers = []
        self._call_observers = []

    def observe_events(self, observer, *, after_call=None) -> None:
        self._event_observers.append(observer)
        if after_call is not None:
            self._call_observers.append(after_call)

    # ── 传输(子类实现)──────────────────────────────────────────────────────

    def _post(self, msg: dict, deadline: float) -> None:
        """把一条消息发出去,**不许超过 deadline**(见 `call` 那条注释)。"""
        raise NotImplementedError

    def _take(self, deadline: float) -> dict:
        raise NotImplementedError

    # ── 协议 ────────────────────────────────────────────────────────────────

    def _send(self, method: str, params: dict | None = None, sid: str = '',
              deadline: float = 0.0) -> int:
        self._seq += 1
        msg = {'id': self._seq, 'method': method, 'params': params or {}}
        if sid:
            msg['sessionId'] = sid
        self._post(msg, deadline or time.monotonic() + CALL_TIMEOUT)
        return self._seq

    def call(self, method: str, params: dict | None = None, sid: str = '',
             timeout: float = CALL_TIMEOUT) -> dict:
        """发一条命令,等它自己那条回复。期间的事件交给已登记的观察者,其余丢掉。

        deadline 要在发出去之前就算出来,发送也受它约束(`_post` 收 deadline):否则对端
        卡住不读时一条命令会停在写上无限等,预算和「停止」都轮不到执行。
        """
        deadline = time.monotonic() + timeout
        budget_limited = False
        if method not in {'Browser.close', 'Target.closeTarget'} and (bound := getattr(self, '_x_deadline', None)):
            budget_limited = bound <= deadline
            deadline = min(deadline, bound)
            if deadline <= time.monotonic():
                raise XBudgetExceeded('X 本阶段时间预算用完,留待下轮')
        try:
            want = self._send(method, params, sid, deadline)
            while True:
                msg = self._take(deadline)
                if msg.get('method'):
                    for observer in self._event_observers:
                        observer(msg)
                if msg.get('id') != want:
                    continue
                if 'error' in msg:
                    raise CdpError(f"{method} 失败:{msg['error'].get('message', '')}")
                return msg.get('result', {})
        except CdpResponseTimeout as error:
            if budget_limited:
                raise XBudgetExceeded(str(error)) from error
            raise
        finally:
            for observer in self._call_observers:
                observer(method)

    # ── 页面 ────────────────────────────────────────────────────────────────

    def _adopt(self, target: str) -> None:
        """登记一个刚被创建出来的标签页。要记所有权的子类重写它。

        必须在 `Target.createTarget` 刚回来那一刻就调,不能等整个 `open_page` 返回:后面
        任何一步失败时页面已经在浏览器里了,而退出清理只认登记过的。
        """

    def open_page(self, url: str = 'about:blank') -> str:
        params: dict = {'url': url}
        if self._BACKGROUND:
            params['background'] = True
            if self._HIDDEN:
                params['hidden'] = True
        self._target = self._create(params)
        self._adopt(self._target)          # 先认下所有权,再做后面的初始化
        self._sid = self.call('Target.attachToTarget',
                              {'targetId': self._target, 'flatten': True})['sessionId']
        self.call('Page.enable', {}, self._sid)
        return self._sid

    def _create(self, params: dict) -> str:
        """建那张标签页。`hidden` 不被认(老 Chrome 判成参数错误)时退到「后台标签页」,
        只退这一档:绝不退到前台,宁可整件事失败。
        """
        try:
            return self.call('Target.createTarget', params)['targetId']
        except CdpError:
            if 'hidden' not in params:
                raise
            return self.call('Target.createTarget',
                             {k: v for k, v in params.items()
                              if k != 'hidden'})['targetId']

    def goto(self, url: str) -> dict:
        """导航,并把 `Page.navigate` 的回包原样交回去,不在这里抛。

        失败的回包带 `errorText`(如 `net::ERR_ABORTED`)而页面停在原处。时间线那两处调用
        不看它,随后各自按 `_STATE_JS` 判页面状态 —— 在这里抛会把那几句各自的话换成一句
        笼统的导航失败。长文那条路把它当早一道提示,承重的是落地之后的身份核对
        (见 `x_article.browser_fetch`)。
        """
        return self.call('Page.navigate', {'url': url}, self._sid)

    def eval(self, expression: str, timeout: float = CALL_TIMEOUT):
        """求值并按值取回。JS 抛错翻成 CdpError,不把失败留成一个 None。"""
        result = self.call('Runtime.evaluate', {
            'expression': expression, 'returnByValue': True,
            'awaitPromise': True}, self._sid, timeout=timeout)
        if result.get('exceptionDetails'):
            text = result['exceptionDetails'].get('text', '页面脚本出错')
            raise CdpError(f'页面求值失败:{text}')
        return result.get('result', {}).get('value')


class Chrome(Session):
    """一个我们自己起的 Chrome + 一个页面会话。退出时一定收尾。"""

    def __init__(self, profile: str, *, headless: bool = True, chrome_path: str = '',
                 window: str = '1280,2000'):
        super().__init__()
        self.profile, self.headless = profile, headless
        self.chrome_path, self.window = chrome_path, window
        self.proc: subprocess.Popen | None = None
        self._buf = b''
        self._r = self._w = -1
        #: 收尾时那次「好好关一次」成了没有。`None` = 还没收尾。只是事实报告,不是异常:
        #: 被 kill 的那一次 profile 可能没存盘,调用方(`x_login_import.install`)要知道。
        self.closed_cleanly: bool | None = None

    # ── 生命周期 ────────────────────────────────────────────────────────────

    def __enter__(self) -> 'Chrome':
        # 在这儿拦,而不是让它在 `fcntl = None` 上抛 AttributeError:那会被上层当成
        # 「浏览器挂了」一路重试。CdpError 的 message 直接给用户看。
        if fcntl is None:
            raise CdpError('X 的浏览器通道只能在 macOS / Linux 上跑(它要把管道搬到 '
                           'Chrome 写死的 fd 3/4,Windows 没有这套机制)。'
                           '在 Windows 上请用 RSS / 导入登录态那两条通道。')
        binary = find_chrome(self.chrome_path)
        os.makedirs(self.profile, exist_ok=True)
        # pr/pw 是我们这头;cr(chrome 读)/cw(chrome 写)要落到子进程的 fd 3/4。
        pr, cw = os.pipe()
        cr, pw = os.pipe()
        hi_r = hi_w = -1
        try:
            hi_r = fcntl.fcntl(cr, fcntl.F_DUPFD, _FD_FLOOR)
            hi_w = fcntl.fcntl(cw, fcntl.F_DUPFD, _FD_FLOOR)
            args = [binary, '--remote-debugging-pipe', f'--user-data-dir={self.profile}',
                    '--no-first-run', '--no-default-browser-check', '--disable-gpu',
                    f'--window-size={self.window}']
            if self.headless:
                args.append('--headless=new')
            # 搬到 3/4 之后立刻关掉高位那两个:否则 Chrome fork 的子进程也继承着多余的
            # 写端,我们这头的 EOF 就不由浏览器主进程的存活决定了。
            script = (f'exec 3<&{hi_r} 4>&{hi_w} {hi_r}<&- {hi_w}>&-; exec "$@"')
            self.proc = subprocess.Popen(
                ['/bin/sh', '-c', script, 'sh', *args], pass_fds=(hi_r, hi_w),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
        except BaseException:
            for fd in (pr, pw):
                os.close(fd)
            raise
        finally:
            for fd in (cr, cw, hi_r, hi_w):
                if fd >= 0:
                    os.close(fd)
        self._r, self._w = pr, pw
        self._nonblocking_write()
        try:
            self.call('Browser.getVersion', timeout=30)
        except (CdpError, EOFError, OSError) as e:
            self.__exit__(None, None, None)
            raise CdpError(_launch_hint(self.profile, e)) from None
        return self

    def __exit__(self, *_exc) -> None:
        """收尾一定做完:关浏览器这一步怎么失败都不许把后面那几步(关 fd、`proc` 复位)
        跳过 —— 否则留下一个攥着 profile `SingletonLock` 的无头浏览器,这条通道从此起不来,
        而用户没有窗口可关。`__enter__` 起不来时兜底走的也是这条路。
        """
        try:
            self._shutdown()
        finally:
            for fd in (self._r, self._w):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            self._r = self._w = -1
            self._buf = b''
            self.proc = None

    def _shutdown(self) -> None:
        """先 `Browser.close`(让浏览器把 profile 存盘,登录态在里面),不行就 kill。
        两步都有界,都不往外抛:抛出去的代价是 fd 不关、`proc` 不复位(见 `__exit__`)。
        """
        proc = self.proc
        if proc is None:
            return
        if proc.poll() is not None:
            # 它自己先走了:不算「好好关了一次」,profile 可能没存盘。
            self.closed_cleanly = False
            return
        try:
            self._send('Browser.close', deadline=time.monotonic() + 5)
            proc.wait(timeout=10)
            self.closed_cleanly = True
            return
        except (CdpError, EOFError, OSError, subprocess.TimeoutExpired):
            pass
        self.closed_cleanly = False
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass

    # ── 传输 ────────────────────────────────────────────────────────────────

    def _nonblocking_write(self) -> None:
        """我们那个写端一律非阻塞(理由同 `ws_client.WebSocket.__init__`):阻塞的 `write`
        对大于剩余空间的载荷会一直等到写完,`_post` 的 deadline 只有在非阻塞下才成立。
        只动我们这一端,Chrome 那一头的阻塞语义不变。
        """
        os.set_blocking(self._w, False)

    def _post(self, msg: dict, deadline: float) -> None:
        """写也带 deadline(口径同 `ws_client._write`):Chrome 卡住不读时管道缓冲一满,
        `os.write` 就会停住。
        """
        view = memoryview(json.dumps(msg).encode('utf-8') + b'\0')
        limit = min(deadline, time.monotonic() + WRITE_TIMEOUT)
        while view:
            left = limit - time.monotonic()
            if left <= 0 or not select.select([], [self._w], [], left)[1]:
                raise CdpTransportError('浏览器没有在预期时间内收下命令')
            try:
                sent = os.write(self._w, view)
            except BlockingIOError:
                continue                  # select 说可写、内核又改主意了
            except OSError as e:
                raise CdpTransportError(f'写浏览器连接出错:{e}') from None
            view = view[sent:]

    def _take(self, deadline: float) -> dict:
        while b'\0' not in self._buf:
            left = deadline - time.monotonic()
            if left <= 0:
                raise CdpResponseTimeout('浏览器没有在预期时间内响应')
            if not select.select([self._r], [], [], left)[0]:
                continue
            chunk = os.read(self._r, 1 << 16)
            if not chunk:
                raise EOFError('浏览器已退出')
            self._buf += chunk
        raw, self._buf = self._buf.split(b'\0', 1)
        return json.loads(raw)


def has_login_footprint(profile: str) -> bool:
    """Whether this standalone profile has the local footprint used by readiness."""
    return os.path.exists(os.path.join(profile, 'Default', 'Cookies'))


#: 独立 profile 里 cookie 主库的两种布局(新版 Chromium 挪进了 `Network/`)。
_COOKIE_STORES = (('Default', 'Network', 'Cookies'), ('Default', 'Cookies'))
_X_SESSION = ("SELECT 1 FROM cookies WHERE name='auth_token' AND (host_key IN ('x.com','.x.com','twitter.com',"
              "'.twitter.com') OR host_key LIKE '%.x.com' OR host_key LIKE '%.twitter.com') LIMIT 1")


def has_x_session(profile) -> bool | None:
    """这个 profile 里登录成功过 X 没有:cookie 库里有没有 X 的会话 cookie(`auth_token`)。

    不能拿 `has_login_footprint` 当证据:Chrome 起过一次就会建出那个文件,里面可以一条
    cookie 都没有。只读名字和域名两列,不碰加密的值。

    返回 True / False / None。False 只在每一份候选库都「确认不存在」或「读到一致快照、
    里面没有」时给,别的一律 None(拿不准;迁移层会把 False 永久存成不登录):
    - 存不存在用 `os.stat` 问,只有 `FileNotFoundError` / `NotADirectoryError` 算不存在。
      不用 `os.path.isfile`(它把 `PermissionError` 也答成 False);在、但不是普通文件的,
      也算拿不准。
    - 不用 `immutable=1`(会读到写入方还没提交的内容)。照常取共享锁读一份一致快照;
      写入方正持着锁就等一小会儿,还忙就是 None。
    """
    unsure = False
    for parts in _COOKIE_STORES:
        path = os.path.join(str(profile), *parts)
        try:
            if not stat.S_ISREG(os.stat(path).st_mode):
                unsure = True
                continue
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            unsure = True
            continue
        try:
            conn = sqlite3.connect(f'file:{quote(os.path.abspath(path))}?mode=ro', uri=True, timeout=0.5)
            try:
                if conn.execute(_X_SESSION).fetchone():
                    return True
            finally:
                conn.close()
        except sqlite3.Error:
            unsure = True
    return None if unsure else False


def profile_busy(profile: str) -> bool:
    """这个 profile 目录此刻是不是真的被一个活着的浏览器占着。

    判据不是「`SingletonLock` 在不在」:Chrome 崩了或被 kill 时链接留在原处(内容是
    `<主机名>-<pid>`),只看文件会在没有窗口可关时把「检查连接」「打开登录窗口」堵死。
    规则只有一句:链接指着一个活着的 pid 才叫占着;别的形态(没有文件、不是链接、
    内容看不懂)一律不是占用的证据 —— 不设「看不懂就当占着」的特例。
    """
    try:
        target = os.readlink(os.path.join(profile, 'SingletonLock'))
    except OSError:
        return False                       # 没有这个锁,或者它压根不是个链接
    pid = target.rpartition('-')[2]
    return pid.isdigit() and _alive(int(pid))


def _reap(pid: int) -> None:
    """收尸:它要是我们的子进程、而且已经死了,把它从进程表里摘掉。

    不收尸的话 `_alive` 会把僵尸说成活着(`os.kill(pid, 0)` 对僵尸照样成功),而留着
    `SingletonLock` 的僵尸会让 `profile_busy` 永远答「被占着」。不是我们的子进程时
    `waitpid` 抛 `ChildProcessError`,吞掉即可。
    调用方不许把收尸挡在身份核对后面:僵尸的 `ps` 身份读不出来。
    """
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                        # 在,只是不归我们这个用户管
    return True


def _launch_hint(profile: str, err: Exception) -> str:
    """起不来的原因里,只有一种是用户当场能处置的:profile 正被别的窗口占着。"""
    if profile_busy(profile):
        return ('浏览器 profile 正被另一个窗口占用。请关掉之前打开的登录窗口再试'
                f'(目录:{profile})')
    return f'浏览器启动失败:{err}'
