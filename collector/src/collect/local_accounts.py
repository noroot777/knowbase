"""从本机绿泡泡的公众号会话里找订阅候选:加一个号不必登录公众平台。

归属(`__biz`,也就是库里的 fakeid)优先从发现索引 `local_wechat_articles` 里取:
那张表每轮本地采集顺手建,覆盖本机所有公众号会话(不只订阅的)。
索引里没有的才现翻它的推送,只翻查询命中的、且有上限 —— 翻一个号是一次读取器
子进程调用。
"""

from __future__ import annotations

import hashlib

from src.crawler.local_wechat import LocalReader, LocalReaderError, session_biz

# 一次 discover 最多现场解析几个会话的归属。只在给了查询词时才会用到。
RESOLVE_LIMIT = 12
# 返回多少条候选。面板上总是带着查询词,这个上限只在终端里裸列时起作用。
MAX_ROWS = 200


def _table(username: str) -> str:
    """会话 → 它在 message 库里的 Msg 表名(与 LocalPushSource 同一个口径)。"""
    return "Msg_" + hashlib.md5(username.encode()).hexdigest()


def indexed_biz(conn) -> dict[str, str]:
    """发现索引里「Msg 表 → __biz」的映射。

    同一张表对应多个 biz 时取文章条数多的那个(升序遍历、后写覆盖)。
    """
    rows = conn.execute(
        "SELECT source_key, biz, COUNT(*) AS n FROM local_wechat_articles "
        "GROUP BY source_key, biz ORDER BY n"
    ).fetchall()
    return {r["source_key"].split(":", 1)[1]: r["biz"] for r in rows}


def discover(repo, query: str = "", *, reader=None,
             resolve_limit: int = RESOLVE_LIMIT) -> list[dict]:
    """本机公众号会话 → 订阅候选,按最近有推送排在前面。

    每行:name(绿泡泡里显示的名字)、username(gh_ 开头的会话号)、fakeid
    (`__biz`,解不出来是空串)、subscribed(已经在订阅列表里)、stored_name
    (已订阅时库里存的档案键,可能是个旧名字)、last_at、probe。

    `probe` 说明 fakeid 是怎么来的 / 为什么为空:`index` / `live` 解出来了;`none`
    翻过它的推送、确实没有可解析的图文;`unchecked` 这一次压根没翻(裸列时一个都
    不翻,给了查询词也只翻前 `resolve_limit` 个);`error` 这条会话读不动。
    后两档不许说成「没有图文」—— 那是没做过的结论。
    """
    reader = reader or LocalReader()
    reader.check()
    sessions = reader.accounts()
    index = indexed_biz(repo.conn)
    subscribed = {r["fakeid"]: r["name"] for r in repo.conn.execute(
        "SELECT name, fakeid FROM accounts WHERE removed=0 AND fakeid<>''")}

    q = (query or "").strip().lower()
    rows = []
    for session in sessions:
        username = session.get("username") or ""
        name = (session.get("display_name") or "").strip()
        if q and q not in name.lower() and q not in username.lower():
            continue
        biz = index.get(_table(username), "")
        rows.append({"name": name, "username": username, "fakeid": biz,
                     "probe": "index" if biz else "unchecked",
                     "last_at": int(session.get("last_timestamp") or 0)})
    rows.sort(key=lambda r: -r["last_at"])
    del rows[MAX_ROWS:]

    if q:
        budget = resolve_limit
        for row in rows:
            if row["fakeid"] or budget <= 0:
                continue
            budget -= 1
            try:
                # 坏推送跳过继续往下找,别让一条解析不了的消息把这个号判死。
                row["fakeid"] = session_biz(reader, row["username"],
                                            lambda _message: None) or ""
                row["probe"] = "live" if row["fakeid"] else "none"
            except LocalReaderError:
                # 单个会话读不动不该让整次搜索失败:它只是这一次解不出归属。
                row["probe"] = "error"

    for row in rows:
        row["subscribed"] = bool(row["fakeid"]) and row["fakeid"] in subscribed
        row["stored_name"] = subscribed.get(row["fakeid"], "")
    return rows


def refresh_display_names(repo, *, reader=None) -> int:
    """用本机会话列表上的名字核对订阅号的显示名,返回改了几个。

    会话列表上就是绿泡泡此刻显示的名字:零请求、不限于发了新文章的号,不需要节流。
    只改 `display_name`,绝不动 `name`:后者是主键,`articles.account_name` 是
    指向它的外键,已导出的 vault 目录也按它归档。
    """
    reader = reader or LocalReader()
    index = indexed_biz(repo.conn)
    live = {}
    for session in reader.accounts():
        biz = index.get(_table(session.get("username") or ""))
        name = (session.get("display_name") or "").strip()
        if biz and name:
            live[biz] = name
    changed = 0
    rows = repo.conn.execute(
        "SELECT name, fakeid FROM accounts WHERE removed=0 AND fakeid<>''").fetchall()
    for row in rows:
        display = live.get(row["fakeid"])
        if display and repo.set_account_display_name(row["name"], display):
            changed += 1
    return changed
