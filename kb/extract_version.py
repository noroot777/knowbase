# -*- coding: utf-8 -*-
"""「这次结果针对的那组输入还是当前那一组吗」—— 提取结果和它的输入绑在一起。

只有判「还是不是同一组输入」那一族;协调(取维护锁、`BEGIN IMMEDIATE`、落库、回写)
在 `kb.extract.commit_extraction`。
"""
import hashlib

from kb import config


class StaleBody(Exception):
    """这次提取结果针对的那份正文已经不是当前那一份了 —— 结果作废。不是故障:
    `extracted_at` 不写,这一篇留在待提取集合里下一轮重提,不记失败。"""


def body_fingerprint(text: str) -> str:
    """一份正文的指纹,口径只有这一份(提取开始时算一次,落库前按索引里那份再比)。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def input_fingerprint(title: str, account: str, body: str) -> str:
    """喂给模型的那一组输入的指纹:标题 + 账号 + 正文(三样都进 prompt,必须一起钉)。
    分隔符 `\x00` 不会出现在 `normalize_body` 过的正文里,三段拼不出歧义。"""
    return body_fingerprint("\x00".join((title, account, body)))


def model_input(conn, path: str) -> dict:
    """一篇文章喂给模型的那组输入 + 它的指纹,三条提取路径(管道 `_extract_one`、
    `kb extract`、`scripts/extract_parallel.py`)的唯一取样点,不要在外面自己拼。

    返回 `doc_input_snapshot` 那四样(title / account / version / body,一条语句一个
    快照,必须同属一版)加 `seen`(= `input_fingerprint`)。不在库里时给全空快照,
    由 `body_gap` 归到「正文空」。
    """
    from kb import store
    snap = store.doc_input_snapshot(conn, path) or {
        "path": path, "title": "", "account": "", "version": "", "body": ""}
    snap["seen"] = input_fingerprint(snap["title"], snap["account"],
                                     snap["body"])
    return snap


def _input_moved(conn, path: str, input_seen: str, *,
                 file_must_match: bool = True) -> str:
    """这次结果针对的那组输入还是当前那一组吗 —— 变了就返回一句原因。口径只有这一份
    (落库前 `_require_current_input`、回写前 `writeback_extraction`、软广补判都过它)。

    两道各管一种交错,缺一不可;漏过去的后果是 `extracted_at` 落在旧输入上,不会自己纠正:
    ① 索引还没扫到当前这份 md(`content_hash` 对不上文件)—— 导出完、索引没跟上。
    ② 索引里那组输入已经不是我读到的那一组 —— 模型回包晚于全文更新。
    ② 问在 ① 前面:它只读库、一定问得出结果,不能被 ① 的读取失败跳过。

    `file_must_match=False` 只关 ①(它把只改 frontmatter 的改动也算版本不对,软广
    补判那一侧改由 `kb.extract_promo.disk_input_indexed` 回答)。

    ① 读文件时:`FileNotFoundError` 放行(交给回写那道锁内复查),别的读取失败一律
    判作废 ——「没读到」不等于「证明了没变」,误报的代价只是下一轮重提。
    """
    # 一条语句一个快照:拆成几句读的话,② 比的标题和正文可能来自两版。
    if model_input(conn, path)["seen"] != input_seen:
        return "喂给模型的输入已更新(标题/账号/正文),提取结果作废"
    if file_must_match:
        from kb import store
        from kb.scanner import file_hash
        try:
            text = (config.vault_root() / path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""               # 见 docstring:这一档交给回写那道锁内复查
        except OSError as e:
            return f"磁盘上这一份 md 读不出来({e}),证不明索引已经扫到它,提取结果作废"
        if store.doc_needs_reindex(conn, path, file_hash(text)):
            return "索引还没扫到当前这份 md,提取结果作废"
    return ""


def _require_current_input(conn, path: str, input_seen: str) -> None:
    """落库之前确认模型输入还是当前那一组,对不上抛 `StaleBody`。要由
    `commit_extraction` 把它和写入圈进同一个维护锁 + 写事务,单独跑不构成保证。"""
    reason = _input_moved(conn, path, input_seen)
    if reason:
        raise StaleBody(f"{reason}: {path}")


def _still_indexed(conn, doc_path: str) -> bool:
    """这一篇此刻还在 vault、也还在库里吗。只在持着维护锁时问才有意义。"""

    if not (config.vault_root() / doc_path).exists():
        return False
    return conn.execute("SELECT 1 FROM documents WHERE path=? LIMIT 1",
                        (doc_path,)).fetchone() is not None
