"""新订阅的历史下界:那道「只收最近几天」的闸,以及它现读的那个下界。

只依赖 `registry`;`sync` 把 `_within_history` 原地再导出。硬约束见
`docs/decisions/history-depth.md`。
"""

from __future__ import annotations

from kb.feeds import registry as reg


def _within_history(source, entries):
    """新订阅只收最近几天的内容,不把源站的整个存档一起拖进来。

    下界是订阅创建(或改链接重置)那一刻钉死的一个日期,不是「距今 N 天」的滑动窗口(源站
    停更几天后恢复时会丢内容),也不是只拦「第一次抓取」(之后整份存档还会回来)。

    没有发布时间的条目照收:丢掉不可恢复(日报按「补录」接住)。区间补抓不受这道闸限制。
    下界现读,不信手里那份订阅快照:这中间 `feed_trim_history` 可能刚钉上下界、清了存档,
    按旧快照存会把刚删掉的旧文再入库一遍。订阅行已经没了才退回快照。
    """
    floor = _stored_floor(source)[:10]
    if not floor:
        return entries
    return [e for e in entries if not e['published'] or e['published'][:10] >= floor]


def _stored_floor(source) -> str:
    with reg.db() as c:
        row = c.execute('SELECT history_floor FROM subscriptions WHERE id=?',
                        (source['id'],)).fetchone()
    return (row['history_floor'] if row else source.get('history_floor')) or ''
