# -*- coding: utf-8 -*-
"""条目级的「还有多少在等、卡在哪一环」—— 判据只有这一份。

硬约束在 `docs/decisions/intake-diagnostics.md` 第一节,改这块之前先读。

- 和同步中心的「需处理」区不是同一个问题:那边数的是这一轮 / 今天欠账的步骤,这里数的是近
  几天(`WINDOW_DAYS`)收进来、还卡着的条目。屏幕上不许共用「需处理」这个词,这里叫「待决定」。
- 每一档的判据都从它真正的主人那里取(`fulltext.queued_sql` / `held_sql` / `exhausted_sql`、
  `translate_scope.queued_sql` / `RETRY_SQL`),这里只做分组和排序,不许发明新的 WHERE。
- 三档必须分开,不许统称「抓取中」:还没取到全文(等一轮调度)、需人工确认(证据不足)、
  确定失败且预算耗尽(人要决定给不给新额度)。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from kb.feeds import fulltext, registry as reg, translate_scope
from kb.intake_diag import shelf

#: 「今天」「最近几天」按项目时区算(CLAUDE.md),不按宿主机。
TZ = ZoneInfo('Asia/Shanghai')

#: 面板只看最近几天。各组按自己那件事发生的时刻回看:待决定 / 待执行按收进来的时刻
#: (`fetched_at`),已完成按成功的时刻,已搁置按做决定的时刻;窗口外的不计数、不列出。
#: 窗口只收窄显示,不改任何一条内容的状态:管道照旧处理窗口外的条目,搁置记录不许删
#: (删了等于把人说过「不要了」的内容放回队列)。分档(`split`)、「从浏览器采集」的准入
#: (`capturable`)和详情(`one`)都不看窗口。
WINDOW_DAYS = 7

#: 收录这条链上的四个环节,和详情里那四步进度一一对应。
BODY, TRANSLATE, INGEST, SOURCE = '正文抓取', '翻译', '入库处理', '来源连接'

#: 条目的四步进度(来源级问题另有自己的四步,见 `kb.intake_diag.sources`)。
ITEM_STEPS = ('发现链接', '补齐正文', '翻译处理', '写入知识库')


@dataclass(frozen=True)
class Lane:
    """一档条目级积压。`group` 是面板上的分组,`step` 是它卡在第几步(0 基)。"""

    id: str
    group: str
    stage: str
    state: str
    summary: str
    step: int
    #: 这一档可以走哪几个出口(口径在 `kb.intake_diag.actions`),顺序就是屏幕上按钮的顺序。
    #: `capture`(从浏览器采集)和 `body`(手动补正文)写的是同一列、过同一道准入
    #: (`browser_capture._admit_body`),只许一起出现;`capture` 排前,`body` 是兜底
    #: (`docs/decisions/browser-capture.md`)。
    exits: tuple[str, ...]


#: 分组名。「待决定」刻意不叫「需处理」,理由见模块说明。
ATTENTION, QUEUED, RUNNING, RESOLVED, ARCHIVED = (
    'attention', 'queued', 'running', 'resolved', 'archived')

LANES: tuple[Lane, ...] = (
    Lane('body_held', ATTENTION, BODY, '待人工确认', '已挂起，不会自动重试', 1,
         ('requeue', 'capture', 'body', 'relink', 'run', 'snooze', 'exclude')),
    Lane('body_exhausted', ATTENTION, BODY, '重试已停止',
         '读不到原文，按订阅自带的内容继续走后面的流程', 1,
         ('run', 'requeue', 'capture', 'body', 'relink', 'snooze', 'exclude')),
    # 不许说「已按原文入库」:这一档只说明翻译额度用完了,入没入库是导出那一头的事实
    # (`exported_hash`),详情里逐条说。
    Lane('translate_exhausted', ATTENTION, TRANSLATE, '重试已停止',
         '译不动，按原文继续走后面的流程', 2,
         ('run', 'requeue', 'snooze', 'exclude')),
    Lane('body_queued', QUEUED, BODY, '待执行', '未开始 · 等待调度', 1,
         ('run', 'capture', 'body', 'relink', 'snooze', 'exclude')),
    Lane('translate_queued', QUEUED, TRANSLATE, '待执行', '未开始 · 等待调度', 2,
         ('run', 'snooze', 'exclude')),
    Lane('ingest_queued', QUEUED, INGEST, '待执行', '正文已定，等待写入知识库', 3,
         ('run', 'snooze', 'exclude')),
    # 两档「已完成」说的都是已经写进知识库(判据里那道 `exported_hash`),不是上游那一环完成了。
    Lane('body_recent', RESOLVED, BODY, '已完成', '正文已补齐，并已写进知识库', 3, ()),
    Lane('translate_recent', RESOLVED, TRANSLATE, '已完成', '译文已写进知识库', 3, ()),
    # 第三条到达成功的路:纯入库(自带中文全文、不需要补抓也不需要翻译,`fulltext_at` /
    # `translated_at` 永远是空串)。必须排在上面两档之后(`probes()` 的顺序),否则会数两遍。
    Lane('ingest_recent', RESOLVED, INGEST, '已完成', '已写进知识库', 3, ()),
)

BY_ID = {lane.id: lane for lane in LANES}
GROUPS = (ATTENTION, QUEUED, RUNNING, RESOLVED, ARCHIVED)
STAGES = (BODY, TRANSLATE, INGEST, SOURCE)


def window_cutoff(now: datetime | None = None) -> str:
    """面板回看窗口的下界,和 `reg.now()` 同一种形状(UTC ISO 带偏移),按项目时区回看。
    不许换成 SQL 的 `datetime('now','-7 day')`:没有 `T` 和偏移,字符串比较会在日界上判反。"""
    at = (now or datetime.now(TZ)).astimezone(TZ) - timedelta(days=WINDOW_DAYS)
    return at.astimezone(timezone.utc).isoformat(timespec='seconds')


def where(lane_id: str) -> tuple[str, list]:
    """这一档的 WHERE(拼在 `FROM feed_items` 之后)。判据一律转手,不新发明。"""
    if lane_id == 'body_queued':
        return fulltext.queued_sql()
    if lane_id == 'body_held':
        return fulltext.held_sql(), []
    if lane_id == 'body_exhausted':
        return fulltext.exhausted_sql()
    if lane_id == 'translate_queued':
        return translate_scope.queued_sql()
    if lane_id == 'translate_exhausted':
        # 「译不动」= 试过、试满、还没有译文,而且正文已经定下来。复用「手动重试」那颗按钮的
        # 射程 `RETRY_SQL` 再 AND 上额度用完:面板上数的正是那颗按钮会放回队列的那几条。
        # 搁置那一道已经在 `RETRY_SQL` 里,这里不再 AND 一遍。
        unsettled, uargs = fulltext.unsettled_sql()
        return (f'{translate_scope.RETRY_SQL} AND translate_tries>=?'
                f' AND NOT ({unsettled})',
                [translate_scope.MAX_TRIES, *uargs])
    if lane_id == 'ingest_queued':
        # 判据只有一句:vault 里还不是这一份内容。不许再要求 `fulltext_at` 非空:排重由
        # `exclusive_where` 按 `probes()` 的顺序做,多那一道会漏掉自带全文、没开补抓的条目。
        return f'exported_hash<>content_hash AND {shelf.free_sql()}', []
    # 「已完成」各档都自己核一遍导出回执(`exported_hash=content_hash`),不靠 `probes()`
    # 的顺序兜:否则改一次声明顺序就会出现「已完成」而 vault 里什么都没有。
    # 判据是「成功过」(`fulltext_at` / `translated_at` 非空)+「知识库里就是这一份」,
    # 不许拿 `*_tries>0` 当成功记录:那两列是剩余失败次数,重新排队和翻译成功都会把它清成 0。
    if lane_id == 'body_recent':
        return ("fulltext_at<>'' AND fulltext_at>=?"
                f" AND exported_hash=content_hash AND {shelf.free_sql()}"), [window_cutoff()]
    if lane_id == 'translate_recent':
        return ("translated_at<>'' AND translated_at>=?"
                f" AND exported_hash=content_hash AND {shelf.free_sql()}"), [window_cutoff()]
    if lane_id == 'ingest_recent':
        # 判据是交付本身(`exported_at` 由交付确认和回执同一笔写下),不是上游哪一环完成了。
        # `exported_hash=content_hash` 照旧自己核:内容在最近一次交付之后又更新过时该回到待办。
        # 老库的 `exported_at` 是空串,不在这个窗口里。
        return ("exported_at<>'' AND exported_at>=?"
                f" AND exported_hash=content_hash AND {shelf.free_sql()}"), [window_cutoff()]
    raise ValueError('未知的积压档位')


def probes() -> list[tuple[str, str, list]]:
    """分桶的探问顺序:搁置那一档排在最前,随后按 `LANES` 的声明顺序(这条链上谁先卡住)。

    这个顺序就是「一条内容算哪一档」的唯一答案(`exclusive_where` 按它把前面各档减掉)。
    各档的原始判据会重叠,屏幕上只算在根因那一档;原始判据照旧原样转手给管道。
    """
    out = [(ARCHIVED, shelf.live_sql(), [])]
    for lane in LANES:
        cond, args = where(lane.id)
        out.append((lane.id, cond, args))
    return out


def exclusive_where(lane_id: str) -> tuple[str, list]:
    """这一档独占的 WHERE:自己的判据,减掉 `probes()` 里排在它前面的每一档。
    计数、列表、分桶三处必须用同一份,否则各档相加和总数对不上。"""
    skip: list[str] = []
    for name, cond, args in probes():
        if name == lane_id:
            joined = ''.join(f' AND NOT ({earlier})' for earlier in skip)
            return f'({cond}){joined}', [*args, *_earlier_args(lane_id)]
        skip.append(cond)
    raise ValueError('未知的积压档位')


def _earlier_args(lane_id: str) -> list:
    out: list = []
    for name, _cond, args in probes():
        if name == lane_id:
            return out
        out.extend(args)
    return out


def shown_where(lane_id: str) -> tuple[str, list]:
    """这一档在面板上列出来的那一份:独占判据,再收进回看窗口(计数和列表都过它)。
    「已完成」各档的判据里已经带着按成功时刻的窗口,不再叠一道;其余按收进来的时刻收。"""
    cond, args = exclusive_where(lane_id)
    if BY_ID[lane_id].group == RESOLVED:
        return cond, args
    return f'{cond} AND feed_items.fetched_at>=?', [*args, window_cutoff()]


def counts(kinds=None) -> dict[str, dict[str, int]]:
    """`{kind: {lane_id: 条数}}`,从库里查。一档一条 `GROUP BY kind`;用的是独占判据且只数
    回看窗口里的(`shown_where`),所以各档相加等于顶上那个总数。"""
    wanted = list(kinds or reg.KINDS)
    out: dict[str, dict[str, int]] = {kind: {} for kind in wanted}
    with reg.read_db() as c:
        for lane in LANES:
            cond, args = shown_where(lane.id)
            rows = c.execute(f'SELECT kind,count(*) FROM feed_items WHERE {cond}'
                             ' GROUP BY kind', args).fetchall()
            tally = {row[0]: row[1] for row in rows}
            for kind in wanted:
                out[kind][lane.id] = tally.get(kind, 0)
    return out


#: 一屏最多列多少条。全库积压轻松上千条,一次全交出去既慢又没人读得完。
PAGE = 40

#: 列表与详情共用的取数。FROM 不起别名:`where()` 里的判据写的是 `feed_items.` 全名,
#: 起了别名就解析不出来。
_COLUMNS = """SELECT feed_items.key,kind,url,title,title_zh,published,fetched_at,
 content_rev,life,content_kind,exported_hash,content_hash,path,
 fulltext_at,fulltext_error,fulltext_tries,fulltext_hold,fulltext_url,
 translated_at,translate_error,translate_tries,lang,body_provenance,
 (SELECT group_concat(s.name,' / ') FROM subscription_items si
   JOIN subscriptions s ON s.id=si.subscription_id
   WHERE si.item_key=feed_items.key) AS subscriptions"""

#: 搁置那几列。判据转手 `shelf.row_sql`,不另写一遍:只按 key 取的话,删掉重收的新内容会
#: 带着上一世的搁置标记。
_SHELF_COLUMNS = shelf.row_sql()

#: 排序:失败过的排前面(和 `fetch_pending` 的取数顺序一致),同一批里新的在前,
#: `key` 收尾定序(`fetched_at` 只精确到秒)。
_ORDER = (' ORDER BY fulltext_tries DESC, translate_tries DESC,'
          ' published DESC, fetched_at DESC, feed_items.key LIMIT ? OFFSET ?')


def _narrow(kind: str, query: str, columns: tuple[str, ...]) -> tuple[str, list]:
    """来源筛选 + 搜索那两段。`columns` 是这一次允许被搜的列(全写死在本模块里)。"""
    cond, params = '', []
    if kind:
        cond += ' AND kind=?'
        params.append(reg.check_kind(kind))
    if query:
        cond += ' AND (' + ' OR '.join(f'{name} LIKE ?' for name in columns) + ')'
        params.extend([f'%{query}%'] * len(columns))
    return cond, params


#: 搜索命中哪几列。失败原因也要能搜:人记得的常常是那半句报错。
_SEARCH = ('title', 'title_zh', 'url', 'fulltext_error', 'fulltext_hold', 'translate_error')


def rows(lane_id: str, kind: str = '', query: str = '',
         offset: int = 0, limit: int = PAGE) -> dict:
    """这一档的条目(带总数)。总数按同一个 WHERE 查,不按返回的行数推。"""
    cond, args = shown_where(lane_id)
    extra, more = _narrow(kind, query, _SEARCH)
    sql_where = f'{cond}{extra}'
    params = [*args, *more]
    with reg.read_db() as c:
        total = c.execute(f'SELECT count(*) FROM feed_items WHERE {sql_where}',
                          params).fetchone()[0]
        found = c.execute(f'{_COLUMNS} FROM feed_items WHERE {sql_where}{_ORDER}',
                          (*params, max(1, limit), max(0, offset))).fetchall()
    return {'total': total, 'items': [dict(row) for row in found]}


def shelved(kind: str = '', query: str = '', offset: int = 0, limit: int = PAGE) -> dict:
    """已搁置那一组,暂缓和不再收录分别带回去。只列回看窗口里做的决定(`shelf.since_sql`);
    更早搁置的照旧搁置着,记录一行都不删。"""
    extra, more = _narrow(kind, query, ('title', 'title_zh', 'url'))
    sql_where = f'{shelf.since_sql()}{extra}'
    params = [window_cutoff(), *more]
    with reg.read_db() as c:
        total = c.execute(f'SELECT count(*) FROM feed_items WHERE {sql_where}',
                          params).fetchone()[0]
        found = c.execute(
            f'{_COLUMNS}{_SHELF_COLUMNS} FROM feed_items WHERE {sql_where}'
            ' ORDER BY published DESC, fetched_at DESC, feed_items.key LIMIT ? OFFSET ?',
            (*params, max(1, limit), max(0, offset))).fetchall()
    return {'total': total, 'items': [dict(row) for row in found]}


def one(key: str) -> dict | None:
    """单条的全部字段(详情抽屉用)。搁置列一起带上,搁置着的也要打得开。"""
    with reg.read_db() as c:
        row = c.execute(f'{_COLUMNS}{_SHELF_COLUMNS} FROM feed_items'
                        ' WHERE feed_items.key=?', (key,)).fetchone()
    return dict(row) if row else None


def identities(keys) -> dict[str, tuple[str, int]]:
    """这几条此刻的生命周期身份 `{key: (life, content_rev)}`,给执行凭证在确认时和动手时各比
    一次用(删掉重收的内容 key 不变)。取不到的 key 不进结果。"""
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return {}
    slots = ','.join('?' for _ in wanted)
    with reg.db() as c:
        rows = c.execute(f'SELECT key,life,content_rev FROM feed_items'
                         f' WHERE key IN ({slots})', wanted).fetchall()
    return {row['key']: (row['life'], row['content_rev']) for row in rows}


def capturable(refs) -> set[tuple[str, str]]:
    """这几条 `(kind, key)` 里此刻还能「从浏览器采集」的那几条(原样返回)。

    判据就是各档的出口表(`exits` 带 `capture`,按 `exclusive_where` 独占取),两块面板上那颗
    按钮共用这一份。`kind` 一起比:别的来源的档案 ID 不许凑巧撞上订阅内容的 key。
    纯读走 `read_db`(状态接口每次轮询都过这里)。
    """
    wanted = {(kind, key) for kind, key in refs if kind and key}
    if not wanted:
        return set()
    keys = sorted({key for _kind, key in wanted})
    slots = ','.join('?' for _ in keys)
    out: set[tuple[str, str]] = set()
    with reg.read_db() as c:
        for lane in LANES:
            if 'capture' not in lane.exits:
                continue
            cond, cargs = exclusive_where(lane.id)
            rows = c.execute(
                f'SELECT feed_items.key, feed_items.kind FROM feed_items'
                f' WHERE feed_items.key IN ({slots}) AND ({cond})',
                (*keys, *cargs)).fetchall()
            out.update(ref for row in rows if (ref := (row[1], row[0])) in wanted)
    return out


def split(keys, kind: str = '') -> dict[str, list[str]]:
    """把这几个 key 按此刻真正所在的那一档分桶(认库里的事实,不认前端的说法)。空串那一桶 =
    已经不在积压里。一次连接、每档一条 `IN` 查询(`reg.db()` 每开一次都连着建表补列)。
    `kind` 非空时约束查询本身:请求体里的 key 不一定属于路由上那个 kind。"""
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return {}
    slots = ','.join('?' for _ in wanted)
    extra, kargs = (' AND kind=?', [reg.check_kind(kind)]) if kind else ('', [])
    left, out = set(wanted), {}
    with reg.db() as c:
        for name, _cond, _args in probes():
            if not left:
                break
            cond, cargs = (shelf.live_sql(), []) if name == ARCHIVED \
                else exclusive_where(name)
            rows = c.execute(
                f'SELECT feed_items.key FROM feed_items'
                f' WHERE feed_items.key IN ({slots}){extra} AND ({cond})',
                (*wanted, *kargs, *cargs)).fetchall()
            if hit := [row[0] for row in rows if row[0] in left]:
                out[name] = hit
                left.difference_update(hit)
    if left:
        out[''] = [key for key in wanted if key in left]
    return out
