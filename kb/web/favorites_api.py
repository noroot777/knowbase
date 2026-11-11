# -*- coding: utf-8 -*-
"""收藏 API:备忘待试清单(整篇或片段,inbox 待试 / done 已处理 / archived 沉底)。

行动卡提取与整体分诊在 kb.favbrain,这里只管存取与状态流转。
"""

from __future__ import annotations

import json
import re

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator

from kb import favbrain, llm, store
from kb.favorite_metadata import FAVORITE_DOCUMENT_COLUMNS, FAVORITE_DOCUMENT_JOIN
from kb.maintenance import LockBusy, maintenance_lock
from kb.scanner import body_version
from kb.web.common import vault_name, read_doc_text, now as _now
from kb.web.model_settings import SettingsWriteRequest, write_settings

router = APIRouter()


# ── 收藏(备忘待试清单:整篇或片段,inbox 待试 / done 已处理 / archived 沉底) ──────

STALE_DAYS = 60  # 待试超过这个天数算"陈旧",提示一键沉底

_FAV_STATUSES = ("inbox", "done", "archived")


# 锚点里的空白:一段连续空白一律压成一个空格。这是采集和回跳共用的坐标系(前端 `snip.js` 的
# `snipTextIndex`、阅读页 `kb/web/pages.py` 的内联副本按同一条规则),不压的话前后文锚点
# 一碰到段落边界就对不上。只压前后文,不压引文:引文是用户收下来的原文,换行和缩进要留着。
_ANCHOR_WS = re.compile(r"\s+")

# 「半个字」:按 UTF-16 单元截断会把代理对切成两半,孤立的那一半 UTF-8 编不出来,INSERT 绑参数
# 时会抛成 500。采集那头不许切开字符(`snip.js` 的 `snipWhole`),这头如实拒成 400;
# 不许替调用方把那半个字悄悄换掉(引文是原文)。
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


# 绑文档的收藏等维护锁的上限(秒)。这是用户在等的一个请求,等不到就该出声(拒了不丢东西,
# 调用方退回 origin=feed 或提示稍后再收)。不许改成无限等:维护锁可能被攥上几分钟。
_DOC_LOCK_WAIT = 10.0


def _doc_version_now(path: str) -> str:
    """盘上此刻那一篇的正文版本号;读不出来按 404 / 503 抛。

    口径只有一份:版本走 `scanner.body_version`,读法和读不出来怎么报走 `common.read_doc_text`,
    和报版本的那几处(`/api/doc`、图鉴条目详情、独立阅读页)一致。
    """
    return body_version(read_doc_text(path))


def _bind_and_insert(conn, path: str, want: str, insert) -> int:
    """绑文档的那一类:「核验 → 写入 → 提交」整段待在维护锁 + 写事务里。

    `doc_version` 只是一次取样,临界区才是不变量:换文件的几条路(导出、重译写回、正文补抓、
    `doc_rewrite`)都认同一把维护锁,圈进来它们就进不来;`BEGIN IMMEDIATE` 排在读版本之前,
    INSERT 不会在核完之后再去等写锁。

    锁序是先维护锁、再 `BEGIN IMMEDIATE`,不许反;取锁之前先把写事务落盘
    (见 `docs/decisions/maintenance-lock.md`)。等不到锁(`LockBusy`)按 503 收场、一个字节不写:
    那是「这一刻没法核对」,不是 404(不在了)也不是 409(已是另一版)。
    """
    if conn.in_transaction:
        conn.commit()           # 取维护锁之前先落盘(锁序,见 docstring)
    try:
        with maintenance_lock(wait=_DOC_LOCK_WAIT):
            conn.execute("BEGIN IMMEDIATE")
            try:
                if conn.execute(
                    "SELECT 1 FROM documents WHERE path=?", (path,)
                ).fetchone() is None:
                    raise HTTPException(404, "文档不在索引里")
                if _doc_version_now(path) != want:
                    raise HTTPException(
                        409, "这一篇的正文已经不是你核对过的那一版了")
                new_id = insert()
                conn.commit()
                return new_id
            finally:
                if conn.in_transaction:
                    conn.rollback()
    except LockBusy as e:
        raise HTTPException(503, f"正文正在被另一轮维护改写,这一刻没法核对你"
                                 f"收藏的是哪一版:{e}")


def _anchor(prefix: str, quote: str, suffix: str) -> tuple[str, str, str]:
    """把一条锚点收成规范形态:前后文空白压平、外侧空白去掉、引文两头的空白挪进前后文。

    不变量是压平之后 `prefix + quote + suffix` 仍是原文里连着的一段,所以不许只 `strip()` 引文
    (否则整段锚点拼不回原文,定位会静默落在第一处相同的话上)。引文本身只去首尾空白。
    这是存储层自己的口径,不押在客户端上。
    """
    p, s = (_ANCHOR_WS.sub(" ", x or "") for x in (prefix, suffix))
    # 外侧那一头的空白去掉(接缝那一头留着):它不带位置信息,却会在另一种渲染里差一个。
    p, s = p.lstrip(), s.rstrip()
    q = quote or ""
    # 挪过去的空白在接缝上只留一个:压平之后正文里也只有一个。
    if q[:1].isspace() and not p.endswith(" "):
        p += " "
    if q[-1:].isspace() and not s.startswith(" "):
        s = " " + s
    return p, q.strip(), s


class FavoriteRequest(BaseModel):
    path: str


# 片段是从哪个界面选的,决定「点回去」怎么走:`doc` 回 `/doc/…` 阅读页按锚点定位,其余回各自
# 面板。和前端 `snip.js` 的 `SNIP_ORIGINS` 是同一份名单。
_ORIGINS = ("doc", "daily", "chat", "feed")


class SnippetRequest(BaseModel):
    # 对应的 vault 文档。可以为空:日报正文、问答回答、还没导出的订阅条目在 documents 里没有行。
    path: str = ""
    quote: str
    prefix: str = ""   # 前后文锚点,回跳原文时定位用
    suffix: str = ""
    note: str = ""
    origin: str = "doc"
    origin_ref: str = Field(default="", max_length=200)
    origin_title: str = Field(default="", max_length=300)
    # 4096:内容自带的真实 URL 会过 2048。和 `snip.js` 的 `SNIP_MAX_URL` 是同一个数;
    # 超长就不送链接,不裁(半截 URL 指向另一个地方)。
    origin_url: str = Field(default="", max_length=4096)
    # 调用方核对过的那一版正文(`/api/doc` 等处给出的 `version`)。绑了文档就必须带:
    # 核对和写入是两个请求,没有它两头就没有共同事实。
    doc_version: str = Field(default="", max_length=64)
    # 采集那一刻这段引文在那一篇里是不是只有一处(1 = 只有一处);回跳退到「只找引文」那一档时
    # 按它决定能不能采信(见 `snip_text.js` 的 `snipSeek`)。不在服务端重算:服务端没有用户
    # 当时看的那一份正文。
    quote_unique: int = 0
    # 采集那一刻这条锚点定不定得住(1 = 整段锚点唯一落回用户选的那一处);记着 0 的回跳时一律
    # 不定位。默认 None = 没记下(老数据、没带这个字段的调用方),按原样放行,和 0 不是一回事。
    # 同样不在服务端重算。
    anchor_exact: int | None = None
    # 问答片段:这段话出自哪一条已经落库的消息。见下面那道归属核验。
    origin_msg: int = 0

    @field_validator("*", mode="before")
    @classmethod
    def _no_half_character(cls, value, info):
        """截断切开的「半个字」在这儿就拦住,见 `_LONE_SURROGATE`。

        抛 HTTPException 而不是 ValueError,并且必须排在 `max_length` 前面(`mode="before"`):
        `RequestValidationError` 的错误体带着 `input` 原串,序列化它会再崩成 500。这里回的话
        不带原串。`"*"` = 所有字段都过这一道。
        """
        if isinstance(value, str) and _LONE_SURROGATE.search(value):
            # 说出是哪个字段:前端据此知道是自己截断切开了字,不是用户选的那段话有问题
            raise HTTPException(
                400, f"{info.field_name} 里有半个字符(一个字被截断切开了),存不下来")
        return value


def _chat_message_id(conn, body: "SnippetRequest") -> int:
    """问答片段的归属核验:这段话出自哪一条消息,那条消息在不在这个会话里。

    会话号非空只说明那个对话存在:传输提前结束时页面上那条回答可能一个字都没落库。所以身份由
    后端确认过的消息 id 给(`done` 帧带回来、或历史消息自带),这里再核一次它确实在那个会话里;
    核不过就拒掉,不存一条点不回去的收藏。客户端另有一道(`chat.js` 的 `SNIP_CID`),两道都要。
    """
    mid = int(body.origin_msg or 0)
    ref = body.origin_ref.strip()
    if mid <= 0 or not ref.isdigit():
        raise HTTPException(
            400, "问答片段要带已落库的消息身份(这一轮可能还没保存,重问一次再收藏)")
    row = conn.execute(
        "SELECT 1 FROM messages WHERE id=? AND conversation_id=?",
        (mid, int(ref)),
    ).fetchone()
    if row is None:
        raise HTTPException(
            400, "这段回答还没落库(或者不属于这个对话),刷新后重问一次再收藏")
    return mid


class FavoritePatch(BaseModel):
    status: str | None = None
    note: str | None = None


def _stale_cutoff() -> str:
    from datetime import datetime, timedelta
    return (datetime.now() - timedelta(days=STALE_DAYS)).isoformat(timespec="seconds")


# 元数据有两个来源:索引里那篇文档(最新),和收藏那一刻存下的快照(`origin_*`)。
# 必须 LEFT JOIN:内连接会让没有 path 的、文档已不在索引里的条目从列表里消失,而计数是全表数的。
_FAV_SELECT = (
    "SELECT f.id, f.path, f.quote, f.prefix, f.suffix, f.note, f.status,"
    " f.action_json, f.origin, f.origin_ref, f.created_at, f.updated_at,"
    # 老数据是 NULL = 没记下,前端按「说不清」办(见 `snip_text.js` 的 `snipSpecOf`/`snipSeek`)。
    # 不许 COALESCE 成 0 或 1:那是比「没记下」更强的断言。`anchor_exact` 同理。
    " f.quote_unique, f.anchor_exact, f.origin_msg,"
    # 采集那一刻核对过的正文版本,回跳时和阅读页此刻的版本比,相等才敢用锚点的弱档。
    # 同样不许 COALESCE 成空串:空串会和「版本号读不出来」撞在一起。
    " f.doc_version,"
    + FAVORITE_DOCUMENT_COLUMNS + FAVORITE_DOCUMENT_JOIN
)

# path 和 `origin_title` 都空(迁移时置空的孤儿行)时列表也得有一行字可点。
_FAV_NO_TITLE = "(原文已不在索引里)"


@router.get("/api/favorites")
def api_favorites(status: str = "inbox"):
    """收藏列表(带文档元数据),按收藏时间倒序。

    返回指定状态或 all 全部条目,同时附带各状态计数、陈旧数(inbox 超过 STALE_DAYS
    没动过的)和整篇收藏 path 集合(搜索卡片/reader 的 ★ 状态用,不分状态)。
    """
    if status not in (*_FAV_STATUSES, 'all'):
        raise HTTPException(400, f"status 只能是 all/{'/'.join(_FAV_STATUSES)}")
    conn = store.connect()
    try:
        # `id` 是必须的那一半:`created_at` 只到秒,同一秒落库的几条没有它顺序就未定义。
        rows = conn.execute(
            _FAV_SELECT
            + (" WHERE f.status = ?" if status != 'all' else "")
            + " ORDER BY f.created_at DESC, f.id DESC",
            (status,) if status != 'all' else (),
        ).fetchall()
        favorites = []
        for r in rows:
            item = {**dict(r), "vault": vault_name(), "action": None}
            # path 为空时一律给空串(否则前端会拼出 `/doc/undefined`),由前端按 origin 走自己的回跳。
            item["path"] = item["path"] or ""
            item["document_available"] = bool(item["document_available"])
            item["title"] = item["title"] or _FAV_NO_TITLE
            aj = item.pop("action_json", "")
            if aj:
                try:
                    item["action"] = json.loads(aj)
                except ValueError:
                    pass
            favorites.append(item)
        counts = {s: 0 for s in _FAV_STATUSES}
        for r in conn.execute("SELECT status, COUNT(*) AS n FROM favorites GROUP BY status"):
            if r["status"] in counts:
                counts[r["status"]] = r["n"]
        stale = conn.execute(
            "SELECT COUNT(*) FROM favorites WHERE status='inbox' AND updated_at < ?",
            (_stale_cutoff(),),
        ).fetchone()[0]
        # `path IS NOT NULL`:迁移置空过的孤儿行也满足 quote='',不排掉会往数组里塞一个 null。
        doc_paths = [r["path"] for r in conn.execute(
            "SELECT DISTINCT path FROM favorites WHERE quote='' AND path IS NOT NULL"
        )]
        return {
            "favorites": favorites,
            "counts": counts, "stale": stale, "stale_days": STALE_DAYS,
            "doc_paths": doc_paths,
        }
    finally:
        conn.close()


@router.post("/api/favorites/toggle")
def api_favorite_toggle(body: FavoriteRequest):
    """收藏/取消收藏一篇文章(整篇条目,quote='';片段收藏不受影响)。"""
    conn = store.connect()
    try:
        if conn.execute(
            "SELECT 1 FROM documents WHERE path=?", (body.path,)
        ).fetchone() is None:
            raise HTTPException(404, "文档不在索引里")
        cur = conn.execute(
            "DELETE FROM favorites WHERE path=? AND quote=''", (body.path,)
        )
        favorited = cur.rowcount == 0
        new_id = None
        if favorited:
            now = _now()
            cur = conn.execute(
                "INSERT INTO favorites (path, created_at, updated_at) VALUES (?, ?, ?)",
                (body.path, now, now),
            )
            new_id = cur.lastrowid
        conn.commit()
        if new_id:
            favbrain.extract_action_async(new_id)  # 行动卡后台补全,不阻塞收藏
        return {"favorited": favorited}
    finally:
        conn.close()


@router.post("/api/favorites")
def api_favorite_snippet(body: SnippetRequest):
    """收藏一个片段(任意能展示正文的界面里选中文字后调用)。

    来源按 `path` 有没有分,不按 `origin` 分:
    - 有 `path`:对应 vault 里一篇被索引过的文档,回跳走 `/doc/…` 的锚点定位。
    - 没有 `path`:日报正文、问答回答、还没导出的订阅条目。`path` 落 NULL(不是空串,外键照查
      空串),标题/链接靠收藏那一刻的快照,回跳由前端按 `origin` 回各自面板。

    `path` 给了但不在索引里 → 404,不悄悄降级成「没有 path」那一类(该降级时调用方自己传空 path
    配 `origin=feed`)。`path` 给了就必须带 `doc_version`,落库前按盘上此刻那一份再核一次,
    核验到提交整段待在维护锁和写事务里(见 `_bind_and_insert`)。

    拒绝各报各的:404 不在了、503 读不出来 / 这一刻没法核对(含等维护锁超时)、409 已经是另一版。
    """
    prefix, quote, suffix = _anchor(body.prefix, body.quote, body.suffix)
    if not quote:
        raise HTTPException(400, "片段内容不能为空")
    if body.origin not in _ORIGINS:
        raise HTTPException(400, f"origin 只能是 {'/'.join(_ORIGINS)}")
    path = body.path.strip()
    version = body.doc_version.strip()
    title = body.origin_title.strip()
    if not path:
        if body.origin == "doc":
            raise HTTPException(400, "doc 来源的收藏必须带 path")
        if not title:
            # 列表、分诊、行动卡都靠它指代这一条;缺了宁可现在拒掉。
            raise HTTPException(400, "没有对应文档的收藏必须带 origin_title")
    if path and not version:
        raise HTTPException(400, "绑文档的收藏必须带 doc_version(核对过的正文版本)")
    conn = store.connect()
    try:
        msg_id = _chat_message_id(conn, body) if body.origin == "chat" else 0

        def insert() -> int:
            now = _now()
            cur = conn.execute(
                "INSERT INTO favorites (path, quote, prefix, suffix, note,"
                " origin, origin_ref, origin_title, origin_url,"
                " quote_unique, anchor_exact, origin_msg, doc_version,"
                " created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (path or None, quote, prefix, suffix, body.note.strip(),
                 body.origin, body.origin_ref.strip(), title,
                 body.origin_url.strip(),
                 1 if body.quote_unique else 0,
                 # 没带这个字段就存 NULL,不许折成 0(0 = 采集那一刻就定不住,回跳一律不定位)。
                 None if body.anchor_exact is None
                 else (1 if body.anchor_exact else 0),
                 msg_id or None,
                 # 核对过的那一版要跟着落库:回跳要靠「库里这一版 == 阅读页此刻这一版」才敢采信
                 # 锚点的弱档。path 为空时一律 NULL。
                 (version if path else "") or None, now, now),
            )
            return cur.lastrowid

        if path:
            new_id = _bind_and_insert(conn, path, version, insert)
        else:
            new_id = insert()
            conn.commit()
        favbrain.extract_action_async(new_id)   # 行动卡后台补全
        return {"id": new_id}
    finally:
        conn.close()


@router.patch("/api/favorites/{fav_id}")
def api_favorite_patch(fav_id: int, body: FavoritePatch):
    """状态流转(待试/已处理/沉底)或改备注。"""
    if body.status is not None and body.status not in _FAV_STATUSES:
        raise HTTPException(400, f"status 只能是 {'/'.join(_FAV_STATUSES)}")
    sets, args = ["updated_at=?"], [_now()]
    if body.status is not None:
        sets.append("status=?")
        args.append(body.status)
    if body.note is not None:
        sets.append("note=?")
        args.append(body.note.strip())
    conn = store.connect()
    try:
        cur = conn.execute(
            f"UPDATE favorites SET {', '.join(sets)} WHERE id=?", (*args, fav_id)
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "收藏不存在")
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


@router.delete("/api/favorites/{fav_id}", status_code=204)
def api_favorite_delete(fav_id: int):
    conn = store.connect()
    try:
        cur = conn.execute("DELETE FROM favorites WHERE id=?", (fav_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "收藏不存在")
        conn.commit()
    finally:
        conn.close()


@router.post("/api/favorites/archive-stale")
def api_favorite_archive_stale():
    """一键沉底:待试超过 STALE_DAYS 没动过的全部转 archived。"""
    conn = store.connect()
    try:
        cur = conn.execute(
            "UPDATE favorites SET status='archived', updated_at=?"
            " WHERE status='inbox' AND updated_at < ?",
            (_now(), _stale_cutoff()),
        )
        conn.commit()
        return {"archived": cur.rowcount}
    finally:
        conn.close()


class FavSettingsRequest(SettingsWriteRequest):
    model: str = ""   # 空 = 清除,回落默认问答模型


@router.get("/api/favorites/settings")
def api_favorite_settings():
    """收藏整理(行动卡/分诊)当前用的模型;下拉候选用 /api/models。"""
    with llm.settings_snapshot() as snapshot:
        return {"model": llm.get_fav_model(), "revision": llm.settings_revision(snapshot)}


@router.post("/api/favorites/settings")
def api_favorite_settings_set(body: FavSettingsRequest):
    _, revision = write_settings(body, lambda **options: llm.set_fav_model(body.model, **options))
    return {**api_favorite_settings(), "operation_revision": revision}


@router.get("/api/favorites/triage")
def api_favorite_triage():
    """分诊状态 + 缓存结果。fresh=False 表示 inbox 变过,结果可能过时(仍可展示)。"""
    return favbrain.triage_status()


@router.post("/api/favorites/triage/run")
def api_favorite_triage_run():
    """后台重跑分诊;前端轮询 GET /api/favorites/triage 直到 running=False。"""
    started = favbrain.run_triage_async()
    return {"started": started}


@router.post("/api/favorites/{fav_id}/extract")
def api_favorite_extract(fav_id: int):
    """手动补一张行动卡(收藏时提取失败/老数据没有时,前端点重试)。"""
    action = favbrain.extract_action(fav_id)
    if action is None:
        raise HTTPException(502, "行动卡生成失败(检查模型与 key 配置)")
    return {"action": action}
