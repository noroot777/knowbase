# -*- coding: utf-8 -*-
"""补抓这条链上的人工出口:看挂起了哪几条、把挂起的放回队列、把额度耗尽的额度还回去。

自动补抓那一轮(取数、抓取、写回、存量清理)在 `fulltext.py`;这里是人发起的三件事,
一次网络请求都没有。名字由 `fulltext` 原样再导出(`fulltext.held()` / `release()` /
`reopen()`)。

硬约束见 `docs/decisions/fulltext.md`;搁置和点名重试那两道见
`docs/decisions/intake-diagnostics.md`。
"""
from __future__ import annotations

from kb.feeds import registry as reg
from kb.feeds.fulltext_scope import _eligible, exhausted_sql, held_sql
from kb.intake_diag import shelf


def held(kind: str) -> list[dict]:
    """挂起等人看一眼的那几条:判出了证据不足,自己不会再抓,人点一次 `release()` 放回队列。

    判据三条都要(`held_sql`,和 `queued_sql` 第一条同源):
    - `fulltext_hold<>''` —— 挂着一个没答案的问题;
    - `fulltext_at=''` —— 还没补到全文(冗余带:宁可少列一条);
    - 这条订阅现在还开着补抓 —— 否则 `release()` 放回队列是句空话。不许替用户把那个
      开关打开。

    不要求额度用完:挂起这一档不扣额度(`_fail` 的 `count=False`),一次就离开队列。
    """
    with reg.db() as c:
        return [dict(r) for r in c.execute(
            "SELECT key,url,title,fulltext_hold,fulltext_tries FROM feed_items fi"
            f" WHERE kind=? AND {held_sql('fi')}"
            " ORDER BY fetched_at DESC, key", (kind,)).fetchall()]


def release(keys, kind: str | None = None, lives=None) -> int:
    """人工出口:把补抓额度还给这几条,放回队列。返回真放回去了几条。

    判据全待在 UPDATE 自己的 WHERE 里(和补抓 worker 是两个写入方),`rowcount==0` 不是失败:
    - `fulltext_at=''`:这期间已经补到全文的不用管了;
    - 这条订阅还开着补抓(和 `held()` 同源):关掉之后放行是句空话,也不许替用户打开;
    - `fulltext_hold<>''`:统计按实际写入结果报,否则重复的 key、没挂起过的也算「恢复成功」。
      同一个 key 重复出现由这条覆盖,不另做去重。

    清的是额度和待办,正文一个字节都不碰。`fulltext_tries` 一起清 0(否则回到队列立刻
    撞上满额度),`fulltext_error` 一起清(否则面板显示一条已作废的失败原因)。
    `fulltext_gen=fulltext_gen+1`:放回队列 = 发一轮新的工作机会,在它之前发出去的请求
    回来 `rowcount==0`,不会把 hold 重新写上或扣掉刚还的额度(`work_version` 比这一列)。
    代次只增不复用;`fulltext_tries` / `fulltext_hold` 不能充当代次(清完和「从没挂起过」
    逐字相同)。

    `kind`:可选的来源范围,HTTP 调用点用 —— 请求体里的 key 不一定属于路由上的 kind,
    范围要约束写入本身。CLI 刻意不传(`--release <key>` 按 key 跨来源)。
    `lives`:`{key: life}`,人看着的那一世(`kb.intake_diag.warrant.life_sql`)。带了就 AND
    进 WHERE:这条被删掉又从同一个链接收回来时,不作用在新一世上。没带照旧。
    """
    from kb.intake_diag import warrant

    done = 0
    with reg.db() as c:
        for key in keys:
            life_cond, life_args = warrant.life_sql(warrant.life_of(lives, key))
            sql = ("UPDATE feed_items SET fulltext_tries=0,fulltext_hold='',fulltext_error='',"
                   'fulltext_gen=fulltext_gen+1'
                   f" WHERE key=? AND fulltext_at='' AND fulltext_hold<>'' AND {_eligible()}"
                   f" AND {shelf.free_sql()} AND ({life_cond})")
            args: list = [key, *life_args]
            if kind is not None:
                sql += ' AND kind=?'
                args.append(kind)
            done += c.execute(sql, args).rowcount
    return done


def reopen(keys, kind: str, lives=None) -> dict:
    """把点名的这几条放回补抓队列 —— 挂起的解挂、额度耗尽的还额度。

    「问题与待办」那两颗按钮(「仅重新排队」和「立即执行」)共用这一份口径。两档走各自的
    既有通道:挂起 → `release()`;额度耗尽 → 还额度,资格由 `exhausted_sql` 判。
    判据一律待在 UPDATE 自己的 WHERE 里;返回实际写入结果。
    `lives`:确认那一刻这几条各在第几世,两档都要带上(见 `release`)。
    """
    from kb.intake_diag import warrant

    reg.check_kind(kind)
    wanted = list(dict.fromkeys(keys))
    done = {'released': 0, 'body': 0}
    if not wanted:
        return done
    done['released'] = release(wanted, kind=kind, lives=lives)
    cond, cargs = exhausted_sql()
    with reg.db() as c:
        for key in wanted:
            life_cond, life_args = warrant.life_sql(warrant.life_of(lives, key))
            done['body'] += c.execute(
                # 代次加一,理由同 `release`:那之前发出去的请求回来不许扣掉刚还回去的这一次。
                "UPDATE feed_items SET fulltext_tries=0,fulltext_error='',"
                'fulltext_gen=fulltext_gen+1'
                f' WHERE key=? AND kind=? AND ({cond}) AND ({life_cond})',
                (key, kind, *cargs, *life_args)).rowcount
    return done
