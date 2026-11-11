# -*- coding: utf-8 -*-
"""给人翻的那一份:历史记录的落盘、读取与「谁顶谁」。

硬约束在 `docs/decisions/pipeline-history.md` 第一节 —— 改这块之前先读那一份。

没有自己的可变状态;依赖方向是 `pipeline_state` → 本模块(那边在模块级 import 并
再导出这几个名字),所以本模块只许在函数体里反过来取它。
"""
from __future__ import annotations

import os
from copy import deepcopy

from kb.pipeline_persist import (
    _dump_bytes,
    _history_runs,
    _history_shape_ok,
    _load_json,
    _load_json_strict,
    _write_atomic,
    run_record,
)
from kb.pipeline_retention import prune_history, shed_bulk


def _history_file():
    """历史文件就在 `_state_file()` 旁边,名字从它派生。"""
    from kb import pipeline_state as ps            # 延迟:方向单向,见模块头
    return ps._state_file().with_name(
        f"{ps._state_file().stem}_runs{ps._state_file().suffix}")


def _history_rounds_strict() -> list[dict]:
    """历史记录的严格版:读不出来、或者形状不对,一律抛(两者都不能当成「这份副本
    没有」)。展示那条路走 `load_history()` 的宽口径。"""
    raw = _load_json_strict(_history_file())
    if not _history_shape_ok(raw):
        raise ValueError(f'历史文件形状不对：{type(raw).__name__}')
    return _history_runs(raw)


def _run_record() -> dict:
    """要留进历史的那一份终态:批次里取整批那份汇总,不是当前子轮(两份落盘必须是
    同一个业务结果的两个投影)。字段取舍在 `pipeline_persist.run_record`。"""
    # 延迟 import:批次层在模块级 import 本模块,反过来只能在函数里取。
    from kb import pipeline_state as ps            # 延迟:方向单向,见模块头
    from kb.pipeline_batch import _batch_aggregate
    return run_record(_batch_aggregate() or ps._state)


def _save_history(record: dict | None = None) -> None:
    """把这一轮的终态记进历史。`record` 缺省 = 这一轮(批次里是整批那份汇总)。

    - 按 run id 幂等(身份非空时):重复落盘替换那一条、不追加。
    - 显式给 `record` 时只顶掉同身份那一条,不读 `_aggregate_covers()`(那是「内存里
      那份权威合并了谁」,拿它去删会删掉上一批的历史)。
    - 原子换文件:读历史的请求随时在跑。
    """
    # `_run_record()` 和 `_aggregate_covers()` 读的是同一本账(都在 `_lock` 里)。
    from kb.pipeline_batch import _aggregate_covers
    explicit = record is not None
    record = record if explicit else _run_record()
    rid = record["run_id"]
    # 空身份一律追加,不去重(空串不是身份)。
    # 存量必须确实读出来了(或文件确实不存在),读不出来就抛:拿空集合去整份替换等于
    # 把存量删掉。
    # 一个业务结果只占一条:整批那一份顶掉这一批前几轮各自留下的那条(它是子轮的
    # 并集,不丢内容),否则同一个 run id 下存着两种含义的结果。待删的身份只认「这
    # 一份记录实际合并了哪几轮」,不许据「内存里有没有权威结果」反推。
    superseded = {rid} if rid else set()
    if not explicit:
        superseded |= _aggregate_covers()
    runs = [r for r in _history_rounds_strict()
            if not (r.get("run_id") and r["run_id"] in superseded)]
    runs.insert(0, record)
    # 窗口决定留哪几轮,体量只削重物、不删记录(`shed_bulk`)。
    runs = shed_bulk(prune_history(runs))
    _write_atomic(_history_file(), _dump_bytes({"runs": runs}))


def update_history_round(record: dict) -> bool:
    """按身份原位更新历史里已有的那一条。有就替换并返回 True,没有返回 False。

    给「发布被拒、但自己那条历史仍要补全结论」的那一档用。不插队、不改排序、绝不
    新增一行;空身份一律不认;`shed_bulk` / `prune_history` 照旧过一遍。
    """
    rid = record.get("run_id") or ""
    if not rid:
        return False
    runs = _history_rounds_strict()
    hit = [i for i, r in enumerate(runs) if r.get("run_id") == rid]
    if not hit:
        return False
    for i in hit:
        runs[i] = deepcopy(record)
    _write_atomic(_history_file(), _dump_bytes({"runs": shed_bulk(prune_history(runs))}))
    return True


def load_history() -> list[dict]:
    """最近几轮的终态,最新排在最前。读不出来或形状不对一律空列表(只读展示)。"""
    return _history_runs(_load_json(_history_file()))


def history_rev() -> str:
    """历史文件这一版的指纹,只用来比相等(前端缓存靠它判新旧:结论可能原位改进
    某一行)。取 inode + mtime_ns + 大小:写入一律原子替换,每写一次都是新文件。
    文件没有、读不出元数据各给一个固定值。"""
    try:
        st = os.stat(_history_file())
    except FileNotFoundError:
        return "none"
    except OSError:
        return "unreadable"
    return f"{st.st_ino}-{st.st_mtime_ns}-{st.st_size}"
