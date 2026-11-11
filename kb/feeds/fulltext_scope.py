# -*- coding: utf-8 -*-
"""正文补抓这一族的判据:谁还排着队、谁的正文还没定下来、谁挂起了、谁试满了,
以及一次补抓的工作身份。

这里只有纯判据、计数和身份,一次网络请求都没有;抓取本体、取数循环、写回、挂起出口和
存量清理在 `fulltext.py`,它把这里的名字原样再导出(`fulltext.queued_sql()` 等照旧成立)。

硬约束见 `docs/decisions/fulltext.md`;搁置那一道见 `docs/decisions/intake-diagnostics.md`。
"""
from __future__ import annotations

from kb.feeds import registry as reg
# 「这一行此刻是哪一版」那份口径在 `grab_store.work_version`。
from kb.feeds.grab_store import work_version as _content_version
from kb.intake_diag import shelf
from kb.source_types import link_body_sql

#: 确定失败的重试额度。试满就离开补抓队列,按 feed 原本那份壳走完翻译和导出 ——
#: 留着原文比把它永远挡在知识库外面强(理由见 `queued_sql` 的 ③ ④)。
MAX_TRIES = 3


def _eligible(ref: str = 'feed_items.key') -> str:
    """「这一条现在还属于某条开着补抓的订阅」—— 补抓这一族的资格判据只有这一份,
    队列、挂起、未定、试满都过它;各判一遍会留下没有出口的夹缝。

    条目和归属订阅都须开放 `SourceType.body_from_link`,旧库误开的开关不授予资格。任意一条
    归属开着就算有资格;关掉最后一条、或者订阅被删掉(条目刻意保留),就不该再等全文。
    `ref` 只有两个写死的取值(`feed_items.key` / `fi.key`),不接外部输入。
    """
    item = ref.rsplit('.', 1)[0]
    return (f"({link_body_sql(item)} AND EXISTS(SELECT 1 FROM subscription_items si"
            " JOIN subscriptions s ON s.id=si.subscription_id"
            f" WHERE si.item_key={ref} AND s.fulltext=1 AND {link_body_sql('s')}))")


def work_version(row) -> tuple[str, int, str, str, int]:
    """补抓这条链上的工作身份,取样和提交都过它(`fetch_pending` 取数、`_save` / `_fail` 写回)。
    五道一起,因为前三道都可以复原,而可复原的输入值不是一次工作的身份:

    - `content_hash` + `content_rev`:`grab_store.work_version` 原样。
    - `fulltext_url`(抓取目标):换链接(`kb.intake_diag.actions.relink`)不碰内容,不带它,
      旧地址的结果会写到新地址头上。
    - `life`(这一世):删掉又从同一个链接收回来时前三道可以逐字相同(见 `kb/feeds/schema.py`)。
    - `fulltext_gen`(这一代):地址 A→B→A 会复原,所以 `relink` 每次加一;人工放回队列
      (`fulltext.release` / `reopen`)也加一,之前发出去的请求回来不许重写挂起、不许扣额度。

    换地址、还额度不动 `content_rev`:别人手上那份内容工作(如手动重抓)不该因此作废。
    """
    return (*_content_version(row), row['fulltext_url'] or '',
            row['life'] or '', int(row['fulltext_gen'] or 0))


def queued_sql() -> tuple[str, list]:
    """「还排在正文补抓队列里」的判据,只有这一份。

    五个条件:①属于某条开了补抓的订阅(`_eligible`);②还没抓到过(`fulltext_at` 空);
    ③没有挂起(`fulltext_hold` 空);④确定失败的重试额度没用完;⑤没有被人搁置
    (`shelf.free_sql`;不带它,点了「暂缓」也照抓)。`unsettled_sql` 刻意不带 ⑤。

    ③ 和 ④ 是两件事:④ 是「对方真的拦着 / 连不上」的重试预算;③ 是「没能判断这一页是不是
    正文」,一次就挂起、不扣 ④ 的预算,出路是人看一眼(`held()` / `release()`)。

    `feed_items.key` 写全名:这段会被拼进别人的 WHERE(`registry.items`、`sync._export`)。
    """
    return (f"{_eligible()} AND {shelf.free_sql()} AND fulltext_at=''"
            " AND fulltext_hold='' AND fulltext_tries<?"), [MAX_TRIES]


def unsettled_sql() -> tuple[str, list]:
    """「这一条的正文还没定下来」—— 翻译那道闸门问的是这个,不是「还排着队吗」。

    两者差一个挂起态:挂起的条目不在队列里,但手里仍是 feed 给的壳,`release()` 之后可能被
    整条换掉;拿 `queued_sql` 当翻译闸门会把壳先译一遍、补上正文后再译一遍。
    导出那一侧刻意不用它:挂起的条目照旧按壳导出,正文补上后会重新导出。

    资格那一道(`_eligible`)排在整个并集外面:只排在「还排着队」那半边的话,关掉补抓之后
    挂起那半边仍然为真,这一条永久「没定下来」而没有任何出口。
    """
    return (f"{_eligible()} AND fulltext_at=''"
            " AND (fulltext_hold<>'' OR fulltext_tries<?)"), [MAX_TRIES]


def pending(kind: str) -> int:
    cond, args = queued_sql()
    with reg.db() as c:
        return c.execute(f'SELECT count(*) FROM feed_items WHERE kind=? AND {cond}',
                         (kind, *args)).fetchone()[0]



def held_sql(alias: str = 'feed_items') -> str:
    """「挂起等人看一眼」的判据,只有这一份(`held()` 和收录诊断面板共用,计数和列表必须
    同一档)。连同「没被搁置」一起:人点过暂缓的不该再出现在「等着人做」的清单里。

    `alias` 不接外部输入,理由同 `_eligible` 的 `ref`。
    """
    return (f"fulltext_hold<>'' AND fulltext_at='' AND {_eligible(alias + '.key')}"
            f" AND {shelf.free_sql(alias)}")


def exhausted_sql(alias: str = 'feed_items') -> tuple[str, list]:
    """「确定失败、重试预算用完」的判据,只有这一份(离开队列、按 feed 原本那份壳走完导出)。

    不许和挂起、和「还没轮到」统称「抓取中」:三者的下一步不同(等一轮 / 人看一眼 /
    人决定要不要再给一轮额度)。面板上的分组和计数见 `docs/decisions/intake-diagnostics.md`。

    写成 `>=` 而不是 `=`:存量库里有被手工改大的值,按相等判会把它们永久漏掉。
    """
    return (f"{_eligible(alias + '.key')} AND {shelf.free_sql(alias)}"
            f" AND {alias}.fulltext_at='' AND {alias}.fulltext_hold=''"
            f" AND {alias}.fulltext_tries>=?"), [MAX_TRIES]

