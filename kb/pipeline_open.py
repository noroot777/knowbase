"""「有一轮开工了」单独落一笔盘 —— 收尾两份终态都写上了才清掉它。

两份终态都没写上(写失败、进程被杀)时磁盘上没有这一轮的任何痕迹,恢复会把上一轮
当成最新。所以开工之前落一笔:这一笔在、而磁盘上找不到同一次事件,就是有一轮跑过
而结果没落下来(判据是「不是同一次事件」,不是「标记还在」)。

这一笔是起跑的前提:写不上就不起跑(`mark`),读不出来算「说不清」而不是「没有」(`gap`)。
"""
from __future__ import annotations

from pathlib import Path

from kb.pipeline_persist import (
    _dump_bytes,
    _load_json_strict,
    _write_atomic,
    event_id,
)


# 边界落不下来时那一句拒绝的唯一出处(见 `pipeline_state.mark_open`)。
NO_BOUNDARY = ('留不下这一轮的开工记录（{err}），所以没有起跑：数据目录写不进去的话'
               '这一轮的结果也会一起丢，而重启之后页面显示的就是上一轮、'
               '「重试失败项」会去抓上一轮的范围。先看一眼磁盘空间和数据目录的权限')


def mark(path: Path, run: dict) -> str:
    """落一笔开工标记。返回诊断(空串 = 写上了);写不上就不许起跑(闸在
    `pipeline_state.mark_open`),否则那一轮可能一个字都留不下、事后推不出来。

    `run` 是这一轮自己的身份(`run_id` / `seq_gen` / `started_at` / `run_kind`),由起跑
    入口发完新身份之后显式传进来,不许拿常驻那份运行状态顶替(那里面还是上一轮)。

    这一笔只回答「有一轮开过工还没交终态」:两份终态一写上就清掉(`clear`)。
    """
    try:
        _write_atomic(path, _dump_bytes({
            "run_id": run.get("run_id", ""),
            "seq_gen": run.get("seq_gen"),
            "started_at": run.get("started_at", ""),
            "run_kind": run.get("run_kind", ""),
        }))
        return ''
    except Exception as exc:  # noqa: BLE001 - 任何落盘坏法都只是「这一笔没留下」
        return f'开工标记（{type(exc).__name__}）'


def clear(path: Path) -> None:
    """清掉开工标记。只在两份终态都写上之后调;清不掉就留着(留着顶多误报一次,
    清早了是漏报)。"""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def gap(path: Path, known) -> str:
    """开工标记指着的那一轮,在磁盘上留下过任何一份终态吗。三档:

    · `''` —— 确证没有未交付的运行:标记不在,或者候选里找得到同一次事件。
    · `'lost'` —— 那一轮跑过,磁盘上一个字都没留下。
    · `'unknown'` —— 这一刻说不清:标记读不出来,或者读出来的根不是字典。

    「读不出来」和「不存在」必须分开(严格读取 `_load_json_strict`),否则一次瞬时
    读失败会被固化成「确证没有」。`known` 是两份落盘里读出来的全部候选;判据是「它
    一份都没留下」,不是「标记还在」,也不是「标记不是挑中的那一轮」。
    """
    try:
        on_disk = _load_json_strict(path)
    except Exception:  # noqa: BLE001 - 任何读不出来都是「说不清」,不是「没有」
        return 'unknown'
    if on_disk is None:
        return ''
    if not isinstance(on_disk, dict):
        return 'unknown'
    got = event_id(on_disk)
    if not got:
        # 标记自己没有可信身份:宁可报失证 —— 它存在就说明有一轮开工过。
        return 'lost'
    found = any(got == event_id(one) for one in known if isinstance(one, dict))
    return '' if found else 'lost'
