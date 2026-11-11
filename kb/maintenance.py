# -*- coding: utf-8 -*-
"""kb.db + vault 的维护互斥锁:一把跨进程独占锁,写这两处的人全都认它。

硬约束在 `docs/decisions/maintenance-lock.md` 第一节 —— 改这块之前先读那一份。

- 为什么:改 kb.db / vault 的几条路(存量清理、订阅同步的存盘与导出、索引、条目化
  入库)都是「先读一份快照 → 过一会儿按它写盘」,不互斥就能用删除之前的快照把刚删
  掉的东西复活。
- 粒度是整趟(竞态的那一半在「读」):scan → upsert → `remove_missing_documents`
  一整段都在锁里。凡是调 `embed_pending_chunks` 的入口也都要在锁里(`chunk_vec`
  没有外键级联,中途被清理会留下孤儿向量)。
- 等不到就别做:等待有上限(`KB_MAINT_LOCK_WAIT`),超时抛 `LockBusy`,调用方一律
  「什么都没动」收场。不许无限等(管道是单例,会把同步、定时和日报一起冻死)。
- `on_wait` 低频出声,`on_poll` 每轮问「还要不要等」;拿到锁之后调用方还要自己认
  一次停止(见 `pipeline_stages._lock_waiter`)。
- 不会抱死:没有任何路径在持有它的时候再去取别的锁;同线程重入直接放行(同进程换
  一个 fd 再 flock 会把自己锁死)。
- lockfile 只创建不删除(unlink 会出现两个持锁者);文件名 `feeds-trim.lock` 不许改
  (升级窗口里新老进程会各锁各的)。
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager

from kb import filelock
from kb import config

LOCK_NAME = 'feeds-trim.lock'

# 等不到锁的上限(秒)。宽到正常绝不会碰到(持锁方的量级都在分钟以内)。
WAIT_SECONDS = float(os.environ.get('KB_MAINT_LOCK_WAIT') or 900)
# 多久跟调用方说一次「还在等」(每条提示占一行环形日志,别太密);第一次立刻说。
NOTIFY_EVERY = 60.0
_POLL = 0.25


class LockBusy(RuntimeError):
    """等到超时都没拿到锁。抛出时这一趟一个字节都还没动,这是安全的那一侧。"""


_held = threading.local()


def _acquire(fh, wait: float, on_wait, on_poll) -> None:
    """拿到锁才返回;超时抛 `LockBusy`。flock 没有超时参数,所以非阻塞加轮询。
    第一次就拿到时两个回调都不调;回调自己抛的异常原样穿出去。"""
    deadline = time.monotonic() + max(wait, 0.0)
    started = time.monotonic()
    told: float | None = None
    while True:
        try:
            filelock.flock(fh.fileno(), filelock.LOCK_EX | filelock.LOCK_NB)
            return
        except OSError:
            pass
        waited = time.monotonic() - started
        if on_poll:
            on_poll(waited)
        if on_wait and (told is None or waited - told >= NOTIFY_EVERY):
            told = waited
            on_wait(waited)
        if time.monotonic() >= deadline:
            raise LockBusy(
                f'另一个 kb.db 维护任务(索引或存量清理)占着维护锁,等了 '
                f'{int(waited)} 秒还没让开;这一趟什么都没做。')
        time.sleep(_POLL)


@contextmanager
def maintenance_lock(wait: float | None = None, on_wait=None, on_poll=None):
    """持有维护锁跑这一段。整段的理由见模块说明。

    wait: 等待上限(秒),缺省 `WAIT_SECONDS`;0 = 拿不到就立刻抛。
    on_wait: `on_wait(已等秒数)`,只在真的等上了才调(立刻一次,之后每
             `NOTIFY_EVERY` 秒一次)——出声用。
    on_poll: `on_poll(已等秒数)`,等待期间每轮调一次(`_POLL` 秒)。自己抛
             异常就是放弃这一趟;「停止」这类取消检查挂在它上面,别挂 on_wait。
    """
    if getattr(_held, 'on', False):
        yield
        return
    config.data_dir().mkdir(parents=True, exist_ok=True)
    fh = (config.data_dir() / LOCK_NAME).open('a+')
    try:
        _acquire(fh, WAIT_SECONDS if wait is None else wait, on_wait, on_poll)
        _held.on = True
        yield
    finally:
        _held.on = False
        fh.close()                       # 关闭即释放 flock
