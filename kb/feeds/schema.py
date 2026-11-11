# -*- coding: utf-8 -*-
"""`feeds.db` 的库结构:建表语句、后加的那些列、以及老库的补列 —— 这三件事只有这一份
(取数、判据、默认订阅补种在 `registry.py`,`SCHEMA` / `_migrate` 也从那边再导出)。

- 新加一列时建表语句和 `_ADDED_COLUMNS` 两边都要动:漏了后者,老库上永远少一列。
- 这里不碰连接、不开事务:`_migrate` 要求调用方已经持有写锁(锁和锁序在 `registry.db()`)。
- 排除名单、搁置、处理记录那几张表的 DDL 在各自模块里,这边只按名字拼在末尾。
- **主干的迁移只增不减**(CLAUDE.md 元规则):要停用一列就停止读写它,别 DROP。
"""
from __future__ import annotations

from kb.feeds.exclusion import SCHEMA as EXCLUSION_SCHEMA
from kb.feeds.x_intake_schema import SCHEMA as X_INTAKE_SCHEMA
from kb.intake_diag.ledger import SCHEMA as CARE_LOG_SCHEMA
from kb.intake_diag.shelf import SCHEMA as SHELF_SCHEMA

SCHEMA = X_INTAKE_SCHEMA + '''
CREATE TABLE IF NOT EXISTS feed_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS subscriptions (
 id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, name TEXT NOT NULL,
 url TEXT NOT NULL, feed_url TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'feed',
 group_name TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
 config TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 last_attempt TEXT NOT NULL DEFAULT '', last_success TEXT NOT NULL DEFAULT '',
 last_error TEXT NOT NULL DEFAULT '', failures INTEGER NOT NULL DEFAULT 0,
 retry_at REAL NOT NULL DEFAULT 0, etag TEXT NOT NULL DEFAULT '',
 modified TEXT NOT NULL DEFAULT '', resolved_url TEXT NOT NULL DEFAULT '',
 -- 排在最后,和老库 ALTER 补出来的列序一致(见 `_ADDED_COLUMNS`)。
 history_floor TEXT NOT NULL DEFAULT '', last_note TEXT NOT NULL DEFAULT '',
 fulltext INTEGER NOT NULL DEFAULT 0, extract INTEGER NOT NULL DEFAULT 0,
 last_notice TEXT NOT NULL DEFAULT '', rev INTEGER NOT NULL DEFAULT 0,
 error_at TEXT NOT NULL DEFAULT '', note_at TEXT NOT NULL DEFAULT '',
 UNIQUE(kind, url)
);
CREATE TABLE IF NOT EXISTS feed_items (
 key TEXT PRIMARY KEY, kind TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,
 author TEXT NOT NULL, published TEXT NOT NULL DEFAULT '', body TEXT NOT NULL,
 content_kind TEXT NOT NULL DEFAULT 'feed', fetched_at TEXT NOT NULL,
 content_hash TEXT NOT NULL, exported_hash TEXT NOT NULL DEFAULT '', path TEXT NOT NULL DEFAULT '',
 -- 排在最后,和老库 ALTER 补出来的列序一致(见 `_ADDED_COLUMNS`)。
 extract_stale INTEGER NOT NULL DEFAULT 0, fetch_round TEXT NOT NULL DEFAULT '',
 content_rev INTEGER NOT NULL DEFAULT 0, x_post_meta TEXT NOT NULL DEFAULT '',
 body_provenance TEXT NOT NULL DEFAULT '', life TEXT NOT NULL DEFAULT '',
 fulltext_gen INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS feed_items_recent ON feed_items(kind, published DESC, fetched_at DESC);
CREATE TABLE IF NOT EXISTS browser_capture_audit (
 id TEXT PRIMARY KEY,item_key TEXT NOT NULL,provenance TEXT NOT NULL,
 body_digest TEXT NOT NULL,content_rev INTEGER NOT NULL,
 -- 排在最后,和老库 ALTER 补出来的列序一致(见 `_ADDED_COLUMNS`)。
 item_fetched_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS browser_capture_item ON browser_capture_audit(item_key);
CREATE TABLE IF NOT EXISTS subscription_items (
 subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
 item_key TEXT NOT NULL REFERENCES feed_items(key), PRIMARY KEY(subscription_id, item_key)
);
-- 主键是 (subscription_id, item_key),**按 item_key 查用不上它**。而正文补抓的
-- 队列判据正是"这个条目属不属于某条开了补抓的订阅"(见 `fulltext.queued_sql`),
-- 它对每一行各查一次:没有这条索引就是逐行全表扫 subscription_items,而那张表
-- 和条目数同量级 —— 面板翻一页、导出选一次待导出集合都要付这笔钱。
CREATE INDEX IF NOT EXISTS subscription_items_item ON subscription_items(item_key);
CREATE TABLE IF NOT EXISTS feed_settings (kind TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS feed_runs (
 id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, started_at TEXT NOT NULL,
 finished_at TEXT NOT NULL, summary TEXT NOT NULL
);
''' + EXCLUSION_SCHEMA + SHELF_SCHEMA + CARE_LOG_SCHEMA

# 后加的列。建表语句的 IF NOT EXISTS 对老库不生效,只能逐列 ALTER 补 —— 补不上,
# 用到那一列的整条流程在老库上永远报 no such column。
_ADDED_COLUMNS = {
    # `staged_at` / `gap_at` / `linked_at` 是「问题与待办」比新旧用的事实自己的时刻:
    # 正文候选进入待补、历史缺口出现、候选被记进某一轮扫描。只在那件事真的发生时写;
    # 不许借 `scan_at`(扫描开始、失败记账都会刷新它,见 `kb.intake_diag.sources.latest`)。
    # 存量补 0 = 没有时间证据。
    'x_intake_candidates': (
        ('unavailable', "TEXT NOT NULL DEFAULT ''"),
        ('staged_at', 'REAL NOT NULL DEFAULT 0'),
    ),
    'x_intake_sources': (
        ('window_end', "TEXT NOT NULL DEFAULT ''"),
        ('block', "TEXT NOT NULL DEFAULT ''"),
        ('screen_waits', "TEXT NOT NULL DEFAULT '{}'"),
        ('gap_at', 'REAL NOT NULL DEFAULT 0'),
    ),
    'x_intake_links': (
        ('linked_at', 'REAL NOT NULL DEFAULT 0'),
    ),
    'x_intake_batches': (
        ('block_token', "TEXT NOT NULL DEFAULT ''"),
    ),
    # 新订阅的历史下界。老库里的订阅补成空串 = 不设下界:回头给它们钉一个下界只会在
    # 源站补发旧文时静默丢内容。
    'subscriptions': (
        ('history_floor', "TEXT NOT NULL DEFAULT ''"),
        # 上一次同步成功但没读完的原因。它不是 `last_error`:记成失败会让面板显示
        # 「连接失败」并触发退避重试。每次成功同步都重写它(读完了就写空串)。
        ('last_note', "TEXT NOT NULL DEFAULT ''"),
        # 「去原文链接把正文抓回来」(见 kb/feeds/fulltext.py)。独立一列、不放 `config`:
        # 换链接时 `save_subscription` 会把 config 整个清成 '{}',用户配置不该跟着被关掉。
        ('fulltext', 'INTEGER NOT NULL DEFAULT 0'),
        # 「这条订阅的内容要不要买一次大模型提取」。默认 0、老库一律补 0(有意的口径收紧:
        # 谁值得提取由用户逐条拍板,见 `kb.extract.pending_docs`);存量已经提取过的不回滚。
        # 独立一列、不放 `config`,理由同 `fulltext`。
        ('extract', 'INTEGER NOT NULL DEFAULT 0'),
        ('last_notice', "TEXT NOT NULL DEFAULT ''"),
        # 「这条订阅的定义改到第几版了」—— 只增、不复用的配置代次,`save_subscription`
        # 每次保存加一;执行凭证靠它认出「确认之后这条订阅被改指了」。不许拿 `url` /
        # `updated_at` 充当:前者 A→B→A 会复原,后者只记到秒。存量补 0。
        ('rev', 'INTEGER NOT NULL DEFAULT 0'),
        # `last_error` / `last_note` 各自是哪一刻写下的(`last_attempt` 顶不了:两句话的
        # 写入方不都碰它)。「问题与待办」按这两列比新旧(`kb.intake_diag.sources.latest`)。
        # 必须和那句话在同一条 UPDATE 里写;存量补空串 = 不参与比新旧。
        ('error_at', "TEXT NOT NULL DEFAULT ''"),
        ('note_at', "TEXT NOT NULL DEFAULT ''"),
    ),
    'feed_items': (
        ('lang', "TEXT NOT NULL DEFAULT ''"),              # '' 未判 / zh 无需翻译 / en 待翻译
        ('title_zh', "TEXT NOT NULL DEFAULT ''"),
        ('body_zh', "TEXT NOT NULL DEFAULT ''"),
        ('translated_at', "TEXT NOT NULL DEFAULT ''"),
        ('translate_error', "TEXT NOT NULL DEFAULT ''"),
        ('translate_tries', 'INTEGER NOT NULL DEFAULT 0'),
        # 「用户在面板上点过重试」:让手动放回队列的条目排在队首(额度清零会把它们变成
        # 「从没试过」,而取数是「失败过的优先」,见 `translate.requeue_failed`)。译成之后清掉。
        ('translate_manual', 'INTEGER NOT NULL DEFAULT 0'),
        # 正文补抓的三列。老库补成空串 = 还没抓过:订阅开了补抓开关之后它们自动排进队列。
        ('fulltext_at', "TEXT NOT NULL DEFAULT ''"),
        ('fulltext_error', "TEXT NOT NULL DEFAULT ''"),
        ('fulltext_tries', 'INTEGER NOT NULL DEFAULT 0'),
        # 「上一次补抓的结论是『证据不足』,而且那半句话是这个」。和 `fulltext_error` 分开:
        # 那一列记「上一次为什么没成」(下一轮自己重试),这一列记「没能判断这一页是什么」
        # (试满额度之后要人看一眼,`fulltext.held` / `fulltext.release`)。合成一列就得去
        # 匹配话术。`_save` 成功时清掉,`_fail` 每次按最后一次的结论重写。
        ('fulltext_hold', "TEXT NOT NULL DEFAULT ''"),
        # 「这一条的正文去哪个地址抓」。空串 = 就去 `url`。人在「问题与待办」里可以换
        # (`kb.intake_diag`)。身份那一列(`url`)不许跟着换:`item_key` 按原网址算,
        # 换掉之后 `exclusion.failure()` 对不上 key。
        ('fulltext_url', "TEXT NOT NULL DEFAULT ''"),
        # 「正文被整篇换过,知识库里那份旧提取结果作废」。它是待办不是历史:`fulltext._save`
        # 置 1,新正文落进 vault 之后由 `fulltext.retire_stale` 清理完再放下;失败时标记
        # 留在原处,下一轮导出再来。
        ('extract_stale', 'INTEGER NOT NULL DEFAULT 0'),
        # 「哪一次业务抓取头一回发现这一条」(`fetch_rounds.round_key()`),导出时当回执里的
        # 抓取身份。老库补成空串 = 说不清(不是「不是本次」),落在 `unsure` 那一档
        # (见 `fetch_rounds.today`)。
        ('fetch_round', "TEXT NOT NULL DEFAULT ''"),
        # 「这一行的内容换到第几版了」—— 只增、不复用的代次,换内容的写入方自己加一
        # (`grab_store.replace`、`fulltext._save`)。答的是「异步工作还有没有交付权」,
        # 见 `fulltext.work_version`。老库补 0;判据比的是取样那一刻的值,起点是几无关。
        ('content_rev', 'INTEGER NOT NULL DEFAULT 0'),
        ('x_post_meta', "TEXT NOT NULL DEFAULT ''"),
        ('body_provenance', "TEXT NOT NULL DEFAULT ''"),
        # 「这一行是哪一世」—— 不可复用的生命周期标识。`item_key` 按网址算,删掉再收回来
        # key 不变;`fetched_at`(只记到秒)和 `content_rev`(新行从 0 起)都是可重复的本地
        # 状态,不是身份。每一次 INSERT 发一个 16 字节随机值,由 `_migrate` 建的 AFTER INSERT
        # 触发器统一种(写入方有好几处,漏一处就认不出来)。老库补空串,随后在同一个事务里回填。
        ('life', "TEXT NOT NULL DEFAULT ''"),
        # 「这一条的补抓工作换到第几代了」—— 只增、不复用的抓取代次。换取正文的地址
        # (`actions.relink`)、人工放回队列(`fulltext.release` / `reopen`)各加一。
        # 和 `content_rev` 分开:换地址、还额度都不换内容,别人手上的内容工作资格不该作废。
        # 也不能用 `fulltext_url` 代替:地址 A→B→A 会复原,旧请求会重新获得写回权。
        ('fulltext_gen', 'INTEGER NOT NULL DEFAULT 0'),
        # 这一条最近一次真交付进知识库是什么时候。只由交付确认那一句写(`sync._export` 里
        # 带判据的 UPDATE,和 `exported_hash`/`path` 同一笔);「已完成」那一组靠它盖住
        # 不需要补抓也不需要翻译的纯入库条目。老库补空串 = 不在任何回看窗口里。
        ('exported_at', "TEXT NOT NULL DEFAULT ''"),
    ),
    # 回执记的是哪一世的那篇文章。判据和「老库补空串 = 说不清,按没有回执办」
    # 见 `kb/browser_capture._same_life`。
    'browser_capture_audit': (('item_fetched_at', "TEXT NOT NULL DEFAULT ''"),),
    # 搁置那张旁表的两道身份:「哪一世的内容」和「这一世的哪一次决定」,见
    # `kb/intake_diag/shelf.py`。空串 = 认不出来 = 当作没有搁置。
    'feed_item_shelf': (
        ('item_life', "TEXT NOT NULL DEFAULT ''"),
        ('decision_id', "TEXT NOT NULL DEFAULT ''"),
    ),
    # 处理记录里那几个 key 各属于哪一世、那一笔搁置发的是哪几个决定编号(见 `shelf.release`)。
    # 都是 JSON 数组,老库补成 `[]`。
    'intake_care_log': (
        ('item_lives', "TEXT NOT NULL DEFAULT '[]'"),
        ('decisions', "TEXT NOT NULL DEFAULT '[]'"),
    ),
}


#: 一个不可复用的生命周期标识。16 字节随机 → 32 位定长 hex,和 `item_key` 同形状
#: (都是定长 hex),所以日志里按整串配子串不会互为前缀。
_LIFE = 'lower(hex(randomblob(16)))'


def _migrate(conn) -> None:
    """补上后加的列。调用方必须已经持有写锁(见 `registry.db()`)。

    「读列集合 → 逐列 ALTER」不在同一把锁里的话,两个连接同时首访老库会撞上
    `duplicate column name`。
    """
    for table, columns in _ADDED_COLUMNS.items():
        have = {r['name'] for r in conn.execute(f'PRAGMA table_info({table})')}
        for name, decl in columns:
            if name not in have:
                conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {decl}')
                if (table, name) == ('feed_items', 'life'):
                    # 回填只在刚补上这一列的那一次跑,和 ALTER 在同一个写事务里(否则每一次
                    # `db()` 都要付一次全表扫)。存量行拿到什么值都行,只要彼此不同。
                    conn.execute('UPDATE feed_items SET life=' + _LIFE)
    # 触发器统一种 `life`,不靠各个写入方自觉。建在这里而不是 `SCHEMA` 里:老库跑
    # `executescript(SCHEMA)` 时 `life` 列还不存在,`CREATE TRIGGER` 会当场报 no such column。
    # `WHEN new.life=''` 让显式带了值的写入方说了算。
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS feed_items_life AFTER INSERT ON feed_items"
        " WHEN new.life='' BEGIN"
        f"  UPDATE feed_items SET life={_LIFE} WHERE key=new.key;"
        " END")
