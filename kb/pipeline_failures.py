# -*- coding: utf-8 -*-
"""失败明细里「用户已经处理掉」的那几条:记一笔身份,此后不再显示。

真正的删除由采集器做(`kb.collectors.ItemDropping`);这个模块只管它不再出现在面板上,
而且不去改那几份运行记录,只在出口过一道 `strip()`(几份投影挨个改既漏得掉,又会撕开
「两份落盘是同一个业务结果的两个投影」,见 `docs/decisions/pipeline-history.md`)。

还显示得到的失败明细里实际出现的身份,一条都不许忘:回收的判据是实际引用,条数和
时刻只是代理;读不出来就一条都不回收(见 `_recycle`)。

硬约束在 `docs/decisions/failure-drop.md` 的第一节 —— 动这一块之前先读那一份。
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from datetime import timedelta

from kb import filelock
from kb import pipeline_state as ps
from kb.pipeline_persist import _dump_bytes, _load_json, _write_atomic
from kb.pipeline_retention import parse_stamp, run_stamp

#: 条数上限,只削得掉「判不出时刻」又没人引用的那些;带时刻而且还在射程里的一条都不动。
_KEEP = 2000
#: 回收时给墙上时钟留的余量(天)。宁可多留一天,忘掉一条是用户看得见的。
_RECYCLE_MARGIN_DAYS = 1

#: 等锁的上限(秒)。临界区是毫秒级的,等上几秒说明对面不正常,这时抛比攥着 Web 线程好。
_WAIT = 5.0
_POLL = 0.02


def _file():
    """账本就在状态文件旁边,从 `ps._state_file()` 派生,不另立模块变量(数据目录换了要跟着走)。"""
    f = ps._state_file()
    return f.with_name(f"{f.stem}_dropped{f.suffix}")


def _lock_file():
    """账本自己的锁文件。只创建不删除:unlink 会让「A 持锁 → B 删文件 → C 新建再
    持锁」出现两个持锁者(同 `kb/maintenance.py`)。"""
    f = _file()
    return f.with_name(f"{f.stem}.lock")


@contextmanager
def _exclusive():
    """把「读出来 → 改 → 整份写回」整段圈起来(丢更新的那一半在「读」)。等不到就抛。

    一把 flock 就够:每次自己 `open` 一个 fd,同进程的线程也互相挡得住。不可重入。
    """
    _file().parent.mkdir(parents=True, exist_ok=True)
    fh = _lock_file().open("a+")
    try:
        deadline = time.monotonic() + _WAIT
        while True:
            try:
                filelock.flock(fh.fileno(), filelock.LOCK_EX | filelock.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"另一个请求正在写面板记录，等了 {_WAIT:.0f} 秒还没让开"
                    ) from None
                time.sleep(_POLL)
        yield
    finally:
        fh.close()                   # 关闭即释放 flock


def _key(channel: str, item_id: str) -> str:
    return f"{channel}:{item_id}"


def _item_keys(item) -> set[str]:
    """包含采集器核实的同文别名；旧账本的原档案身份也继续有效。"""
    drop = item.get("drop") if isinstance(item, dict) else None
    if not isinstance(drop, dict):
        return set()
    channel, item_id = str(drop.get("channel") or ""), str(drop.get("id") or "")
    if not channel or not item_id:
        return set()
    identities = (item_id,)
    try:
        from kb.collectors import get_collector, item_aliases

        identities = item_aliases(get_collector(channel), drop)
    except Exception:
        pass
    return {_key(channel, identity) for identity in identities}


def dropped_keys() -> set[str]:
    """账本里记着的那些身份。读不出来一律空集(代价只是那几条重新显示,再点一次是
    幂等的删除)。不缓存。"""
    raw = _load_json(_file())
    got = raw.get("dropped") if isinstance(raw, dict) else None
    if not isinstance(got, list):
        return set()
    return {k for k in got if isinstance(k, str) and k}


def _visible():
    """还显示得到的那些结果:返回 `(最老那一轮的时刻, 里面实际出现的身份集合)`。

    - 说不清一律 `None`(那一趟一条都不回收),所以历史走严格版读法,不走
      `load_history()` 的宽口径:那会把一次瞬时读失败变成永久遗忘。
    - 引用集三处都收:历史那几轮、`last_result()`、`get_state()`(留档失败的那一轮
      不在历史里,而面板正显示着它)。
    - 最老时刻只从留档那几轮取(读不出时刻的不参与取最小值);活着那两份只进引用集。
      留档里一轮都没有 = 下限未知 = 不按时间回收。
    """
    try:
        rounds = list(ps._history_rounds_strict())
        runs = rounds + [ps.last_result() or {}, ps.get_state()]
        used = set()
        for run in runs:
            stages = run.get("stages") if isinstance(run, dict) else None
            for stage in (stages or {}).values() if isinstance(stages, dict) else ():
                items = stage.get("failures") if isinstance(stage, dict) else None
                for item in items if isinstance(items, list) else ():
                    used.update(_item_keys(item))
        stamps = [t for t in (run_stamp(r) for r in rounds) if t is not None]
    except Exception:
        return None
    return (min(stamps) if stamps else None), used


def _recycle(keys: list[str], stamps: dict, visible, *, keep: int | None = None):
    """回收:返回 `(留下的身份, 留下的时刻表)`。`keys` 按插入顺序(最老在前)。

    判据是「它还会不会显示出来」:被引用的一律留(`_KEEP` 也不许动);时刻在最老那
    一轮之后的留;判不出时刻又没人引用的也留,条数超了只削这一类(最老的先走);
    `visible is None` 一条都不回收。
    """
    keep = _KEEP if keep is None else keep
    if visible is None:
        return keys, stamps
    floor_at, used = visible
    old = (floor_at - timedelta(days=_RECYCLE_MARGIN_DAYS)) if floor_at else None
    spare, kept = [], []
    for k in keys:
        at = parse_stamp(stamps.get(k))
        if k in used:
            kept.append(k)
        elif at is None:
            spare.append(k)          # 判不出时刻、也没人引用:条数超了先削这一类
            kept.append(k)
        elif old is None or at >= old:
            kept.append(k)
    over = len(kept) - keep
    if over > 0:
        doomed = set(spare[:over])
        kept = [k for k in kept if k not in doomed]
    live = set(kept)
    return kept, {k: v for k, v in stamps.items() if k in live}


def remember(channel: str, item_id: str) -> None:
    """记一笔「这一条已经处理掉了」。写不成会抛,由调用方如实说一句。

    读、合并、回收(判据在 `_recycle`)、写回整段在 `_exclusive()` 里。读不出来当空
    账本。每条带一个时刻(`at`,回收用);没有时刻的老条目按「判不出时刻」留着,
    `dropped` 列表的形状不动。
    """
    key = _key(channel, item_id)
    # 那几份结果在锁外面读:只用来算回收判据,不拉长持锁时间。
    visible = _visible()
    with _exclusive():
        raw = _load_json(_file())
        got = raw.get("dropped") if isinstance(raw, dict) else None
        keys = ([k for k in got if isinstance(k, str) and k]
                if isinstance(got, list) else [])
        at = raw.get("at") if isinstance(raw, dict) else None
        stamps = ({k: v for k, v in at.items() if isinstance(k, str) and isinstance(v, str)}
                  if isinstance(at, dict) else {})
        keys = [k for k in keys if k != key]
        keys.append(key)
        stamps[key] = ps._now()
        keys, stamps = _recycle(keys, stamps, visible)
        _write_atomic(_file(), _dump_bytes({"dropped": keys, "at": stamps}))


def strip(run, keys: set[str] | None = None) -> int:
    """把一份运行结果里已处理掉的失败明细剔掉(就地改),返回剔了几条。
    `keys` 省略时自己读一次账本;要过一串记录时由调用方读一次传进来。"""
    if keys is None:
        keys = dropped_keys()
    if not keys or not isinstance(run, dict):
        return 0
    # 两处都带明细:阶段卡片和结果账里逐来源那几格,都要过。返回值只数卡片那一处
    # (结果账里的是同一条的副本)。
    results = run.get("results")
    for owned in results.values() if isinstance(results, dict) else []:
        for cell in owned.values() if isinstance(owned, dict) else []:
            if isinstance(cell, dict):
                _strip_entry(cell, keys)
    stages = run.get("stages")
    return sum(_strip_entry(st, keys) for st in stages.values()
               if isinstance(st, dict)) if isinstance(stages, dict) else 0


def _strip_entry(stage: dict, keys: set[str]) -> int:
    return remove_where(stage, lambda f: not _item_keys(f).isdisjoint(keys))


def remove_where(stage: dict, gone) -> int:
    """把这一格明细里 `gone(f)` 为真的那几条剔掉(就地改),返回剔了几条。
    `failures_total` 跟着减的口径只有这一份(`kb.pipeline_capture` 也走这里)。"""
    items = stage.get("failures")
    if not isinstance(items, list):
        return 0
    kept = [f for f in items if not gone(f)]
    n = len(items) - len(kept)
    if not n:
        return 0
    stage["failures"] = kept
    total = stage.get("failures_total")
    if isinstance(total, int):
        # 截断过的那一档:总数跟着减,但不许掉到清单长度以下。
        total = max(len(kept), total - n)
        if total > len(kept):
            stage["failures_total"] = total
        else:
            stage.pop("failures_total", None)
    return n


def strip_state(state) -> None:
    """一份 `/api/pipeline/status` 回包里带明细的两处都过一遍:当前这一轮的 `stages`
    和 `last_run`(空闲时面板渲染后者)。"""
    keys = dropped_keys()
    if not keys:
        return
    strip(state, keys)
    strip(state.get("last_run"), keys)


def strip_runs(runs) -> None:
    """历史清单整份过一遍,账本只读一次。"""
    keys = dropped_keys()
    if not keys:
        return
    for run in runs or []:
        strip(run, keys)
