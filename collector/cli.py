#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""公众号采集器命令行入口 —— 一次性任务,跑完就退,不常驻。

    python -m cli status                           健康状况(JSON)
    python -m cli collect                          日常增量采集
    python -m cli collect --since 2026-08-01 --until 2026-08-26 [--targets a,b]
    python -m cli export [--no-images]             导出到 obsidian
    python -m cli accounts list                    看订阅的公众号
    python -m cli accounts discover [关键词]       从本机已关注的号里找候选
    python -m cli accounts add <名字> [--fakeid X] 加入订阅
    python -m cli accounts remove <名字>
    python -m cli accounts enable|disable <名字>   是否参与采集
    python -m cli articles drop --id <文章 id> [--account <名字>]
                                                   这一篇不再采集(拉黑身份)

文章从本机绿泡泡数据库里已同步的推送发现,正文按文章链接抓。不需要登录
公众平台,也不需要任何代理或逐号凭证。

输出协议:stdout 只出 NDJSON(每行一个事件),给上游程序解析;
人类可读的提示一律走 stderr。这样同一个命令既能给知识库管道调,也能手敲。

退出码:0 正常 / 1 一般错误 / 2 本机数据库读不了
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

EXIT_OK, EXIT_ERROR = 0, 1


def emit(event: dict) -> None:
    """一个事件一行,立即 flush——上游是边读边显示进度的。"""
    print(json.dumps(event, ensure_ascii=False), flush=True)


def info(*parts) -> None:
    print(*parts, file=sys.stderr, flush=True)


def _pad(text: str, width: int) -> str:
    """按显示宽度补空格。中日韩字符占两格,用 len() 对齐会歪。"""
    shown = sum(2 if ord(c) > 0x2E80 else 1 for c in text)
    return text + " " * max(1, width - shown)


# ── status ──────────────────────────────────────────────────────────────────────

def cmd_status(args) -> int:
    from src.collect.local_runner import local_status

    emit(local_status())
    return EXIT_OK


# ── collect ─────────────────────────────────────────────────────────────────────

def cmd_collect(args) -> int:
    from src.collect.local_runner import collect

    since, until = args.since or "", args.until or ""
    if bool(since) != bool(until):
        info("错误:--since 和 --until 必须同时给")
        return EXIT_ERROR
    if since:
        from datetime import date
        try:
            dates = [date.fromisoformat(d) for d in (since, until)]
            if dates[0] > dates[1] or [d.isoformat() for d in dates] != [since, until]:
                raise ValueError
        except ValueError:
            info("错误:日期须为 YYYY-MM-DD，且起始日期不能晚于结束日期")
            return EXIT_ERROR
    targets = [t.strip() for t in (args.targets or "").split(",") if t.strip()]

    result = collect(emit, targets=targets or None, since=since, until=until,
                     round_key=args.round or "")
    info(f"采集完成:新增 {result['new_articles']} 篇"
         + (f",{len(result['errors'])} 个号失败" if result["errors"] else ""))
    return EXIT_ERROR if result["errors"] else EXIT_OK


# ── export ──────────────────────────────────────────────────────────────────────

def cmd_export(args) -> int:
    """导出到 obsidian。转调现成脚本,它自己会打进度。"""
    with tempfile.TemporaryDirectory(prefix="gzh-export-") as tmp:
        report = Path(tmp) / "report.json"
        argv = [sys.executable, str(ROOT / "scripts" / "export_obsidian.py"),
                "--report", str(report)]
        if args.no_images:
            argv.append("--no-images")
        proc = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True)
        # 脚本的输出是人类可读的行,原样转到 stderr;结构化结果自己 emit
        if proc.stdout:
            info(proc.stdout.rstrip())
        if proc.returncode != 0:
            info(proc.stderr.rstrip()[-500:])
            emit({"stage": "export", "status": "error",
                  "detail": (proc.stderr or proc.stdout).rstrip()[-300:]})
            return EXIT_ERROR
        fails = _no_body_items(report, proc.stdout)
    items, out, torn = _export_receipt(proc.stdout)
    tail = [l for l in proc.stdout.splitlines() if "完成" in l]
    event = {"stage": "export", "status": "ok",
             "detail": tail[-1].replace("[export] ", "") if tail else "完成",
             "no_body": fails, "out": out}
    # 清单完整才给这个键。缺键就是「说不出来」,上层照旧报「不可确认」
    # (口径在 kb/collectors/wechat_local.py 的 `_receipt`)。
    if not torn:
        event["items"] = items
    emit(event)
    return EXIT_OK


def _item_text(value):
    """`[item]` 行里一个文本字段:读得懂给它,读不懂给 `None`。

    键没给算空串(「说不清」,合法答案)。不许 `str()` 糊过去:`str(None)` 是非空
    字符串,当抓取身份交上去会被归进「确定不是这一轮抓的」。
    口径与 `kb/fetch_rounds.py` 的 `text_field` 各抄一份,**改一边要同步改另一边**。
    """
    if value is None:
        return ""
    return value if isinstance(value, str) else None


def _export_receipt(stdout: str) -> tuple[list[dict], str, bool]:
    """这一轮真写下去的那几篇(每篇带身份)、输出目录、清单是否残缺 `torn`。

    脚本逐篇打一行 `  [item] {"id": …, "round": …, "name": "<天>/<文件名>"}`,知识库拿
    它当成果回执(口径在 `kb/collectors/__init__.py` 的 materialize 契约)。
    只认 `[item]` 这一份清单,不另收路径清单。
    `torn`:有一行读不懂就作废整份清单,不许跳过它接着收 —— 少记的清单会被上层
    当确定值用。
    """
    items, out, torn = [], "", False
    for line in stdout.splitlines():
        if line.startswith("  [item] "):
            try:
                one = json.loads(line[len("  [item] "):])
            except ValueError:
                one = None
            fields = one if isinstance(one, dict) else {}
            got = {k: _item_text(fields.get(k)) for k in ("id", "round", "name")}
            # 不是字典、名字空着、哪个字段读不懂,三种一律整份作废。
            if None in got.values() or not got["name"].strip():
                torn = True
                continue
            items.append(got)
        elif line.startswith("[export] 输出目录: "):
            out = line[len("[export] 输出目录: "):].strip()
    return items, out, torn


def _no_body_items(report: Path, stdout: str) -> list[dict]:
    """这一轮因为没正文而没导出的那几篇。每条 `{name, id, account, title, link}`。

    先读结构化报告,读不出来才退回解析 stdout 那行「无正文,跳过 账号 · 标题」。
    退回那一档只给 `name`、不给身份(标题会重名,反查会指到另一篇),上游据此
    显示成不可点、不可删;但不许让这几条整个消失。
    """
    try:
        items = json.loads(report.read_text(encoding="utf-8"))["no_body"]
    except (OSError, ValueError, KeyError, TypeError):
        items = None
    if isinstance(items, list):
        out = []
        for one in items:
            if not isinstance(one, dict):
                continue
            account, title = str(one.get("account") or ""), str(one.get("title") or "")
            out.append({"name": f"{account} · {title}".strip(" ·"),
                        "id": str(one.get("id") or ""), "account": account,
                        "title": title, "link": str(one.get("link") or "")})
        return out
    return [{"name": line.split("无正文,跳过", 1)[1].strip(),
             "id": "", "account": "", "title": "", "link": ""}
            for line in stdout.splitlines() if "无正文,跳过" in line]


# ── articles ────────────────────────────────────────────────────────────────────

def cmd_articles(args) -> int:
    """这一篇不再采集:删掉它,并把它的身份记进黑名单。

    幂等:重复点一次、或者它已被另一条路径删掉,都不报红。
    但「库里没有这一行」不等于「它已经被永久排除」,见 `_drop_missing`。
    """
    from src.db.repository import ArticleRepository
    from src.utils.article_identity import article_identity, exclusion_keys, existing_article_id

    if args.action == "resolve":
        return _resolve_article(args)
    if args.action != "drop":
        return _fail(f"不认识的操作「{args.action}」", args.json)
    if not args.id:
        return _fail("需要给文章 id(--id)", args.json)
    link = getattr(args, "link", "") or ""
    with ArticleRepository() as repo:
        row = repo.conn.execute(
            "SELECT id, account_name, title, link FROM articles WHERE id=?", (args.id,)
        ).fetchone()
        if row is None and link:
            # 「按这个 ID 查不到」不等于「库里没有这一篇」:同一原文可能以另一个档案
            # ID 保存。不按链接再找一遍,库里那一行会留着、下一趟导出照旧写进知识库。
            # 找到了就走常规删除(归属照旧核对),不走 `_drop_missing`。
            alias = existing_article_id(repo, link)
            if alias:
                row = repo.conn.execute(
                    "SELECT id, account_name, title, link FROM articles WHERE id=?",
                    (alias,),
                ).fetchone()
        if row is None:
            return _drop_missing(repo, args.id, link, args.json)
        # 归属对不上一律拒:两边说的不是同一篇,删下去就是删错文章。
        if args.account and row["account_name"] != args.account:
            return _fail(
                f"这一篇属于「{row['account_name']}」，与给定的"
                f"「{args.account}」对不上，没有改动", args.json)
        if link and article_identity(link) != article_identity(row["link"]):
            return _fail("文章标识与原文链接不符，没有改动", args.json)
        repo.remove_article(row["id"], row["account_name"])
        # 请求方给的那组键一并记进名单:`remove_article` 只记它删掉的那个档案 ID,
        # 而上面删的可能是另一个 ID;不补记,换个通道再发现同一篇时挡不住。
        # 名单里存的键 = `exclusion_keys` 那一组,与写入/发布侧同一份。
        repo.exclude_identities(*exclusion_keys(args.id, link))
        repo.commit()
    detail = f"已移除,以后不再采集:{row['account_name']} · {row['title']}"
    if args.json:
        emit({"ok": True, "detail": detail, "removed": True})
    else:
        info(detail)
    return EXIT_OK


def _resolve_article(args) -> int:
    from urllib.parse import urlparse

    from src.db.repository import ArticleRepository
    from src.utils.article_identity import existing_article_id, stable_article_id

    link = args.link or ""
    stable_id = stable_article_id(link)
    if urlparse(link).scheme not in ("http", "https") or not stable_id:
        return _fail("原文链接没有可核实的公众号文章身份", args.json)
    with ArticleRepository() as repo:
        article_id = existing_article_id(repo, link) or stable_id
        row = repo.conn.execute("SELECT account_name FROM articles WHERE id=?",
                                (article_id,)).fetchone()
    emit({"ok": True, "id": article_id, "link": link,
          "account": row["account_name"] if row else ""})
    return EXIT_OK


def _drop_missing(repo, article_id: str, link: str, as_json: bool) -> int:
    """`articles` 里没有这一行时,那句「以后也不会再采集」怎么兑现。

    前提:调用方已按链接身份找过同一原文的其他档案 ID,这里是库里真的没有这一篇。

    缺行不是排除凭据:采集库可能被清理、重建或回退,照旧报成功的话主系统会把它从
    明细里隐藏,而下一轮它照样入库、导出,用户再也看不到。只有拿得出凭据的两档算成功:

    1. 名单里已经有它(`exclusion_keys` 任一个命中)—— 幂等成功。
    2. 算得出链接身份(给了 `--link`)—— 当场用 `exclude_identities` 补写名单再报
       成功(`add_deleted_blacklist` 要从 `articles` 那一行读链接,这里走不通)。
    3. 两样都没有 —— 拒。只写一个旧档案 ID 挡不住换个通道再发现同一篇。
    """
    from src.utils.article_identity import exclusion_keys

    keys = exclusion_keys(article_id, link)
    if any(repo.is_deleted_blacklist(k) for k in keys):
        detail = "这一篇已经不在库里了,此前已记为永久不再采集"
        if as_json:
            emit({"ok": True, "detail": detail, "removed": False, "excluded": True})
        else:
            info(detail)
        return EXIT_OK
    # 名单里没有它。能算出链接身份就当场补上——那是跨通道也认的那个键。
    identity_keys = [k for k in keys if k != article_id]
    if identity_keys:
        repo.exclude_identities(*keys)
        repo.commit()
        detail = "这一篇已经不在库里了,已记为永久不再采集"
        if as_json:
            emit({"ok": True, "detail": detail, "removed": False, "excluded": True})
        else:
            info(detail)
        return EXIT_OK
    return _fail(
        "这一篇已经不在采集库里,而且没有原文链接可以算出它的身份,"
        "没法承诺「以后不再采集」(换个通道发现同一篇时挡不住)。"
        "下一轮同步会重新带上链接,那时再移除", as_json)


# ── accounts ────────────────────────────────────────────────────────────────────

def cmd_accounts(args) -> int:
    from src.db.repository import ArticleRepository

    action = args.action
    if action == "list":
        with ArticleRepository() as repo:
            rows = repo.conn.execute(
                "SELECT name, fakeid, display_name, in_crawl_config, latest_crawl_at "
                "FROM accounts WHERE removed=0 ORDER BY in_crawl_config DESC, name"
            ).fetchall()
        out = [dict(r) for r in rows]
        if args.json:
            emit({"accounts": out})
        else:
            active = sum(1 for a in out if a["in_crawl_config"])
            info(f"共 {len(out)} 个公众号,{active} 个参与采集(✓):")
            for a in out:
                mark = "✓" if a["in_crawl_config"] else "·"
                # 绿泡泡上已经改了名的,把新名字跟在后面——库里的键还是旧的那个
                shown = a["name"]
                if a["display_name"] and a["display_name"] != a["name"]:
                    shown = f"{a['name']} →{a['display_name']}"
                info(f"  {mark} {_pad(shown, 32)}最近采集 {a['latest_crawl_at'] or '-'}")
        return EXIT_OK

    if action == "discover":
        return _accounts_discover(args.name or "", args.json)

    if not args.name:
        info(f"错误:{action} 需要给公众号名字")
        return EXIT_ERROR

    if action == "add":
        return _accounts_add(args.name, args.fakeid, args.json)

    with ArticleRepository() as repo:
        exists = repo.conn.execute(
            "SELECT 1 FROM accounts WHERE name=? AND removed=0",
            (args.name,)).fetchone()
        if not exists:
            return _fail(f"订阅列表里没有「{args.name}」", args.json)
        if action == "remove":
            repo.remove_account_from_list(args.name)
            detail = f"已移出订阅列表(已采集的文章保留):{args.name}"
        else:
            flag = 1 if action == "enable" else 0
            repo.conn.execute(
                "UPDATE accounts SET in_crawl_config=? WHERE name=? AND removed=0",
                (flag, args.name))
            detail = f"{'启用' if flag else '停用'}采集:{args.name}"
        repo.commit()
    if args.json:
        emit({"ok": True, "detail": detail})
    else:
        info(detail)
    return EXIT_OK


def _fail(detail: str, as_json: bool, code: int = EXIT_ERROR) -> int:
    """失败的统一出口。detail 是成品文案,上游原样显示,不再自己拼错误话术。"""
    if as_json:
        emit({"ok": False, "detail": detail})
    else:
        info(f"错误:{detail}")
    return code


def _accounts_discover(query: str, as_json: bool) -> int:
    """从本机绿泡泡会话里找候选。不需要扫码凭证,也不走网络。"""
    from src.collect.local_accounts import discover
    from src.crawler.local_wechat import LocalReaderError
    from src.db.repository import ArticleRepository

    try:
        with ArticleRepository() as repo:
            rows = discover(repo, query)
    except LocalReaderError as e:
        return _fail(str(e), as_json, EXIT_ERROR)

    candidates = [{"name": r["name"], "fakeid": r["fakeid"],
                   "alias": r["username"],
                   "signature": _discover_note(r),
                   "probe": r["probe"],
                   "subscribed": r["subscribed"],
                   "stored_name": r["stored_name"]}
                  for r in rows if r["name"]]
    if as_json:
        emit({"candidates": candidates})
    elif not candidates:
        info(f"本机没有名字含「{query}」的公众号会话" if query
             else "本机还没有任何公众号会话")
    else:
        addable = sum(1 for c in candidates if c["fakeid"] and not c["subscribed"])
        info(f"本机 {len(candidates)} 个公众号会话,其中 {addable} 个可以添加:")
        for c in candidates:
            mark = ("已订阅" if c["subscribed"] else "可添加" if c["fakeid"]
                    else "无图文" if c["probe"] == "none" else "待核验")
            info(f"  {mark}  {_pad(c['name'], 26)}{c['signature']}")
    return EXIT_OK


# 解不出归属时该说什么,按 `discover` 记下的 probe 分档:「翻过、确实没有」和
# 「这一次没翻」不是一件事,后者说成没有图文,用户就不会再试了。
# 拆成「状态」和「怎么办」两半,列表那一列和加号失败的提示各自组合。
_NO_BIZ_STATE = {
    "none": "本机暂无可解析的图文推送",
    "unchecked": "这次没核验",
    "error": "本机这条会话读不动",
}

# 只有「真的没有图文」那档该去绿泡泡里同步一篇;另两档是这一轮没解析到,
# 号本身可能早就有图文了。
_NO_BIZ_FIX = {
    "none": "可能只收到过服务通知;在绿泡泡里打开它、同步一篇图文之后再试",
    "unchecked": "缩小关键词再搜",
    "error": "缩小关键词再搜",
}

# 列表那一列:「怎么办」收在括号里;「没有图文」那档的处置话太长,列表里不写。
_NO_BIZ_NOTE = {
    key: state + ("" if key == "none" else f"({_NO_BIZ_FIX[key]})")
    for key, state in _NO_BIZ_STATE.items()
}


def _worst_probe(rows: list[dict]) -> str:
    """一组同名候选里取最该说出来的那一档:读不动 > 没核验 > 确实没有图文。

    前两档是「这一轮没查清」,照它们给建议最多多搜一次;把读不动说成「没有图文」,
    用户就不会再试了。
    """
    probes = {r.get("probe", "") for r in rows}
    for probe in ("error", "unchecked", "none"):
        if probe in probes:
            return probe
    return "unchecked"


def _discover_note(row: dict) -> str:
    if not row["fakeid"]:
        return _NO_BIZ_NOTE.get(row.get("probe", ""), _NO_BIZ_NOTE["unchecked"])
    if row["subscribed"] and row["stored_name"] != row["name"]:
        return f"已订阅,库里存作「{row['stored_name']}」"
    if row["subscribed"]:
        return "已订阅"
    return "最近推送 " + (
        datetime.fromtimestamp(row["last_at"]).strftime("%Y-%m-%d")
        if row["last_at"] else "—")


def _accounts_add(name: str, fakeid: str = "", as_json: bool = False) -> int:
    """写入订阅列表。给了 fakeid 就直接落库,不再搜一次(再搜可能选中另一个同名号)。"""
    from src.db.repository import AccountNameTaken, ArticleRepository

    if not fakeid:
        # 终端里直接按名字加的路:只认完全同名,不做模糊匹配 —— 加错号之后文章
        # 按它的档案键归档,改回来要连 vault 目录一起搬。
        from src.collect.local_accounts import discover
        from src.crawler.local_wechat import LocalReaderError

        try:
            with ArticleRepository() as repo:
                rows = discover(repo, name)
        except LocalReaderError as e:
            return _fail(str(e), as_json, EXIT_ERROR)
        same = [r for r in rows if r["name"] == name]
        exact = [r for r in same if r["fakeid"]]
        blind = [r for r in same if not r["fakeid"]]
        ids = {r["fakeid"] for r in exact}
        if same and not ids:
            # 名字对上了、只是没拿到 __biz:别说成「没关注」。没拿到有三档、处置
            # 不同,按 probe 分档报,文案口径与列表那一列(_NO_BIZ_NOTE)同源。
            probe = _worst_probe(same)
            return _fail(f"「{name}」在本机有会话,但{_NO_BIZ_STATE[probe]}。"
                         f"{_NO_BIZ_FIX[probe]},或者用 --fakeid 直接指定是哪一个",
                         as_json)
        if not ids:
            near = "、".join(dict.fromkeys(r["name"] for r in rows[:5]))
            return _fail(f"本机没有名叫「{name}」的公众号会话"
                         + (f",相近的有:{near}" if near else "")
                         + "。请先在绿泡泡里关注并同步该号", as_json)
        if len(ids) > 1:
            return _fail(f"本机有 {len(ids)} 个同名公众号会话,"
                         f"请用 --fakeid 指定是哪一个", as_json)
        if blind:
            # 同名会话里还有没解析出归属的,一样是歧义:归属只认 `__biz`,同名不是
            # 线索。拿解析出来的那个去入库,订阅的可能是另一个号。
            probe = _worst_probe(blind)
            return _fail(f"本机有 {len(same)} 个名叫「{name}」的会话,其中 "
                         f"{len(blind)} 个{_NO_BIZ_STATE[probe]},没法确定你要的是"
                         f"哪一个。{_NO_BIZ_FIX[probe]},或者用 --fakeid 指定",
                         as_json)
        fakeid = exact[0]["fakeid"]

    with ArticleRepository() as repo:
        # 走 enable_crawl_account 而不是 upsert_account:add 是用户主动订阅,得把
        # removed 标记一并清掉;upsert_account 是采集过程用的,不许复活已移除的号。
        try:
            stored = repo.enable_crawl_account(name, fakeid)
        except AccountNameTaken as e:
            # 同名、不同号:拒掉,**一个字都不写**。档案名是主键,旧号的文章和导出
            # 目录都挂在它名下,覆盖等于把那些历史接到新号的身份上。
            # 目前不支持同时订阅两个同名号(第二个号要另起档案键 = 新的 vault 目录名)。
            return _fail(
                f"「{name}」这个档案名在库里已经是另一个号的(__biz {e.held}),"
                f"历史文章都挂在它名下、导出目录也按它归档,不能改挂到 {e.wanted} "
                f"上。目前不支持同时订阅两个同名公众号;如果是刚才加错了号,把那条"
                f"订阅移除(名下还没有文章的号移除时整行就删掉了,名字跟着空出来)"
                f"再加这一个", as_json)
        repo.commit()
    if stored != name:
        # 同一个号改了名:认出来了,没有再插一行
        detail = f"「{stored}」就是这个号(已改名为「{name}」),已更新显示名并确保在采集列表里"
    else:
        detail = f"已添加:{name} ({fakeid})"
    if as_json:
        emit({"ok": True, "detail": detail, "name": stored, "fakeid": fakeid})
    else:
        info(detail)
    return EXIT_OK


# ── 入口 ────────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cli", description="公众号采集器(一次性任务,不常驻)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="健康状况与订阅列表(JSON)")

    c = sub.add_parser("collect", help="采集文章到本地库")
    c.add_argument("--since", help="起始日期 YYYY-MM-DD(与 --until 同时给)")
    c.add_argument("--until", help="结束日期 YYYY-MM-DD")
    c.add_argument("--targets", help="逗号分隔的公众号名,默认全部订阅号")
    # 知识库那次业务抓取的身份:新发现的文章各记一笔,导出时原样交回去。
    # 不给就是说不清,照旧采集,只是那几篇没有身份。
    c.add_argument("--round", default="", help="知识库业务抓取身份(可空)")

    e = sub.add_parser("export", help="把本地库导出成 obsidian md")
    e.add_argument("--no-images", action="store_true", help="不下图,保留远程 URL")

    a = sub.add_parser("accounts", help="维护订阅的公众号")
    a.add_argument("action",
                   choices=["list", "discover", "add", "remove", "enable", "disable"])
    a.add_argument("name", nargs="?",
                   help="公众号名字(discover 时是关键词,可省略)")
    a.add_argument("--fakeid", default="", help="add 时直接指定,跳过查找")
    a.add_argument("--json", action="store_true", help="输出 JSON 而不是人话")

    r = sub.add_parser("articles", help="维护已采集的文章")
    r.add_argument("action", choices=["drop", "resolve"])
    r.add_argument("--id", default="", help="文章 id")
    r.add_argument("--account", default="", help="它该属于哪个公众号(对不上就拒)")
    r.add_argument("--link", default="",
                   help="它的原文链接。库里已经没有这一行时,永久排除只能靠它算身份")
    r.add_argument("--json", action="store_true", help="输出 JSON 而不是人话")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    from src.collect.bootstrap import install

    install()          # 绿泡泡域名绕过系统代理,不装会在有 MITM 代理时静默失败
    handlers = {
        "status": cmd_status, "collect": cmd_collect, "export": cmd_export,
        "accounts": cmd_accounts, "articles": cmd_articles,
    }
    try:
        return handlers[args.cmd](args)
    except KeyboardInterrupt:
        info("\n已中断")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
