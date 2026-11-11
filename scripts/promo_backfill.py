#!/usr/bin/env python3
"""存量文章的软广补判。

软广判定搭在提取阶段做(kb/extract.py),新文章进管道时顺带就判了。这个脚本只补
判定上线之前就提取过的那批存量(`promo_level=''`)。

省钱的两件事:
  1. 只判软广,不重跑整套 extract —— 输入只取头尾两段(`PROMO_HEAD` + `PROMO_TAIL`:
     软广信号密集在开头的钩子和结尾的转化引导),输出是一个小 JSON。
  2. 同稿去重 —— 喂给模型的那三样(账号、标题、正文)逐字相同的归成一组,每组只判
     一篇,结论广播给同组其余篇。

判定口径改了之后,存量要跟上也走这里 —— `--recheck` 连已判过的一起重判。
它覆盖已有判定,所以必须同时用 `--account` 圈定范围(见 `_scope_args`)。

用法:
  uv run python scripts/promo_backfill.py scan            # 规模 + token/费用预估
  uv run python scripts/promo_backfill.py run [--limit N] # 实际补判
  uv run python scripts/promo_backfill.py report          # 判出来的软广清单
  uv run python scripts/promo_backfill.py sync-tags       # 修「标记没写进 md」的待办
  # 口径改了,重判某个号的存量(先 scan 看规模和花费):
  uv run python scripts/promo_backfill.py scan --account GitHub猿 --recheck
  uv run python scripts/promo_backfill.py run  --account GitHub猿 --recheck
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kb import store                                            # noqa: E402
from kb.extract import (PROMO_HEAD, PROMO_TAIL, PROMO_TAG,       # noqa: E402
                        align_promo_tag, commit_promo, input_fingerprint,
                        judge_promo, pending_promo_docs,
                        promo_tag_pending_docs)

# 软广只在公众号来源里成气候。dr(英文博客/HN 汇总)没有投放稿;pre_tagged 的视频系是
# 衍生条目,源头文章判过就够了。
SOURCES = ["dr-gzh", "gzh"]
WORKERS = 6          # 与 pipeline_stages.EXTRACT_WORKERS 同口径

# 估算用的常量:中文正文约 1 字符 1 token;PROMPT_OVERHEAD 是 prompt 模板本身的 token 数。
# 改 `_PROMO_RULES` 要顺手核一次 PROMPT_OVERHEAD:它只用于 scan 的费用预估,偏小会让人
# 按一个虚低的报价决定要不要跑。
CHARS_PER_TOKEN = 1.0
PROMPT_OVERHEAD = 1324
OUTPUT_TOKENS = 95   # 实测平均,一个 {"level","reason"} 小 JSON


def _scope_args(args) -> tuple[list[str], bool]:
    """把「判哪些篇」这两个参数解析成 (账号名, 要不要重判),顺带落守卫。

    `--recheck` 覆盖已有判定(含人工核对过的),所以必须配 `--account`;守卫搭在参数解析
    这一层,scan/run 共用这一处。两个参数都按 `getattr` 兜底:有手工拼 `Namespace` 的
    调用方,args 不一定带这两个属性。
    """
    accounts = [a.strip() for a in getattr(args, "account", None) or []
                if a.strip()]
    recheck = bool(getattr(args, "recheck", False))
    if recheck and not accounts:
        raise SystemExit("--recheck 会覆盖已有判定,必须用 --account 指定账号范围")
    return accounts, recheck


def _candidates(conn, limit: int = 0, accounts: list[str] | None = None,
                recheck: bool = False) -> list[dict]:
    """待补判的文档 + 它的那组输入。正文为空的跳过(判不了,也没内容可污染)。

    喂给模型的三样(标题、账号、正文)和它们所属的那一版 `content_hash` 要从
    `store.doc_input_snapshot` 一条语句里读:拆成两句,中间插进一次索引换版,判的就是
    一份没人写过的组合,而后面的条件写照旧放行(理由同 `kb.extract.mark_no_body`)。

    候选就是那个快照本身,不在上面挂别的键;指纹由消费方各自按
    `extract.input_fingerprint` 算。
    """
    rows = pending_promo_docs(conn, SOURCES, limit, accounts, recheck)
    out = []
    for r in rows:
        snap = store.doc_input_snapshot(conn, r["path"])
        if snap is None or not snap["body"].strip():
            continue
        out.append(snap)
    return out


def _group(cands: list[dict]) -> list[list[dict]]:
    """把同一份稿子的多个副本归成一组,组内只需判一次。

    归组键是「喂给模型的那三样逐字相同」,直接用 `extract.input_fingerprint`:组内任一篇
    的 prompt 和代表篇一个字节都不差,广播结论才不是推断。落库那一侧(`_input_moved`)
    比的也是它,口径只有一份 —— 各算一遍的话广播出去的判定会被拦在门外。

    **不许**换成近似键(长度桶、折叠空白):不同文章并进一组,一篇的 hard 会被广播给另一篇
    正常文章、把它永久隐藏;漏并一组的代价只是多一次调用。
    """
    buckets: dict[str, list[dict]] = {}
    for c in cands:
        key = input_fingerprint(c["title"], c["account"], c["body"])
        buckets.setdefault(key, []).append(c)
    # 组内按 path 定序:谁当代表、谁的 path 写进广播理由,同一批输入每次跑出同样的归属。
    return [sorted(g, key=lambda c: c["path"]) for g in buckets.values()]


def _estimate(groups: list[list[dict]]) -> dict:
    calls = len(groups)
    in_tok = sum(
        min(len(g[0]["body"]), PROMO_HEAD + PROMO_TAIL) / CHARS_PER_TOKEN
        + PROMPT_OVERHEAD for g in groups)
    return {"calls": calls, "docs": sum(len(g) for g in groups),
            "in_tokens": int(in_tok), "out_tokens": calls * OUTPUT_TOKENS}


def _fmt_cost(est: dict) -> str:
    """按两档常见单价给个区间。中转站价格各不相同,这里只作数量级参考。"""
    mtok_in, mtok_out = est["in_tokens"] / 1e6, est["out_tokens"] / 1e6
    rows = []
    for name, pin, pout in (("Haiku 4.5 ($1/$5)", 1.0, 5.0),
                            ("Sonnet 4.6 ($3/$15)", 3.0, 15.0)):
        rows.append(f"    {name}: ${mtok_in * pin + mtok_out * pout:.2f}")
    return "\n".join(rows)


def cmd_scan(args) -> int:
    accounts, recheck = _scope_args(args)
    conn = store.connect()
    try:
        cands = _candidates(conn, 0, accounts, recheck)
    finally:
        conn.close()
    groups = _group(cands)
    est = _estimate(groups)
    scope = f"来源 {'/'.join(SOURCES)}"
    if accounts:
        scope += f",账号 {'/'.join(accounts)}"
    if recheck:
        scope += ",含已判过的(会覆盖原判定)"
    print(f"待补判文档: {est['docs']}({scope})")
    print(f"同稿归组后实际调用: {est['calls']} 次"
          f"(省掉 {est['docs'] - est['calls']} 次重复判定)")
    print(f"预估输入 {est['in_tokens']:,} token,输出 {est['out_tokens']:,} token")
    print("预估花费:")
    print(_fmt_cost(est))
    return 0


def _judge_group(group: list[dict],
                 require_verdict: bool = False) -> tuple[list[dict], dict]:
    """判一组里的代表篇。重判时要求回包带明确判定,见 `judge_promo`。"""
    rep = group[0]
    return group, judge_promo(rep["title"], rep["body"], rep["account"],
                              require_verdict=require_verdict)


def _deliver(conn, cand: dict, promo: dict) -> tuple[str, bool]:
    """交付一篇的判定 —— 落库、`doc_tags`、md 那行,整段经 `commit_promo`。
    返回 `(为什么什么都没写, md 那行对齐了没有)`,三档的含义见 `commit_promo`。

    三件事必须在同一个协调区间里成立(见 `kb.extract_promo.commit_promo`):只写 doc_tags
    留不住(重索引按 frontmatter 重建),改判成 none 时 md 那行也得摘掉。

    单篇回写失败不让整组判定作废(判定已落库),但也不算成功交付:`commit_promo` 留一条
    待办、返回 `("", False)`,这里只如实打印和计数,不放宽也不收紧交付层的口径。

    等不到维护锁时 `LockBusy` 照常抛、整轮中止。取锁在落库之前,所以这一档一个字都没写,
    下一轮照旧捞得到这一篇。
    """
    def note(e):
        print(f"      (同步 {cand['path']} 的 {PROMO_TAG} 失败: {e};"
              f" 已记待办,跑 sync-tags 修)", flush=True)

    return commit_promo(
        conn, cand["path"], promo, cand["version"],
        input_fingerprint(cand["title"], cand["account"], cand["body"]),
        on_error=note)


def cmd_run(args) -> int:
    conn = store.connect()
    try:
        accounts, recheck = _scope_args(args)
        cands = _candidates(conn, args.limit * 4 if args.limit else 0,
                            accounts, recheck)
        groups = _group(cands)
        if args.limit:
            groups = groups[: args.limit]
        est = _estimate(groups)
        print(f"[promo] 待判 {est['docs']} 篇 → {est['calls']} 次调用,"
              f"{WORKERS} 并发", flush=True)
        if args.dry_run:
            print("[promo] --dry-run,不实际调用")
            return 0
        done = failed = hard = soft = skipped = unsynced = 0
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = [pool.submit(_judge_group, g, recheck) for g in groups]
            for i, fut in enumerate(as_completed(futs), 1):
                try:
                    group, promo = fut.result()
                except Exception as e:
                    # 重判时「回包里没有合法 level」也走到这里(judge_promo 的
                    # require_verdict):这一篇的旧结论一个字没动,下次重跑。
                    failed += 1
                    print(f"[{i}/{len(groups)}] FAIL {str(e)[:120]}", flush=True)
                    continue
                reason = promo["reason"]
                wrote = 0
                for j, c in enumerate(group):
                    p = dict(promo)
                    if j:   # 广播给同稿副本,注明结论不是它自己判的
                        p["reason"] = f"{reason}(同稿判定:{group[0]['path']})"
                    # 逐篇一个协调区间:落库、doc_tags、md 那行在同一把维护锁里对齐。
                    # 不整趟圈起来 —— 那等于攥着锁跑完几千篇。
                    why, synced = _deliver(conn, c, p)
                    if why:
                        # 什么都没写:正文换版了(旧结论不许盖上去)、这一篇还没进索引,
                        # 或者等锁期间被清理掉了。如实记成跳过,下一轮重判。
                        skipped += 1
                        print(f"[{i}/{len(groups)}] 跳过({why}) {c['path']}",
                              flush=True)
                        continue
                    done += 1
                    wrote += 1
                    if not synced:
                        # 判定落库了、md 那行没对齐(待办已记):和成功分开报。
                        unsynced += 1
                # 计数按实际写进去的篇数,不按组的长度。
                if promo["level"] == "hard" and wrote:
                    hard += wrote
                    print(f"[{i}/{len(groups)}] 软广 ×{wrote} "
                          f"{group[0]['title'][:34]} — {reason[:40]}", flush=True)
                elif promo["level"] == "soft":
                    soft += wrote
                if i % 50 == 0:
                    print(f"[{i}/{len(groups)}] 已判 {done} 篇", flush=True)
        print(f"[promo] 完成: 判定 {done} 篇,hard {hard},soft {soft},"
              f"失败组 {failed},跳过 {skipped} 篇(失败和跳过的下次重跑)",
              flush=True)
        if unsynced:
            print(f"[promo] 其中 {unsynced} 篇的 {PROMO_TAG} 没写进 md"
                  f"(判定已落库):跑 `sync-tags` 补,不花钱", flush=True)
    finally:
        conn.close()
    # 全组都失败时退出码要看得出来:「一篇都没判成」和「判完了」是两件事。
    return 1 if failed and not done else 0


def cmd_sync_tags(args) -> int:
    """把留着待办的那几篇的 md 那行 flag 重新对齐到库里的判定。不调模型。

    交付跨两个存储,第二步失败时会留下 `promo_tag_pending`;这条命令是那条待办的出口,
    `align_promo_tag` 按库里的判定幂等对齐,对上了才清待办。仍然对齐不了的如实记成失败、
    待办留着 —— 不许清掉一条没修好的待办。
    """
    from kb.maintenance import maintenance_lock

    accounts, _ = _scope_args(args)
    conn = store.connect()
    try:
        paths = promo_tag_pending_docs(conn, accounts)
        print(f"[promo] 待对齐 {len(paths)} 篇", flush=True)
        fixed = failed = 0
        for path in paths:
            try:
                # 一篇一把维护锁(见 `docs/decisions/maintenance-lock.md`)。取锁之前先
                # 提交:锁序是维护锁 → SQLite 写锁,攥着没提交的写事务去等维护锁,
                # 持锁的清理会卡在它自己的 DELETE 上。
                if conn.in_transaction:
                    conn.commit()
                with maintenance_lock():
                    align_promo_tag(conn, path)
                fixed += 1
            except Exception as e:
                failed += 1
                print(f"  仍对不齐 {path}: {str(e)[:120]}", flush=True)
        print(f"[promo] 完成: 对齐 {fixed} 篇,仍失败 {failed} 篇", flush=True)
    finally:
        conn.close()
    return 1 if failed else 0


def cmd_report(args) -> int:
    conn = store.connect()
    try:
        rows = conn.execute(
            "SELECT path, title, account, published, promo_level, promo_reason"
            " FROM documents WHERE promo_level IN ('hard','soft')"
            " ORDER BY promo_level, published DESC"
        ).fetchall()
        hard = [r for r in rows if r["promo_level"] == "hard"]
        soft = [r for r in rows if r["promo_level"] == "soft"]
        done = conn.execute(
            "SELECT count(*) c FROM documents WHERE promo_level <> ''"
        ).fetchone()["c"]
        print(f"已判定 {done} 篇:hard {len(hard)},soft {len(soft)}\n")
        print(f"## 软广 hard({len(hard)})\n")
        for r in hard:
            print(f"- [{r['account']}] {r['title']}\n  {r['promo_reason']} · {r['path']}")
        if args.soft:
            print(f"\n## 疑似 soft({len(soft)})\n")
            for r in soft:
                print(f"- [{r['account']}] {r['title']}\n  {r['promo_reason']}")
    finally:
        conn.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def _scope(p):
        p.add_argument("--account", action="append", metavar="名字",
                       help="只判这个号(可重复给)")
        p.add_argument("--recheck", action="store_true",
                       help="连已判过的一起重判(覆盖原判定,必须配 --account)")
    _scope(sub.add_parser("scan"))
    r = sub.add_parser("run")
    r.add_argument("--limit", type=int, default=0, help="只处理前 N 组(试跑用)")
    r.add_argument("--dry-run", action="store_true", help="只打印规模,不调模型")
    _scope(r)
    rp = sub.add_parser("report")
    rp.add_argument("--soft", action="store_true", help="连 soft 一档也列出来")
    # sync-tags 不调模型、不覆盖判定,所以只收 --account 这一个范围参数
    sub.add_parser("sync-tags").add_argument(
        "--account", action="append", metavar="名字", help="只修这个号的")
    args = ap.parse_args()
    return {"scan": cmd_scan, "run": cmd_run, "report": cmd_report,
            "sync-tags": cmd_sync_tags}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
