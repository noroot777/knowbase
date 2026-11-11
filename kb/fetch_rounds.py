# -*- coding: utf-8 -*-
"""当日抓取账本:今天抓了第几次、最后那一次往 vault 新落了多少篇(日报按钮旁那句提示)。

一个只装这一件事的小库 `fetch_rounds.db`(不进 kb.db:面板每 15 秒读一次,不能排在
索引那种长事务后面)。三张表:`rounds` 一次业务抓取一行,`segs` 参与这一轮物化的每次
运行一行,`items` 这一轮落下的每篇内容一行。硬约束在 `docs/decisions/daily.md`。

- **一次抓取 = 一个业务批次**(`pipeline_batch.round_key`),不是一次管道运行:一轮日报、
  一次勾了三个来源的同步都只开一轮。只跑导出的运行不开轮,它的回执不记。
- **成果只认生产者的回执**(`SourceCollector.materialize()` 的返回值),按**内容身份**
  去重,所以重放、两条通道各报一次都不多记。路径当不了身份:标题一改文件名就变。
- **`added` = 这次同步之后日报能多拿到多少。** 其中这一轮新抓到的(`fresh`)、之前抓到
  这次才补导的(`carried`)、说不清是哪一次抓到的(`unsure`,抓取身份是空串)分开报;
  `unsure` 不并进 `carried` —— 那是把「不知道」写成「确定不是」。
- **三种回答分得开**:确定没有(`n=0`)、确定 N 条、不可确认(`None`,或者 `partial` =
  这个数只是下界)。「确定」要这一轮登记过的运行**全部**交了结束行(`note_end`):收到过
  回执不算,一个运行交完也不算。
- **写不进去的那一笔不许变成一个看着确定的偏小值。** 会物化的运行登记不上就不往下抓
  (`NoEvidence`);登记之后哪一笔没写上,这一轮只报下界。
- 轮次按**开工那天**归属、按起跑时刻排先后;时间一律 Asia/Shanghai。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from kb.config import DATA_DIR

TZ = ZoneInfo('Asia/Shanghai')
FILE_NAME = 'fetch_rounds.db'
# 换成这张表之前的那本账。建库那一刻导入一次,之后不再读它。
LEGACY_NAME = 'fetch_rounds.jsonl'
# 账本里留几天。只回答「今天」,但不能只留今天:23:59 开的那一轮 00:01 才物化完。
_KEEP_DAYS = 2
_BUSY_SECONDS = 5
_VERSION = 1
_BROKEN = '.broken-'
# 没带运行身份的登记(不带 `seg` 的调用、导入的存量行)都归到这一个名下。
_SOLO = '-'

_SCHEMA = (
    'CREATE TABLE rounds (key TEXT PRIMARY KEY, day TEXT NOT NULL, at TEXT NOT NULL,'
    ' t TEXT NOT NULL, partial INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID',
    'CREATE TABLE segs (key TEXT NOT NULL, seg TEXT NOT NULL,'
    ' ended INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (key, seg)) WITHOUT ROWID',
    "CREATE TABLE items (key TEXT NOT NULL, item TEXT NOT NULL,"
    " fetch TEXT NOT NULL DEFAULT '', PRIMARY KEY (key, item)) WITHOUT ROWID",
    'CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID',
)
# 同一轮重复开是空操作,起跑事实(`day`/`at`/`t` 三样一起)取最早那一次。
_OPEN = ('INSERT INTO rounds (key, day, at, t) VALUES (?, ?, ?, ?) ON CONFLICT(key) DO UPDATE'
         ' SET day=excluded.day, at=excluded.at, t=excluded.t WHERE excluded.t < rounds.t')
_ENLIST = 'INSERT OR IGNORE INTO segs (key, seg) VALUES (?, ?)'
_END = ('INSERT INTO segs (key, seg, ended) VALUES (?, ?, 1)'
        ' ON CONFLICT(key, seg) DO UPDATE SET ended=1')
# 同一篇报两次而只有一次带得出抓取身份时留非空那个:空串是「说不清」,不许顶掉知道的。
_ITEM = ("INSERT INTO items (key, item, fetch) VALUES (?, ?, ?) ON CONFLICT(key, item)"
         " DO UPDATE SET fetch=excluded.fetch WHERE excluded.fetch <> ''")
_PARTIAL = 'UPDATE rounds SET partial=1 WHERE key=?'
# 这一天的账断过一次(坏库重建、旧账本读不全):那天抓过几次答不出来。
_BLIND = "INSERT OR IGNORE INTO meta (name, value) VALUES ('blind:' || ?, '')"

# 没写上的那几笔,下一次写(或者面板下一次读)时补:不物化的轮次没登记上的那一行,
# 以及缺了一笔的轮次。**还欠着的时候 `today()` 一律答「不可确认」。**
_owed_lock = threading.Lock()
_late: dict[str, tuple] = {}
_gaps: set[str] = set()


class NoEvidence(RuntimeError):
    """这一轮在账本上登记不上,所以没有往下抓(消息就是 `NO_EVIDENCE`)。

    单独一个类型,编排那一侧只把这一档的原因写进抓取卡片 —— 拿 `RuntimeError` 当判据会把
    采集器自己抛的运行时错误也说成「抓取没有起跑」。
    """


NO_EVIDENCE = (
    '这一轮抓取在当日账本上登记不上，所以没有往下抓：登记不上的话这一轮新落的文章永远'
    '不会进账，面板会笃定地报一个少记的数，而重导时它们已经不算新文件、补不回来。'
    '先看一眼磁盘空间，以及数据目录和里面那个 fetch_rounds.db 的权限')


# ---------- 回执上的两个身份、哪几棵树算成果 ----------

def text_field(value, *, missing_ok: bool = True) -> str | None:
    """协议里一个文本字段的**唯一判据**:读得懂给它,读不懂给 `None`。

    **不是字符串就是读不懂,不许 `str()` 糊过去** —— `str(None)` 是 `'None'`,一个非空
    字符串,当抓取身份用会被归进「确定不是这一轮抓的」。字段没给(`None`)默认算空串
    (「说不清」是合法答案);要求字段必须在场时传 `missing_ok=False`。

    采集器那一侧(`collector/cli.py` 的 `_item_text`)另有一份同口径的副本:两个包、两个
    进程,导不过来,改这里记得同步改它。
    """
    if value is None:
        return '' if missing_ok else None
    return value if isinstance(value, str) else None


def _identity(one) -> tuple[str, str, str]:
    """一条回执成果的 `(内容身份, 抓取身份, 路径)`;读不懂返回三个空串,由调用方记成缺口。

    只认 `kb.collectors.Fetched` 那个三元形状,字段必须是字符串。裸路径也照收(身份退成
    路径自己、抓取身份说不清):还按旧契约返回路径集合的采集器交上来的清单,拒掉就是
    把真落进库的那几篇少记成确定值。
    """
    if isinstance(one, str):
        return f'path:{one}', '', one
    try:
        cid, fid, path = one
    except (TypeError, ValueError):
        return '', '', ''
    got = [text_field(x, missing_ok=False) for x in (cid, fid, path)]
    return ('', '', '') if any(x is None for x in got) else (got[0], got[1], got[2])


def _scope_prefixes() -> list[tuple[tuple[str, ...], frozenset]] | None:
    """算「抓到的新内容」的那些树:各自的 vault 相对前缀 + 要跳过的子目录。

    **没读全就交 `None`,不许交一份少了几棵树的清单** —— 那会把一份真回执筛成空集。
    `resolve()` 抛 `OSError`(权限、目录暂时不可用)和 `RuntimeError`(循环符号链接)都是
    「答不出来」;`ValueError` 是那棵树确定不在 vault 底下,跳过它才对。
    """
    from kb.config import SOURCES, VAULT_ROOT

    try:
        root = Path(VAULT_ROOT).resolve()
    except (OSError, RuntimeError):
        return None
    out = []
    for src in SOURCES:
        if src.derived or not src.enabled:
            continue
        try:
            out.append((Path(src.root).resolve().relative_to(root).parts, src.skip_dirs))
        except (OSError, RuntimeError):
            return None
        except ValueError:
            continue
    return out


def in_scope(rel: str, prefixes) -> bool:
    """这个路径算不算「抓到的新内容」:和日报取材认的那批树一致(`daily._scope` ——
    非衍生、启用中、不在 `skip_dirs` 里)。条目化衍生树和原文是同一批内容,算进来的话
    一轮条目化就能让提示写出三位数而日报一条新的都没有。"""
    parts = Path(rel).parts
    for prefix, skip in prefixes:
        if parts[:len(prefix)] != prefix:
            continue
        rest = parts[len(prefix):]
        return not (rest and rest[0] in skip)
    return False


# ---------- 库 ----------

def _file() -> Path:
    return DATA_DIR / FILE_NAME


def _now(now: datetime | None = None) -> datetime:
    """项目时区的此刻;不带时区的按项目时区补齐。"""
    at = now or datetime.now(TZ)
    return at.replace(tzinfo=TZ) if at.tzinfo is None else at.astimezone(TZ)


def _day(at: datetime) -> str:
    return at.date().isoformat()


def _connect() -> sqlite3.Connection:
    """连上账本;头一次连上时建表,并把旧账本导进来。

    建表在一个 `BEGIN IMMEDIATE` 里,取到写锁之后再问一次版本:两个连接同时头一次连上时
    后到的那个等前一个建完(等锁走 busy timeout),不许因此被当成「登记不上」。所以这里
    不切 WAL —— 切日志模式那一句不等锁。**挪开过的坏库各算一天「答不出来」**,记在建库
    这一笔里:挪开之后、重建登记之前出任何岔子,这句话都不会丢。
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_file(), timeout=_BUSY_SECONDS, isolation_level=None)
    try:
        if conn.execute('PRAGMA user_version').fetchone()[0] != _VERSION:
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute('PRAGMA user_version').fetchone()[0] != _VERSION:
                for statement in _SCHEMA:
                    conn.execute(statement)
                for day in _broken_days():
                    conn.execute(_BLIND, (day,))
                _import_legacy(conn)
                conn.execute(f'PRAGMA user_version={_VERSION}')
            conn.execute('COMMIT')
    except BaseException:
        conn.close()
        raise
    return conn


def _write(work=None) -> None:
    """一个写事务:先补上之前没写上的那几笔,再做 `work(conn)`,一起提交。

    写不成就抛(`sqlite3.Error` / `OSError`),这一个事务里的东西一行都不留 —— 所以
    「结束行落了、它前面那几笔没落」这种前缀不存在。
    """
    with _owed_lock:
        late, gaps = dict(_late), set(_gaps)
    conn = _connect()
    try:
        conn.execute('BEGIN IMMEDIATE')
        for row in late.values():
            conn.execute(_OPEN, row)
        for key in gaps:
            conn.execute(_PARTIAL, (key,))
        if work is not None:
            work(conn)
        conn.execute('COMMIT')
    finally:
        conn.close()
    with _owed_lock:
        for key, row in late.items():
            if _late.get(key) == row:
                del _late[key]
        _gaps.difference_update(gaps)


def _owing() -> bool:
    with _owed_lock:
        return bool(_late or _gaps)


def _set_aside(at: datetime) -> None:
    """把读不成库的那个文件挪开(连同它的日志文件),名字里带上是哪一天坏的。它是纯展示
    账本:文章、库、日报都不在里面,留着只会让每一次同步都登记不上。"""
    for suffix in ('', '-journal', '-wal', '-shm'):
        path = Path(f'{_file()}{suffix}')
        try:
            path.rename(f'{path}{_BROKEN}{at:%Y%m%d-%H%M%S}')
        except FileNotFoundError:
            pass


def _broken_days() -> list[str]:
    """挪开过坏库的那几天(从留下的文件名上读)。"""
    days = set()
    for path in DATA_DIR.glob(f'{FILE_NAME}{_BROKEN}*'):
        stamp = path.name.rsplit(_BROKEN, 1)[1][:8]
        if len(stamp) == 8 and stamp.isdigit():
            days.add(f'{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}')
    return sorted(days)


def _import_legacy(conn: sqlite3.Connection) -> None:
    """把 JSONL 那本旧账搬进来,只在建库那一刻做这一次。

    行的五种形状照旧认:开轮(带 `day`)、回执(`items`,或更老的 `paths`)、不可确认
    (`partial`)、运行登记(`seg`)、运行交完(`seg` + `end`)。**读不全就把今天记成
    答不出来**:文件读不出来、有行读不懂时,今天抓过几次我们不知道。找不到轮次的行
    直接略过(它那一轮早就滚出了保留窗口)。会物化而一个运行都没登记过的老轮次只能
    报下界。
    """
    from kb.pipeline_persist import _loads_json

    try:
        lines = (DATA_DIR / LEGACY_NAME).read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return
    except (OSError, UnicodeDecodeError):
        conn.execute(_BLIND, (_day(_now()),))
        return
    torn, expects = False, set()
    for raw in filter(None, map(str.strip, lines)):
        obj = _loads_json(raw)
        if not isinstance(obj, dict) or not obj.get('key'):
            torn = True
            continue
        key = str(obj['key'])
        if 'day' in obj:
            _legacy_open(conn, key, obj)
            if obj.get('ex', 1):
                expects.add(key)
        elif not conn.execute('SELECT 1 FROM rounds WHERE key=?', (key,)).fetchone():
            continue
        if obj.get('partial'):
            conn.execute(_PARTIAL, (key,))
        if 'seg' in obj or obj.get('end'):
            conn.execute(_END if obj.get('end') else _ENLIST, (key, str(obj.get('seg') or _SOLO)))
        if 'items' in obj or 'paths' in obj:
            pairs = _legacy_pairs(obj)
            if pairs is None:
                torn = True
                continue
            conn.executemany(_ITEM, [(key, cid, fid) for cid, fid in pairs])
    for key in expects:
        if not conn.execute('SELECT 1 FROM segs WHERE key=?', (key,)).fetchone():
            conn.execute(_PARTIAL, (key,))
    if torn:
        conn.execute(_BLIND, (_day(_now()),))


def _legacy_open(conn: sqlite3.Connection, key: str, obj: dict) -> None:
    """旧账本的一条开轮行。同一轮有几条时起跑事实取最早那条;**说不出起跑时刻的(没有
    `at` / `t`)不许顶掉说得出的**,都说不出时按更早那一天算 —— 答案是数据的函数,不是
    行序的函数。"""
    day, at = str(obj.get('day') or ''), str(obj.get('at') or '')
    start = str(obj.get('t') or '') or (f'{at}:00.000000' if at else '')
    known = conn.execute('SELECT day, t FROM rounds WHERE key=?', (key,)).fetchone()
    if known is None:
        conn.execute('INSERT INTO rounds (key, day, at, t) VALUES (?, ?, ?, ?)',
                     (key, day, at, start))
    elif (start and (not known[1] or start < known[1])) or (
            not start and not known[1] and day < known[0]):
        conn.execute('UPDATE rounds SET day=?, at=?, t=? WHERE key=?', (day, at, start, key))


def _legacy_pairs(obj: dict) -> list[tuple[str, str]] | None:
    """旧账本一条回执行里的 `(内容身份, 抓取身份)`;读不懂返回 `None`。

    `items` 是 `[[内容身份, 抓取身份], …]`,`paths` 是更老的 `[路径, …]`(那时还没记
    抓取身份,一律空串)。
    """
    if 'items' not in obj:
        raw = obj.get('paths')
        if not isinstance(raw, list) or not all(isinstance(one, str) for one in raw):
            return None
        return [(f'path:{one}', '') for one in raw if one]
    if not isinstance(obj['items'], list):
        return None
    out = []
    for one in obj['items']:
        if not isinstance(one, (list, tuple)) or not one:
            return None
        cid = text_field(one[0], missing_ok=False)
        fid = text_field(one[1]) if len(one) > 1 else ''
        if not cid or fid is None:
            return None
        out.append((cid, fid))
    return out


# ---------- 对外那几个动作 ----------

def round_key() -> str:
    """此刻属于哪一次**业务抓取** —— 账本的键,也是回执里的抓取身份。

    采集器往自己的库里记「这一条是哪一次抓到的」时问的就是它(`feed_items.fetch_round`、
    公众号那张 `article_fetch_rounds`)。算法只有一处,在 `pipeline_batch.round_key`。
    管道没在跑时是空串(「说不清」),不冒充任何一次抓取。
    """
    from kb.pipeline_batch import round_key as _business

    return _business()[0]


def open_round(key: str, now: datetime | None = None,
               materializes: bool = True, seg: str = '') -> None:
    """抓取阶段开始时报到:今天又开了一次抓取(同一个 `key` 重复调不多算一次)。

    `materializes`:这次运行后面还跑不跑物化。只勾了抓取的运行一篇都落不进 vault,它的
    0 条是确定的;会物化的运行把自己(`seg`,这次运行的 run id)登记成这一轮要等的人,
    交了结束行才算数 —— 不登记的话第一个运行交完就冒充了整批交完。

    **会物化而登记不上就抛 `NoEvidence`,而且什么都不留下**(登记是一个事务):继续抓会
    产生一批永远不进账的文章。不物化的运行不拦,那一行留着下次补。**库文件本身坏了
    (不是一个数据库、内容损坏)时挪开重建再登记**,并把今天记成答不出来 —— 一份坏掉的
    展示账本不许把抓取永久拦住。
    """
    if not key:
        return
    at, key = _now(now), str(key)
    row = (key, _day(at), at.strftime('%Y-%m-%d %H:%M'), at.strftime('%Y-%m-%d %H:%M:%S.%f'))
    floor = _day(at - timedelta(days=_KEEP_DAYS - 1))

    def enter(conn):
        conn.execute(_OPEN, row)
        if materializes:
            conn.execute(_ENLIST, (key, str(seg) or _SOLO))
        conn.execute('DELETE FROM rounds WHERE day < ?', (floor,))
        for table in ('segs', 'items'):
            conn.execute(f'DELETE FROM {table} WHERE key NOT IN (SELECT key FROM rounds)')

    try:
        try:
            _write(enter)
        except sqlite3.DatabaseError as error:
            if type(error) is not sqlite3.DatabaseError:    # 锁、磁盘满、权限:不是坏库
                raise
            _set_aside(at)
            _write(enter)
    except (sqlite3.Error, OSError):
        if materializes:
            raise NoEvidence(NO_EVIDENCE) from None
        with _owed_lock:
            _late.setdefault(key, row)


def _note(key: str, work) -> None:
    """往**开过的**那一轮上记一笔;没开过这一轮就什么都不记(它不是一次抓取)。

    按 `key` 找轮次,不按「今天」:23:59 开的轮次 00:01 才物化完。**不抛**:展示账本写
    不上不该把这一轮抓取带红。写不上就记下「这一轮缺了一笔」,补写时它落成 `partial`。
    """
    key = str(key)

    def guarded(conn):
        if conn.execute('SELECT 1 FROM rounds WHERE key=?', (key,)).fetchone():
            work(conn, key)

    try:
        _write(guarded)
    except (sqlite3.Error, OSError):
        with _owed_lock:
            _gaps.add(key)


def note_new(key: str, items) -> None:
    """这一轮往 vault 新落了哪几篇 —— 参数是生产者交回来的那串 `kb.collectors.Fetched`。

    不收一个数(调用方就没法把别的阶段算出来的产出当成抓取成果递进来),收内容身份
    (去重按它)和抓取身份(那句分解按它)。不在取材范围内的按路径筛掉(`in_scope`),那是
    正常的筛掉;**范围算不出来、清单里有读不懂的行,这一轮就只报下界** —— 跳过而不留
    标记等于交一个看着确定的偏小值。
    """
    if not key:
        return
    scope = _scope_prefixes()
    if scope is None:
        note_unknown(key)
        return
    keep: dict[str, str] = {}
    torn = False
    for one in items:
        cid, fid, path = _identity(one)
        if not cid or not path:
            torn = True
        elif in_scope(path, scope):
            keep[cid] = fid or keep.get(cid, '')

    def work(conn, key):
        conn.executemany(_ITEM, [(key, cid, fid) for cid, fid in sorted(keep.items())])
        if torn:
            conn.execute(_PARTIAL, (key,))

    _note(key, work)


def note(key: str, produce) -> None:
    """跑一次生产者,把它交回来的回执记进这一轮。

    「说不出来」(返回 `None`)和「中途炸了」对账本是同一件事:这一段的条数不全。口径
    只放在这一处,免得某个调用点把 `None` 当成空集。
    """
    got = None
    try:
        got = produce()
    finally:
        if got is None:
            note_unknown(key)
        else:
            note_new(key, got)


def note_unknown(key: str) -> None:
    """这一轮有一段成果说不出来(采集器给不出清单、物化中途炸了):只报下界。

    少了这一笔,三个来源里炸掉的那一个会让面板拿前两个的数当确定的总数。
    """
    if key:
        _note(key, lambda conn, key: conn.execute(_PARTIAL, (key,)))


def note_end(key: str, seg: str = '') -> None:
    """这次运行(`seg`)的物化明确走完了 —— 只有它能把一轮变成「确定的 N 条」,而且要
    登记过的运行全都交齐。

    没登记过的运行交结束行时一并算登记(一批里只跑导出的那次运行没开过轮)。写在逐来源
    循环走完之后,不写在某个来源的回执里。
    """
    if key:
        mark = str(seg) or _SOLO
        _note(key, lambda conn, key: conn.execute(_END, (key, mark)))


def today(now: datetime | None = None) -> dict | None:
    """今天抓了第几次、最后那一次新落了多少。

    `{'n': 今天第几次, 'added': 那一次新落了多少篇, 'fresh': 其中这一次新抓到的,
    'carried': 其中之前抓到、这一次才补导进来的, 'unsure': 其中说不清是哪一次抓到的,
    'partial': 这个数是不是只是下界, 'at': 'HH:MM'}`;`n=0` 是确定今天还没有抓取过。
    **读不出来、还有没写上的行、今天的账断过时返回 `None`(不可确认)**,由 API 原样交给
    前端。还欠着行时顺手补一次,不然故障恢复之后要等下一次抓取才补。
    """
    day = _day(_now(now))
    try:
        if _owing():
            _write()
        conn = _connect()
        try:
            conn.execute('BEGIN')       # 下面几句读的是同一份快照
            blind = conn.execute("SELECT 1 FROM meta WHERE name = 'blind:' || ?",
                                 (day,)).fetchone()
            mine = conn.execute('SELECT key, at, partial FROM rounds WHERE day=?'
                                ' ORDER BY t, key', (day,)).fetchall()
            key, at, partial = mine[-1] if mine else ('', '', 0)
            waiting = conn.execute('SELECT count(*) FROM segs WHERE key=? AND ended=0',
                                   (key,)).fetchone()[0]
            added, fresh, unsure = conn.execute(
                "SELECT count(*), coalesce(sum(fetch=?), 0), coalesce(sum(fetch=''), 0)"
                ' FROM items WHERE key=?', (key, key)).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return None
    if blind or _owing():
        return None
    return {'n': len(mine), 'added': added, 'fresh': fresh,
            'carried': added - fresh - unsure, 'unsure': unsure,
            'partial': bool(partial or waiting), 'at': at[-5:]}
