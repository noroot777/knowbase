# -*- coding: utf-8 -*-
"""可撤销的搁置:「暂缓」和「不再收录」各一档,都只影响被点名的那一条。

硬约束在 `docs/decisions/intake-diagnostics.md` 第一节,改这块之前先读。

它不是 `kb/feeds/exclusion.py`(那一份是永久移除,没有撤销路径,不能拿来冒充「可恢复的不再
收录」)。这一份不碰正文、条目行和文件,只在一张旁表上记一句「这一条先别动」;恢复 = 删掉
那一行,条目回到搁置前逐字相同的状态(搁置不改任何 `fulltext_*` / `translate_*` 列)。

两种身份各有自己那一列:
- 「哪一世的内容」= `feed_items.life`(不可复用,见 `kb/feeds/schema.py`)。`item_key` 按网址
  算,删掉重收后 key 不变;`fetched_at` / `content_rev` 是可重复的本地状态,当不了身份。
- 「这一世的哪一次决定」= `decision_id`(每次 `shelve` 新发一个,改写也新发)。恢复要绑它,
  否则会把后来那次决定一起取消;`created_at` 只记到秒,顶不了这个用。

认不出来就当「没有搁置」(`item_life<>''` 那一道):重收回来的是全新的待办,不许继承上一世的
决定。上一世留下的行留着不碍事,下次对同一个 key 搁置时由 `ON CONFLICT` 原地改写。
"""
from __future__ import annotations

import secrets

SCHEMA = '''
CREATE TABLE IF NOT EXISTS feed_item_shelf (
 item_key TEXT PRIMARY KEY, kind TEXT NOT NULL, decision TEXT NOT NULL,
 reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
 -- 排在最后,和老库 ALTER 补出来的列序一致(见 `kb/feeds/schema.py`)。
 -- 前两列是上一版的「哪一世」判据,现在**只留着不读**(元规则:迁移只增不减),
 -- 身份改认 `item_life`;它们仍然照写,人工排查时能看出这一世是什么时候收的。
 item_fetched_at TEXT NOT NULL DEFAULT '', content_rev INTEGER NOT NULL DEFAULT 0,
 item_life TEXT NOT NULL DEFAULT '', decision_id TEXT NOT NULL DEFAULT ''
);
'''

#: 两档搁置。面板上分开显示,不许合并成一句「已处理」,都不计为解决。
SNOOZE = 'snooze'
EXCLUDE = 'exclude'
DECISIONS = (SNOOZE, EXCLUDE)


def _match(alias: str) -> str:
    """「这一行搁置记录说的就是这一世的这一条」—— 搁置的身份判据只有这一份,三处读都过它:
    `live_sql`(算哪一档)、`free_sql`(四族队列的准入)、`row_sql`(列表和详情上的标记)。

    `alias` 是外层 `feed_items` 在调用方语句里的名字(`feed_items` 或 `fi`),不接外部输入。
    """
    return (f"sh.item_key={alias}.key AND sh.item_life<>''"
            f" AND sh.item_life={alias}.life")


def live_sql(alias: str = 'feed_items') -> str:
    """「这一条此刻真的被搁置着」。"""
    return f'EXISTS(SELECT 1 FROM feed_item_shelf sh WHERE {_match(alias)})'


def since_sql(alias: str = 'feed_items') -> str:
    """「这一条此刻搁置着,而且那次决定是在 `?` 之后做的」(面板的回看窗口用)。原地改写会
    刷新 `created_at`,所以比的是最近一次决定的时刻。"""
    return ('EXISTS(SELECT 1 FROM feed_item_shelf sh'
            f' WHERE {_match(alias)} AND sh.created_at>=?)')


def free_sql(alias: str = 'feed_items') -> str:
    """「这一条没有被搁置」。补抓、翻译、待办、以及导出四族判据都要 AND 上它。

    导出那一道是承重处:交付层的判据是队列的反集(`sync._export` 的 `AND NOT (...queued_sql())`),
    往队列里加的正向筛选在那头会取反成放行 —— 离开某个队列不等于获准进入下一环节。
    `fulltext.unsettled_sql` 是例外,刻意不带它:带上之后被暂缓、正文还是跳转壳的条目会变成
    「正文已定」、排进翻译队列(见那个函数的说明)。
    """
    return 'NOT ' + live_sql(alias)


def admitted(key: str) -> bool:
    """派发前的最后一道:这一条此刻还获准为它做事吗。判据只有 `free_sql` 那一份。

    给补抓和翻译两个 worker 用:它们取样一批、再逐条发请求,不能把「取样时获准」当成「整批
    一直获准」。它和写回那道判据两道都要:这一道管「别开始」,写回那道管「这次结果算不算」
    (`fulltext._save` / `_fail` 的 WHERE,以及 `sync._export` 那一句)。
    这一问返回之后、请求发出之前搁置仍可能落下,这一瞬关不掉;那时补抓那一侧被写回判据拒掉,
    翻译那一侧按已经付过钱收下(理由在 `fulltext._save` 末尾),交付层保证它进不了知识库。
    """
    from kb.feeds import registry as reg

    with reg.db() as c:
        return bool(c.execute(
            f'SELECT 1 FROM feed_items WHERE key=? AND {free_sql()}',
            (key,)).fetchone())


def row_sql(alias: str = 'feed_items') -> str:
    """列表和详情要显示的那几列(逗号起头,直接拼在 SELECT 列表后面)。和 `live_sql` 认的是
    同一世(`_match`);`shelf_decision_id` 带出去是为了让恢复绑得住「这一次决定」。"""
    def pick(column: str, name: str) -> str:
        return (f' (SELECT {column} FROM feed_item_shelf sh'
                f' WHERE {_match(alias)}) AS {name}')
    return ',\n' + ',\n'.join([
        pick('decision', 'shelf_decision'),
        pick('reason', 'shelf_reason'),
        pick('created_at', 'shelf_at'),
        pick('decision_id', 'shelf_decision_id'),
    ])


def shelve(keys, kind: str, decision: str, reason: str = '', lives=None) -> dict:
    """把这几条搁置起来。返回真写进去了哪几条(不是整份请求)和各自那次决定的编号。

    判据都在写语句自己的 WHERE 里:`kind` 约束写入本身(请求体里的 key 不一定属于路由上那个
    kind);这一世的身份也在同一条语句里现取,不先 SELECT 再写。`rowcount==0` 就是拒绝信号。
    `lives` 是人勾选那一刻这几条各在第几世(`{key: life}`,口径在 `warrant.life_sql`):列表
    开着时这条被删掉又收回来,决定不许按在新一世上。带了就 AND 进同一条语句;没带照旧。
    """
    if decision not in DECISIONS:
        raise ValueError('未知的搁置方式')
    from kb.feeds import registry as reg
    from kb.intake_diag import warrant

    done, ids = [], []
    with reg.db() as c:
        for key in keys:
            rid = secrets.token_hex(16)
            life_cond, life_args = warrant.life_sql(warrant.life_of(lives, key))
            if c.execute(
                'INSERT INTO feed_item_shelf'
                ' (item_key,kind,decision,reason,created_at,item_fetched_at,content_rev,'
                '  item_life,decision_id)'
                ' SELECT key,kind,?,?,?,fetched_at,content_rev,life,? FROM feed_items'
                f' WHERE key=? AND kind=? AND ({life_cond})'
                ' ON CONFLICT(item_key) DO UPDATE SET decision=excluded.decision,'
                ' reason=excluded.reason,created_at=excluded.created_at,'
                ' item_fetched_at=excluded.item_fetched_at,content_rev=excluded.content_rev,'
                ' item_life=excluded.item_life,decision_id=excluded.decision_id',
                    (decision, str(reason)[:300], reg.now(), rid, key, kind,
                     *life_args)).rowcount:
                done.append(key)
                ids.append(rid)
    return {'shelved': len(done), 'keys': done, 'decisions': ids}


def release(keys, kind: str, decisions=()) -> int:
    """恢复这几条:删掉搁置记录。返回真删掉了几行。

    `decisions` 和 `keys` 一一对应,判据在 DELETE 自己的 WHERE 里:取消的是「那一次」决定
    (只按 key 删会把后来改过的决定一起取消),`rowcount==0` = 这颗按钮已经失效。缺编号时一律
    拒绝,不退化成按 key 删。`item_life` 也在同一条 WHERE 里:上一世留下的行还在表上,不带它
    的话从没被搁置过的重收内容会报「已恢复 1 条」。`kind` 同样约束写入本身。
    """
    from kb.feeds import registry as reg

    wanted = list(keys)
    ids = list(decisions)
    if len(ids) != len(wanted):
        raise ValueError('恢复请求里缺少对应那次决定的编号，没有恢复任何内容；'
                         '请刷新再看一次')
    done = 0
    with reg.db() as c:
        for key, rid in zip(wanted, ids):
            done += c.execute(
                'DELETE FROM feed_item_shelf WHERE item_key=? AND kind=? AND decision_id=?'
                " AND item_life<>'' AND item_life=(SELECT life FROM feed_items"
                ' WHERE key=feed_item_shelf.item_key)',
                (key, kind, str(rid))).rowcount
    return done


def live_decisions(ids) -> list[str]:
    """这几个决定编号里,哪几个此刻还按在这一世上(`_match`)。给处理记录那颗「恢复」用:
    按钮的可点性和 `release` 真能删掉的行问的必须是同一句话,只查「还在表上」不够。"""
    wanted = [str(one) for one in dict.fromkeys(ids) if one]
    if not wanted:
        return []
    from kb.feeds import registry as reg

    slots = ','.join('?' for _ in wanted)
    with reg.db() as c:
        rows = c.execute(
            'SELECT sh.decision_id FROM feed_item_shelf sh JOIN feed_items'
            f' ON {_match("feed_items")}'
            f' WHERE sh.decision_id IN ({slots})', wanted).fetchall()
    return [row[0] for row in rows]
