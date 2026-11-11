# -*- coding: utf-8 -*-
"""这一轮抓哪几条订阅 —— 范围匹配,外加「确认过的那份描述还对得上吗」。

只回答「选谁」:一次网络请求都没有、一个字节都不写。

**硬约束见 `docs/decisions/intake-diagnostics.md` 第一节**(描述怎么一路传到这里)。
"""
from __future__ import annotations

from kb.feeds import registry as reg
from kb.intake_diag import warrant


def pick_sources(kind: str, scope, settings: dict) -> tuple[list, list[str]]:
    """`(这一轮要抓的那几条, 确认之后被改掉、这一轮作废的那几条的名字)`。

    匹配判据只有一份(`reg.in_scope`):这一轮抓哪几条,和「这几条现在抓不抓得动」
    (`FeedCollector.status(targets=...)`)必须认同一批订阅。

    带着确认描述来的那几条,这里用同一份口径重算一次再比:入口那一道
    (`intake_api.start_sync`)关不掉「确认完、真读到这一条之前被改指」的窗口。对不上就作废
    这一条,不许认领当前版本 —— 它不进返回的名单,既不算检查过、也不会去结清谁的旧失败
    (契约在 `kb.collectors.Coverage`)。它不是失败:退避和水位都不动,下一轮按新设置照常跑。

    没带描述的那几条照旧(日常同步、定时那一轮、CLI):口径在 `warrant` 模块头。
    """
    picked, stale = [], []
    for source in reg.subscriptions(kind):
        if not (source['enabled'] and reg.in_scope(source, scope.targets)):
            continue
        want = dict(scope.expect or ()).get(reg.id_target(source['id']))
        if want is not None and want != warrant.source_sig(source, kind, settings):
            stale.append(source['name'])
            continue
        picked.append(source)
    return picked, stale
