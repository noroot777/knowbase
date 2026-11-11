"""本机绿泡泡推送 → 增量文章索引 → 按范围下载正文。"""

from __future__ import annotations

from src.crawler.local_wechat import LocalReader, LocalReaderError


def local_status() -> dict:
    from src.db.repository import ArticleRepository

    with ArticleRepository() as repo:
        targets = sorted(repo.get_name2fakeid())
    try:
        LocalReader().check()
    except LocalReaderError as e:
        return {"ready": False, "message": "绿泡泡数据库不可读", "hint": str(e), "targets": targets}
    return {"ready": True, "message": "绿泡泡数据库可读",
            "hint": "只采集本机已同步的公众号推送；完整正文仍通过原文链接获取", "targets": targets}


def collect(emit, *, targets=None, since="", until="", reader=None,
            round_key="") -> dict:
    from src.collect.local_accounts import refresh_display_names
    from src.collect.local_index import ArticleIndex
    from src.db.repository import ArticleRepository
    from src.utils.helpers import time_now

    result = {"new_articles": 0, "errors": [], "done": 0, "total": 0,
              "missing_accounts": [], "deferred_articles": 0, "unavailable_articles": 0,
              "matched_articles": 0, "download_done": 0, "download_total": 0,
              "download_succeeded": 0, "download_failed": 0, "existing_articles": 0,
              "excluded_articles": 0,
              "body_failures": [], "article_failures": [],
              "unreadable_messages": 0, "unreadable_accounts": [],
              "unattributed_messages": 0, "coverage_unknown_accounts": []}
    reader = reader or LocalReader()

    def progress(event):
        emit({"stage": "crawl", "status": "running", **result, **event})

    try:
        reader.check()
        with ArticleRepository() as repo:
            accounts = repo.list_accounts()
            known = {a["name"] for a in accounts}
            for name in set(targets or []) - known:
                result["errors"].append(f"{name}: 未启用或不在订阅列表中")
            if targets:
                accounts = [a for a in accounts if a["name"] in targets]
            result["total"] = len(accounts)
            if accounts:
                index = ArticleIndex(repo)
                active = index.refresh(reader, progress, result["errors"].append)
                # 改名核对放在发现之后:新订阅的号在同一轮里就能解出归属、对上名字。
                try:
                    refresh_display_names(repo, reader=reader)
                except LocalReaderError as e:
                    result["errors"].append(f"核对公众号名字: {e}")
                covered = index.covered_accounts(accounts, active)
                result.update(index.discovery_issues(accounts, active))
                # 已有覆盖的账号统一记录最近完成发现检查的时间；坏推送单独诊断。
                incomplete = index.failed_accounts(accounts)
                for name in covered - incomplete:
                    repo.set_account_latest_crawl(name, time_now())
                repo.commit()
                articles = index.query(accounts, active, since, until)
                result["matched_articles"] = len(articles)
                _download(repo, articles, result, progress, round_key)
                repo.commit()
                result["done"] = len(accounts)
    except LocalReaderError as exc:
        result["errors"].append(str(exc))
    result["errors"] = list(dict.fromkeys(result["errors"]))
    emit({"stage": "crawl", "status": "done", **result})
    return result


def _download(repo, articles, result, progress, round_key=""):
    import api
    from src.utils.article_identity import has_readable_body, prepare_article
    from src.utils import body_retry
    from src.utils.request_pacing import RequestPacer

    queue = []
    for name, article in articles:
        prepared = prepare_article(repo, name, article)
        if prepared is None:
            continue
        owner, normalized, is_new = prepared
        if not is_new and has_readable_body(repo, normalized["id"]):
            result["existing_articles"] += 1
            continue
        if body_retry.deferred(repo, normalized["id"], normalized["link"]):
            result["deferred_articles"] += 1
            continue
        queue.append((owner, normalized, is_new))
    result["download_total"] = len(queue)
    progress({"phase": "download", "current": ""})
    pacer = RequestPacer()
    for owner, article, is_new in queue:
        current = f"{owner} · {article['title']}"
        item = {"name": current, "id": article["id"], "account": owner,
                "title": article["title"], "link": article["link"]}
        progress({"phase": "download", "current": current})
        succeeded = excluded = False
        try:
            pacer.wait()
            # 这里只把批次号递下去:队列里既有首次发现的、也有只来补正文的,
            # 谁算首次由仓储写入时的 `rowcount` 说了算,这一层不分。
            api._ingest_crawl_article(repo, owner, article, fetch_round=round_key)
            repo.commit()
            # 按实际写入结果报:发现之后被「不再抓取」的那一篇会被写入层拒掉,
            # 它既不算新增也不算失败,更不许说「已安排自动重试」。
            if not repo.has_article(article["id"]):
                excluded = True
                result["excluded_articles"] += 1
                continue
            result["new_articles"] += int(is_new)
            succeeded = has_readable_body(repo, article["id"])
            if not succeeded:
                state = body_retry.state(repo, article["id"])
                if state and state["reason"] == "unavailable":
                    result["unavailable_articles"] += 1
                else:
                    result["body_failures"].append({**item,
                        "reason": "正文暂未获取，已安排自动重试"})
        except Exception as exc:
            message = f"{current}: {exc}"
            result["errors"].append(message)
            result["article_failures"].append({**item, "error": message,
                                              "reason": f"文章发现或入库失败：{exc}"})
        finally:
            # 一篇一个事务单元,出口一定要收掉:受限写入即使影响 0 行也开着写事务,
            # 而下一圈开头是退避和网络请求 —— 不收尾就是攥着整库写锁等网络
            # (见 `failure-drop.md`)。异常路径没有自己的 commit,全靠这里。
            if repo.conn.in_transaction:
                repo.conn.rollback()
            result["download_done"] += 1
            if not excluded:
                result["download_succeeded" if succeeded else "download_failed"] += 1
            progress({"phase": "download", "current": current})
