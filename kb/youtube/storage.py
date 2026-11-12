import json
import time
from contextlib import contextmanager

from kb.feeds import registry as reg
from kb.maintenance import maintenance_lock
from kb.youtube.diagnosis import shown


METADATA_PENDING = '发布时间与播放量尚未核实，暂按候选信息预排，处理前再次核实'
METADATA_STALE = '播放量为超过 6 小时的缓存快照，暂按缓存预排，处理前再次核实'


SCHEMA = '''CREATE TABLE IF NOT EXISTS youtube_videos (
 video_id TEXT PRIMARY KEY, entry TEXT NOT NULL, views INTEGER NOT NULL DEFAULT 0,
 heat REAL NOT NULL DEFAULT 0, value REAL NOT NULL DEFAULT 0,
 heat_rank INTEGER NOT NULL DEFAULT 0, value_rank INTEGER NOT NULL DEFAULT 0,
 score REAL NOT NULL DEFAULT 0, score_rank INTEGER NOT NULL DEFAULT 0,
 state TEXT NOT NULL DEFAULT 'candidate', reason TEXT NOT NULL DEFAULT '',
 attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
 duration REAL NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',
 last_error TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
 validation TEXT NOT NULL DEFAULT '', repair_pending INTEGER NOT NULL DEFAULT 0,
 gate_code TEXT NOT NULL DEFAULT '', metadata_pending INTEGER NOT NULL DEFAULT 0
)'''
OWNERS = '''CREATE TABLE IF NOT EXISTS youtube_video_sources (
 video_id TEXT NOT NULL REFERENCES youtube_videos(video_id) ON DELETE CASCADE,
 source_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
 source_url TEXT NOT NULL, committed INTEGER NOT NULL DEFAULT 0,
 discovery_after TEXT NOT NULL DEFAULT '',
 PRIMARY KEY(video_id,source_id)
)'''


def metadata_deferral():
    """元数据专属延后的 SQL 判据与参数，始终按写入时的行值判断归属。"""
    return ("state='deferred' AND gate_code='' AND reason IN (?,?)",
            (METADATA_PENDING, METADATA_STALE))


def migrate(connection):
    if connection.execute("SELECT 1 FROM feed_meta WHERE key='youtube-ownership-v2'").fetchone():
        return
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='youtube_candidates'").fetchone():
        connection.execute('''INSERT OR IGNORE INTO youtube_videos
            (video_id,entry,views,score,score_rank,state,reason,attempts,retry_at,duration,note,last_error,updated_at)
            SELECT video_id,entry,views,heat,heat_rank,state,reason,attempts,retry_at,duration,note,
            CASE WHEN state='failed' THEN reason ELSE '' END,updated_at FROM youtube_candidates''')
        connection.execute('''INSERT OR IGNORE INTO youtube_video_sources
            (video_id,source_id,source_url,committed)
            SELECT video_id,source_id,source_url,committed FROM youtube_candidates''')
    connection.execute("INSERT INTO feed_meta VALUES('youtube-ownership-v2',?)", (reg.now(),))


def initialize(connection):
    from kb.youtube.channels import seed
    from kb.youtube import sync_window
    seed(connection, reg.now(), reg.history_floor())
    connection.execute(SCHEMA)
    connection.execute(OWNERS)
    if 'discovery_after' not in {column['name'] for column in connection.execute('PRAGMA table_info(youtube_video_sources)')}:
        connection.execute("ALTER TABLE youtube_video_sources ADD COLUMN discovery_after TEXT NOT NULL DEFAULT ''")
    columns = {column['name'] for column in connection.execute('PRAGMA table_info(youtube_videos)')}
    for name, definition in (('validation', "TEXT NOT NULL DEFAULT ''"),
                             ('repair_pending', 'INTEGER NOT NULL DEFAULT 0'),
                             ('gate_code', "TEXT NOT NULL DEFAULT ''"),
                             ('metadata_pending', 'INTEGER NOT NULL DEFAULT 0'),
                             ('score', 'REAL NOT NULL DEFAULT 0'),
                             ('score_rank', 'INTEGER NOT NULL DEFAULT 0')):
        if name not in columns:
            connection.execute(f'ALTER TABLE youtube_videos ADD COLUMN {name} {definition}')
    # `heat`/`value`/`heat_rank`/`value_rank` 停止读写但不 DROP(主干迁移只增不减)。补列那一刻
    # 把老的热度名次搬进新列,否则存量库在下一轮排名之前整张榜没有名次。
    if 'score' not in columns:
        connection.execute('UPDATE youtube_videos SET score=heat, score_rank=heat_rank')
    if 'metadata_pending' not in columns:
        waiting, reasons = metadata_deferral()
        connection.execute(f'UPDATE youtube_videos SET metadata_pending=1 WHERE {waiting} AND retry_at>0', reasons)
        connection.execute(f"UPDATE youtube_videos SET state='candidate' WHERE {waiting} AND metadata_pending=0",
                           reasons)
    migrate(connection)
    sync_window.initialize(connection)
    connection.execute("UPDATE youtube_videos SET state='deferred',gate_code='legacy',retry_at=0 "
                       "WHERE state='excluded' AND gate_code=''")
    # 已完成的不带名次(`ranking.score` 先把它们拿掉再排)。守在库这一层:落成 ready 那一刻就
    # 清零,不等下一轮排名。触发器管住每一个写入方(包括没重启的旧进程、一次性脚本);
    # 下面那句只清触发器建起来之前落下的存量。
    connection.execute('''CREATE TRIGGER IF NOT EXISTS youtube_ready_unranked
        AFTER UPDATE ON youtube_videos WHEN NEW.state='ready' AND NEW.score_rank<>0
        BEGIN UPDATE youtube_videos SET score_rank=0 WHERE video_id=NEW.video_id; END''')
    connection.execute("UPDATE youtube_videos SET score_rank=0 WHERE state='ready' AND score_rank<>0")
    connection.execute('''CREATE TRIGGER IF NOT EXISTS youtube_subscription_reset
        AFTER UPDATE OF url,feed_url,mode ON subscriptions
        WHEN OLD.kind='youtube' AND (NEW.url<>OLD.url OR NEW.feed_url<>OLD.feed_url OR NEW.mode<>OLD.mode)
        BEGIN DELETE FROM youtube_video_sources WHERE source_id=OLD.id; END''')
    connection.execute('''CREATE TRIGGER IF NOT EXISTS youtube_membership_removed
        AFTER DELETE ON subscription_items
        BEGIN UPDATE youtube_video_sources SET committed=0 WHERE source_id=OLD.subscription_id
        AND video_id IN (SELECT video.video_id FROM youtube_videos video JOIN feed_items item
            ON item.url=json_extract(video.entry,'$.url') WHERE item.key=OLD.item_key AND item.kind='youtube'); END''')


@contextmanager
def db():
    with reg.db() as connection:
        connection.execute('BEGIN IMMEDIATE')
        yield connection


def permanently_excluded(row, connection=None):
    if connection is None:
        with db() as current:
            return permanently_excluded(row, current)
    return bool(connection.execute('SELECT 1 FROM feed_item_exclusions WHERE key=?',
                (reg.item_key('youtube', row['entry']['url']),)).fetchone())


def snapshot(entry):
    """所有精确 entry 写入口统一记录快照时间，flat 列表不续期。"""
    return entry if entry.get('approximate') else {**entry, 'metadata_checked_at': time.time()}


def discover(source, entries):
    with maintenance_lock(), db() as connection:
        current = connection.execute('SELECT url,enabled FROM subscriptions WHERE id=?',
                                     (source['id'],)).fetchone()
        if not current or current['url'] != source['url'] or not current['enabled']:
            return
        from kb.youtube.sync_window import record
        record(connection, source)
        connection.execute('DELETE FROM youtube_video_sources WHERE source_id=? AND source_url<>?',
                           (source['id'], source['url']))
        replaces = '''(json_extract(excluded.entry,'$.approximate') IS NOT 1
                       OR json_extract(youtube_videos.entry,'$.approximate') IS 1
                          AND (json_extract(excluded.entry,'$.views_seen_at') IS NOT NULL
                               OR json_extract(youtube_videos.entry,'$.views_seen_at') IS NULL))'''
        for entry in entries:
            if permanently_excluded({'entry': entry}, connection):
                continue
            entry = snapshot(entry)
            # 估算数据不许覆盖已有的精确数据(flat 列表的日期是粗的、没有简介,见
            # `windowed_discovery.lightweight`);精确数据照旧覆盖估算数据。判据待在这条语句
            # 自己的 CASE 里,不先 SELECT 再决定。
            # 估算盖估算时多一道:不知道播放量的那份(没有 `views_seen_at`)不许盖掉知道的那份。
            # `views` 列跟着 entry 走,同一个 CASE:两处永远是同一个数。这条语句没换掉的那份
            # entry(已有的精确条目),它的播放量由下面的 `_observe_views` 另写。
            connection.execute(f'''INSERT INTO youtube_videos
                (video_id,entry,views,updated_at) VALUES(?,?,?,?)
                ON CONFLICT(video_id) DO UPDATE SET
                    entry=CASE WHEN {replaces} THEN excluded.entry ELSE youtube_videos.entry END,
                    views=CASE WHEN {replaces} THEN excluded.views ELSE youtube_videos.views END,
                    updated_at=excluded.updated_at''',
                (entry['video_id'], json.dumps(entry, ensure_ascii=False), entry.get('views', 0), reg.now()))
            connection.execute('''INSERT INTO youtube_video_sources(video_id,source_id,source_url,discovery_after)
                VALUES(?,?,?,?) ON CONFLICT(video_id,source_id) DO UPDATE SET source_url=excluded.source_url,
                discovery_after=CASE WHEN source_url<>excluded.source_url THEN excluded.discovery_after
                    WHEN discovery_after='' OR excluded.discovery_after='' THEN ''
                    WHEN julianday(discovery_after)<=julianday(excluded.discovery_after) THEN discovery_after
                    ELSE excluded.discovery_after END,
                committed=CASE WHEN source_url=excluded.source_url THEN committed ELSE 0 END''',
                (entry['video_id'], source['id'], source['url'],
                 source.get('discovery_after', '') if entry.get('approximate') else ''))
        _observe_views(connection, source, source.get('discovery_views') or {},
                       {entry['video_id'] for entry in entries if not entry.get('approximate')})


def _observe_views(connection, source, observed, exact):
    """把这一轮列频道时看到的播放量写回本频道名下的候选。

    **「这一轮交回过这一条」不等于「上面那条语句写了它」**:估算条目撞上已有的精确条目时
    entry 原样留着(估算不盖精确),它带来的播放量只能从这里进去 —— 别的频道头一次列到一条
    已经核实过的视频就是这样。只有这一轮自己交回的精确条目(`exact`)跳过:它带的是刚核实的
    事实值,不拿列表的约数去盖。

    播放量是随时间变的观测值,新看到的盖旧的,不分对方是估算还是精确:候选在窗口里每天重排,
    发得离采集太近或慢热的视频靠这个数涨上来。只动 `views` 和 `views_seen_at`;发布时间、简介、
    `approximate`、`metadata_checked_at` 一个字都不碰(「估算不盖精确」管的是那几样)。已完成
    和已移除的不写:它们不再排名。`updated_at` 也不动,这不是状态变化。

    entry 在 Python 这边改完整份写回,不用 `json_set`:`refresh_metadata` 拿 Python 序列化的
    那份文本比 `entry=?`,SQLite 重排过格式的话它往后每次都是 0 行。读到写之间的保护是调用方
    已经持有的写事务,外加 `entry=?` 这道 WHERE。
    """
    seen_at = time.time()
    for video_id, views in observed.items():
        if video_id in exact:
            continue
        row = connection.execute('''SELECT entry FROM youtube_videos video
            WHERE video_id=? AND state NOT IN ('ready','excluded')
            AND EXISTS(SELECT 1 FROM youtube_video_sources owner WHERE owner.video_id=video.video_id
                AND owner.source_id=? AND owner.source_url=?)''',
            (video_id, source['id'], source['url'])).fetchone()
        if row is None:
            continue
        entry = {**json.loads(row['entry']), 'views': views, 'views_seen_at': seen_at}
        connection.execute('UPDATE youtube_videos SET entry=?,views=? WHERE video_id=? AND entry=?',
                           (json.dumps(entry, ensure_ascii=False), views, video_id, row['entry']))


def rows(source_ids=None, connection=None):
    where, arguments = '', []
    if source_ids is not None:
        if not source_ids:
            return []
        where = ' AND owner.source_id IN (' + ','.join('?' for _ in source_ids) + ')'
        arguments = list(source_ids)
    if connection is None:
        with db() as current:
            return rows(source_ids, connection=current)
    result = connection.execute('''SELECT candidate.*,owner.source_id,owner.source_url,
            owner.committed AND EXISTS(SELECT 1 FROM subscription_items link JOIN feed_items item ON item.key=link.item_key
                WHERE link.subscription_id=owner.source_id AND item.kind='youtube'
                AND item.url=json_extract(candidate.entry,'$.url')) AS committed,
            EXISTS(SELECT 1 FROM feed_item_exclusions removed WHERE removed.kind='youtube'
                AND removed.url=json_extract(candidate.entry,'$.url')) AS excluded,
            source.name AS channel,source.config,source.history_floor,owner.discovery_after,
            source.id AS owner_id
            FROM youtube_videos candidate JOIN youtube_video_sources owner ON owner.video_id=candidate.video_id
            JOIN subscriptions source ON source.id=owner.source_id
            WHERE source.enabled=1 AND source.url=owner.source_url''' + where + ' ORDER BY owner.source_id',
            arguments).fetchall()
    grouped = {}
    for item in result:
        row = dict(item)
        owner = {key: row[key] for key in ('source_id', 'source_url', 'committed', 'channel', 'config',
                                         'history_floor', 'discovery_after')}
        candidate = grouped.setdefault(row['video_id'], {**row, 'entry': json.loads(row['entry']), 'owners': []})
        candidate['owners'].append(owner)
    return list(grouped.values())


def recalibrate(video_id, entry):
    """把一条估算候选的 `entry` 换成校准过的那一份(事实日期、真实播放量)。

    判据待在语句自己的 WHERE 里:只改还标着 `approximate` 的那一条。0 行不是失败
    (别人已经校准过了)。不走 `update()`:它的白名单是无条件覆盖,`entry` 不能那样写。
    """
    payload = json.dumps(snapshot(entry), ensure_ascii=False)
    views = entry.get('views')
    with db() as connection:
        connection.execute("""UPDATE youtube_videos
            SET entry=?, views=CASE WHEN ?>=0 THEN ? ELSE views END, updated_at=?
            WHERE video_id=? AND json_extract(entry,'$.approximate') IS 1""",
            (payload, views if isinstance(views, int) else -1,
             views if isinstance(views, int) else 0, reg.now(), video_id))


def refresh_metadata(row, entry):
    """仅更新尚未被替换、未被永久移除且仍有有效归属的元数据快照。"""
    waiting, reasons = metadata_deferral()
    releasable = f"metadata_pending=1 AND last_error='' AND ({waiting})"
    with maintenance_lock(), db() as connection:
        changed = connection.execute(f'''UPDATE youtube_videos SET entry=?,views=?,updated_at=?,
            state=CASE WHEN {releasable} THEN 'candidate' ELSE state END,
            reason=CASE WHEN {releasable} THEN '' ELSE reason END,
            retry_at=CASE WHEN {releasable} THEN 0 ELSE retry_at END,
            metadata_pending=0
            WHERE video_id=? AND entry=?
            AND NOT EXISTS(SELECT 1 FROM feed_item_exclusions removed
                WHERE removed.kind='youtube' AND removed.url=json_extract(youtube_videos.entry,'$.url'))
            AND EXISTS(SELECT 1 FROM youtube_video_sources owner JOIN subscriptions source
                ON source.id=owner.source_id WHERE owner.video_id=youtube_videos.video_id
                AND source.enabled=1 AND source.url=owner.source_url)''',
            (json.dumps(snapshot(entry), ensure_ascii=False), entry['views'], reg.now(),
             *reasons, *reasons, *reasons, row['video_id'],
             json.dumps(row['entry'], ensure_ascii=False)))
        return changed.rowcount == 1


def defer_metadata(updates, attempted=False):
    """同一连接批量挂起待更新候选，保留既有失败、成品和永久移除状态。"""
    if not updates:
        return
    waiting, reasons = metadata_deferral()
    with db() as connection:
        connection.executemany(f'''UPDATE youtube_videos SET
            score_rank=CASE WHEN state IN ('ready','excluded','failed','processing') THEN score_rank ELSE 0 END,
            state=CASE WHEN state IN ('ready','excluded','failed','processing') THEN state
                WHEN ? OR metadata_pending=1 OR state='deferred' THEN 'deferred' ELSE 'candidate' END,
            reason=CASE WHEN state IN ('ready','excluded','failed','processing') OR (state='deferred' AND reason<>'')
                THEN reason ELSE ? END,
            retry_at=CASE WHEN state IN ('ready','excluded','failed','processing')
                OR (state='deferred' AND NOT ({waiting})) THEN retry_at ELSE COALESCE(?,retry_at) END,
            metadata_pending=CASE WHEN state IN ('ready','excluded') THEN metadata_pending
                WHEN ? THEN 1 ELSE metadata_pending END
            WHERE video_id=? AND NOT EXISTS(SELECT 1 FROM feed_item_exclusions removed
                WHERE removed.kind='youtube' AND removed.url=json_extract(youtube_videos.entry,'$.url'))''',
            [(attempted, reason, *reasons, retry_at, attempted, row['video_id'])
             for row, reason, retry_at in updates])


def update(video_id, **values):
    allowed = {'score', 'score_rank', 'state', 'reason',
               'attempts', 'retry_at', 'duration', 'note', 'last_error', 'validation', 'repair_pending', 'gate_code',
               'metadata_pending'}
    if not values or set(values) - allowed:
        raise ValueError('视频处理状态字段不正确')
    if values.get('state') == 'ready':
        values['metadata_pending'] = 0
    with db() as connection:
        connection.execute('UPDATE youtube_videos SET ' +
                           ','.join(key + '=?' for key in values) + ',updated_at=? WHERE video_id=?',
                           [*values.values(), reg.now(), video_id])


def failed(row, error):
    """这条视频这一轮失败了。落库那份文本一律由 `diagnosis.shown` 出,这儿不自己裁:
    它就是人在候选排名里读到的那一行(`listing` 只交 `reason`),是诊断交付链的末端。"""
    attempts = row['attempts'] + 1
    told = shown(error, 1000)
    update(row['video_id'], state='failed', attempts=attempts,
           retry_at=time.time() + min(86400, 1800 * 2 ** min(attempts - 1, 5)),
           reason=told, last_error=told)


def mark_committed(connection, source, video_id):
    connection.execute('''UPDATE youtube_video_sources SET committed=EXISTS(
        SELECT 1 FROM subscription_items link JOIN feed_items item ON item.key=link.item_key
        JOIN youtube_videos video ON item.url=json_extract(video.entry,'$.url')
        WHERE link.subscription_id=? AND item.kind='youtube' AND video.video_id=?)
        WHERE video_id=? AND source_id=? AND source_url=?''',
        (source['id'], video_id, video_id, source['id'], source['url']))


def ready(source):
    from kb.youtube.products import valid
    return [row for row in rows([source['id']]) if row['state'] == 'ready'
            and not row['committed'] and not row['excluded'] and row['source_url'] == source['url'] and valid(row)]


def shelf(row):
    """候选榜上这一条归哪一格。面板按它分组,口径只有这一份。

    不处理的判据排在名次前面:处理那一步拒掉一条只改状态和理由,名次要等下次重排才清。
    `ranked` 是排上名、还在等处理的;没排上名的分三格:已完成、不处理(过滤、判定不处理或
    用户移除)、暂未排名(候选身份还在、名次被清掉,下一轮排名时回榜)。
    """
    if row['state'] == 'ready':
        return 'ready'
    if row['state'] in ('filtered', 'excluded') or row.get('excluded'):
        return 'skipped'
    if row['score_rank']:
        return 'ranked'
    return 'waiting'


def listing(source_id=None, limit=100, settings=None):
    """排上名的一条都不截(截了,名次靠后的会从它们那天的分组里消失)。没排上名的那三格
    各留最近 `limit` 条,总数在 `shelves` 里照报。

    「最近」按时刻比,不按字符串比:库里的发布时间带着不同的偏移,字典序不等于先后。
    解析走 `ranking.stamp`(跟排名同一份),解析不出来的排最后。`settings` 给了才标
    `admitted`(`ranking.admissible`)。
    """
    from kb.youtube.ranking import admissible, stamp  # 延迟 import:ranking 顶上就 import 了本模块
    candidates = rows([source_id] if source_id is not None else None)

    def moment(row):
        published = stamp(row['entry'].get('published', ''))
        return published.timestamp() if published else float('-inf')

    counts, shelves, kept = {}, {}, {}
    for row in candidates:
        counts[row['state']] = counts.get(row['state'], 0) + 1
        group = shelf(row)
        shelves[group] = shelves.get(group, 0) + 1
        kept.setdefault(group, []).append(row)
    shown = kept.pop('ranked', [])
    for members in kept.values():
        members.sort(key=moment, reverse=True)
        shown.extend(members[:limit])
    shown.sort(key=lambda row: (row['score_rank'] or 100000, -row['score']))
    result = []
    for row in shown:
        entry, group = row['entry'], shelf(row)
        published = stamp(entry.get('published', ''))
        result.append({key: row[key] for key in ('video_id', 'source_id', 'channel', 'views',
                      'score', 'score_rank', 'state', 'reason', 'duration')}
                      | {key: entry.get(key, '') for key in ('title', 'url', 'published')}
                      # 估出来的那条要带上这面旗。`views_known`:列表那一行没给播放量时 `views`
                      # 写的是 0,面板不许把「没数据」显示成「0 次观看」。
                      | {'approximate': bool(entry.get('approximate')), 'shelf': group,
                         'views_known': not entry.get('approximate') or 'views_seen_at' in entry,
                         'published_at': published.timestamp() if published else None,
                         'admitted': bool(settings) and group == 'ranked' and admissible(row, settings)})
    return {'items': result, 'total': len(candidates), 'counts': counts, 'shelves': shelves}
