# -*- coding: utf-8 -*-
"""这一轮是人按的还是定时自己跑的 —— 口径只有一份。

这个事实只有一个消费方(抓取要不要跳过来源退避)。入口只声明自己是怎么被触发的
(`MANUAL` / `SCHEDULE`),判和盖都在这里;不许各入口自己写「这一轮带 force」
(漏掉的那个入口会静默跳过退避中的订阅,而页面说「同步已开始」)。

退避:一条订阅抓失败了,`kb.feeds.sync._save_failure` 会给它记一个 `retry_at`。那道闸是给
自动轮次用的,免得一直去撞同一个坏地址;人按的那一轮必须跳过它(「失败之后手动点一次
同步」是绕开它唯一的办法)。

硬约束写在 `docs/decisions/sync-entry.md`(弹窗那一侧)和
`docs/decisions/sync-schedule.md`(定时那一侧)。
"""
from __future__ import annotations

#: 人按的:界面上那几颗按钮、手动调 API 的脚本。
MANUAL = 'manual'
#: 定时自己跑的:只有 `kb.daily_run.tick` 这一条。
SCHEDULE = 'schedule'


def hand_pressed(trigger: str | None = MANUAL) -> bool:
    """这一轮是不是人按的。没说就算手动。

    方向是安全的那一侧:误判成手动顶多多抓一次,误判成定时是静默不同步。
    """
    return str(trigger or MANUAL) != SCHEDULE


def apply_force(crawl_filter: dict | None, trigger: str | None = MANUAL) -> dict | None:
    """把触发方式落到抓取范围上:人按的那一轮跳过来源退避。

    `force` 是整轮一份的(`kb.pipeline_stages._fetch` 从 `filters` 顶层读),不按
    来源分。`crawl_filter` 为 `None`(整库增量,不限来源)照旧返回 `None` ——
    那种形态下面那几层压根不读 `filters`。
    """
    if crawl_filter is None or not hand_pressed(trigger):
        return crawl_filter
    return {**crawl_filter, 'force': True}
