# -*- coding: utf-8 -*-
"""跨平台的文件锁:`fcntl.flock` 那四个常量加一个同名函数,Windows 上用 LockFileEx 实现。

口径只有一份:所有取文件锁的地方都过这里,**不许**哪一处自己 `import fcntl`(POSIX
专有,出现在 `kb.server` 的 import 链上 Windows 的 kb-web 就起不来)。POSIX 上四个常量
直接转发平台自己的值,不写死 1/2/4/8(各家 libc 不保证一样)。

Windows 这一侧跟 flock 对得上的(现有调用方依赖的):
  - LOCK_SH / LOCK_EX 都是真的(LockFileEx 不带 `EXCLUSIVE` 就是共享锁)。
  - LOCK_NB 撞锁时抛 `BlockingIOError`,权限、解锁及其他故障仍抛原始 `OSError`。调用方拿
    这两档区分「有人在跑」和「这个文件系统锁不住」(`wechat_setup._lock`、
    `x_login_import`);照搬 `ctypes.WinError` 的话 `ERROR_LOCK_VIOLATION` 映到 `EACCES`,
    正常的并发撞锁会被报成文件系统有问题。
  - 句柄关掉或进程死掉,锁自动释放(`maintenance`「持锁者崩了也不会把别人堵死」的前提)。

对不上的(所以下面这两件事不许做):
  - 同一个句柄对同一段再锁一次不会「转换」,而是自己把自己挡住(POSIX flock 会把
    LOCK_SH 升级成 LOCK_EX)。重入要在上层放行 —— `maintenance` 的 `_held`、`llm` 的
    `_lock_depth` 干的就是这件事,别删。
  - Windows 的字节段锁是强制锁:锁住的那一段别的进程连读写都会失败。锁只加在专门的
    lockfile 上;改成直接锁数据文件,Windows 上不持锁的旁路读取就会报错。

锁的是第 0 个字节,不是整个文件:范围只要上锁和解锁两边一致就行;超出文件末尾加锁在
Windows 上合法,所以空 lockfile 也锁得住。
"""

from __future__ import annotations

import os

try:                                     # POSIX
    import fcntl as _fcntl
except ImportError:                      # pragma: no cover - Windows 走下面那一支
    _fcntl = None


def _fd_of(fd) -> int:
    """调用方给的可能是 fd(`fh.fileno()`、`os.open` 的返回值),也可能是文件对象。"""
    return fd.fileno() if hasattr(fd, 'fileno') else int(fd)


if _fcntl is not None:
    LOCK_SH = _fcntl.LOCK_SH
    LOCK_EX = _fcntl.LOCK_EX
    LOCK_NB = _fcntl.LOCK_NB
    LOCK_UN = _fcntl.LOCK_UN
    HAVE_FLOCK = True
    BACKEND = 'fcntl'

    def flock(fd, operation: int) -> None:
        """`fcntl.flock` 原样转发。"""
        _fcntl.flock(_fd_of(fd), operation)

elif os.name == 'nt':
    import ctypes
    from ctypes import wintypes
    import errno as _errno
    import msvcrt

    #: 这四个值在 Windows 上由我们自己定,只要本模块内自洽就行 —— 调用方一律用这里
    #: 导出的名字,不许写字面量。
    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8
    HAVE_FLOCK = True
    BACKEND = 'LockFileEx'

    _LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _RANGE = 1                           # 锁第 0 个字节;见模块说明
    #: 「这一段已经被别人锁着」。LockFileEx 带 FAIL_IMMEDIATELY 拿不到锁时报的
    #: 就是它,要翻成 `BlockingIOError`(见模块说明里「对得上」那一条)。
    _ERROR_LOCK_VIOLATION = 33

    class _Overlapped(ctypes.Structure):
        # Internal / InternalHigh 是 ULONG_PTR:用 LPVOID 才能在 32 位和 64 位上都拿到
        # 正确的结构大小(写成 DWORD 的话 64 位上 Offset 错位,锁加到别的偏移上,
        # 互斥静默失效)。
        _fields_ = [('Internal', wintypes.LPVOID),
                    ('InternalHigh', wintypes.LPVOID),
                    ('Offset', wintypes.DWORD),
                    ('OffsetHigh', wintypes.DWORD),
                    ('hEvent', wintypes.HANDLE)]

    _k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _k32.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                wintypes.DWORD, wintypes.DWORD,
                                ctypes.POINTER(_Overlapped)]
    _k32.LockFileEx.restype = wintypes.BOOL
    _k32.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.DWORD, ctypes.POINTER(_Overlapped)]
    _k32.UnlockFileEx.restype = wintypes.BOOL

    def flock(fd, operation: int) -> None:
        """`fcntl.flock` 的 Windows 版。拿不到锁抛 `BlockingIOError`,别的失败抛 `OSError`,
        两档要分开(见模块说明)。"""
        handle = msvcrt.get_osfhandle(_fd_of(fd))
        over = _Overlapped()
        if operation & LOCK_UN:
            ok = _k32.UnlockFileEx(handle, 0, _RANGE, 0, ctypes.byref(over))
        else:
            flags = 0
            if operation & LOCK_EX:
                flags |= _LOCKFILE_EXCLUSIVE_LOCK
            if operation & LOCK_NB:
                flags |= _LOCKFILE_FAIL_IMMEDIATELY
            ok = _k32.LockFileEx(handle, flags, 0, _RANGE, 0, ctypes.byref(over))
        if not ok:
            code = ctypes.get_last_error()
            exc = ctypes.WinError(code)
            if (code == _ERROR_LOCK_VIOLATION
                    and operation & LOCK_NB and not operation & LOCK_UN):
                # errno 用 POSIX 那一侧的 EAGAIN(`ctypes.WinError` 映出来的是
                # EACCES);winerror 留在话里,诊断时还认得出是哪一个。
                raise BlockingIOError(
                    _errno.EAGAIN, f'{exc.strerror}(WinError {code})') from None
            raise exc

else:                                    # pragma: no cover - 既不是 POSIX 也不是 NT
    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8
    HAVE_FLOCK = False
    BACKEND = 'none'

    def flock(fd, operation: int) -> None:
        """没有文件锁可用。**抛 OSError 而不是安静返回** —— 安静返回等于骗调用方
        「锁住了」,而它们据此整份覆盖写回;抛出来的话,写 kb.db 那一族会按
        「等不到锁 → 这一趟什么都不动」收场,那是安全的那一侧。"""
        raise OSError('这个平台没有可用的文件锁(既没有 fcntl 也不是 Windows)')
