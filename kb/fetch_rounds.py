# -*- coding: utf-8 -*-
"""当日抓取账本:今天抓了第几次、最后那一次往 vault 新落了多少篇(日报按钮旁那句提示)。

一个只装这一件事的小库 `fetch_rounds.db`(不进 kb.db:面板每 15 秒读一次,不能排在
索引那种长事务后面)。三张表:`rounds` 一次业务抓取一行,`segs` 参与这一轮物化的每次
运行一行,`items` 这一轮落下的每篇内容一行。硬约束在 `docs/decisions/daily.md`。

- **一次抓取 = 一个业务批次**(`pipeline_batch.round_key`),不是一次管道运行:一轮日报、
  一次勾了三个来源的同步都只开一轮。只跑导出的运行不开轮,没开过的轮次它的回执不记。
- **成果只认生产者的回执**(`SourceCollector.materialize()` 的返回值),按**内容身份**
  去重,所以重放、两条通道各报一次都不多记。路径当不了身份:标题一改文件名就变。
- **`added` = 这次同步之后日报能多拿到多少。** 其中这一轮新抓到的(`fresh`)、之前抓到
  这次才补导的(`carried`)、说不清是哪一次抓到的(`unsure`,抓取身份是空串)分开报;
  `unsure` 不并进 `carried` —— 那是把「不知道」写成「确定不是」。
- **三种回答分得开**:确定没有(`n=0`)、确定 N 条、不可确认(`None`,或者 `partial` =
  这个数只是下界)。「确定」要这一轮登记过的运行**全部**交了结束行(`note_end`):收到过
  回执不算,一个运行交完也不算。
- **「不确定」只认盘上那一份,不认哪个进程的内存** —— 读的人多半在另一个进程里,或者
  是重启之后的自己。所以登记写在事情发生之前:抓取之前先开轮(`open_round`),往 vault
  落东西之前盘上先有一行「这次运行还没交完」(`open_round` / `note_begin`),**登记不上
  就不往下走**(`NoEvidence`)。之后哪一笔没写上,这一轮只报下界:那一笔跟着这次运行的
  结束行同一个事务落盘,进程在那之前没了,盘上留着的正是「还没交完」。
- 轮次按**开工那天**归属、按起跑时刻排先后;时间一律 Asia/Shanghai。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from kb import config

TZ = ZoneInfo('Asia/Shanghai')
FILE_NAME = 'fetch_rounds.db'
# 换成这张表之前的那本账。建库那一刻导入一次,之后不再读它。
LEGACY_NAME = 'fetch_rounds.jsonl'
# 旧代码的欠账凭证:哪个进程手里有行没写进那本账,就在这个目录里留一份
# `{"day": 哪天写的, "keys": [轮次, …]}`。跟旧账本一起导入。
LEGACY_OWED = 'fetch_rounds.pending'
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
# 这次运行要开始往 vault 落东西了:只记在开过的轮次上,交完过的也翻回「没交完」。
_BEGIN = ('INSERT INTO segs (key, seg) SELECT ?, ? WHERE EXISTS (SELECT 1 FROM rounds WHERE key=?)'
          ' ON CONFLICT(key, seg) DO UPDATE SET ended=0')
_END = ('INSERT INTO segs (key, seg, ended) VALUES (?, ?, 1)'
        ' ON CONFLICT(key, seg) DO UPDATE SET ended=1')
# 同一篇报两次而只有一次带得出抓取身份时留非空那个:空串是「说不清」,不许顶掉知道的。
_ITEM = ("INSERT INTO items (key, item, fetch) VALUES (?, ?, ?) ON CONFLICT(key, item)"
         " DO UPDATE SET fetch=excluded.fetch WHERE excluded.fetch <> ''")
_PARTIAL = 'UPDATE rounds SET partial=1 WHERE key=?'
# 这一天的账断过一次(坏库重建、旧账本读不全):那天抓过几次答不出来。
_BLIND = "INSERT OR IGNORE INTO meta (name, value) VALUES ('blind:' || ?, '')"

# 缺了一笔的轮次,下一次写(或者面板下一次读)时落成 `partial`。**还欠着的时候 `today()`
# 一律答「不可确认」。** 它只是本进程里的提前量,别的进程靠的是盘上那一行「还没交完」
# (见模块开头):缺的这一笔和那次运行的结束行在同一个事务里落盘。
_owed_lock = threading.Lock()
_gaps: set[str] = set()


class NoEvidence(RuntimeError):
    """这一步在账本上登记不上,所以没有往下走(消息是 `NO_EVIDENCE` / `NO_BEGIN`)。

    单独一个类型,编排那一侧只把这一档的原因写进阶段卡片 —— 拿 `RuntimeError` 当判据会把
    采集器自己抛的运行时错误也说成「抓取没有起跑」。
    """


_LOOK_AT = '先看一眼磁盘空间，以及数据目录和里面那个 fetch_rounds.db 的权限'
NO_EVIDENCE = (
    '这一轮抓取在当日账本上登记不上，所以没有往下抓：登记不上的话面板会把这一轮说成'
    '没发生过，新落的文章也永远不会进账、报出来的是一个少记的数，而重导时它们已经不算'
    '新文件、补不回来。' + _LOOK_AT)
NO_BEGIN = (
    '这次导出在当日账本上登记不上，所以没有往下导：登记不上的话这次新落的文章不会进账，'
    '面板会笃定地报一个少记的数。抓到的内容还在采集器那边，账本恢复之后再同步一次就会'
    '导出来。' + _LOOK_AT)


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

    try:
        root = Path(config.vault_root()).resolve()
    except (OSError, RuntimeError):
        return None
    out = []
    for src in config.sources():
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
    return config.data_dir() / FILE_NAME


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
    config.data_dir().mkdir(parents=True, exist_ok=True)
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
        gaps = set(_gaps)
    conn = _connect()
    try:
        conn.execute('BEGIN IMMEDIATE')
        for key in gaps:
            conn.execute(_PARTIAL, (key,))
        if work is not None:
            work(conn)
        conn.execute('COMMIT')
    finally:
        conn.close()
    with _owed_lock:
        _gaps.difference_update(gaps)


def _owing() -> bool:
    with _owed_lock:
        return bool(_gaps)


def _register(work, at: datetime, refusal: str) -> None:
    """登记那一类的写(开轮、报到「要开始落东西了」):写不成就抛 `NoEvidence(refusal)`,
    一行都不留。

    **库文件本身坏了(不是一个数据库、内容损坏)时挪开重建再登记**,并把今天记成答不
    出来 —— 一份坏掉的展示账本不许把同步永久拦住。锁、磁盘满、权限不算坏库。
    """
    try:
        try:
            _write(work)
        except sqlite3.DatabaseError as error:
            if type(error) is not sqlite3.DatabaseError:
                raise
            _set_aside(at)
            _write(work)
    except (sqlite3.Error, OSError):
        raise NoEvidence(refusal) from None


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
    for path in config.data_dir().glob(f'{FILE_NAME}{_BROKEN}*'):
        stamp = path.name.rsplit(_BROKEN, 1)[1][:8]
        if len(stamp) == 8 and stamp.isdigit():
            days.add(f'{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}')
    return sorted(days)


def _import_legacy(conn: sqlite3.Connection) -> None:
    """把旧账搬进来,只在建库那一刻做这一次:JSONL 那本账,连同它旁边那几份欠账凭证。

    **读不全就把今天记成答不出来**:哪一样读不出来、有哪一处读不懂,今天抓过几次我们
    就不知道。凭证排在账本后面读 —— 它说的是「这几轮还有行没写进账本」。
    """
    whole = _legacy_lines(conn)
    whole = _legacy_owed(conn) and whole
    if not whole:
        conn.execute(_BLIND, (_day(_now()),))


def _legacy_lines(conn: sqlite3.Connection) -> bool:
    """JSONL 那本旧账的每一行;返回「读全了没有」。

    行的五种形状照旧认:开轮(带 `day`)、回执(`items`,或更老的 `paths`)、不可确认
    (`partial`)、运行登记(`seg`)、运行交完(`seg` + `end`)。找不到轮次的行直接略过
    (它那一轮早就滚出了保留窗口),那不是读不懂。会物化而一个运行都没登记过的老轮次
    只能报下界。
    """
    from kb.pipeline_persist import _loads_json

    try:
        lines = (config.data_dir() / LEGACY_NAME).read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return True
    except (OSError, UnicodeDecodeError):
        return False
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
    return not torn


def _legacy_owed(conn: sqlite3.Connection) -> bool:
    """旧代码留下的欠账凭证;返回「读全了没有」。

    一份凭证 = 某个进程手里有这几轮的行没写进旧账本(登记、回执、结束行都可能),而它
    多半已经不在了。**账本里那几行可以全部合法,却不是全部事实**:认得出来的那一轮从此
    只报下界;**账本里压根没有的轮次算读不全**(今天确实抓过一次而盘上没有它),读不懂
    的凭证、列不出来的目录同档。过了保留窗口的凭证不看:它指的那一轮早就不在了。
    """
    from kb.pipeline_persist import _load_json

    try:
        certs = sorted(path for path in (config.data_dir() / LEGACY_OWED).iterdir()
                       if path.name.endswith('.json'))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    floor = _day(_now() - timedelta(days=_KEEP_DAYS - 1))
    whole = True
    for path in certs:
        obj = _load_json(path)
        day, keys = (obj.get('day'), obj.get('keys')) if isinstance(obj, dict) else (None, None)
        if not _is_day(day) or not isinstance(keys, list):
            whole = False
        elif day >= floor:
            for key in filter(None, keys):
                if conn.execute(_PARTIAL, (str(key),)).rowcount == 0:
                    whole = False
    return whole


def _is_day(value) -> bool:
    """是不是一个 `YYYY-MM-DD`(保留窗口按字符串比,形状不对的排不进去)。"""
    try:
        return isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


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

    **登记不上就抛 `NoEvidence`,而且什么都不留下**(登记是一个事务):会物化的继续抓会
    产生一批永远不进账的文章;不物化的也一样拦 —— 放它过去的话「今天又抓了一次」只在
    这个进程的内存里,换一个进程读就是确定的「没抓过」。库文件本身坏了不算登记不上
    (见 `_register`)。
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

    _register(enter, at, NO_EVIDENCE)


def note_begin(key: str, seg: str = '', now: datetime | None = None) -> None:
    """这次运行(`seg`)要开始往 vault 落东西了:盘上先留一行「它还没交完」,`note_end`
    才把它翻过来。

    抓取阶段开过轮的运行这一行已经在了;这里补的是**没抓取就来导出的那种运行**(一批里
    只勾了导出、抓取那一步被跳过):它不留这一行的话,前面的运行都交完了的那一轮在它
    落文章的整段时间里照旧报「确定 N 条」,进程中途没了、或者哪一笔回执没写上,那个
    偏小的数就永久确定下去。没开过的轮次什么都不记(它不是一次抓取)。

    **留不下这一行就抛 `NoEvidence`,不往下导**(抓到的内容还在采集器那边,下次照样导得
    出来)。写不成时再读一次盘上:这一轮确定没开过、或者这一行已经在了,都照常放行。
    """
    if not key:
        return
    key, mark = str(key), str(seg) or _SOLO
    try:
        _register(lambda conn: conn.execute(_BEGIN, (key, mark, key)), _now(now), NO_BEGIN)
    except NoEvidence:
        if not _begun(key, mark):
            raise


def _begun(key: str, mark: str) -> bool:
    """盘上已经用不着 `note_begin` 那一行了:这一轮确定没开过,或者这次运行「还没交完」
    那一行已经在。读不出来是说不清,不算。"""
    try:
        conn = _connect()
        try:
            row = conn.execute(
                'SELECT (SELECT ended FROM segs WHERE segs.key = rounds.key AND seg = ?)'
                ' FROM rounds WHERE key = ?', (mark, key)).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return False
    return row is None or row[0] == 0


def _note(key: str, work) -> None:
    """往**开过的**那一轮上记一笔;没开过这一轮就什么都不记(它不是一次抓取)。

    按 `key` 找轮次,不按「今天」:23:59 开的轮次 00:01 才物化完。**不抛**:展示账本写
    不上不该把这一轮抓取带红。写不上就记下「这一轮缺了一笔」,补写时它落成 `partial`
    —— 最晚跟这次运行的结束行同一个事务(`_write`),所以盘上不会出现「交完了」而缺的
    那一笔没记上。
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

    没登记过的运行交结束行时一并算登记(没经过 `note_begin` 的调用方)。写在逐来源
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
