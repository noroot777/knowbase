"""Persistent subscriptions and fetched items, independent of the rebuildable search index.

这个模块被好几块的硬约束管着,改之前先读对应那一份 `docs/decisions/`:默认订阅补种
(`defaults-backfill.md`)、新订阅的历史下界(`history-depth.md`)、语言判定与翻译队列
(`translate.md`)、`uses_channel` 与通道就绪(`x-channels.md`)。
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import sqlite3
import time
from contextlib import contextmanager, suppress
from functools import lru_cache
# 直接按名字拿:`sqlite3` 这个模块名在测试里会被换成一个只有 connect/Row 的替身,
# 而异常类不随连接工厂变 —— 走 `sqlite3.OperationalError` 会在那种替身下 AttributeError。
from sqlite3 import OperationalError
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from kb import config
from kb.feeds import read_ready
from kb.feeds.exclusion import item_key
# 库结构整组搬去了 `kb/feeds/schema.py`(这边到了 700 行上限):建表语句、后加的
# 那些列、以及老库的补列。这里**原地再导出**:`reg.SCHEMA` / `reg._migrate` 那些
# 调用一个字都没改,实现仍然只有一份 —— 下面 `db()` 拿的也是这个模块属性,所以
# 回归里那一处打桩照旧穿得过去。`EXCLUSION_SCHEMA` 跟着搬走了,它只在拼建表
# 语句那一处用。
from kb.feeds.schema import (SCHEMA, _ADDED_COLUMNS,   # noqa: F401 - 再导出
                             _migrate)
# 范围目标的身份口径整组搬去了 `kb/feeds/targets.py`(这边到了 700 行上限),
# 这里**原地再导出**:`reg.in_scope` / `reg.id_target` 那些调用一个字都没改,
# 实现仍然只有一份。
from kb.feeds.targets import (ID_PREFIX, NAME_PREFIX,   # noqa: F401 - 再导出
                              bare_target, id_target, in_scope, name_target,
                              target_source_id, target_source_name)
from kb.source_types import feed_types, permits_link_body


def db_path() -> Path:
    return config.data_dir() / 'feeds.db'


KINDS = {k: s.label for k, s in feed_types().items()}


# 「这段文字要不要翻译」搬去了 `kb/feeds/lang.py`(700 行上限)。**公开名字仍然
# 从这里取** —— `reg.text_language` 有五个模块在用、两组回归在打桩,而 `put_items`
# 自己也走这个模块属性,所以这一行既是出口也是打桩点。
from kb.feeds.lang import text_language  # noqa: E402,F401


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def moment() -> str:
    """一件事**发生在什么时候**(`error_at` / `note_at`),记到微秒。

    「问题与待办」一个账号只列最后发生的那一条,靠这两列和 X 那几条的浮点时刻比先后。
    `now()` 只记到秒:同一频道先连接失败、紧接着又写下「没读完」是两笔独立的写,落在
    同一秒里比出来相等,就留下了早的那条。这里不保证跨进程/时钟回拨下的严格顺序,
    只保证不再因为截断把先后抹平。
    """
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


# 新订阅第一次抓取最多带回多少天以前的内容。一个刚添加的源常常把自己的整个
# 存档一次交出来(实测 Hugging Face Blog 的 feed 一口气给了 500 条、最早到
# 2024-04-10),这些旧文随后逐批翻译、逐批重新导出,每重新导出一次 `indexed_at`
# 就刷新一次,于是连着十几天以"补录"的形态占满当天日报——而它们并不是那几天
# 发生的事(2026-10-01 那份日报 46 条素材里补录占了 30 条)。
HISTORY_DAYS = 5


def history_floor(when: datetime | None = None) -> str:
    """新订阅的历史下界(含当天),`YYYY-MM-DD`。

    按 Asia/Shanghai 算,因为被比较的 `published` 就是 `fetching.parse_feed`
    按这个时区格式化出来的——两头不同时区的话,每天有 8 小时窗口会差一整天。
    """
    at = (when or datetime.now(timezone.utc)).astimezone(ZoneInfo('Asia/Shanghai'))
    return (at.date() - timedelta(days=HISTORY_DAYS)).isoformat()


# 存量清理与订阅写入之间的互斥靠 `kb.maintenance.maintenance_lock()` —— 那把锁
# 不止管这两边,索引(管道 index 阶段与 `kb index`)也认它,原委和取舍都在
# kb/maintenance.py 的模块说明里。这里不再留第二个名字:一把锁两个叫法,下一个
# 写入方照哪一个都说不清。


def check_kind(kind: str) -> str:
    if kind not in KINDS:
        raise ValueError('未知来源模块')
    return kind


def normalize_url(value: str) -> str:
    value = value.strip()
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError('链接格式不正确') from None
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
        raise ValueError('请输入完整的 http(s) 链接，不要在链接中包含账号密码')
    if len(value) > 2048 or any(c.isspace() for c in value):
        raise ValueError('链接过长或包含空格')
    host = parts.hostname.lower()
    # Public subscriptions only. A local RSSHub can be exposed through a public hostname.
    if host in ('localhost',) or host.endswith(('.localhost', '.local', '.internal')):
        raise ValueError('订阅链接须使用公开地址')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError('订阅链接须使用公开地址')
    netloc = f'[{host}]' if ':' in host else host
    if port and not ((parts.scheme == 'https' and port == 443) or (parts.scheme == 'http' and port == 80)):
        netloc += f':{port}'
    return urlunsplit((parts.scheme, netloc, parts.path or '/', parts.query, ''))


def x_handle(url: str) -> str:
    p = urlsplit(url)
    if p.hostname not in ('x.com', 'www.x.com', 'twitter.com', 'www.twitter.com', 'mobile.twitter.com'):
        return ''
    path = p.path.strip('/').split('/')
    if len(path) not in (1, 2) or (len(path) == 2 and path[1] not in ('with_replies', 'media')):
        raise ValueError('请填写 X / Twitter 账号主页，不是单条推文链接')
    handle = path[0]
    if not re.fullmatch(r'[A-Za-z0-9_]{1,15}', handle) or handle.lower() in ('home', 'search', 'explore', 'i', 'intent', 'settings'):
        raise ValueError('X / Twitter 账号链接不正确')
    return handle


def source_url(kind: str, value: str) -> str:
    url = normalize_url(value)
    if kind == 'youtube':
        from kb.youtube.channels import normalize
        return normalize(url)
    if feed_types()[kind].adapter == 'social' and (handle := x_handle(url)):
        return 'https://x.com/' + handle.lower()
    return url


# 默认订阅的修订号。**新增一条默认订阅时 +1,并给那一条标上 `since`。**
# 原来只有 `defaults-v1` 一个"种过没有"的标记,于是往 defaults.json 里加来源
# 这件事对**所有存量库永久不生效** —— 升级重启之后面板上那一类来源是 0 个
# 订阅、「同步全部」还点不了,而新装的机器上它好好的(2026-10-10 审查实测)。
DEFAULTS_REV = 2


def _seed_defaults(conn) -> None:
    """按修订号补种默认订阅。**可重入**:号推到当前值之后这段再也不跑。

    删掉的默认订阅不会在重启后回来 —— 判据是"这个库种到第几号了",不是
    "这条订阅还在不在"。用户停用、改名、删除都是他的选择,补种只认号。
    """
    rows = dict(conn.execute(
        "SELECT key,value FROM feed_meta WHERE key IN ('defaults-v1','defaults-rev')"))
    seeded = 'defaults-v1' in rows
    # 老库只有 `defaults-v1`、没有号:它种的是第 1 版。全新库两个都没有,从 0 起
    # 种 —— 于是"全新安装"和"升级补种"是同一段代码的两个起点。
    rev = int(rows.get('defaults-rev') or (1 if seeded else 0))
    if rev >= DEFAULTS_REV:
        return
    defaults = json.loads(Path(__file__).with_name('defaults.json').read_text())
    # 补种的这几条对**这个库**也是新的:照样只收最近几天,否则第一次同步就把
    # 这个源的整个存档拖进来(口径同全新安装)。
    floor = history_floor()
    for s in defaults:
        if int(s.get('since', 1)) <= rev:
            continue
        # `fulltext` 只有链接聚合源标了(默认不标,见 kb/feeds/fulltext.py)。
        # `INSERT OR IGNORE`:用户自己手工加过同一个地址时不重复插。
        conn.execute('''INSERT OR IGNORE INTO subscriptions
            (kind,name,url,mode,group_name,config,created_at,updated_at,history_floor,fulltext,extract)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
            (s['kind'], s['name'], source_url(s['kind'],s['url']), s['mode'], s['group_name'],
             '{}', now(), now(), floor,
             int(bool(s.get('fulltext')) and permits_link_body(s['kind'])),
             int(bool(s.get('extract')))))
    if not seeded:
        conn.execute("INSERT INTO feed_meta VALUES('defaults-v1',?)", (now(),))
    conn.execute("INSERT OR REPLACE INTO feed_meta VALUES('defaults-rev',?)", (str(DEFAULTS_REV),))


def _upgrade(conn) -> None:
    """补列、种默认值、YouTube 那几张表。调用方必须已经持有写锁(见 `db()`)。

    `read_ready` 拿它在内存库上从零建一遍,当作「当前代码要的样子」—— 两边走同一份,
    改了迁移那一侧的比对标准自动跟上。"""
    _migrate(conn)
    _seed_defaults(conn)
    from kb.youtube.storage import initialize
    initialize(conn)


@lru_cache(maxsize=4)
def _statements(script: str) -> tuple[str, ...]:
    """`SCHEMA` 拆成单句,在 `BEGIN IMMEDIATE` 里逐句跑(见 `db()`)。按调用时的
    `SCHEMA` 取,和上面「`db()` 拿的是模块属性」同一个口径。"""
    out, pending = [], ''
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            out.append(pending.strip())
            pending = ''
    return tuple(out)


def _build(conn) -> None:
    for statement in _statements(SCHEMA):
        conn.execute(statement)
    _upgrade(conn)


def _wait_until(conn, deadline: float | None) -> None:
    """下一次争锁最多等到 `deadline`。SQLite 的 busy 超时管的是**每一次**争锁,不是整笔。"""
    if deadline is not None:
        left = max(0, int((deadline - time.monotonic()) * 1000))
        conn.execute(f'PRAGMA busy_timeout={left}')


@contextmanager
def read_db(timeout=30):
    """Read an initialized WAL database without schema writes or a reserved writer lock.

    **纯读的地方用它,不用 `db()`。** `db()` 每开一次都要在 `BEGIN IMMEDIATE` 里把
    建表补列种默认值跑一遍,也就是**每一次读都先排队抢写锁**:别的连接握着一笔写事务
    多久,这一问就卡多久(实测握 3 秒,「问题与待办」的概览和列表各卡 3 秒)。WAL
    下只读连接不跟写入方抢,读到的是开始那一刻提交过的快照。
    """
    deadline = time.monotonic() + timeout

    def migrate(until):
        with db(timeout=max(0.0, until - time.monotonic()), deadline=until):
            pass
    # 库已经是当前样子就不碰写锁;真要迁也只等 `timeout` 里剩下的那点(`read_ready`)。
    read_ready.ensure(db_path(), _build, migrate, deadline)
    conn = sqlite3.connect(db_path().resolve().as_uri() + '?mode=ro', uri=True,
                           timeout=max(0.0, deadline - time.monotonic()))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA query_only=ON')
        yield conn
    finally:
        conn.close()


@contextmanager
def db(timeout=30, deadline: float | None = None):
    """`deadline`(`time.monotonic()` 口径):建表补列这一段整笔最多等到那一刻(`read_db` 用)。"""
    db_path().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path(), timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    # 切 journal 模式要的是**排他锁**,而 SQLite 对这条语句**不走 busy handler**
    # (`timeout=30` 管不着它):两个连接同时首访一个还是 rollback-journal 的库时,
    # 输的那个当场 `database is locked` —— 而它想做的事已经由赢的那个做掉了,
    # WAL 是写在库头里的持久状态。所以这里丢掉 BUSY 继续往下走:真写不进去,
    # 两行之后的 BEGIN IMMEDIATE 会报一个说得清的错。
    with suppress(OperationalError):
        conn.execute('PRAGMA journal_mode=WAL')
    try:
        # One transaction: deleting a default never brings it back on restart.
        # 补列也在这把写锁里:它先读列集合再 ALTER,锁外跑的话两个首访连接会
        # 读到同一份旧列集合,后一个 ALTER 报 duplicate column(见 `_migrate`)。
        # **建表也在这把锁里,所以整段只争一次锁。** 原先 `executescript(SCHEMA)` 在锁外
        # 逐句自动提交,缺表的库上每一句各争一次,随后 `BEGIN IMMEDIATE` 再争一次 ——
        # 每一次都能等满一份 busy 超时,调用方给的整笔时限(`read_db(timeout=…)`)就守不住。
        _wait_until(conn, deadline)
        conn.execute('BEGIN IMMEDIATE')
        _build(conn)
        _wait_until(conn, deadline)
        conn.commit()
        read_ready.mark(db_path())
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# 设置的修订号。**存量设置里的旧默认值靠它迁移**:改 `SourceType.interval_minutes`
# 只影响"压根没有设置行"的新库 —— 已经保存过的那份 JSON 在 `get_settings` 里盖在
# 默认值上面,面板保存通道时又把旧间隔原样带回去,于是"social 改成每天一次"对所有
# 老用户都没有发生(2026-10-08 审查实测:存量 `interval_minutes=60` 的设置行,真跑
# 一次 `schedule.tick` 仍然安排一小时后再来)。
_SETTINGS_REV = 1
# rev → {kind: {键: (旧默认值, 新默认值)}}。**只改仍然等于旧默认值的那些**:
# 用户自己挑过的间隔不是我们该动的东西,而"他挑的恰好等于旧默认值"这一档没有
# 办法和"从没碰过"分开 —— 那就按从没碰过办,代价是他下次打开面板改回去一次,
# 而反过来(谁都不迁)的代价是这条需求对存量库永久不生效。
_SETTINGS_FIXUPS = {
    1: {'social': {'interval_minutes': (60, 1440)}},
}


def _upgrade_settings(kind: str, settings: dict) -> dict:
    """把存量设置里没人碰过的旧默认值迁到当前默认值。

    **读的时候归一,写的时候盖章**(`save_settings` 把 `settings_rev` 一起存下去,
    所以升级之后用户自己挑的值不会被再迁一次)。

    反过来写 —— 首次访问这个库时就落一条"已迁移"的标记 —— 会在标记落下之后、
    设置行写进来之前留一个窗口,那时这份设置永远不会被迁移;而这正是升级的常态:
    老库里设置行早就有了,标记却是新代码第一次碰库才写的。读侧归一和顺序无关。
    """
    for rev in range(int(settings.get('settings_rev') or 0) + 1, _SETTINGS_REV + 1):
        for key, (was, now_) in _SETTINGS_FIXUPS.get(rev, {}).get(kind, {}).items():
            if settings.get(key) == was:
                settings[key] = now_
    settings['settings_rev'] = _SETTINGS_REV
    return settings


def get_settings(kind: str, conn=None) -> dict:
    """`conn`:调用方手里那条连接(比如只读的 `read_db`);不给就开一条 `db()`。"""
    check_kind(kind)
    if conn is None:
        with db() as c:
            return get_settings(kind, c)
    row = conn.execute('SELECT value FROM feed_settings WHERE kind=?', (kind,)).fetchone()
    # `enabled` / `interval_minutes` / `next_run` 是**按来源类型自动同步**那一档
    # 留下的,那一档整条拆掉了(见 `kb.pipeline._scheduler_tick`),现在没有任何
    # 地方读它们。**键一个都不删**(元规则「只增不减」):盘上存量里就有,摘掉
    # 之后另一条分支或者还没重启的进程读到的就是一份缺字段的设置。
    default = {'enabled': False, 'interval_minutes': feed_types()[kind].interval_minutes,
               'next_run': 0}
    if kind == 'youtube':
        from kb.youtube.settings import DEFAULTS
        default['youtube'] = dict(DEFAULTS)
    if feed_types()[kind].adapter == 'social':
        from kb.feeds import x_channels
        default |= {'x_channel': x_channels.DEFAULT, 'x_feedgrab_bin': '', 'x_chrome_path': ''}
        if 'x_channel' not in (json.loads(row['value']) if row else {}):
            row = _settle_x_channel(kind)
    settings = {**default, **(json.loads(row['value']) if row else {})}
    if 'x_channel' in settings:
        from kb.feeds import x_channels
        # 归一留在这一层:退役名翻成现用名,两条可执行文件位置去掉首尾空白。
        # **各处读设置的地方都从这里拿**,所以口径只有一份(`x_channels.config_of`)。
        # 放在面板那个 HTTP 入口里不够 —— 采集(`sync.collect` → `x_channels.prefetch`)
        # 读的是同一份设置的**原值**,于是「面板比的、面板跑的」和「同步真正跑的」
        # 会是两个文件:审查实测,存着末尾带一个空格的那份、面板发来不带空格的,
        # 面板这边判"对得上"、检查也说就绪,而同步执行的是另一个可执行文件。
        settings |= x_channels.config_of(settings)
    return _upgrade_settings(kind, settings)


def _settle_x_channel(kind: str):
    """X 的取法存量库里压根没有这个键:**判一次、存下来**,返回存过之后的那一行(可能是 None)。

    读出来必须和升级前同义 —— 默认换成不登录之后,独立 profile 里真登录过 X 却没存过通道的照旧是
    browser(判据和理由在 `x_channels.unsaved_default`)。**存下来**是为了这个结论不再随 profile 里的
    文件来去变档;判不准就不存,这一次按它给的读。两条写都把判据放在自己的 WHERE 里(另一个请求
    刚存了别的值,这里就是 0 行,不盖掉它),写完再读一次那一行。
    """
    from kb.feeds import x_channels
    channel, certain = x_channels.unsaved_default()
    with db() as c:
        if certain:
            c.execute('INSERT OR IGNORE INTO feed_settings VALUES(?,?)',
                      (kind, json.dumps({'x_channel': channel})))
            c.execute("UPDATE feed_settings SET value=json_set(value,'$.x_channel',?) "
                      "WHERE kind=? AND json_extract(value,'$.x_channel') IS NULL", (channel, kind))
        row = c.execute('SELECT value FROM feed_settings WHERE kind=?', (kind,)).fetchone()
    if row is None or 'x_channel' not in json.loads(row['value']):
        return {'value': json.dumps({**(json.loads(row['value']) if row else {}), 'x_channel': channel})}
    return row


def save_settings(kind: str, values: dict) -> dict:
    cur = get_settings(kind)
    if kind == 'youtube' and isinstance(values.get('youtube'), dict):
        values = {**values, 'youtube': {**cur['youtube'], **values['youtube']}}
    cur.update(values)
    if kind == 'youtube':
        from kb.youtube.settings import of
        cur['youtube'] = of(cur)
    if not isinstance(cur['interval_minutes'], int) or not 15 <= cur['interval_minutes'] <= 10080:
        raise ValueError('同步间隔须在 15 分钟至 7 天之间')
    if feed_types()[kind].adapter == 'social':
        from kb.feeds import x_channels
        x_channels.validate(cur)
    with db() as c:
        c.execute('INSERT OR REPLACE INTO feed_settings VALUES(?,?)', (kind, json.dumps(cur)))
    return cur


def uses_channel(source: dict) -> bool:
    """这条订阅的内容是不是要走「X 通道」拿(而不是它自己那条 feed 地址)。

    判据:social 来源 + 没填专用订阅链接 + 是个 X 账号。
    (原名 `uses_bridge` —— 桥接那一档删掉之后名字就只剩误导了。)
    """
    return (feed_types()[source['kind']].adapter == 'social' and not source['feed_url']
            and bool(x_handle(source['url'])))


def configuration_error(source: dict, settings: dict) -> str:
    """这条订阅现在能不能开工。空串 = 能。

    判据按当前通道走:feedgrab 要有可执行文件和登录态,独立 profile 要在那里
    登录过,直连那档要有一个开着调试开关的浏览器。判断本身一律交给
    `x_channels.readiness`,这里不自己再写一份 —— 新增一条通道时这个函数一个
    字都不用改。**问的必须是当前通道**:按别的档判的话,用户会看到一条跟他这
    一轮采集毫无关系的「待配置」。
    """
    if not uses_channel(source):
        return ''
    from kb.feeds import x_channels
    ready, why, _hint = x_channels.readiness(settings)
    return '' if ready else f'待配置：{why}'


def subscriptions(kind: str, conn=None) -> list[dict]:
    """`conn`:调用方手里那条连接(比如只读的 `read_db`);不给就开一条 `db()`。"""
    check_kind(kind)
    if conn is None:
        with db() as c:
            return subscriptions(kind, c)
    rows = conn.execute('''SELECT s.*, (SELECT count(*) FROM subscription_items si
        WHERE si.subscription_id=s.id) AS item_count FROM subscriptions s
        WHERE kind=? ORDER BY id''', (kind,)).fetchall()
    return [dict(r) for r in rows]


def subscription(kind: str, source_id: int) -> dict:
    with db() as c:
        r = c.execute('SELECT * FROM subscriptions WHERE id=? AND kind=?', (source_id, check_kind(kind))).fetchone()
    if not r:
        raise LookupError('订阅不存在或已被删除')
    return dict(r)


def save_subscription(kind: str, data: dict, source_id: int | None = None) -> dict:
    check_kind(kind)
    old = subscription(kind, source_id) if source_id else {}
    name = str(data.get('name', old.get('name', ''))).strip()
    if not name or len(name) > 120:
        raise ValueError('名称不能为空，且不能超过 120 个字符')
    url = source_url(kind,data.get('url', old.get('url', '')))
    feed_url = data.get('feed_url', old.get('feed_url', '')).strip()
    if kind == 'youtube' and feed_url:
        raise ValueError('YouTube 频道不使用专用订阅链接，请填写频道主页')
    if feed_url:
        feed_url = normalize_url(feed_url)
    mode = data.get('mode', old.get('mode', 'feed'))
    if mode != 'feed':
        raise ValueError('来源类型不正确')
    group = str(data.get('group_name', old.get('group_name', ''))).strip()[:80]
    enabled = bool(data.get('enabled', old.get('enabled', True)))
    fulltext = bool(data.get('fulltext', old.get('fulltext', False)))
    if not permits_link_body(kind):
        if data.get('fulltext'):
            raise ValueError(f'{KINDS[kind]}不支持去原文链接补抓正文')
        fulltext = False
    # 「这条订阅要不要买提取」。默认关,理由见 `kb/feeds/schema.py` 的
    # `_ADDED_COLUMNS` 里那一段。
    extract = bool(data.get('extract', old.get('extract', False)))
    reset = any(old.get(k) != v for k, v in [('url', url), ('feed_url', feed_url), ('mode', mode)])
    from kb.youtube.channels import subscription_values
    youtube = subscription_values(kind, data, old, reset)
    try:
        with db() as c:
            if source_id:
                # **`rev=rev+1`:这条订阅的定义换了一版。** 只增、不复用 —— 它是
                # 「问题与待办」那张来源执行凭证的身份(见 `kb/feeds/schema.py`
                # 的 `rev` 和 `kb.intake_diag.actions._source_scope`)。
                # 不拿 `updated_at` 顶:那一列只记到秒,而且改回原值之后它也只是
                # 又前进一次,表达不了「这是第几版」。**无论改了哪一格都加**:
                # 停用、改名、换专用链接都会改变那一轮重试真正会跑的事。
                c.execute('''UPDATE subscriptions SET name=?,url=?,feed_url=?,mode=?,group_name=?,
                    enabled=?,fulltext=?,extract=?,updated_at=?,rev=rev+1 WHERE id=?''',
                    (name,url,feed_url,mode,group,enabled,int(fulltext),int(extract),
                     now(),source_id))
                if reset:
                    # 换了链接 = 这个订阅从头开始,历史下界也跟着重算:指向一个
                    # 全新的源时,旧订阅那个两年前的下界等于没有下界。
                    # **上一轮那条「没读完」的提示也要一起清掉**(`last_note`):
                    # 它说的是旧账号读到哪儿了,留着就是在新账号那一行显示
                    # 「部分同步」——前端的状态链在 `last_success` 之前先看它,
                    # 而 `last_success` 这里已经清了(2026-10-08 审查实测)。
                    # `fulltext` 和 `extract` 都不在这一排里:它们是用户对这条
                    # 订阅的配置,换个链接不该把它们静默改掉(上面那句 UPDATE
                    # 已经按入参存过了)。
                    # 被清掉的都是采集进度 —— 指向新的源之后它们本来就不作数。
                    c.execute("""UPDATE subscriptions SET etag='',modified='',resolved_url='',
                        last_error='',last_success='',last_attempt='',failures=0,retry_at=0,config='{}',
                        last_note='',last_notice='',error_at='',note_at='',history_floor=? WHERE id=?""", (history_floor(), source_id))
                    c.execute('DELETE FROM subscription_items WHERE subscription_id=?', (source_id,))
            else:
                source_id = c.execute('''INSERT INTO subscriptions
                    (kind,name,url,feed_url,mode,group_name,enabled,fulltext,extract,
                     created_at,updated_at,history_floor)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''', (kind,name,url,feed_url,mode,group,enabled,
                    int(fulltext),int(extract),now(),now(),history_floor())).lastrowid
            if youtube is not None:
                c.execute('UPDATE subscriptions SET config=?,fulltext=0 WHERE id=?',
                          (json.dumps(youtube, ensure_ascii=False), source_id))
    except sqlite3.IntegrityError:
        raise ValueError('这个链接已经在订阅列表中') from None
    return subscription(kind, source_id)


def delete_subscription(kind: str, source_id: int):
    subscription(kind, source_id)
    with db() as c:
        c.execute('DELETE FROM subscriptions WHERE id=?', (source_id,))


@contextmanager
def _writing(conn=None):
    """复用调用方的事务,没给就自己开一个。

    存盘那条路要把"条目 + 水位 + 成功时间戳"放进同一个事务 —— 各自开一个的话
    任意一步失败都会留下半个结果,而最坏的那半正是"水位推进了、条目没进去"
    (见 `x_channels.watermark_patch`)。
    """
    if conn is not None:
        yield conn
        return
    with db() as c:
        yield c


def merge_config(source_id: int, patch: dict, conn=None) -> None:
    """把几个键并进 `subscriptions.config`,别的键原样留着。

    整份覆盖会把另一条通道的水位、以及将来别人加的字段一起抹掉;所以是读-改-写,
    而且要和调用方在同一个事务里(`conn`)——否则读到的 config 可能已经过时。
    """
    if not patch:
        return
    with _writing(conn) as c:
        row = c.execute('SELECT config FROM subscriptions WHERE id=?', (source_id,)).fetchone()
        if not row:
            return
        try:
            cfg = json.loads(row['config'] or '{}')
            cfg = cfg if isinstance(cfg, dict) else {}
        except (TypeError, ValueError):
            cfg = {}
        cfg.update(patch)
        c.execute('UPDATE subscriptions SET config=? WHERE id=?',
                  (json.dumps(cfg, ensure_ascii=False), source_id))


def put_items(source: dict, entries: list[dict], conn=None) -> int:
    # 这一条是哪一次业务抓取发现的。**口径只有一份**(`fetch_rounds.round_key`),
    # 别在这里另写一遍读 `_state` 的逻辑 —— 两份迟早漂,而漂的后果是 tooltip 把本次
    # 新抓到的算成补导的。管道没在跑时它是空串 = 说不清,照旧入库。
    from kb.fetch_rounds import round_key

    round_id = round_key()
    added = 0
    with _writing(conn) as c:
        for e in entries:
            key = item_key(source['kind'], e['url'])
            digest = hashlib.sha256(json.dumps(e, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            # First provenance remains stable when an aggregate also contains this URL.
            # `DO NOTHING` 顺手把 fetch_round 钉成**首次发现**那一轮:聚合源里
            # 同一个 URL 后面还会再出现,重抓也按 URL 去重,改写它等于把首次发现
            # 的事实改成最后一次看见的时刻。
            inserted = c.execute('''INSERT INTO feed_items
                (key,kind,url,title,author,published,body,content_kind,fetched_at,content_hash,lang,
                 fetch_round,x_post_meta,body_provenance)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO NOTHING''',
                (key,source['kind'],e['url'],e['title'],e.get('author') or source['name'],
                 e.get('published',''),e['body'],e.get('content_kind','feed'),now(),digest,
                 text_language(e['title'], e['body']),round_id,e.get('x_post_meta', ''),
                 e.get('body_provenance', '')))
            added += inserted.rowcount
            c.execute('INSERT OR IGNORE INTO subscription_items SELECT ?,? '
                      'WHERE EXISTS (SELECT 1 FROM feed_items WHERE key=?)', (source['id'],key,key))
    return added


def items(kind: str, source_id: int | None = None, offset: int = 0, limit: int = 30, q: str = '') -> dict:
    args: list = [check_kind(kind)]
    where = 'kind=?'
    if source_id:
        where += ' AND key IN (SELECT item_key FROM subscription_items WHERE subscription_id=?)'
        args.append(source_id)
    if q:
        # 译文也要能搜到:面板上显示的就是译文,搜屏幕上看得见的词却搜不出来
        # 是最难解释的一种"没结果"。
        where += (' AND (title LIKE ? OR body LIKE ? OR author LIKE ?'
                  ' OR title_zh LIKE ? OR body_zh LIKE ?)')
        args.extend(['%' + q + '%'] * 5)
    # 「还在等翻译」的条目要在面板上标出来:它们被扣在导出闸门外,vault 里
    # 还没有这一份,而没有译文时展示逻辑会回退成原文——不标的话用户看到的就
    # 是一条英文内容,和"英文先译成中文再入库"直接矛盾(2026-09-30 审查实测
    # 一次进来 41 条时第 41 条整条英文出现在面板上)。
    # 口径必须和导出那道闸门(`sync.export(hold_untranslated=)`)严格一致:
    # 那边扣着不入库、这边才说"等翻译";没配 key 时那边按原文入库,这边也就
    # 照原文显示——两边各判各的话,面板上写着"等翻译"的条目其实早已以英文
    # 躺在 vault 里了。
    #
    # **"在队列里"和"没入库"是两件事,分成两态**:没配 key 那阵子英文原文是
    # 按原样进过 vault 的(`exported_hash` 有值),补上 key 之后这一条重新排进
    # 翻译队列,但说它"暂未写入知识库"和文件、索引的事实正相反
    # (2026-09-30 复审实测)。所以按 `exported_hash` 再分一次:
    #   translating    还没入库,在等译文(导出闸门确实扣着它)
    #   retranslating  原文已经入库,在等中文译文覆盖
    # 顶上那个"还有几条在等翻译"的计数只数前者——后者已经能读了。
    #
    # 还有第三档 `partial`:**不在队列里、可正文是中文而标题还是原文**。这批是
    # 老解析器留下的半成品(`translate.PARTIAL_SQL`),同步跑起来时
    # `_requeue_partial` 会把它们清回队列,但在那之前打开面板也不能说它"已译为
    # 中文"——页脚这么写而标题明明是英文,是三轮审查里同一处谎报的最后一块
    # (第 3 轮实测)。"完成"的判据前后端必须是同一个:正文有译文、而且标题
    # (只要原标题不空)也有译文。
    from kb.feeds import fulltext, translate, x_post_meta
    queued, qargs = translate.queued_sql()
    holding = translate.available()
    # **正文还没补抓回来**(见 `kb.feeds.fulltext`)。它排在翻译之前,所以这一档
    # 的条目手里那份正文是 feed 给的跳转壳 —— 面板照它显示就是一行
    # "标题(域名)↑ 101 HN Points",而知识库里马上要落的是整篇正文。不标的话
    # 用户看到的是一条内容空空如也的条目,和它一分钟后的样子完全不同,却没有
    # 任何东西解释这中间发生了什么。
    #
    # **「在队列里」和「没入库」是两件事,按 `exported_hash` 分两态** —— 口径
    # 同下面翻译那两档,理由也一模一样。打开这个开关最常见的时机正是"已经同步
    # 过、面板上几百条壳就摆在眼前",那批壳**早就在 vault 里了**(重新导出会
    # 覆盖它们):对它们说"抓到之后才写进知识库"和文件、索引的事实正相反,而且
    # 那句文案配着"不给展开阅读",等于把一批本来读得到的条目一起藏起来。
    #   4 `fetching`    —— `exported_hash=''`,导出闸门确实扣着它(新条目)
    #   5 `refetching`  —— 已经导出过,库里此刻就是那份壳:如实显示、可以展开
    fetch_cond, fargs = fulltext.queued_sql()
    # 半成品那一档排在最前面,而且要求它**已经导出过**:库里此刻那篇 md 就是
    # "中文正文 + 原文标题",如实显示、可以展开,页脚写清标题还在等补译。清回
    # 队列之后它同时满足 queued,可"外文原文已入库"那句话对它就不准了(正文已经
    # 是中文)。没导出过的(极少见)照旧按队列那两档走——那时库里确实没有这一条,
    # 不能给展开。
    partial = f"({translate.PARTIAL_SQL}) AND exported_hash<>''"
    # 补抓那一档排在最前面:它在流水线上也排在翻译前面,而且 `translate.queued_sql`
    # 已经把这批条目排除在翻译队列之外 —— 两处顺序一致,同一条内容不会既说
    # "等翻译"又说"等正文"。
    tail = ((f"WHEN ({partial}) THEN 3 WHEN ({queued}) THEN"
             " (CASE WHEN exported_hash='' THEN 1 ELSE 2 END)"), qargs) if holding else (
            f'WHEN ({partial}) THEN 3', [])
    state_sql = (f"CASE WHEN ({fetch_cond}) THEN"
                 " (CASE WHEN exported_hash='' THEN 4 ELSE 5 END) "
                 f'{tail[0]} ELSE 0 END')
    sargs = [*fargs, *tail[1]]
    with db() as c:
        total = c.execute('SELECT count(*) FROM feed_items WHERE ' + where, args).fetchone()[0]
        waiting = (c.execute(f'SELECT count(*) FROM feed_items WHERE {where}'
                             f" AND ({queued}) AND exported_hash=''",
                             [*args, *qargs]).fetchone()[0] if holding else 0)
        # 顶上那句计数只数"还没入库"那一档(同 `waiting`):另一档已经读得到了,
        # 把它算进"正在补抓、抓到才写进知识库"就是又说了一遍那句不准的话。
        fetching = c.execute(f'SELECT count(*) FROM feed_items WHERE {where}'
                             f" AND ({fetch_cond}) AND exported_hash=''",
                             [*args, *fargs]).fetchone()[0]
        rows = c.execute(f'SELECT *, {state_sql} AS translate_state FROM feed_items WHERE ' + where +
                         " ORDER BY COALESCE(NULLIF(published,''),fetched_at) DESC,key DESC LIMIT ? OFFSET ?",
                         [*sargs,*args,limit,offset]).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        state = d.pop('translate_state')
        d['translating'] = state == 1
        d['retranslating'] = state == 2
        d['partial'] = state == 3
        d['fetching'] = state == 4
        d['refetching'] = state == 5
        d['long_read'] = x_post_meta.long_read(d)
        out.append(d)
    # 「译不动的有几条」**不跟搜索词走,只跟选中的订阅走**(见
    # `translate._retry_where`):它是面板上那颗重试按钮的射程说明,而按钮的
    # 射程必须可预测 —— 跟着搜索框里打了什么变的话,用户看着「3 条」点下去,
    # 放回队列的是这条订阅的全部二十几条。上面那个 `waiting` 跟着 `where`
    # (含 q)走是对的:它说的是「这一屏列出来的内容里有几条扣着没入库」。
    return {'items': out, 'total': total, 'offset': offset, 'translating': waiting,
            'fetching': fetching, 'translate_ready': holding,
            'stuck': translate.stuck(kind, source_id)}


def latest_run(kind: str) -> dict | None:
    with db() as c:
        row = c.execute('SELECT * FROM feed_runs WHERE kind=? ORDER BY id DESC LIMIT 1', (kind,)).fetchone()
    return {**dict(row), 'summary': json.loads(row['summary'])} if row else None
