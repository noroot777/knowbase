# -*- coding: utf-8 -*-
"""「这一轮算哪些条目」的全部判据:队列、手动重试的射程,以及一次确认的凭证。

这里只回答「哪些条目算在里面」(纯判据 + 计数 + 点名),一个模型调用都没有;翻译本体、
取数循环、存盘和语言复判在 `translate.py`,这里的名字由它原样再导出。
"""

from __future__ import annotations

import hashlib

from kb.feeds import registry as reg
# 搁置那一道判据(`RETRY_SQL` 和 `manual_sql` 都要 AND 上它)。模块层 import 不成环:
# `shelf` 对 kb 的依赖全是函数内的延迟 import。
from kb.intake_diag import shelf


MAX_TRIES = 3


def queued_sql() -> tuple[str, list]:
    """「还排在翻译队列里」的判据,只有这一份。

    这些条目不按英文导出(否则索引、提取、检索、日报读的都是那份英文);试满 `MAX_TRIES`
    次仍然失败的离开这个集合、按原文导出。

    - 判据是 `translated_at`(`_save` 只在整条译成时写它),不是「有没有 body_zh」:
      只有标题的短动态译完之后 body_zh 仍是空串。
    - 被搁置的条目不算待翻译(`shelf.free_sql`;为什么加在这里而不是 `unsettled_sql`
      里,见那边)。
    - 正文还没定下来的条目不算待翻译,问的必须是 `fulltext.unsettled_sql`(含挂起态),
      不是 `fulltext.queued_sql`:否则同一条先按壳译一遍、补上正文再译一遍。
    """
    from kb.feeds import fulltext      # 函数内 import:两个模块互相认识对方的口径
    from kb.intake_diag import shelf
    cond, args = fulltext.unsettled_sql()
    return (f"lang='en' AND translated_at='' AND translate_tries<? AND NOT ({cond})"
            f" AND {shelf.free_sql()}",
            [MAX_TRIES, *args])



def pending(kind: str, source_id: int | None = None,
            only_manual: bool = False, conn=None) -> int:
    """还有多少条排在翻译队列里(判据和 `translate_pending` 共用)。

    `source_id` 给面板那颗按钮算射程,`only_manual` 给重试那一轮算「这一轮还剩几条」。
    """
    cond, args = queued_sql()
    if only_manual:
        cond += ' AND translate_manual=1'
    extra, eargs = _retry_where(source_id)
    sql = f'SELECT count(*) FROM feed_items WHERE kind=? AND {cond}{extra}'

    def run(c):
        return c.execute(sql, (kind, *args, *eargs)).fetchone()[0]

    if conn is not None:          # 调用方已经在一个读事务里(见 `stuck`):别另开
        return run(conn)          # 连接 —— 那次读就不在它那个快照里了
    with reg.db() as c:
        return run(c)


# 「手动重试」的射程:判成外文、还没有译文、而且试过至少一次的条目。
# - 含试满 `MAX_TRIES` 的那一批:它们已离开队列、按原文导出,这颗按钮是放回队列的唯一入口。
# - 判据是「试过至少一次」,不是「有错误信息」:`translate_error` 可能是空串。
# - 不含 `translate_tries=0` 的:它们会在同步时自动取走。
# - 带上「没有被搁置」(`shelf.free_sql`):这一段同时是按钮射程、`stuck()` 里
#   `shipped`/`exhausted` 的计数和面板「翻译重试已停止」那一档的判据。
RETRY_SQL = ("lang='en' AND translated_at='' AND translate_tries>0"
             f" AND {shelf.free_sql()}")


def _retry_where(source_id: int | None) -> tuple[str, list]:
    """手动重试的 WHERE 里按订阅收窄的那一半,只有这一份(计数和写回共用)。

    按钮的射程要跟着面板当前筛选的订阅收窄,否则会动用户没确认过的条目。
    """
    if not source_id:
        return '', []
    return (' AND key IN (SELECT item_key FROM subscription_items'
            ' WHERE subscription_id=?)', [source_id])


def stuck(kind: str, source_id: int | None = None) -> dict:
    """译不动的内容有多少条、其中几条已经按原文入库、最近一次是什么原因(给面板提示用)。

    `exhausted` 和 `shipped` 是两个问题,不许合并:前者是「射程里有几条已经离开队列」
    (确认框总量要把它们加回来),后者是「其中几条真的按原文落盘了」(面板那句「已按
    原文写进知识库」只能用它)。射程不许改用 `shipped`:`requeue_failed` 不看导出状态。
    """
    extra, eargs = _retry_where(source_id)
    # `exhausted` 要和点名集合(`manual_sql`)逐字同一个射程:它是确认框数字的一部分,
    # 口径一漂就是「说一个数、动另一批」。
    from kb.feeds import fulltext
    body_cond, body_args = fulltext.unsettled_sql()
    with reg.db() as c:
        # 两个数字、那句原因、那份指纹必须出自同一个数据库快照:legacy `isolation_level`
        # 下 SELECT 不开事务,几次读之间能插进别人的提交,确认框的数字和指纹就对不上。
        # `BEGIN DEFERRED` 把这个连接钉在一个快照上(WAL 下读不挡写)。
        c.execute('BEGIN DEFERRED')
        row = c.execute(
            f'SELECT count(*) AS failed,'
            f' sum(translate_tries>=? AND NOT ({body_cond})) AS exhausted,'
            f" sum(translate_tries>=? AND exported_hash<>'') AS shipped"
            f' FROM feed_items WHERE kind=? AND ({RETRY_SQL}){extra}',
            (MAX_TRIES, *body_args, MAX_TRIES, kind, *eargs)).fetchone()
        # 原因取最近抓回来的那一条的非空错误。
        why = c.execute(
            f'SELECT translate_error FROM feed_items WHERE kind=? AND ({RETRY_SQL})'
            f"{extra} AND translate_error<>'' ORDER BY fetched_at DESC, key LIMIT 1",
            (kind, *eargs)).fetchone()
        sig = scope_signature(kind, source_id, conn=c)
        # 还排在队列里的有几条:按订阅收窄、不跟搜索词走(它是按钮的射程说明)。
        # `conn=c` 不能省:另开连接读就不在这个快照里了。
        queued = pending(kind, source_id, conn=c)
    return {'failed': row['failed'] or 0, 'shipped': row['shipped'] or 0,
            'exhausted': row['exhausted'] or 0, 'sig': sig,
            'reason': (why['translate_error'] if why else '')[:300],
            'queued': queued}


def manual_sql() -> tuple[str, list]:
    """「这一轮用户点名要译的」的射程,只有这一份:这个来源(或这一条订阅)里所有还没有
    译文、而且现在就译得了的外文条目。

    - 比 `RETRY_SQL` 宽是有意的:没轮到的普通积压(`translate_tries=0`)也要标记 ——
      重试那条路只译带标记的条目(`only_manual`)。
    - 正文还没定下来的条目一个都不许标记(付费边界):补抓和翻译在同一轮里先后跑,带着
      标记的条目补完正文当场被取走,超出确认框的数字。少译一条是如实的。
    - 搁置的条目一个都不许标记(`shelf.free_sql`):这份射程同时是 `scope_signature`
      (确认框的指纹)和 `requeue_failed`(真正点名)的口径。
    """
    from kb.feeds import fulltext      # 函数内 import:两个模块互相认识对方的口径
    cond, args = fulltext.unsettled_sql()
    return (f"lang='en' AND translated_at='' AND NOT ({cond})"
            f" AND {shelf.free_sql()}"), list(args)


# 点名标记的清场语句。`requeue_failed`(开工前作废上一轮)和 `clear_manual`
# (收工后收掉这一轮)共用这一份 —— 两头问的是同一个问题:「库里还留着谁的标记」。
_CLEAR_MANUAL = ('UPDATE feed_items SET translate_manual=0'
                 ' WHERE kind=? AND translate_manual=1')


class ScopeChanged(Exception):
    """确认那一刻的候选集合,和真要动手时的不是同一批。"""


def scope_signature(kind: str, source_id: int | None = None, conn=None) -> str:
    """「这一轮会动哪几条」的指纹。确认框弹出时算一次,真要动手时再算一次。

    口径就是 `manual_sql()`,和确认框的数字(`stuck` 的 `queued` + `exhausted`)同一批。
    按成员而不是条数算:范围固定后集合仍会变(订阅设置变了、一条译完同时一条新抓回来),
    宁可多拒一次,不许多译一条。指纹不落盘,活不过这一轮。
    """
    cond, cargs = manual_sql()
    extra, eargs = _retry_where(source_id)
    sql = f'SELECT key FROM feed_items WHERE kind=? AND ({cond}){extra} ORDER BY key'
    args = (kind, *cargs, *eargs)

    def run(c):
        keys = [r[0] for r in c.execute(sql, args)]
        # 带上条数:它是人读得懂的那一半(日志里能看出是 1 变 2 还是 2 变 1)。
        return f"{len(keys)}:{hashlib.sha1('|'.join(keys).encode()).hexdigest()[:16]}"

    if conn is not None:          # 调用方已经在一个(写)事务里:别另开连接 ——
        return run(conn)          # 那次 SELECT 就和这次写入不在同一个快照里了
    with reg.db() as c:
        return run(c)


def requeue_failed(kind: str, source_id: int | None = None,
                   scope_sig: str = '') -> int:
    """把这个来源(或这一条订阅)里还没译的条目点名放到队首。返回点了几条。

    三件事缺一不可:
    ①额度清零 —— 试满 `MAX_TRIES` 的那批否则永远选不到(见 `RETRY_SQL`);
    ②置 `translate_manual` —— 排序:额度清零后这一批否则排到队尾,积压超过一轮上限时
      一条都轮不到;射程:重试那一轮只译带标记的条目,这是付费边界(取数按整个 kind 取,
      只有标记能把确认的范围带到 `translate_pending`);
    ③作废上一轮留下的点名(见函数体)。

    不动 `exported_hash`:那批英文此刻就在 vault 里,等 `_save` 真拿到译文时它自己清。
    `scope_sig` 非空而候选集合变了时抛 `ScopeChanged`,一条都不点名。
    """
    extra, eargs = _retry_where(source_id)
    cond, cargs = manual_sql()
    with reg.db() as c:
        # 判据和写入在同一个写事务里:`BEGIN IMMEDIATE` 先拿写锁,指纹校验和点名之间
        # 没有别的写入方。
        c.execute('BEGIN IMMEDIATE')
        # 先把上一轮的点名作废,和这一次的点名在同一个事务里:进程被 kill 的那一轮
        # `clear_manual` 跑不到,残留标记和本次写下的无法区分,会被当成本次授权取走。
        # 清场的射程是整个 kind(不含别的 kind),不只是本次范围。
        # 由此「库里的 `translate_manual=1` 全都是本轮写的」是不变量,不必另存运行身份。
        c.execute(_CLEAR_MANUAL, (kind,))
        # 确认那一刻的那一批和此刻不是同一批(见 `scope_signature`)就一条都不点名;
        # 清场照旧提交(旧标记不许留着)。空指纹 = 调用方没有确认快照(脚本直调),放行。
        if scope_sig:
            now = scope_signature(kind, source_id, conn=c)
            if now != scope_sig:
                c.commit()
                raise ScopeChanged(
                    f'这个范围里等着译的内容在确认之后变过了（确认时 {scope_sig}'
                    f'，现在 {now}），这一轮一条都没译。请回面板看一眼新的条数，'
                    '再点一次。')
        cur = c.execute(
            "UPDATE feed_items SET translate_tries=0, translate_error='',"
            f' translate_manual=1 WHERE kind=? AND ({cond}){extra}',
            (kind, *cargs, *eargs))
        return cur.rowcount or 0


def clear_manual(kind: str) -> int:
    """把这个来源的点名标记全部收掉。返回收了几条。

    标记是一次性的:不收的话下一次同步仍只盯着这批,残留标记还会把别的订阅的条目带进
    `only_manual` 的射程。必须排在整轮翻译之后,无论成败都要跑(译成的由 `_save` 自己清)。
    进程被 kill 时它跑不到,兜底是开工前 `requeue_failed` 里那次清场。
    """
    with reg.db() as c:
        cur = c.execute(_CLEAR_MANUAL, (kind,))
        return cur.rowcount or 0
