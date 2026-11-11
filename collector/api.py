#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""采集器的公共底层:入库单篇、按链接抓正文、数字数。

文件名保持 `api`:cli.py / src/collect/{local_runner,bootstrap}.py 里的
`import api` 都指着它。
"""

from pathlib import Path

# ── 数据目录和文件路径 ──────────────────────────────────────────────────────────
DATA_DIR = Path(__file__).parent / "data"


def _word_count_from_body_raw(raw: object, title: str = "") -> int:
    """同事务内统计字数，避免未提交正文在新连接中不可见。"""
    import re

    if isinstance(raw, list):
        text = "".join(str(x) for x in raw)
    else:
        text = str(raw or "")
    cleaned = re.sub(r"\s+", "", text)
    if cleaned:
        return len(cleaned)
    return len(re.sub(r"\s+", "", str(title or "")))


def _ingest_crawl_article(repo, account_name: str, article: dict,
                          *, fetch_round: str = "") -> bool:
    """入库单篇爬取文章：元数据、正文、字数。

    `fetch_round` 是知识库这一次业务抓取的批次号，只透传给仓储（只在首次落库时
    记，见 `ArticleRepository.upsert_article_from_blog`）。元数据的 commit 必须在
    走网络抓正文之前：元数据和身份先落地，正文失败不影响它们。
    """
    from src.utils.article_identity import prepare_article

    prepared = prepare_article(repo, account_name, article)
    if prepared is None:
        return False
    account_name, article, _is_new = prepared

    article_id = str(article.get("id") or "")
    # 写不进去 = 这个身份在上面那次检查之后被永久排除了:到此为止,不抓正文、不记字数。
    # 拒写也要 commit:那句受限写入即使影响 0 行也开着写事务,收尾待在开事务的这一层。
    if not repo.upsert_article_from_blog(account_name, article,
                                         fetch_round=fetch_round):
        repo.commit()
        return False
    repo.commit()
    nickname = _fetch_article_detail_text(
        article_id, str(article.get("link") or ""), repo=repo
    )
    # 顺手记下正文页带的当前昵称。改的是 display_name,不动主键 name。
    if nickname and repo.set_account_display_name(account_name, nickname):
        repo.commit()
    body_raw = repo.get_body_text(article_id) or ""
    wc = _word_count_from_body_raw(body_raw, str(article.get("title") or ""))
    repo.set_word_count(article_id, wc)
    repo.commit()
    return _is_new


def _fetch_article_detail_text(
    article_id: str,
    link: str,
    *,
    repo=None,
) -> str:
    """
    根据文章链接拉取正文：纯文本（LLM/检索）+ HTML（预览排版），写入 article_bodies。
    传入 repo 时复用同一连接；调用方应在网络抓取前 commit 元数据，避免长事务占锁。

    返回这篇文章所属公众号的当前昵称（读不到、或没抓时为空串）。
    """
    if not link or not article_id:
        return ""
    from src.db.connection import db_write_with_retry
    from src.db.repository import ArticleRepository
    from src.utils.wechat_body import body_unavailable, fetch_article_body_full
    from src.utils.article_identity import has_readable_body
    from src.utils import body_retry

    own_repo = repo is None
    if own_repo:
        repo = ArticleRepository()
    try:
        if has_readable_body(repo, article_id):
            return ""
        if body_retry.deferred(repo, article_id, link):
            return ""
        text, html, nickname = fetch_article_body_full(link)
        # 下面三条失败路径写的是挂在这篇文章上的退避状态,判据在
        # `repository.set_fetch_state` 的 WHERE 里:文章在抓取期间被永久移除时写
        # 0 行、不抛,否则用户主动的移除会被记成同步失败(见 `failure-drop.md`)。
        if isinstance(text, str):
            # 作者删除/平台违规下架/投诉侵权 → 一周复查一次;其余算临时故障退避重试
            body_retry.failed(repo, article_id, link,
                              unavailable=bool(body_unavailable(text)))
            return nickname
        paragraphs = text if isinstance(text, list) else [text]
        if not any(str(p or "").strip() for p in paragraphs) and not (html or "").strip():
            body_retry.failed(repo, article_id, link)
            return nickname

        def _persist() -> None:
            # 正文被拒写(抓取期间按了「不再抓取」)就不再记重试状态。
            # 拒写也要 commit:影响 0 行也开着写事务,直接 return 会把整库写锁
            # 攥到下一篇的网络请求里去。
            if not repo.set_body_text(article_id, text, link=link):
                repo.commit()
                return
            # HTML 一并落库：Markdown 导出和预览都依赖它，抓取时不存后面就得重抓
            if html:
                repo.set_body_html(article_id, html, link=link)
            body_retry.succeeded(repo, article_id)
            repo.commit()

        db_write_with_retry(_persist)
        return nickname
    except Exception as e:
        # 走到这里说明上面一处都没来得及记,补一笔(文章已被移除时写 0 行,不会再抛)。
        body_retry.failed(repo, article_id, link)
        print(f"[detail] 抓取正文失败 {article_id}: {e}")
        return ""
    finally:
        if own_repo:
            repo.close()
