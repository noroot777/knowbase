# -*- coding: utf-8 -*-
"""给人翻的那份历史留多久、留多大:一轮记录什么时候可以不要了。

失败账本(`pipeline_failures`)的回收窗口和这里同一个口径,从这里取。

窗口是唯一会让一轮记录消失的时间判据,没有条数上限(「保留三天」和「保留最近 N 轮」
不是一个轴);体量那道守卫按字节算,只削重物、不删记录。

硬约束见 `docs/decisions/pipeline-history.md` 的第一节 —— 这里写错多半不可恢复
(那一轮的红没有第二个地方查得到)。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from kb.pipeline_persist import _dump_bytes

#: 窗口:这么多天之内跑过的那几轮全留着。唯一决定「一轮还在不在」的时间判据。
_HISTORY_DAYS = 3
#: 下限:最近这几轮无论多老都留着(「永远还有几轮可翻」,顺带限制时钟跳跃的损失)。
#: 要小:给大了实际生效的又成了「按条数留」。
_HISTORY_FLOOR = 3
#: 体量预算(字节)。正常三天的量远小于它,只在病态重试循环那一档才咬得到。
#: 它只管削重物,不管删记录(见 `shed_bulk`)。
_HISTORY_BYTES = 8 * 1024 * 1024
#: 削明细时每个阶段留前几条。留几条是为了「翻开还有东西看」,总数照旧说实话。
_FAILURE_SHOW = 3


def history_keep_days() -> int:
    """历史按几天留。面板上那句话和失败账本的回收窗口(`pipeline_failures`)都从这里取,
    不许另写一个数字。"""
    return _HISTORY_DAYS


def parse_stamp(raw):
    """把落盘的那种时刻字符串解析出来,读不出来一律 `None`(不是「很久以前」)。

    格式是 `pipeline_state._now()` 那一份(`%Y-%m-%d %H:%M:%S`,不带时区)。字段来自
    落盘文件,形状没有保证:非字符串先按类型筛掉(`strptime` 对它抛的是 `TypeError`)。
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def run_stamp(run: dict):
    """一条历史记录自己说的收尾时刻,读不出来就是 `None`。

    没收尾时间就退到开工时间:一轮被硬杀在半路时只有后者,而它照样是「这条记录有多老」
    的一个诚实答案。
    """
    for key in ("finished_at", "started_at"):
        got = parse_stamp(run.get(key) if isinstance(run, dict) else None)
        if got is not None:
            return got
    return None


def prune_history(runs: list[dict], *, days: int | None = None, floor: int | None = None,
                  now: datetime | None = None) -> list[dict]:
    """按时间窗口裁历史(`runs` 是倒序的,最新在最前)。只按时间,不按条数。

    - 窗口(`days`)是主判据:窗口内的全留。不许在这里再塞一个条数上限(体量守卫在
      `shed_bulk`)。
    - 判不出时间的(`run_stamp()` 给 `None`)一律留着:丢一条历史不可恢复,多留只是多一行。
    - `floor` 是下限不是上限:最近这几轮无论多老都留着,管「窗口里只剩当前一轮」和
      「墙上时钟往前跳、整份历史看着全过期」两档。它只限制损失,兜不住时钟。
    """
    days = _HISTORY_DAYS if days is None else days
    floor = _HISTORY_FLOOR if floor is None else floor
    # 和写时刻同一个钟:两边都是 `pipeline_state._now()`(`datetime.now()`,不带时区)。
    # 拿项目时区的此刻去比,UTC 宿主机上会差出八小时,把窗口边缘的几轮误判成过期。
    at = now or datetime.now()
    oldest = at - timedelta(days=days)
    kept = []
    for i, run in enumerate(runs):
        stamp = run_stamp(run)
        if i < floor or stamp is None or stamp >= oldest:
            kept.append(run)
    return kept


def shed_bulk(runs: list[dict], *, budget: int | None = None, floor: int | None = None,
              items: int | None = None) -> list[dict]:
    """体量那道守卫:超出预算时从最老那头削重物,一条记录都不删(就地改)。

    这份文件每收尾一轮整份重写一次,所以体量要有上限;但不许靠删记录来守(那一轮的红
    没有第二个地方查得到)。削两级,都从最老那头开始:

    1. 日志正文(`log`)清空。
    2. 明细清单削到前 `items` 条,`failures_total` 留着真实总数(面板走既有的「仅列前
       N 条」那条显示路径)。

    两级都削完还超,就留着超;最后一道是窗口本身。`floor` 那几轮(最近的)一律不动。

    成本必须是线性的:每条记录只序列化它自己,总量增量维护,不许每削一条把整份再编码
    一遍 —— 这一步跑在收尾那把锁里(`_end_run`),状态端点等同一把锁。预算是数量级
    口径,不是精确到字节的不变量。

    坏行只许坏自己:`stages` 不是字典的记录跳过,不许抛(抛了整份历史这一轮写不进去)。
    """
    budget = _HISTORY_BYTES if budget is None else budget
    floor = _HISTORY_FLOOR if floor is None else floor
    items = _FAILURE_SHOW if items is None else items
    sizes = [len(_dump_bytes(run)) for run in runs]
    used = sum(sizes)
    if used <= budget:
        return runs
    # 从最老那头削:倒着走,`floor` 那几轮不碰
    for i in reversed(range(floor, len(runs))):
        if not runs[i].get("log"):
            continue
        runs[i]["log"] = []
        after = len(_dump_bytes(runs[i]))
        used += after - sizes[i]
        sizes[i] = after
        if used <= budget:
            return runs
    for i in reversed(range(floor, len(runs))):
        stages = runs[i].get("stages")
        if not isinstance(stages, dict):
            continue                       # 坏行只许坏自己,见上面那段
        shed = False
        for stage in stages.values():
            got = stage.get("failures") if isinstance(stage, dict) else None
            if isinstance(got, list) and len(got) > items:
                # 总数先补上再削:没被 `_cap_failures` 截断过的记录没有 `failures_total`,
                # 不补的话面板按数组长度念,削过和没削过长得一样。
                stage.setdefault("failures_total", len(got))
                stage["failures"] = got[:items]
                shed = True
        if not shed:
            continue
        after = len(_dump_bytes(runs[i]))
        used += after - sizes[i]
        sizes[i] = after
        if used <= budget:
            return runs
    return runs
