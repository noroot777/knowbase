import contextlib
import json
import time
from datetime import datetime, timedelta, timezone

from kb.collectors import Coverage
from kb.collectors.feeds import FeedCollector
from kb.feeds import registry as reg
from kb.feeds.sync import FAILURE_CAP, _claim_write, _repointed, _save_failure, _within_history
from kb.maintenance import maintenance_lock
from kb.pipeline_flow import halted
from kb.pipeline_segments import note_retry_targets
from kb.pipeline_state import _stage
from kb.youtube import (candidate_metadata, diagnosis, discovery, login, media, notes,
                        products, ranking, report, source_status, storage, sync_window, throttle)
from kb.youtube.admission import TEMPORARY, UNDATED, calibrate, gate
from kb.youtube.channels import config
from kb.youtube.faults import local_fault, record_local
from kb.youtube.settings import of


def stopped():
    """整轮停止,或者正在跑的这一类被提前结束(口径只有一份:`pipeline_flow.halted`)。"""
    return halted()


DISCOVERY_PER_SOURCE = 180.0
DISCOVERY_SPACING = 1.0
DISCOVERY_CEILING = 900.0
RANGE_DISCOVERY_CEILING = 1800.0


class _Told(RuntimeError):
    """交给主干那个共用出口之前,把展示文本按统一口径定下来(`diagnosis.shown`)。

    `_save_failure` 自己从头裁到 `FAILURE_CAP`,而列表失败的消息很容易超过它、决定性那几行会被
    裁掉。主干不认识 `diagnostic` 这个约定,所以转换放在这条适配边界上:过了 `shown` 之后文本
    不长于上限。`_save_failure` 还会读 `unavailable` / `notice`,要原样转过去。
    """

    def __init__(self, error):
        super().__init__(diagnosis.shown(error, FAILURE_CAP))
        for name in ('unavailable', 'notice'):
            if hasattr(error, name):
                setattr(self, name, getattr(error, name))


def save_failure(source, error, summary):
    """YouTube 这一侧交给主干共用出口的唯一入口:文本在这里先过 `_Told`。"""
    previous, failed = len(summary.get('notices', ())), len(summary['errors'])
    saved = _save_failure(source, _Told(error), summary)
    for notice in summary.get('notices', ())[previous:]:
        notice['source_id'] = source['id']
    caused(summary, failed, error)
    return saved


def commit_listing(source):
    with maintenance_lock(), reg.db() as connection:
        if not _claim_write(connection, source):
            return False
        changed = connection.execute("UPDATE subscriptions SET last_attempt=?,last_error='',failures=0,retry_at=0 "
                                     'WHERE id=? AND enabled=1', (reg.now(), source['id']))
    return changed.rowcount == 1


def caused(summary, previous, error):
    """给这一次新记下的失败条目配一句人话原因(`login.cause`);原文照旧留在 `reason`。"""
    if said := login.cause(error, summary.get('browser', login.DEFAULT)):
        for item in summary['errors'][previous:]:
            item['cause'] = said


def content_failure(source, error, summary, cause=None):
    """`error` 是给人看的那一份,`cause` 是分档用的那一份(缺省就是 `error` 自己)。几条视频的失败
    拼成一条时两者分开(见 `videos_failed`)。"""
    reason = diagnosis.shown(error, FAILURE_CAP)
    summary['errors'].append({'title': source['name'], 'reason': reason, 'url': source['url']})
    caused(summary, len(summary['errors']) - 1, cause or error)
    summary['failed_ids'].append(str(source['id']))
    summary['notices'].append({'source_id': source['id'], 'title': source['name'],
                               'reason': '视频处理未完成：' + reason})


def videos_failed(errors):
    """一个频道下几条视频的失败合成一条,返回(给人看的那一份, 分档用的那一份)。

    `errors` 是原始异常,一直带着上游和分档走到这儿:原文在这一刻才裁(`login.evidence`),分档按
    结构化失败归并(`login.merge`)。不许拿裁过、拼过的文本重新分类 —— 模型配额的 429 会被判成
    YouTube 限流,长诊断中段那句决定性的话也会被裁掉。
    """
    shown = RuntimeError('；'.join(login.evidence(error, 500) for error in errors))
    return shown, login.merge(RuntimeError(str(shown)), errors)


def wall(summary, source_ids, error):
    """把这次失败的分档记在账上。分类只在拿着异常对象的这一刻做一次(`login.coded`),
    不许事后拿裁过的文本重新 `classify`。
    """
    code = login.coded(error)
    if code in login.AUTH_CODES:
        known = summary.setdefault('walls', {}).setdefault(code, [])
        known.extend(str(source_id) for source_id in source_ids)


def caution(summary, source_ids, ledger, conclusion=''):
    """这一段里工具报过的那些话:记在账上,由收尾归并成一句话。

    - 只认 YouTube 那个上游说的(`diagnosis.witnessed`),本机工具的输出和登录态无关。
    - 不是失败:取到的条目照旧收下,只是并列说一句这一轮可能没带上登录态
      (口径同 `login.CAUTIONS`)。
    - 按分档归并、不逐条堆原文;认不出的档不说(见 `login.cautioned`)。
    """
    # 和这一步结论冲突的那一档不说,口径与「检查登录态」同一份(`login.beside`)。
    for noise in diagnosis.witnessed(ledger):
        code = login.beside(conclusion, noise)
        if code in login.CAUTIONS:
            known = summary.setdefault('cautions', {}).setdefault(code, [])
            known.extend(str(source_id) for source_id in source_ids)
    # 这一步实际用的是哪一份 cookie 库也从同一本账上读(`login.arguments` 记的那条道)。
    # 不过 `classify`:那条道上记的是我们自己这一侧的准备结果,不是 YouTube 说的话。
    if diagnosis.witnessed(ledger, diagnosis.COOKIES):
        known = summary.setdefault('cautions', {}).setdefault(login.UNPINNED, [])
        known.extend(str(source_id) for source_id in source_ids)


@contextlib.contextmanager
def heeded(summary, source_ids):
    """这一步开一本诊断账,不管它最后成没成,账上有的都要交(`finally`)。

    「这条诊断有没有发生」不能由「后面那个产物成没成」推断:记账在 `media.run` 的完成边界
    (`diagnosis.record`),这儿只负责开账和交账。
    """
    with diagnosis.heard() as ledger:
        conclusion = ''
        try:
            yield ledger
        except Exception as error:
            conclusion = login.coded(error)
            raise
        finally:
            caution(summary, source_ids, ledger, conclusion)


def discovery_budget(count, per_source=None, ceiling=None):
    """这一轮发现的总额度。歇的那几拍要算进去(否则每轮固定有最后几个频道被拦进 `skipped`),
    至少留够一个频道的额度;显式补抓使用独立上限。
    """
    per_source = DISCOVERY_PER_SOURCE if per_source is None else per_source
    budget = max(per_source, count * (per_source + DISCOVERY_SPACING))
    return min(DISCOVERY_CEILING if ceiling is None else ceiling, budget)


def process(rows, settings, scope, summary, deadline):
    """排名之后那一段:逐条探元数据、取字幕、出中文成品。

    要在一轮里调它(`throttle.opened`,`collect` 已经开好):限流熔断是本轮共享的账,
    轮外调用没有熔断。
    """
    policy = of(settings)
    now = datetime.now(timezone.utc)
    floor = now - timedelta(days=policy['window_days'])
    ready, why = notes.available()
    chosen = ranking.select(rows, policy, scope.force)
    failures = {}
    spent = 0
    attempts = 0
    for position, row in enumerate(chosen):
        affected = row.get('eligible_sources', [row['source_id']])
        if any(str(source_id) in summary.get('local_ids', []) for source_id in affected):
            continue
        if storage.permanently_excluded(row):
            continue
        if summary['stopped'] or stopped() or time.monotonic() >= deadline:
            summary['stopped'] |= stopped()
            summary['message'] = report.budget_spent(summary['stopped'], policy['run_seconds'])
            for pending in chosen[position:]:
                storage.update(pending['video_id'], state='deferred',
                               reason='视频处理已停止或时间预算用尽，未完成的内容留待下轮')
            break
        if notice := throttle.notice():
            # 这一轮已经有上游说了「请求过多」就不再探下一条。判据是本轮共享的熔断账
            # (`throttle`),不是某个 except 看到了什么(发现阶段撞上的那一次不经过这里)。
            # 剩下的一律 `deferred`:它们没毛病,只是没轮到。
            summary['message'] = notice
            for pending in chosen[position:]:
                storage.update(pending['video_id'], state='deferred', reason=notice)
            break
        # 一轮做多少只由准入名次(`rank_limit`)和处理时间(`deadline`)决定(见 `settings.RETIRED`)。
        if not ready:
            storage.update(row['video_id'], state='deferred', reason=why)
            continue
        try:
            # 取成功时工具报的那一句也要收上来(见 `caution`)。一步一本账、出了这一步就交账:
            # 一本账跨两步的话同一条警告会被后面那一步再记一遍。
            with heeded(summary, row.get('eligible_sources', [row['source_id']])):
                metadata = row.get('_metadata') or media.probe(
                    row, settings, deadline, stopped, scope.force or row['gate_code'] in TEMPORARY)
            decision = gate(metadata, policy, row)
            # 估算日期那一档的时长不在这里判:此刻的合格归属是按估算日期算的,事实日期可能
            # 换掉它。时长交给下面校准之后的逐归属重判。
            if decision and decision.code == 'duration_budget' and row['entry'].get('approximate'):
                decision = None
            if decision:
                # 超长那一档把时长记下来:下一轮排名据此直接判掉它(`ranking.rejection`),
                # 不再每轮占一个名额、再探一次。
                measured = {'duration': float(metadata['duration'])} if decision.code == 'duration_budget' else {}
                storage.update(row['video_id'], state=decision.state, reason=decision.reason,
                               gate_code=decision.code, retry_at=time.time() + decision.retry_seconds, **measured)
                continue
            # ── 事实日期一到手就闭环:换掉估算值,再用同一个 `rejection` 重判资格 ──
            # 排名时判的日期范围、历史下界、未来时间都是估算值,这一轮不许只判窗口。
            # `fallback=False` 挡不住这一类:库里上一轮留下的估算候选照旧会被挑中。
            if row['entry'].get('approximate'):
                calibrated = calibrate(row, metadata)
                if calibrated is None:
                    storage.update(row['video_id'], state=UNDATED.state, reason=UNDATED.reason,
                                   gate_code=UNDATED.code, retry_at=time.time() + UNDATED.retry_seconds)
                    continue
                storage.recalibrate(row['video_id'], calibrated)
                # 重判要对每个归属都来一次,走 `ranking.qualify` 那一份口径(只判代表归属会让
                # 新订阅的历史下界把这条视频对老订阅也判死)。探到的时长一起带进重判:
                # 逐归属判过之后,留下来的每个归属都放得下它。
                calibrated_row = {**row, 'entry': calibrated, 'duration': float(metadata['duration'])}
                representative, reasons, unknown = ranking.qualify(calibrated_row, policy, scope, now, floor)
                if representative is None:
                    # 日期这类判据是「这一轮不要」,不是「永久不要」:写 `filtered` 而不是
                    # `excluded`,下一轮 `score()` 拿事实日期重新判;永久排除只由用户的移除
                    # 动作产生。校准之后拒绝一律判得准、`unknown` 必然为空,两个都取只是不留
                    # IndexError 的口子。
                    storage.update(row['video_id'], state='filtered', gate_code='window',
                                   reason=(reasons or unknown)[0], score_rank=0,
                                   duration=calibrated_row['duration'])
                    continue
                row = representative
            duration = float(metadata['duration'])
            storage.update(row['video_id'], duration=duration)
            if storage.permanently_excluded(row):
                continue
            spent += duration
            attempts += 1
            storage.update(row['video_id'], state='processing', gate_code='', reason='正在读取字幕或音频，随后翻译为中文')
            _stage('crawl', 'running', f"YouTube · 处理 {attempts}/{len(chosen)} · {row['entry']['title']}")
            # 字幕和音频才真正用得上登录态,这两步报的警告也要收上来(见 `caution`)。
            with heeded(summary, row.get('eligible_sources', [row['source_id']])):
                transcript = media.obtain(row, metadata, settings, deadline, stopped)
            if storage.permanently_excluded(row):
                continue
            entry = notes.build(row, transcript, deadline, stopped)
            storage.update(row['video_id'], state='ready', note=json.dumps(entry, ensure_ascii=False),
                           validation=products.certify(row, metadata, transcript, entry), repair_pending=0,
                           reason='中文内容笔记已完成', retry_at=0, last_error='')
            summary['processed'] += 1
        except media.Interrupted as error:
            for pending in chosen[position:]:
                storage.update(pending['video_id'], state='deferred', reason=str(error))
            summary['stopped'] |= stopped()
            summary['message'] = report.budget_spent(summary['stopped'], policy['run_seconds'])
            break
        except throttle.NotAttempted as error:
            # 「这一次没发出去」不是这条视频的失败:不记 attempts、不推退避、不进「重试失败项」。
            # 当前这条连同剩下的一律 `deferred`。
            notice = throttle.notice(getattr(error, 'origin', None)) or str(error)
            summary['message'] = notice
            for deferred in chosen[position:]:
                storage.update(deferred['video_id'], state='deferred', reason=notice)
            break
        except Exception as error:
            if local_fault(error):
                record_local(summary, error, affected)
                continue
            storage.failed(row, error)
            affected = row.get('eligible_sources', [row['source_id']])
            wall(summary, affected, error)
            # 刚接住的这一条是限流的话先记进本轮(`throttle.caught` 是冗余带,正路在请求入口)。
            # 收手只有循环头那一个判据,不在两处各写一遍。
            throttle.caught(error)
            for source_id in affected:
                # 展示用的那一份两头都留(`login.evidence`),别从一头裁。
                failures.setdefault(source_id, []).append(error)
    # 撞在最后一条候选上时循环头没有下一次,那句话在这儿补上。
    if not summary['message']:
        summary['message'] = throttle.notice()
    if not ready and chosen:
        # 这句话不许盖掉已经写下的那条:「这一轮为什么停的」要先说,两件事并列、按因果排序。
        report.say(summary, '入选视频待配置翻译和内容笔记模型：' + why)
        summary['unconfigured'] = len({row['source_id'] for row in chosen})
    summary['admitted'] = attempts
    summary['video_minutes'] = round(spent / 60, 1)
    return failures


def commit_notes(source, completed, summary, pending_failure=False, ranged=False, record_success=True):
    with maintenance_lock():
        entries = [json.loads(row['note']) for row in completed]
        if not ranged:
            entries = _within_history(source, entries)
        with reg.db() as connection:
            if not _claim_write(connection, source):
                return False
            current = connection.execute('SELECT enabled FROM subscriptions WHERE id=?', (source['id'],)).fetchone()
            if not current or not current['enabled']:
                return False
            urls = {entry['url'] for entry in entries}
            for row in completed:
                linked = connection.execute('SELECT 1 FROM subscription_items WHERE subscription_id=? AND item_key=?',
                    (source['id'], reg.item_key('youtube', row['entry']['url']))).fetchone()
                if row['entry']['url'] in urls or linked:
                    summary['added'] += products.publish(connection, source, row)
                    storage.mark_committed(connection, source, row['video_id'])
            summary['stopped'] = summary.get('stopped', False) or stopped()
            pending_failure |= summary['stopped']
            videos = storage.rows([source['id']], connection=connection) if pending_failure else ()
            note, notice = source_status.fields(source, summary, pending_failure, videos)
            if pending_failure or not record_success:
                connection.execute('UPDATE subscriptions SET last_attempt=?,last_note=?,last_notice=?,note_at=? '
                                   'WHERE id=?', (reg.now(), note, notice, reg.moment(), source['id']))
            else:
                connection.execute('''UPDATE subscriptions SET last_attempt=?,last_success=?,last_error='',
                    failures=0,retry_at=0,last_note=?,last_notice=?,note_at=? WHERE id=?''',
                                   (reg.now(), reg.now(), note, notice, reg.moment(), source['id']))
    return True


def commit_successes(sources, summary):
    """成功覆盖集中落在同一事务；收尾中断时不清除任何频道的错误账。"""
    summary['stopped'] |= stopped()
    if not sources:
        return
    completed = []
    with maintenance_lock(), reg.db() as connection:
        connection.execute('BEGIN IMMEDIATE')
        summary['stopped'] |= stopped()
        if not summary['stopped']:
            for source in sources:
                current = connection.execute('SELECT enabled FROM subscriptions WHERE id=?',
                                             (source['id'],)).fetchone()
                if _repointed(connection, source) or not current or not current['enabled']:
                    summary['repointed'] += 1
                    continue
                note, notice = source_status.fields(source, summary)
                connection.execute('''UPDATE subscriptions SET last_success=?,last_error='',
                    failures=0,retry_at=0,last_note=?,last_notice=?,note_at=? WHERE id=?''',
                                   (reg.now(), note, notice, reg.moment(), source['id']))
                completed.append(str(source['id']))
            summary['stopped'] |= stopped()
        if summary['stopped']:
            connection.rollback()
            summary['deferred'] += len(sources)
    if not summary['stopped']:
        summary['succeeded_ids'].extend(completed)


def collect(scope):
    """一轮 YouTube 同步。熔断账的生命周期就是这一轮(见 `throttle` 的模块说明)。"""
    with throttle.opened():
        return _round(scope)


def _round(scope):
    started = reg.now()
    sources = [source for source in reg.subscriptions('youtube')
               if source['enabled'] and reg.in_scope(source, scope.targets)]
    settings = reg.get_settings('youtube')
    summary = {'sources': len(sources), 'checked': 0, 'added': 0, 'deferred': 0,
               'unconfigured': 0, 'skipped': 0, 'message': '', 'skip_reasons': [],
               'errors': [], 'partial': [], 'notices': [], 'repointed': 0, 'cautions': {},
               'stopped': False, 'failed_ids': [], 'succeeded_ids': [],
               'discovered': 0, 'ranked': 0, 'processed': 0, 'walls': {},
               'initial_fetch_at': {},
               'browser': of(settings)['cookies_browser']}
    pending = []
    for source in sources:
        if source['retry_at'] > time.time() and not scope.force:
            summary['deferred'] += 1
        elif not config(source).get('ranking_enabled', True):
            summary['skipped'] += 1
        else:
            pending.append(source)
    pending.sort(key=lambda source: (source['last_attempt'], source['id']))
    # 登录态不就绪就不开跑(否则每个频道各撞一次同样的墙)。不写 last_error、不推退避:
    # 缺的是本机配置,配好之后该立刻能跑。
    gateway = login.readiness(settings)
    if not gateway['ready'] and pending:
        summary['message'] = gateway['message']
        summary['unconfigured'] = len(pending)
        _stage('crawl', 'error', gateway['message'])
        with reg.db() as connection:
            connection.execute('INSERT INTO feed_runs(kind,started_at,finished_at,summary) VALUES(?,?,?,?)',
                               ('youtube', started, reg.now(), json.dumps(summary, ensure_ascii=False)))
        return summary
    succeeded, incomplete = [], set()
    per_source = 90.0 if scope.ranged else DISCOVERY_PER_SOURCE
    discovery_started = time.monotonic()
    ceiling = RANGE_DISCOVERY_CEILING if scope.ranged else None
    discovery_deadline = discovery_started + discovery_budget(len(pending), per_source, ceiling)
    while pending and not stopped():
        # 第一个频道无条件放行:「剩下的时间够不够再查一个」这道闸只能拦后续的,
        # 否则额度刚好时一轮一个频道都查不了。
        if summary['checked'] and time.monotonic() + DISCOVERY_SPACING + per_source > discovery_deadline:
            break
        if summary['checked']:
            # 歇在下一个频道之前,不是查完就歇(最后一个频道后面那一拍纯属白等)。
            # 歇完再看一眼停止请求。
            time.sleep(DISCOVERY_SPACING)
            if stopped():
                break
            if time.monotonic() + per_source > discovery_deadline:
                break
        source, pending = pending[0], pending[1:]
        # 显式日期范围那一轮只禁估算那条路(见 `discovery.fetch`)。
        # 每个频道一份自己的 `notes`:共写一份就说不出是哪个频道没列完。
        told = []
        try:
            with heeded(summary, [source['id']]):
                source = sync_window.prepare(source, scope, when=ranking.stamp(started), settings=settings)
                if not scope.ranged and not source.get('discovery_after'):
                    # 普通一轮里 `prepare` 不给窗口起点只有一种原因:订阅在开查之前已经被
                    # 改走、停用或删掉了。列了也会在 `commit_listing` 那儿整份作废,不发请求。
                    summary['repointed'] += 1
                    continue
                if source.get('initial_fetch_at'):
                    summary['initial_fetch_at'][str(source['id'])] = source['initial_fetch_at']
                entries = discovery.fetch(source, settings, per_source, not scope.ranged, told)
            if not commit_listing(source):
                summary['repointed'] += 1
                continue
            storage.discover(source, entries)
            if unavailable := source.get('discovery_unavailable'):
                notice = f'{len(unavailable)} 条视频无法读取'
                if entries:
                    notice += '，已返回的其他条目继续处理'
                summary['notices'].append({'source_id': source['id'], 'title': source['name'], 'reason': notice,
                                          'count': len(unavailable), 'items': unavailable})
            summary['discovered'] += len(entries)
            succeeded.append(source)
            if told:
                incomplete.add(source['id'])
            # 「没列完」不是失败,但也不许静默(口径同 `feeds.sync` 的 `partial`):列到的照旧
            # 入库,记成 error 会显示「连接失败」并让这条订阅进退避。
            for note in told:
                summary['partial'].append({'source_id': source['id'], 'title': source['name'], 'reason': note})
        except throttle.NotAttempted:
            # 口径同处理阶段那一道:这个频道一次请求都没发出去,不记失败、不推退避。
            # 退回 `pending`,由收尾那句「还有 N 个频道未轮到」收口。
            pending = [source, *pending]
            break
        except Exception as error:
            if local_fault(error):
                record_local(summary, error, [source['id']])
                summary['deferred'] += 1
            else:
                wall(summary, [source['id']], error)
                save_failure(source, error, summary)
                throttle.caught(error)
        summary['checked'] += 1
        _stage('crawl', 'running', f"YouTube · 频道列表 {summary['checked']}/{len(sources)} 个频道")
        # 撞上 429 就当场收手这一轮:限的是出口不是这个频道。判据是本轮的熔断账,不是这个
        # `except` 看到了什么(限流也可能出现在成功分支上)。没轮到的那些一个字都不写,
        # 照旧进 `skipped`;撞上的那一个照常记失败和退避。
        if throttle.tripped(throttle.YOUTUBE):
            break
    summary['skipped'] += len(pending)
    discovery_seconds = time.monotonic() - discovery_started
    metadata_started = time.monotonic()
    processing_started = None
    prepared, failures, waiting_metadata = {'unfinished_ids': set()}, {}, set()
    summary['metadata'] = {'reused': 0, 'refreshed': 0, 'pending': 0, 'failed': 0,
                           'ttl_seconds': candidate_metadata.TTL_SECONDS}
    try:
        rows = storage.rows([source['id'] for source in succeeded])
        _stage('crawl', 'running', f"YouTube · 频道列表完成 {summary['checked']}/{len(sources)}，增量更新元数据")
        prepared = candidate_metadata.refresh(
            rows, settings, scope, metadata_started + candidate_metadata.RUN_SECONDS, stopped,
            observe=lambda row: heeded(summary, [owner['source_id'] for owner in row['owners']]),
            progress=lambda done, total: _stage('crawl', 'running', f'YouTube · 元数据更新 {done}/{total}'))
        summary['metadata'] = prepared['stats']
        summary['stopped'] |= prepared['stopped']
        for row, error in prepared.get('local_errors', []):
            record_local(summary, error, [owner['source_id'] for owner in row['owners']])
        for source_id, errors in prepared['source_errors'].items():
            for error in errors:
                wall(summary, [source_id], error)
                failures.setdefault(source_id, []).append(error)
        ranked = ranking.score(prepared['rows'], of(settings), scope)
        summary['ranked'] = len(ranked)
        processing_started = time.monotonic()
        selected_ids = {row['video_id'] for row in ranking.select(ranked, of(settings), scope.force)}
        waiting_metadata = prepared['not_reached_ids'] - selected_ids
        for source_id, reasons in process(ranked, settings, scope, summary,
                                          processing_started + of(settings)['run_seconds']).items():
            failures.setdefault(source_id, []).extend(reasons)
        # 处理完再看:第一次探到超长的那几条是在 `process` 里才记下时长的。
        lengthy = {}
        for row in ranking.over_length(storage.rows([source['id'] for source in succeeded]), of(settings), scope):
            for source_id in row['eligible_sources']:
                lengthy.setdefault(source_id, []).append(row)
        for source in succeeded:
            if source['id'] in lengthy:
                summary['notices'].append({'source_id': source['id'], 'title': source['name'],
                                           'reason': source_status.over_length(
                                               lengthy[source['id']], lengthy[source['id']][0]['limits'][source['id']])})
    except Exception as error:
        if not local_fault(error):
            raise
        record_local(summary, error, [source['id'] for source in succeeded])
    if processing_started is None:
        processing_started = time.monotonic()
    summary['timings'] = {'discovery_seconds': round(discovery_seconds, 2),
                          'metadata_seconds': round(processing_started - metadata_started, 2)}
    summary['timings']['processing_seconds'] = round(time.monotonic() - processing_started, 2)
    summary['stopped'] |= stopped()
    for notice in summary['notices']:
        report.say(summary, f"{notice['title']}：{notice['reason']}")
    # 「取到了,但…」和「卡住了」分开说(口径见 `caution`)。这句话不许自称「取到了内容」:
    # 同一条警告在失败路上也要说,只说得住「请求发出去了」。
    # 同一个频道的同一档不说两遍:已经成了这个频道的失败结论(`walls`)的不再并列说;
    # `summary['cautions']` 里那份事实照旧留着。
    for code, ids in summary.get('cautions', {}).items():
        # 变量名别叫 `pending`:外面那个「还没轮到的频道」正叫这个名字。
        unsaid = {str(source_id) for source_id in ids} - set(summary.get('walls', {}).get(code, []))
        if not unsaid:
            continue
        report.say(summary, f"{report.channels(sources, unsaid)}这一轮发出过请求，" +
                   login.cautioned(code, gateway['browser']))
    completed_sources = []
    for source in succeeded:
        try:
            rows = storage.rows([source['id']])
            if source['id'] in failures:
                shown, cause = videos_failed(failures[source['id']])
                content_failure(source, shown, summary, cause)
            outstanding = (summary['stopped'] or source['id'] in incomplete or source['id'] in failures or
                       str(source['id']) in summary.get('local_ids', []) or
                       any(not row['excluded'] and
                           (row['last_error'] or row['state'] in ('failed', 'processing') or
                            row['state'] not in ('ready', 'excluded', 'filtered') and
                            (row.get('metadata_pending') or row['video_id'] in prepared['unfinished_ids'] or
                             row['state'] == 'deferred' and row['video_id'] not in waiting_metadata))
                           for row in rows))
            completed = storage.ready(source)
            if scope.ranged:
                completed = [row for row in completed if scope.since <= row['entry']['published'][:10] <= scope.until]
            if not commit_notes(source, completed, summary, outstanding, scope.ranged, record_success=False):
                summary['repointed'] += 1
                continue
            if outstanding or summary['stopped']:
                summary['deferred'] += 1
            else:
                completed_sources.append(source)
        except Exception as error:
            if local_fault(error):
                record_local(summary, error, [source['id']])
                summary['deferred'] += 1
            else:
                wall(summary, [source['id']], error)
                content_failure(source, error, summary)
                throttle.caught(error)
    try:
        commit_successes(completed_sources, summary)
    except Exception as error:
        record_local(summary, error, [source['id'] for source in completed_sources], phase='保存成功结果')
        summary['deferred'] += len(completed_sources)
    # 同一个原因归并成一句带频道数的话,逐条明细照旧留在 errors 里。
    # 按真正出现的那一档说话:机器人验证、cookie 读不出来、登录失效的下一步完全不同。
    for code, ids in summary.get('walls', {}).items():
        report.say(summary, f"{len(set(ids))} 个频道卡在同一处：" + login.describe(code, gateway['browser']))
    if summary['partial']:
        report.say(summary, f"{len(summary['partial'])} 个频道没列完（{summary['partial'][0]['reason']}）")
    if pending:
        # 按熔断账判,不按 `walls` 判:限流不一定有异常落进 `walls`。
        report.say(summary, ('撞上 429 后这一轮提前收手，' if throttle.tripped(throttle.YOUTUBE) else '') +
                   f'还有 {len(pending)} 个频道未轮到，留待下轮轻量检查')
    with reg.db() as connection:
        connection.execute('INSERT INTO feed_runs(kind,started_at,finished_at,summary) VALUES(?,?,?,?)',
                           ('youtube', started, reg.now(), json.dumps(summary, ensure_ascii=False)))
        connection.execute("DELETE FROM feed_runs WHERE kind='youtube' AND id NOT IN "
                           "(SELECT id FROM feed_runs WHERE kind='youtube' ORDER BY id DESC LIMIT 30)")
    note_retry_targets('youtube', summary['failed_ids'], reg.now())
    message = report.progress(summary, len(sources))
    _stage('crawl', 'stopped' if summary['stopped'] else 'error' if summary['errors'] or summary.get('local_error') else 'ok',
           message, failures=summary['errors'])
    return summary


class YouTubeCollector(FeedCollector):
    def __init__(self, name):
        super().__init__(name)
        self.range_hint = '按视频发布时间筛选，仅检查频道当前 feed 提供的视频；不保证补齐完整历史。'

    def fetch(self, scope):
        summary = collect(scope)
        whole = not scope.targets and not any(summary[key] for key in
                    ('failed_ids', 'deferred', 'unconfigured', 'skipped', 'repointed', 'stopped'))
        return Coverage(targets=tuple(summary['succeeded_ids']), whole=whole)
