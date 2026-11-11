# -*- coding: utf-8 -*-
"""X 登录窗口的生命周期:谁开的、此刻还在不在、什么时候关、关之前怎么认人。

只答一件事:那个有头登录窗口现在算谁的。判错的后果是向一个无关进程发 SIGKILL。
依赖方向只有一个:本模块 → `x_cdp`(用它的 `_alive` / `_reap`),那边不许反过来 import。

硬约束见 `docs/decisions/x-channels.md`。
"""

from __future__ import annotations

import json
import os
import subprocess
import time

from kb.feeds.x_cdp import _alive, _reap


def _ps_field(pid: int, field: str) -> str:
    """向 `ps` 问这个 pid 的一个字段。问不出来返回空串。

    一次只问一个字段,不自己切词:`comm` 的路径带空格,`lstart` 的段数跟着 locale 变,
    切错就是把身份比歪。
    """
    try:
        out = subprocess.run(['ps', '-p', str(pid), '-o', f'{field}='],
                             capture_output=True, text=True, timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ''
    return out.stdout.strip()


def _proc_identity(pid: int) -> tuple[str, str]:
    """向系统问这个 pid 此刻是谁:(启动时刻, 可执行文件)。问不出来返回 ('', '')。

    pid 不是跨重启的身份(系统会复用),启动时刻和可执行文件合起来才是。问不出来就当成
    认不出,调用方据此不碰任何进程。比的是两次 `ps` 输出的字符串:locale 换掉会比不上,
    那一档落在安全侧(认不出 ⇒ 不动)。
    """
    if pid <= 0:
        return '', ''
    born, exe = _ps_field(pid, 'lstart'), _ps_field(pid, 'comm')
    return (born, exe) if born and exe else ('', '')


# ── 登录窗口:谁开的、什么时候关 ────────────────────────────────────────────
# 登录窗口是有头的,起完就返回;它攥着 profile 的 ProcessSingleton 锁,不关的话这条通道
# 每一轮同步全红。三道各有射程:
#   ① 起它的那一刻记下身份(`remember_login_window`),并起守望线程到点关掉它;
#   ② 抓取和「检查连接」开工前各兜一次(`release_login_window`):服务重启后守望线程没了;
#   ③ 没到点的不动(用户可能正在登录),由 `login_window_left` 把剩余时间交给面板。
#
# 只关我们自己起的那一个:判据是「ProcessSingleton 指着的 pid == 我们记下的那个」。
# 用户自己拿同一个 `--user-data-dir` 开的窗口不归我们管,宁可不关。
# 记录落在 profile 目录里(跟着目录走,不留孤儿);时刻用墙上时钟不用 `monotonic`
# (守望线程和下一次抓取可能隔着一次进程重启)。

_LOGIN_NOTE = '.kb-login-window.json'

#: 登录窗口最多开这么久:给足两步验证和人机校验的时间,到点没关按忘了关处理。
LOGIN_WINDOW_TTL = 10 * 60

#: 刚起那几秒算启动中:Chrome 还没建好 ProcessSingleton 锁,`login_window_pid` 认不出
#: 我们的窗口。这段时间里「认不出」不许当成「窗口已经关了」去删记录。
LOGIN_WINDOW_STARTUP = 30.0


def _login_note(profile: str) -> str:
    return os.path.join(profile, _LOGIN_NOTE)


def remember_login_window(profile: str, pid: int) -> None:
    """记下「这个登录窗口是我们起的」。写不进去不抛(退回「窗口要用户自己关」)。

    身份连 pid 一起记(`_proc_identity`):发信号之前要拿它重新核对。
    """
    pid = int(pid)                 # 调用方给的是 `Popen.pid`,先定型再往下用
    _write_login_note(profile, pid, time.time(), _proc_identity(pid))


def _write_login_note(profile: str, pid: int, at: float,
                      ident: tuple[str, str]) -> None:
    """落盘只有这一个出口。

    `at` 由调用方给:重新认人时要原样留住起始时刻,换成「现在」就是把 TTL 重新计时。
    """
    born, exe = ident
    try:
        with open(_login_note(profile), 'w', encoding='utf-8') as fh:
            json.dump({'pid': pid, 'at': at, 'born': born, 'exe': exe}, fh)
    except OSError:
        pass


def forget_login_window(profile: str) -> None:
    try:
        os.unlink(_login_note(profile))
    except OSError:
        pass


def _read_login_note(profile: str) -> tuple[int, float, tuple[str, str]]:
    """(pid, 起始时刻, 进程身份)。读不出、格式不对、pid 不是正整数一律全空。

    坏记录等于没有记录(不当成「占着」,也不当成「该关」)。身份(`born`/`exe`)缺席
    也算认不出。
    """
    try:
        with open(_login_note(profile), encoding='utf-8') as fh:
            note = json.load(fh)
        pid, at = int(note['pid']), float(note['at'])
        ident = (str(note.get('born') or ''), str(note.get('exe') or ''))
    except (OSError, ValueError, TypeError, KeyError):
        return 0, 0.0, ('', '')
    return (pid, at, ident) if pid > 0 else (0, 0.0, ('', ''))


def login_window_pid(profile: str) -> int:
    """我们起的那个登录窗口此刻的 pid;认不出就是 0。

    四个条件缺一不可:记录读得出、profile 真的被占着、占着的就是记录里那个 pid、
    而且这个 pid 此刻还是当初那个进程(防 pid 复用)。
    这是唯一的归属判据,`release_login_window` 那条杀进程的路只从这儿进来。
    """
    pid, _, ident = _read_login_note(profile)
    if not pid:
        return 0
    try:
        target = os.readlink(os.path.join(profile, 'SingletonLock'))
    except OSError:
        return 0
    holder = target.rpartition('-')[2]
    if not (holder.isdigit() and int(holder) == pid and _alive(pid)):
        return 0
    # 身份对不上(或者压根问不出来/记录里没有)= 认不出,不是我们的窗口。
    return pid if ident != ('', '') and _proc_identity(pid) == ident else 0


def _starting(at: float) -> bool:
    """这份记录还在启动中那几秒里吗(见 `LOGIN_WINDOW_STARTUP`)。

    清记录的两条路(守望线程、抓取开工前那一问)都要先过它。
    """
    return at > 0 and (time.time() - at) < LOGIN_WINDOW_STARTUP


def login_window_left(profile: str, *, ttl: float = LOGIN_WINDOW_TTL) -> float:
    """我们那个登录窗口还剩几秒自动关闭。0 = 没有我们的窗口,或者已经到点。

    只读:不杀进程、不删记录(面板每次刷新都调它)。
    """
    if not login_window_pid(profile):
        return 0.0
    at = _read_login_note(profile)[1]
    return max(0.0, at + ttl - time.time())


def login_window_stuck(profile: str) -> bool:
    """有我们开的窗口、它还占着这个 profile,可是认不出来 —— 到点不会自动关。

    成因:记下身份时 `ps` 失败过,或启动脚本 `exec` 换掉了可执行文件。只在没有句柄时
    (服务重启过)留下来;那时不许凭对不上的身份杀进程,面板要据此改口(否则 readiness
    会说「就绪」而每一轮照旧全红)。
    只认我们自己那份记录指着的 pid:锁指着别人时是用户自己开的窗口,不在这一档。
    """
    pid, at, _ = _read_login_note(profile)
    if not pid or _starting(at) or login_window_pid(profile):
        return False
    try:
        target = os.readlink(os.path.join(profile, 'SingletonLock'))
    except OSError:
        return False
    holder = target.rpartition('-')[2]
    return holder.isdigit() and int(holder) == pid and _alive(pid)


def release_login_window(profile: str, *, ttl: float = LOGIN_WINDOW_TTL) -> str:
    """到点了就关掉我们那个登录窗口。返回一句说明(没关就是空串)。

    这是兜底:主路是守望线程,它死于进程退出,这一道管重启之后。
    没到点的不动,由调用方据 `login_window_left` 照实说还有多久。
    """
    note_pid, at, ident = _read_login_note(profile)
    # 先收尸再往下判:窗口被别人结束掉时留下的僵尸加上没删的 `SingletonLock`,会让
    # `profile_busy` 永远为真。收尸读记录里的 pid、不押在身份核对上(僵尸的 `ps` 身份
    # 读不出来);`waitpid` 只对自己的子进程成立,碰不到无关进程。
    if note_pid:
        _reap(note_pid)
    pid = login_window_pid(profile)
    if not pid:
        # 启动中的那几秒不许清记录:Chrome 还没建好锁,清掉就没人再管这个窗口。
        if _starting(at):
            return ''
        # 「认不出来」不等于「已经退出」:记录还指着一个活着、仍占着 profile 的进程时
        # 保留记录(面板靠 `login_window_stuck` 改口),但照旧不发任何信号。
        if login_window_stuck(profile):
            return ''
        # 窗口已经不在了:清掉陈旧记录,免得这个 pid 被复用之后认错。
        if note_pid:
            forget_login_window(profile)
        return ''
    waited = time.time() - at
    if waited < ttl:
        return ''
    opened = int(waited // 60)
    if not _close_login_window(pid, ident):
        # 没确认它退出,就不许说已经关掉,也不许删记录:否则那个窗口还占着 profile,
        # 而面板和下一次释放都看不见它。
        return (f'关不掉那个开了 {opened} 分钟的 X 登录窗口'
                f'(上限 {int(ttl // 60)} 分钟),它还占着抓取要用的浏览器，'
                '请手动关掉它')
    forget_login_window(profile)
    return (f'已自动关掉开了 {opened} 分钟的 X 登录窗口'
            f'(上限 {int(ttl // 60)} 分钟),它占着抓取要用的浏览器')


#: 两步关闭各等多久(秒):先 SIGTERM 等 Chrome 把 profile 存盘,再 SIGKILL。
#: 句柄那条路(`_close_by_handle`)共用。
_CLOSE_GRACE = (6.0, 3.0)


def _close_login_window(pid: int, ident: tuple[str, str]) -> bool:
    """先 SIGTERM(让 Chrome 把 profile 存盘),不行就 SIGKILL。两步都有界,都不往外抛。

    返回「确认它退出了没有」:宽限期走满还活着、或发信号收到 `OSError`,都是状态未知,
    不许报成功(调用方会据此删记录、说「已自动关掉」)。
    每发一次信号之前重新核对身份(`ident` 是记录里那一份):两刀之间隔着宽限期,
    pid 可能已经被复用。
    """
    import signal
    for sig, grace in zip((signal.SIGTERM, signal.SIGKILL), _CLOSE_GRACE):
        now = _proc_identity(pid)
        if not any(now):
            # 问不出来不等于它走了(`ps` 超时或读失败):状态未知,不发信号,如实报「没确认」。
            return False
        if now != ident:
            # 身份核不上 = 这个号上已经不是我们那个窗口:收尸,算确认退出。
            _reap(pid)
            return True
        try:
            os.kill(pid, sig)
        except OSError:
            # 它自己先走了(ESRCH)和不归我们管(EPERM)在这里分不开:不许直接报成功,
            # 收尸后按它此刻的死活答。
            _reap(pid)
            return not _alive(pid)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            # 先收尸再问死活:子进程死后留一格僵尸,`os.kill(pid, 0)` 对僵尸照样成功。
            _reap(pid)
            if not _alive(pid):
                return True
            time.sleep(0.1)
    # 两段宽限期都走满了它还在:如实答「没关掉」。
    return False


def _relearn_identity(profile: str, proc) -> bool:
    """手里那个句柄还活着时,重新问一次它的身份并写回记录。认出来了返回 True。

    只在手里有活着的句柄时做:`proc.poll()` 是 None 说明这个 pid 还没被回收、不可能被
    复用,「这个 pid 是我们的」由句柄作证。没有句柄时一个字都不改。
    `at` 原样留住(见 `_write_login_note`):重新认人不是重新计时。
    """
    if proc is None or proc.poll() is not None:
        return False
    pid, at, ident = _read_login_note(profile)
    if pid != proc.pid:
        return False                     # 记录说的不是手里这一个,不碰
    fresh = _proc_identity(pid)
    if fresh == ('', ''):
        return False                     # 这会儿还是问不出来,下一跳再试
    if fresh != ident:
        _write_login_note(profile, pid, at, fresh)
    return True


def _close_by_handle(proc) -> bool:
    """用手里那个 `Popen` 句柄关掉它。句柄是精确身份,碰不到别的进程。

    返回「确认它退出了没有」,口径同 `_close_login_window`:宽限期超时或 `terminate()`
    抛 `OSError` 都报「没确认」。两步同那边(先 SIGTERM 存盘再 SIGKILL),不往外抛。
    """
    for stop, grace in zip((proc.terminate, proc.kill), _CLOSE_GRACE):
        if proc.poll() is not None:
            return True                  # 已经退了,句柄说的就是确凭
        try:
            stop()
            proc.wait(timeout=grace)     # wait 顺带收尸
            return True
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            return proc.poll() is not None
    return False


def watch_login_window(profile: str, *, proc=None,
                       ttl: float = LOGIN_WINDOW_TTL) -> None:
    """起一个守望线程:到点把登录窗口关掉。

    daemon 线程,不拦进程退出(退出后归 `release_login_window` 管)。轮询而不是
    `waitpid`:关心的事件是「到点了」。

    `proc` 是我们手里那个 `Popen` 句柄。有它时「它还在不在」由它回答,不由 profile 里的
    锁和记录回答(启动头几百毫秒、记录暂时读不出时,后者会把「还在」说成「不在」)。
    认不出我们的窗口时不按 pid 动任何进程:按 pid 杀谁只认 `login_window_pid` 那一份。
    """
    import threading

    def _watch() -> None:
        started = time.time()
        while True:
            # ① 手里那个进程自己退了:这儿自己清记录,不走 `release_login_window`
            #    (它的启动宽限会把刚写下的记录留住)。
            if proc is not None and proc.poll() is not None:
                forget_login_window(profile)
                return
            if not login_window_pid(profile):
                # ② 认不出(启动中、记录暂时读不出、身份那一问失败过):句柄还活着就
                #    重新认一次人再接着守,上限是这个窗口自己的 TTL。
                if proc is not None and time.time() - started < ttl:
                    _relearn_identity(profile, proc)
                    time.sleep(2.0 if time.time() - started < LOGIN_WINDOW_STARTUP
                               else 15.0)
                    continue
                # 到点了还是认不出、而句柄说它还活着:用句柄关掉它(`_close_by_handle`),
                # 不是把记录一删了之。
                if proc is not None and proc.poll() is None:
                    # 确认退出了才删记录(口径同 `release_login_window`)。
                    if _close_by_handle(proc):
                        forget_login_window(profile)
                    return
                release_login_window(profile, ttl=ttl)   # 清陈旧记录
                return
            # ③ 到点了就关(关不关、关谁,全在 `release_login_window` 里判)
            left = login_window_left(profile, ttl=ttl)
            if left <= 0:
                release_login_window(profile, ttl=ttl)
                return
            time.sleep(min(15.0, left))

    threading.Thread(target=_watch, name='x-login-window', daemon=True).start()
