#!/usr/bin/env python
"""把订阅在历史下界之前的存量条目清出去(feeds.db + vault + kb.db)。

`sync._within_history` 只拦以后抓回来的东西;订阅钉下界之前已经整份收进来的旧存档要靠
这个脚本清(否则旧文逐批翻译、重新导出,以「补录」的形态占满当天日报)。

    scripts/feed_trim_history.py scan                # 只读:每个订阅会清掉多少
    scripts/feed_trim_history.py run --source 60     # 真清(先备份)

另一条筛选口径 `--pending-translation`:清掉某个源还排在翻译队列里的条目,给服务已经
停掉的源用(它们每一轮都占着 `translate.MAX_ITEMS` 的额度)。这一路不钉
`history_floor`(筛的维度不是日期)。

    scripts/feed_trim_history.py scan --pending-translation
    scripts/feed_trim_history.py run --source 52 --pending-translation --yes

清理同时会给这个订阅钉上 `history_floor`,否则下一次同步把整个存档原样再拉一遍。
没有旧文可清时同样要钉。

动手整段持 `kb.maintenance.maintenance_lock()`,删除进度落在备份目录的 `progress.json`
里,中途失败重跑会把没做完的那几步续完 —— 那一趟只续,不会再开新的一轮(`--yes` 批准的
是那份计划;要再清一轮就重新跑一次)。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kb import config          # noqa: E402
from kb.feeds import registry as reg                # noqa: E402
from kb.maintenance import LockBusy, maintenance_lock  # noqa: E402

STATUS_URL = 'http://127.0.0.1:8787/api/pipeline/status'
PHASES = ('feeds', 'vault', 'index')
_FLOOR_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def norm_floor(value: str, where: str = '--floor') -> str:
    """校验并规范成 `YYYY-MM-DD`;不合格的直接抛,一个字节都别动。

    下界是拿来和 `published[:10]` 做字符串比较的(`below_floor` 与 `sync._within_history`),
    非规范写法(`2026-10-1`)的字典序不是日期序,会错删当天的、错拦之后的。所以在备份和
    任何删除之前就拒掉。
    """
    text = (value or '').strip()
    if not _FLOOR_RE.match(text):
        raise ValueError(f'{where} 要写成 YYYY-MM-DD(四位年-两位月-两位日),收到 {value!r}')
    try:
        date.fromisoformat(text)
    except ValueError:
        raise ValueError(f'{where} 不是一个真实的日期:{value!r}') from None
    return text


def planned_floor(source: dict) -> str:
    """这个订阅「本该」有的历史下界 = 创建日 - HISTORY_DAYS。

    已经钉过下界的就用它自己那个:清掉的和以后拦掉的必须是同一批。
    """
    if source['history_floor']:
        return norm_floor(source['history_floor'][:10],
                          where=f"订阅 {source['id']} 存着的 history_floor")
    created = datetime.fromisoformat(source['created_at'])
    return reg.history_floor(created)


def below_floor(rows: list[sqlite3.Row], floor: str) -> list[dict]:
    """低于下界的那些。没有发布时间的照留 —— 和 `sync._within_history` 同一个口径。"""
    return [dict(r) for r in rows if r['published'] and r['published'][:10] < floor]


def pending_translation(conn, rows: list[sqlite3.Row]) -> list[dict]:
    """还排在翻译队列里的那些 —— `--pending-translation` 用这个口径。

    判据直接拿 `translate.queued_sql()` 那段 SQL 去查库,不许在 Python 里照着复写一遍:
    那份判据里有 Row 上没有对应字段的条件(如正文补抓那一档),复写的版本会把还在等正文
    的条目当成排队中清掉。
    """
    from kb.feeds import translate
    cond, extra = translate.queued_sql()
    picked: set[str] = set()
    keys = [r['key'] for r in rows]
    # 一个订阅的条目数没有上界,分批查(SQLite 的变量数有上限)。
    for i in range(0, len(keys), 400):
        batch = keys[i:i + 400]
        ph = ','.join('?' * len(batch))
        picked |= {r[0] for r in conn.execute(
            f'SELECT key FROM feed_items WHERE key IN ({ph}) AND ({cond})', (*batch, *extra))}
    # 按 rows 的顺序返回:调用方拿它去建计划、打备份,顺序稳定才可复现。
    return [dict(r) for r in rows if r['key'] in picked]


def find_source(conn, token: str) -> tuple[dict | None, str]:
    """按 id 或名字定位订阅,返回 `(订阅, 拦下的原因)`。

    纯数字一律按 id 查,不许退回名字(名字恰好叫「62」的订阅会抢在 id=62 前面)。
    名字命中多条时拒绝执行、要求改用 id:注册表允许重名,而这是不可逆删除。
    """
    if token.isdigit():
        row = conn.execute('SELECT * FROM subscriptions WHERE id=?', (int(token),)).fetchone()
        if not row:
            return None, f'找不到 id 为 {token} 的订阅(先跑 scan 看 id)'
        return dict(row), ''
    rows = conn.execute('SELECT * FROM subscriptions WHERE name=? ORDER BY id',
                        (token,)).fetchall()
    if not rows:
        return None, f'找不到叫「{token}」的订阅(先跑 scan 看 id)'
    if len(rows) > 1:
        ids = '、'.join(str(r['id']) for r in rows)
        return None, (f'有 {len(rows)} 个订阅都叫「{token}」(id {ids});'
                      f'这是不可逆删除,请改用 id 点名。')
    return dict(rows[0]), ''


def _items(conn, source_id: int) -> list[sqlite3.Row]:
    return list(conn.execute(
        'SELECT fi.* FROM feed_items fi JOIN subscription_items si ON si.item_key=fi.key '
        'WHERE si.subscription_id=? ORDER BY fi.published', (source_id,)))


def _shared_keys(conn, keys: list[str], source_id: int) -> set[str]:
    """这些条目里还被别的订阅收录着的那些(聚合源和单号源常常收同一篇)。

    它们只摘掉本订阅那条归属,`feed_items` 行、vault 文件、kb.db 索引全留着:否则另一边
    仍列着这篇却读不到、搜不到,而 `exported_hash` 没变,再同步也不恢复。
    """
    if not keys:
        return set()
    ph = ','.join('?' * len(keys))
    return {r['item_key'] for r in conn.execute(
        f'SELECT DISTINCT item_key FROM subscription_items '
        f'WHERE item_key IN ({ph}) AND subscription_id<>?', [*keys, source_id])}


def _live_paths(paths: list[str]) -> set[str]:
    """这些路径里还有 `feed_items` 行指着的那些 —— 文件和索引不能动。"""
    if not paths:
        return set()
    with reg.db() as c:
        ph = ','.join('?' * len(paths))
        return {r['path'] for r in c.execute(
            f'SELECT DISTINCT path FROM feed_items WHERE path IN ({ph})', paths)}


class FavoritesAppeared(Exception):
    """动手时发现收藏(多半是这一趟开跑之后才加的),这一轮不删。"""

    def __init__(self, paths: list[str]):
        super().__init__(f'{len(paths)} 篇在收藏里')
        self.paths = paths


def _favorites(conn, paths: list[str]) -> list[str]:
    """这些路径里被收藏的那些。用调用方那条连接查,不自己开一条。

    真正的闸门是 `_apply` 里那次:它跑在同一条连接的 `BEGIN IMMEDIATE` 里,「查完」到
    「删完」之间才没有缝。
    """
    if not paths:
        return []
    ph = ','.join('?' * len(paths))
    # DISTINCT:一篇可以有整篇 + 若干片段好几行,消息和计数说的都是「几篇」。
    return [r['path'] for r in conn.execute(
        f'SELECT DISTINCT path FROM favorites WHERE path IN ({ph}) ORDER BY path', paths)]


def _favorites_rows(conn, paths: list[str]) -> list[dict]:
    ph = ','.join('?' * len(paths))
    return [dict(r) for r in conn.execute(
        f'SELECT * FROM favorites WHERE path IN ({ph}) ORDER BY id', paths)]


def _pipeline_busy() -> str:
    """拦下这一趟的原因;`''` = 可以动手。

    管道跑在 kb-web 进程内,运行状态只能问 HTTP。连接被拒 = 服务没起 = 没有管道在跑,
    放行;别的毛病(超时、HTTP 错、回包不是 JSON)证明不了「没人在跑」,一律拦下。
    真正的互斥靠 `maintenance_lock()`,这里只是早一道:管道正忙时当场说清楚。
    """
    try:
        with urllib.request.urlopen(STATUS_URL, timeout=5) as r:
            if json.load(r).get('running'):
                return '管道正在跑,先等它跑完 —— index 阶段也在写 kb.db。'
            return ''
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            return ''
        return f'问不到管道状态({e.reason});确认 kb-web 空闲后再跑。'
    except (OSError, ValueError, TimeoutError) as e:
        return f'问不到管道状态({type(e).__name__}: {e});确认 kb-web 空闲后再跑。'


# ---- 续跑日记 ----------------------------------------------------------------
# feeds.db 那一步是先提交的:后面 unlink 或 kb.db 清理失败时,重跑按 feeds 查出来的
# 待清集合已经空了。所以把待删路径和已完成的阶段写在备份目录里,重跑据它续完。

def _plan_path(out: Path) -> Path:
    return out / 'progress.json'


def _mark(out: Path, plan: dict, phase: str) -> None:
    plan[phase] = True
    p = _plan_path(out)
    fd, tmp = tempfile.mkstemp(dir=out, suffix='.tmp')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(plan, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def _plans(source_id: int | None = None) -> list[tuple[Path, dict]]:
    """没做完的清理(新到旧)。"""
    out = []
    for p in sorted((config.data_dir() / 'backups').glob('feedtrim-*/progress.json')):
        try:
            plan = json.loads(p.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if plan.get('done') or not isinstance(plan.get('paths'), list):
            continue
        if source_id is None or plan.get('subscription_id') == source_id:
            out.append((p.parent, plan))
    return out


def _cut_feeds(plan: dict) -> None:
    keys, source_id = plan['keys'], plan['subscription_id']
    with reg.db() as c:
        c.execute('BEGIN IMMEDIATE')
        # 下界只属于「清历史存量」那条路:`--pending-translation` 不钉(否则这个源重新
        # 启用时自己的存档会被永久挡在门外)。老计划没有 mode 字段,照旧钉下界。
        if plan.get('mode') != 'pending-translation':
            c.execute('UPDATE subscriptions SET history_floor=? WHERE id=?',
                      (plan['floor'], source_id))
        if keys:
            ph = ','.join('?' * len(keys))
            c.execute(f'DELETE FROM subscription_items WHERE item_key IN ({ph}) '
                      f'AND subscription_id=?', [*keys, source_id])
            # 别的订阅还收着的那些留在 feed_items 里,只摘掉本订阅那条归属。
            c.execute(f'DELETE FROM feed_items WHERE key IN ({ph}) AND key NOT IN '
                      f'(SELECT item_key FROM subscription_items)', keys)


def _drop_index(conn, paths: list[str]) -> int:
    """删 `documents` 行及 chunk/tag/entity/向量,收藏只解除文档关联。

    连接由 `_apply` 给:收藏复查和这一步必须是同一条连接上的同一个写事务(另开一条
    连接会跟自己抢写锁)。
    """
    from kb import store
    return store.remove_documents(conn, paths)


def _apply(out: Path, plan: dict, allow_favorites: bool = False) -> None:
    """按 feeds.db → vault → kb.db 往下做;每一步幂等,做完就记一笔。

    顺序要紧:先钉下界、再删 feeds.db 的行 —— 它是「要不要重新导出」的事实来源,先删它
    才不会留下「文件没了、exported_hash 还在」的半状态。

    删文件和删索引整段跑在 kb.db 的一个 `BEGIN IMMEDIATE` 里,收藏的最终复查也在同一条
    连接的同一个事务里。`--allow-favorites` 只授权清理被收藏的原文,不授权删除收藏:
    外键将 path 置空,引文、备注、行动卡保留;显式放行时另外备份收藏。
    """
    if not plan.get('feeds'):
        _cut_feeds(plan)
        _mark(out, plan, 'feeds')
        # pending-translation 不钉下界,别报一个没发生的改动。
        print('  feeds.db 已清' + ('' if plan.get('mode') == 'pending-translation'
                                  else f",history_floor={plan['floor']}"))
    # 还有 feed_items 行指着的路径一律跳过:计划是动手之前算的,这一道是兜底。
    dead = [p for p in plan['paths'] if p not in _live_paths(plan['paths'])]
    from kb import store
    conn = store.connect()
    try:
        conn.execute('BEGIN IMMEDIATE')          # 这一刻起收藏写不进来
        if (fav := _favorites(conn, dead)) and not allow_favorites:
            conn.rollback()
            raise FavoritesAppeared(fav)
        if fav:
            # 显式放行时把会解除关联的那几行收藏也存进备份:它们不在 vault 里,
            # md 压缩包重建不出来。
            (out / 'favorites.json').write_text(
                json.dumps(_favorites_rows(conn, dead), ensure_ascii=False, indent=1),
                encoding='utf-8')
        if not plan.get('vault'):
            gone = 0
            for p in dead:
                fp = config.vault_root() / p
                if fp.exists():
                    fp.unlink()
                    gone += 1
            _mark(out, plan, 'vault')
            print(f'  vault 删除 {gone} 个 md')
        if not plan.get('index'):
            dropped = _drop_index(conn, dead)
            conn.commit()
            _mark(out, plan, 'index')
            print(f'  kb.db 删除 {dropped} 篇文档(级联 chunk/tag/entity 与向量)')
        else:
            conn.commit()
    finally:
        conn.close()
    _mark(out, plan, 'done')


def _backup(source: dict, cut: list[dict], paths: list[str], floor: str) -> Path:
    """备份 + 这一趟的续跑记录,目录名带 id,并且原子地占一个唯一名字。

    唯一性不能靠名字 + 时间戳(同名订阅同一秒、slug 截断都会撞,后一个会覆盖前一个的
    备份和续跑计划):用 `mkdtemp`,由内核保证这个目录是新建的。
    """
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    slug = ''.join(ch if ch.isalnum() else '-' for ch in source['name'])[:30].strip('-')
    root = config.data_dir() / 'backups'
    root.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix=f'feedtrim-{source["id"]}-{slug}-{stamp}-', dir=root))
    (out / 'feed_items.json').write_text(json.dumps(cut, ensure_ascii=False, indent=1))
    (out / 'manifest.json').write_text(json.dumps(
        {'subscription_id': source['id'], 'name': source['name'], 'floor': floor,
         'keys': [r['key'] for r in cut], 'paths': paths}, ensure_ascii=False, indent=1))
    with tarfile.open(out / 'vault-md.tar.gz', 'w:gz') as t:
        for p in paths:
            if (config.vault_root() / p).exists():
                t.add(config.vault_root() / p, arcname=p)
    return out


def cmd_scan(args) -> int:
    with reg.db() as c:
        subs = [dict(r) for r in c.execute('SELECT * FROM subscriptions ORDER BY kind, id')]
        for s in subs:
            rows = _items(c, s['id'])
            if not rows:
                continue
            if args.pending_translation:
                cut = pending_translation(c, rows)
                print(f"[{s['id']:>3}] {s['name'][:28]:30} {len(rows):>4} 条 "
                      f"最早 {rows[0]['published'][:10] or '—'}  "
                      f"还排在翻译队列里 {len(cut)}")
            else:
                floor = planned_floor(s)
                cut = below_floor(rows, floor)
                mark = '' if s['history_floor'] else '  (还没钉下界)'
                print(f"[{s['id']:>3}] {s['name'][:28]:30} {len(rows):>4} 条 "
                      f"最早 {rows[0]['published'][:10] or '—'}  下界 {floor}  "
                      f"可清 {len(cut)}{mark}")
            if cut and args.verbose:
                shared = len(_shared_keys(c, [r['key'] for r in cut], s['id']))
                print(f"       待清区间 {cut[0]['published'][:16]} ~ {cut[-1]['published'][:16]}"
                      f"；与别的订阅共享 {shared} 条(只摘归属,文件和索引留着)")
    for out, plan in _plans():
        done = '/'.join(p for p in PHASES if plan.get(p)) or '无'
        # 续跑按计划里记着的 keys/paths 走,不看命令行上的筛选开关,所以提示里不带
        # `--pending-translation`/`--floor`。口径这一栏只是给人看这份计划当初怎么筛的。
        scope = ('翻译队列' if plan.get('mode') == 'pending-translation'
                 else f"下界 {plan.get('floor') or '—'}")
        print(f"!! 有一份没做完的清理:{out}(订阅 {plan['subscription_id']},"
              f"口径 {scope},已完成 {done}) —— 跑 "
              f"run --source {plan['subscription_id']} --yes 续完它"
              f"(只续这一份,不会再开新的一轮)")
    return 0


def cmd_run(args) -> int:
    # 互斥检查必须排在所有副作用之前,包括续跑和取锁:两个开关同时给时一个字节都不许动,
    # 有没做完的旧计划时也一样。
    # 「给了 --floor 没有」要问 `is not None`,不许问真值:`--floor ""`(多半是 shell 变量
    # 没赋值)也算给了 —— 它和 `--pending-translation` 互斥,并且必须过 `norm_floor` 被拒,
    # 而不是被当成没给、按默认下界去删。
    if args.pending_translation and args.floor is not None:
        print('--pending-translation 筛的是翻译队列,不是日期;这两个开关不能一起用。',
              file=sys.stderr)
        return 2
    if blocked := _pipeline_busy():
        print(blocked, file=sys.stderr)
        return 2
    try:
        override = norm_floor(args.floor) if args.floor is not None else ''
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    # 动手整段在维护锁里(同步的存盘和导出、索引的整趟扫描都认这把锁):否则并发的同步 /
    # 索引会把刚删掉的内容按旧快照写回来(见 `kb.maintenance`)。
    try:
        with maintenance_lock(on_wait=_lock_wait):
            return _run_locked(args, override)
    except LockBusy as e:
        print(e, file=sys.stderr)
        return 2


def _lock_wait(waited: float) -> None:
    print(f'等维护锁:另一个 kb.db 维护任务(索引或另一趟清理)正在跑'
          f'(已等 {int(waited)} 秒)…', file=sys.stderr, flush=True)


def _run_locked(args, override: str) -> int:
    with reg.db() as c:
        source, why = find_source(c, args.source)
    if not source:
        print(why, file=sys.stderr)
        return 2
    left = _plans(source['id'])
    if left and not args.yes:
        for out, plan in left:
            done = '/'.join(p for p in PHASES if plan.get(p)) or '无'
            print(f'有一份没做完的清理:{out}(已完成 {done});加 --yes 续完它。',
                  file=sys.stderr)
        return 1
    if left:
        # 有没做完的计划时,这一趟只续它,续完就结束:`--yes` 批准的是那份已备份、删了
        # 一半的计划,不是按这次命令行的开关再开一轮(恢复提示里不带筛选开关,接着开
        # 新一轮会按默认日期口径多删)。计划自带 keys/paths/mode,筛选开关只用来建新计划。
        for out, plan in left:
            # 续跑也要过收藏那道护栏:按此刻真要删的那几篇再查一遍(失败之后用户可能
            # 把其中一篇收藏了)。
            print(f'续上没做完的那一份:{out}')
            try:
                _apply(out, plan, args.allow_favorites)
            except FavoritesAppeared as e:
                print(f'这份没做完的清理({out})里有 {len(e.paths)} 篇在收藏里:\n  '
                      + '\n  '.join(e.paths[:10])
                      + '\n收藏是用户显式留下的(可能是这次失败之后才加的),'
                        '清理原文需加 --allow-favorites，收藏和备注仍保留。计划留着,改完参数能接着续。',
                      file=sys.stderr)
                return 2
        print('续完了。这一趟只做这一件事 —— 要再清一轮(不管按哪个口径)请重新跑一次。')
        return 0
    # 互斥检查在 `cmd_run` 里、续跑之前就做完了。
    mode = 'pending-translation' if args.pending_translation else ''
    try:
        # pending-translation 这一趟跟下界无关,不算它(真正「不动它」在 `_cut_feeds`)。
        floor = '' if mode else (override or planned_floor(source))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    with reg.db() as c:
        rows = _items(c, source['id'])
        cut = pending_translation(c, rows) if mode else below_floor(rows, floor)
        keys = [r['key'] for r in cut]
        shared = _shared_keys(c, keys, source['id'])
    if not cut and mode:
        print(f"[{source['id']}] {source['name']}:翻译队列里没有这个源的条目,无事可做。")
        return 0
    if not cut:
        if source['history_floor'][:10] == floor:
            print(f"[{source['id']}] {source['name']}:下界 {floor} 之前没有条目,无事可做。")
            return 0
        # 空集合不等于「不用钉下界」:空下界的老订阅眼下没有旧文,源站以后补发旧文
        # 照样会整批收。
        print(f"[{source['id']}] {source['name']}:下界 {floor} 之前没有条目;"
              f"把 history_floor 从「{source['history_floor'] or '空'}」钉成 {floor}。")
        if not args.yes:
            print('确认请加 --yes。')
            return 1
        with reg.db() as c:
            c.execute('UPDATE subscriptions SET history_floor=? WHERE id=?',
                      (floor, source['id']))
        print(f'  history_floor={floor}')
        return 0
    # 共享条目只摘归属,所以它们的文件和索引不进待删清单。
    paths = [r['path'] for r in cut if r['path'] and r['key'] not in shared]
    if shared and not args.allow_shared:
        print(f'{len(shared)} 条还被别的订阅收录着:这边只摘掉归属,文件和索引'
              f'留给那边。确认请加 --allow-shared。', file=sys.stderr)
        return 2
    # 早一道:动手之前就把话说清楚(省掉建备份目录)。真闸门在 `_apply` 的写事务里。
    from kb import store as _store
    _c = _store.connect()
    try:
        fav = _favorites(_c, paths)
    finally:
        _c.close()
    if fav and not args.allow_favorites:
        print(f'这批里有 {len(fav)} 篇在收藏里:\n  ' + '\n  '.join(fav[:10])
              + '\n清理这些原文需加 --allow-favorites，收藏和备注仍保留。', file=sys.stderr)
        return 2
    scope = ('还排在翻译队列里的 ' + str(len(cut)) + ' 条') if mode \
        else f'下界 {floor},清掉 {len(cut)} 条'
    print(f"[{source['id']}] {source['name']}:{scope}"
          f"({cut[0]['published'][:10]} ~ {cut[-1]['published'][:10]});"
          f"其中 {len(shared)} 条被共享、只摘归属,{len(paths)} 篇连文件和索引一起删")
    if not args.yes:
        print('这一步不可逆(有备份)。确认请加 --yes。')
        return 1

    out = _backup(source, cut, paths, floor)
    plan = {'subscription_id': source['id'], 'name': source['name'], 'floor': floor,
            'keys': keys, 'paths': paths, 'mode': mode}
    _mark(out, plan, 'planned')
    print(f'  备份 → {out}')
    try:
        _apply(out, plan, args.allow_favorites)
    except FavoritesAppeared as e:
        print(f'这一趟开跑之后有 {len(e.paths)} 篇被收藏了:\n  '
              + '\n  '.join(e.paths[:10])
              + '\n这一轮保留被收藏的原文，收藏和备注不会删除。'
                f'计划留在 {out},清理原文需加 --allow-favorites 续跑。',
              file=sys.stderr)
        return 2
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('scan', help='只读:每个订阅在下界之前压着多少条')
    s.add_argument('-v', '--verbose', action='store_true')
    s.add_argument('--pending-translation', action='store_true',
                   help='改为按「还排在翻译队列里」统计')
    s.set_defaults(func=cmd_scan)
    r = sub.add_parser('run', help='清理一个订阅(先备份);有没做完的那一趟只续完它')
    r.add_argument('--source', required=True, help='订阅 id 或名字')
    r.add_argument('--floor', help='覆盖下界(YYYY-MM-DD),缺省按「创建日 - HISTORY_DAYS」')
    r.add_argument('--pending-translation', action='store_true',
                   help='改为清掉「还排在翻译队列里」的条目(源已停服时用),不动 history_floor')
    r.add_argument('--yes', action='store_true', help='确认执行')
    r.add_argument('--allow-shared', action='store_true', help='条目被别的订阅共享时照样摘归属')
    r.add_argument('--allow-favorites', action='store_true', help='允许清理被收藏的原文，收藏和备注仍保留')
    r.set_defaults(func=cmd_run)
    args = ap.parse_args()
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
