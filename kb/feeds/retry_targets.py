# -*- coding: utf-8 -*-
"""「重试失败项」现在还该抓哪几条:那一轮失败之后,它是不是已经不用抓了。

**硬约束在 `docs/decisions/retry-scope.md` —— 改这块之前先读那一份。**

`sync` 原地再导出这里的名字。「页面上今天还欠哪几步」必须和这里读同一份派生
(`pipeline_retry.owed_now`):两处各判一遍会出现「页面说还欠一步、点下去又说没有可补」。
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from kb.feeds import registry as reg

#: 「今天」按项目时区算,不按宿主机,更不按 `last_success` 自己那个 UTC 日期(见
#: `_succeeded_today`)。
TZ = ZoneInfo('Asia/Shanghai')


def _succeeded_today(stamp: str, now: datetime | None = None) -> bool:
    """这条订阅今天成功同步过(项目时区)。空串 / 读不懂一律 False。

    必须换算时区再取日期,**不许截 `stamp` 的前 10 个字符**:`last_success` 是 UTC ISO,截
    字符串会在每天 08:00 之前判反,昨天成功过的订阅被跳过重抓(静默丢数据)。读不懂的时刻
    算「没成过」,不按项目时区补齐:顶多多抓一次。见 `docs/decisions/retry-scope.md`。
    """
    if not stamp:
        return False
    try:
        at = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return False
    if at.tzinfo is None:
        return False
    return at.astimezone(TZ).date() == (now or datetime.now(TZ)).astimezone(TZ).date()


def still_failing(kind, note):
    """上一轮失败的那几条订阅里,现在仍然需要重抓的那些(返回订阅 id)。

    判据不是 `last_error` 还在不在:改链接时 `save_subscription` 的 reset 会把它清空,照它筛
    会把「已改正、还没验证过」的那条漏掉(见 `note_retry_targets`)。

    摘掉的两档都是「再抓一遍也没有新东西」:
    - 那一轮失败之后成功同步过:`last_success` 比名单的时刻新。改过链接的那条
      `last_success` 被 reset 清成了空串,所以它留在名单里。
    - 今天已经成功同步过(`_succeeded_today`),哪怕后来又失败了一次。这一档只在当日内
      有效:这颗按钮的射程是「把上一轮没成的补上」,不是「再取一次新内容」。

    订阅被删掉、停用、或者名单里的 id 不存在时一并摘掉。
    """
    at = note.get('at') or ''
    ids = {str(t) for t in (note.get('targets') or [])}
    # 名单是空的就别去开订阅库:答案只能是空集,而读库失败不该由同一轮里的 index/extract
    # 承担(调用方另有一道按来源的隔离,见 `retry_crawl_scopes`)。
    if not ids:
        return []
    live = []
    for source in reg.subscriptions(kind):
        if str(source['id']) not in ids or not source['enabled']:
            continue
        if at and source['last_success'] and source['last_success'] > at:
            continue
        if _succeeded_today(source['last_success']):
            continue
        live.append(str(source['id']))
    return live
