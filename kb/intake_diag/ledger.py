# -*- coding: utf-8 -*-
"""处理记录:这块面板上点过的每一下都落一行,人回头能看见「我对这一条做过什么」。

硬约束见 `docs/decisions/intake-diagnostics.md` 第一节。

- 不做快照回滚:把重试次数按快照写回去是伪造一次没发生过的失败。只有暂缓/不再收录可撤销
  (`shelf` 那张表删一行就回到原状),其余出口只记录,`undo` 留空。
- 「恢复」绑的是它自己那一次决定(`decisions` 列,见 `shelf.release`);后来改过决定的那几笔,
  `recent` 把 `undo_ready` 报成 0,按钮要明确失效。
- 记录也绑「哪一世」(`item_lives` 列):`item_key` 按网址算,删掉重收之后 key 不变。
- 保留 `KEEP_DAYS` 天:写的时候清,读的时候也按同一个下界过滤。
- 记录只是给人看的旁证,不参与任何判据;档位和计数一律现查 `feed_items`。
"""
import json
from datetime import datetime, timedelta, timezone

from kb.intake_diag import shelf

SCHEMA = '''
CREATE TABLE IF NOT EXISTS intake_care_log (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 at TEXT NOT NULL,
 action TEXT NOT NULL,
 kind TEXT NOT NULL DEFAULT '',
 summary TEXT NOT NULL DEFAULT '',
 detail TEXT NOT NULL DEFAULT '',
 affected INTEGER NOT NULL DEFAULT 0,
 item_keys TEXT NOT NULL DEFAULT '',
 undo TEXT NOT NULL DEFAULT '',
 -- 排在最后,和老库 ALTER 补出来的列序一致(见 `kb/feeds/schema.py`)。
 item_lives TEXT NOT NULL DEFAULT '[]',
 decisions TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_care_log_at ON intake_care_log(at DESC);
'''

KEEP_DAYS = 30
MAX_KEYS = 40
LIMIT = 60

# 可撤销的那一个出口:把 shelf 那一行删掉就回到原状。
UNDO_RELEASE = 'shelf_release'


def _reg():
    """延迟 import:`kb.feeds.schema` 把本模块的 `SCHEMA` 拼进建表脚本,而
    `registry` 又从那里取 —— 模块层 import 它会成环(`shelf.py` 同理)。"""
    from kb.feeds import registry as reg
    return reg


def _cutoff() -> str:
    """保留窗口的下界,写成和 `reg.now()` 同一种形状的字符串(UTC ISO 带偏移)。

    形状不同(没有 `T`、没有偏移)的话字符串比较会在日界上判反,和 `lanes.window_cutoff`
    同一个坑。
    """
    at = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    return at.isoformat(timespec='seconds')


def record(action: str, kind: str, summary: str, *, detail: str = '',
           affected: int = 0, keys=(), undo: str = '', decisions=()) -> int:
    """落一行。`affected` 必须是实际写入行数,不是计划条数。

    `keys` 只收真改成了的那几条;`decisions` 和 `keys` 一一对应(这一行上的「恢复」按它取消
    自己那一次),没有可撤销动作时留空。
    """
    reg = _reg()
    sample = list(dict.fromkeys(keys))[:MAX_KEYS]
    with reg.db() as c:
        lives = []
        if sample:
            slots = ','.join('?' for _ in sample)
            rows = c.execute(f'SELECT key,life FROM feed_items WHERE key IN ({slots})',
                             sample).fetchall()
            found = {row['key']: row['life'] for row in rows}
            lives = [found[key] for key in sample if found.get(key)]
        cur = c.execute(
            'INSERT INTO intake_care_log'
            ' (at,action,kind,summary,detail,affected,item_keys,undo,item_lives,decisions)'
            ' VALUES (?,?,?,?,?,?,?,?,?,?)',
            (reg.now(), action, kind, summary, detail, int(affected),
             json.dumps(sample, ensure_ascii=False), undo,
             json.dumps(lives), json.dumps(list(decisions)[:MAX_KEYS])))
        row_id = int(cur.lastrowid or 0)
        c.execute('DELETE FROM intake_care_log WHERE at<?', (_cutoff(),))
    return row_id


def _loads(value) -> list:
    try:
        found = json.loads(value or '[]')
    except ValueError:
        return []
    return found if isinstance(found, list) else []


def recent(kind: str = '', limit: int = LIMIT) -> list:
    """最近的记录。窗口下界和写入时那一刀同一份(`_cutoff`)。

    每条可撤销的记录带一个 `undo_ready`:它那几个决定编号里还有几个没被后来的操作换掉。
    0 = 这颗按钮已经失效,前端据此禁掉并说明原因。
    """
    sql = ('SELECT id,at,action,kind,summary,detail,affected,item_keys,undo,decisions'
           ' FROM intake_care_log WHERE at>=?')
    args: list = [_cutoff()]
    if kind:
        sql += ' AND kind=?'
        args.append(kind)
    sql += ' ORDER BY id DESC LIMIT ?'
    args.append(max(1, min(limit, 200)))
    out = []
    with _reg().db() as c:
        for r in c.execute(sql, args).fetchall():
            row = dict(r)
            row['item_keys'] = _loads(row['item_keys'])
            row['decisions'] = _loads(row['decisions'])
            out.append(row)
    # 一次问清所有记录的决定编号,不逐行各发一条。
    alive = set(shelf.live_decisions(
        [one for row in out for one in row['decisions']]))
    for row in out:
        row['undo_ready'] = sum(1 for one in row['decisions'] if one in alive)
    return out


def for_item(key: str, life: str, limit: int = 12) -> list:
    """这一世这一条自己的记录。

    `item_keys` / `item_lives` 都是 JSON 数组,用 LIKE 配带引号的整串避免前缀误配(两者都是
    定长 hex)。两道都要:只按 key 查会把上一世的记录列在删掉重收的新内容上。`life` 取不到时
    一行都不列。
    """
    if not life:
        return []
    with _reg().db() as c:
        rows = c.execute(
            'SELECT id,at,action,summary,detail,affected,undo FROM intake_care_log'
            ' WHERE at>=? AND item_keys LIKE ? AND item_lives LIKE ?'
            ' ORDER BY id DESC LIMIT ?',
            (_cutoff(), '%' + json.dumps(key) + '%', '%' + json.dumps(life) + '%',
             max(1, min(limit, 50)))).fetchall()
    return [dict(r) for r in rows]
