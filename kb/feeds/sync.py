"""Incremental fetch and atomic Markdown export for all feed-backed source types."""
from __future__ import annotations

import json
import os as os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import yaml

from kb import config
from kb.feeds import registry as reg
from kb.maintenance import maintenance_lock
from kb.feeds import digest as digest, x_channels as x_channels
from kb.feeds import fulltext, source_failure, translate, x_intake_commit, x_intake_store
from kb.feeds.sync_select import pick_sources
# 交付层那道搁置闸门(`_export` 里那一句)。判据只有 `shelf` 那一份。
from kb.intake_diag import shelf
from kb.feeds.exported import item_body_md
from kb.feeds.exclusion import failure
# `export_meta` 的名字在这里再导出(别处按 `sync._kept_meta` 引用)。
from kb.feeds.export_commit import Delivery
from kb.feeds.export_meta import _kept_meta, _new_failures, _OWNED_META  # noqa: F401
from kb.feeds.history import _within_history
from kb.feeds.paths import export_path
# `prefetch` 的名字在这里再导出(别处按 `sync._prefetch_x` 这些名字引用)。两份预算常量只是
# 别名:改预算要改 `prefetch` 那一份。
from kb.feeds.prefetch import (DIGEST_SECONDS, X_LOCAL_SECONDS,  # noqa: F401
                               _prefetch_digest, _prefetch_x)
# `retry_targets` 的名字在这里再导出(别处按 `sync.still_failing` / `sync._succeeded_today` 引用)。
from kb.feeds.retry_targets import (TZ, _succeeded_today,  # noqa: F401
                                    still_failing)
from kb.feeds.fetching import CollectionBudgetExceeded, SOURCE_SECONDS, fetch_source
from kb.pipeline_flow import halted
from kb.pipeline_segments import note_retry_targets
from kb.source_types import SOURCE_TYPES
from kb.pipeline_state import _state, _stage


FETCH_WORKERS = 4
COLLECT_SECONDS = 90
BUDGET_MESSAGE = '本轮采集时间预算不足，剩余订阅留待下次同步'


def _fetch_with_budget(source, settings, scope, collect_deadline):
    # Check again in the worker: submission/scheduling can use up the margin.
    # Each admitted source gets its own full allowance, never a clipped tail.
    deadline = time.monotonic() + SOURCE_SECONDS
    if deadline > collect_deadline:
        raise CollectionBudgetExceeded
    entries, validators = fetch_source(source, settings, unconditional=scope.ranged,
                                       deadline=deadline, collect_deadline=collect_deadline)
    from kb.feeds.markdown_source import enrich
    return enrich(source, entries, deadline=deadline, collect_deadline=collect_deadline), validators


def _note_skip(summary, why: str) -> None:
    """记一条「这一轮有订阅被跳过」的理由。三个写入口都过这里。

    理由不许互相覆盖:`skipped` 是各种原因之和,那句解释也得是(否则面板给出的解释由线程池
    的完成顺序决定)。按出现顺序去重。
    """
    if why not in summary['skip_reasons']:
        summary['skip_reasons'].append(why)
    summary['message'] = '；'.join(summary['skip_reasons'])


def _repointed(c, source) -> bool:
    """手里这份结果还属于这条订阅吗? —— 存盘那个事务里现读一次身份再答。

    订阅快照是发请求之前读的,中间用户可能把这条订阅改指到另一个账号 / feed
    (`registry.save_subscription` 的 `reset`)。那之后按 `source['id']` 写回去,旧账号的条目、
    etag 和水位都会记到新账号头上 —— 水位那一条让新账号更早的推文任何一轮增量都选不到。

    判据必须和这次写入同生共死:调用方得先拿到写锁(见 `_claim_write`)。API 入口那道
    `intake_api.guard` 只是早一道,不是互斥。

    订阅行已经被删掉时同样返回 True:那一轮的结果不该把条目归属重新插回去。
    """
    row = c.execute('SELECT url, feed_url FROM subscriptions WHERE id=?',
                    (source['id'],)).fetchone()
    if not row:
        return True
    return (row['url'], row['feed_url']) != (source.get('url'), source.get('feed_url'))


def _claim_write(c, source) -> bool:
    """先拿写锁、再认身份,返回「这一轮的结果还写不写得进去」。

    顺序不能反:`reg.db()` 交出来的连接不在事务里,而 legacy `isolation_level` 下 SELECT
    不开事务、不持锁 —— 先认身份再写,另一个连接的订阅修改照样插得进检查和写入之间。
    `BEGIN IMMEDIATE` 当场拿到写锁之后,订阅修改要么赶在取锁之前提交(被 `_repointed`
    看见,整轮作废),要么等我们提交之后才落下(`reset` 把刚写的东西一并清掉),两种末态
    都对。

    也不能写成「先 SELECT 再升级成写事务」:WAL 下拿不到快照报的是 `SQLITE_BUSY_SNAPSHOT`,
    `busy_timeout` 管不着它。大V观点那一路的连接(`x_intake_store.save_db`)交出来时已经
    `BEGIN IMMEDIATE` 过了。
    """
    if not c.in_transaction:
        c.execute('BEGIN IMMEDIATE')
    return not _repointed(c, source)


def _save_result(source, result, scope):
    entries, validators = result
    validators['x_save_started'] = time.monotonic()
    if scope.ranged:
        entries = [e for e in entries if e['published'] and scope.since <= e['published'][:10] <= scope.until]
        # A ranged import must not cache away entries outside the selected dates.
        # 重建这一份也顺手丢掉 `config_patch`(登录态通道的水位):区间补抓读的是用户点名的
        # 那段日期,不能拿它当增量进度。
        validators = {k: source[k] for k in ('etag', 'modified', 'resolved_url')}
    x_intake_commit.check_budget(validators)
    # 大V观点那一路也排队等锁,但受停止和整轮截止约束(`x_intake_store.save_lock` / `save_db`):
    # 各来源同时跑时锁被占是常态,零等待会让这一轮的成品挪到下一轮。
    x_intake = validators.get('x_intake')
    with (x_intake_store.save_lock(validators, halted) if x_intake else maintenance_lock()):
        if not scope.ranged and not validators.get('x_intake'):
            entries = _within_history(source, entries)
        # 条目、水位、成功时间戳一个事务:分开的话 `put_items` 失败那一轮水位已经推进,
        # 这批推文从此任何一轮增量都选不到(见 `x_channels.watermark_patch`)。
        with (x_intake_store.save_db(validators, halted) if x_intake else reg.db()) as c:
            if not _claim_write(c, source):
                # 这条订阅在采集期间被改指了:一个字都不写(条目、水位、成功时间戳),
                # 这一轮作废,下一轮按新身份重新抓。
                return None
            if validators.get('x_intake') and not x_intake_commit.store.current(c, source):
                return None
            entries = x_intake_commit.filtered(c, source, entries, validators)
            added = reg.put_items(source, entries, conn=c)
            if not validators.get('x_failure'):
                reg.merge_config(source['id'], validators.get('config_patch') or {}, conn=c)
            partial = x_intake_commit.partial(c, source, entries, validators)
            if failure := validators.get('x_failure'):
                source_failure.write(c, source, failure, now=time.time())
            if partial:
                return added
            stamp = reg.now()
            c.execute('''UPDATE subscriptions SET last_attempt=?,last_success=?,last_error='',
                failures=0,retry_at=0,etag=?,modified=?,resolved_url=?,last_note=?,last_notice=?,
                note_at=? WHERE id=?''',
                (stamp,stamp,validators['etag'],validators['modified'],
                 validators['resolved_url'],
                 # 区间补抓不改日常增量的任何状态,这条提示也算。
                 source.get('last_note','') if scope.ranged else validators.get('note',''),
                 source.get('last_notice','') if scope.ranged else validators.get('notice',''),
                 source.get('note_at','') if scope.ranged else reg.moment(),
                 source['id']))
    return added


FAILURE_CAP = source_failure.CAP


def _save_failure(source, error, summary) -> bool:
    """失败也要先拿写锁再认身份(见 `_claim_write`),返回这一笔记没记上。

    否则被改指之后,旧账号那次失败会把一条没被访问过的新订阅推进退避。
    """
    with reg.db() as c:
        if not _claim_write(c, source):
            return False
        source_failure.write(c, source, error, now=time.time())
    source_failure.note(summary, source, error)
    return True


def collect(kind, scope):
    started = reg.now()
    # 不可轮询的来源在这一步空转(手动收录:内容在收录那一刻已经入库,见 `kb/feeds/grab.py`),
    # 它照旧参与后面的 export/index/extract。必须在这儿拦,不能靠"它没有启用的订阅":
    # 收件桶是启用着的,放过去会拿桶的地址发一次 HTTP,而 `ADAPTERS` 里没有这个适配器。
    if not SOURCE_TYPES[kind].pollable:
        _stage('crawl', 'ok', f'{reg.KINDS[kind]} · 没有要轮询的来源'
                              f'（内容在收录那一刻已经抓好）')
        return {'sources': 0, 'checked': 0, 'added': 0, 'deferred': 0,
                'unconfigured': 0, 'skipped': 0, 'message': '', 'skip_reasons': [],
                'errors': [], 'partial': [], 'notices': [], 'repointed': 0,
                'stopped': False, 'stale': 0, 'failed_ids': [], 'succeeded_ids': []}
    settings = reg.get_settings(kind)
    # 选谁、以及「确认过的那份描述还对得上吗」只有一份口径(`pick_sources`):对不上的那几条
    # 作废、不进名单 —— 既不算检查过,也不会去结清谁的旧失败。
    sources, stale_names = pick_sources(kind, scope, settings)
    summary = {'sources': len(sources), 'checked': 0, 'added': 0, 'deferred': 0,
               'unconfigured': 0, 'skipped': 0, 'message': '', 'skip_reasons': [],
               'errors': [], 'partial': [], 'notices': [], 'repointed': 0,
               'stopped': False,
               'stale': len(stale_names),
               'failed_ids': [],
               'succeeded_ids': []}
    pending, unconfigured_why = [], ''
    for source in sources:
        if problem := reg.configuration_error(source, settings):
            summary['unconfigured'] += 1
            # 理由按当前通道走,所以收尾那行提示也从这里取,不写死某一档的前提。
            unconfigured_why = unconfigured_why or problem.removeprefix('待配置：')
        elif source['retry_at'] > time.time() and not scope.force:
            summary['deferred'] += 1
        else:
            pending.append(source)
    # Budget-limited runs continue with never/least recently attempted sources.
    pending.sort(key=lambda s: (s['last_attempt'], s['id']))
    _prefetch_x(kind, pending, settings, scope)
    _prefetch_digest(kind, pending, settings, scope)
    # HTTP 那一侧的预算要在预取之后才开始算:预取可能跑十几分钟(见 X_LOCAL_SECONDS),
    # 算在前面的话每条订阅都已经超了预算,整轮一条也取不走。
    deadline = time.monotonic() + COLLECT_SECONDS
    # Fetches alone run concurrently; persistence and pipeline state have one writer.
    # Submit only one bounded batch so failures/stop never leave a 51-job backlog.
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS, thread_name_prefix='feed') as pool:
        while pending:
            if halted():
                summary['stopped'] = True
                break
            if deadline - time.monotonic() < SOURCE_SECONDS:
                summary['skipped'] += len(pending)
                _note_skip(summary, BUDGET_MESSAGE)
                break
            batch, pending = pending[:FETCH_WORKERS], pending[FETCH_WORKERS:]
            if not batch:
                break
            _stage('crawl', 'running', f"{reg.KINDS[kind]} · 正在读取 {len(batch)} 个来源（已检查 {summary['checked']}/{len(sources)}）")
            futures = {pool.submit(_fetch_with_budget, s, settings, scope, deadline): s for s in batch}
            for future in as_completed(futures):
                source = futures[future]
                try:
                    result = future.result()
                    saved = _save_result(source, result, scope)
                    if saved is None:
                        # 采集期间被改指(见 `_repointed`):这一份结果作废,既不算新增也不
                        # 算检查过 —— 说"检查过"等于替新账号宣布它同步过了。
                        summary['repointed'] += 1
                        continue
                    summary['added'] += saved
                    x_intake_commit.saved(summary, source, result[1])
                    # 「没读完」不是失败,但也不许静默:抓到的照旧入库、水位留在原处。
                    # 不记成 error —— 那会让这条订阅进退避重试,而连接好得很。
                    if note := result[1].get('note'):
                        summary['partial'].append({'title': source['name'], 'reason': note})
                    if notice := result[1].get('notice'):
                        summary['notices'].append({
                            'title': source['name'], 'reason': notice,
                            'count': result[1].get('notice_count', result[1].get('unavailable_count', 0)),
                            'items': result[1].get('unavailable', [])})
                except CollectionBudgetExceeded as e:
                    # 跳过的理由由抛出那一侧说(登录态通道带着自己那句话:预算用完或按了
                    # 停止);光秃秃抛的才回落到"预算不足"。
                    summary['skipped'] += 1
                    _note_skip(summary, str(e) or BUDGET_MESSAGE)
                    continue
                except Exception as e:
                    if x_intake_commit.local(source, e, summary):
                        continue
                    if not _save_failure(source, e, summary):
                        summary['repointed'] += 1
                        continue
                summary['checked'] += 1
                _stage('crawl', 'running', f"{reg.KINDS[kind]} {summary['checked']}/{len(sources)} · {source['name']}")
    summary['stopped'] |= halted()
    x_intake_commit.telemetry(kind, summary)
    with reg.db() as c:
        c.execute('INSERT INTO feed_runs(kind,started_at,finished_at,summary) VALUES(?,?,?,?)',
                  (kind,started,reg.now(),json.dumps(summary,ensure_ascii=False)))
        c.execute('DELETE FROM feed_runs WHERE kind=? AND id NOT IN '
                  '(SELECT id FROM feed_runs WHERE kind=? ORDER BY id DESC LIMIT 30)', (kind,kind))
    # 把这一轮失败的那几条留给「重试失败项」。一条都没失败也要记:空名单 = "扫完了、没有
    # 要重抓的",而「没留下名单」= 整批失败、按原范围重跑(见 `note_retry_targets`)。
    # 名单里只有真失败过的:被停掉、因预算/退避没轮到的不是失败项,下一轮常规同步会补上。
    # 时刻用 `reg.now()`:它要和 `subscriptions.last_success` 比(见 `still_failing`),格式必须一致。
    note_retry_targets(kind, summary['failed_ids'], reg.now())
    label = f"检查 {summary['checked']}/{len(sources)} 个来源，新增 {summary['added']} 条"
    if summary['deferred']:
        label += f"，{summary['deferred']} 个等待重试"
    if summary['errors']:
        label += f"，失败 {len(summary['errors'])} 个"
    if summary['partial']:
        label += f"，{len(summary['partial'])} 个没读完（{summary['partial'][0]['reason']}）"
    if summary['notices']:
        label += f"，{len(summary['notices'])} 个来源有跳过说明（{summary['notices'][0]['reason']}）"
    if summary['repointed']:
        label += f"，{summary['repointed']} 个采集期间改了订阅链接（这一轮的结果已丢弃）"
    if summary['stale']:
        # 这一句要说清「没跑」:说成「检查过」等于替改完之后那一条宣布它同步过了。
        label += (f"，{summary['stale']} 个在你确认之后改过"
                  f"（{stale_names[0]}；这一轮没有跑它，下一轮按新设置照常跑）")
    if summary['unconfigured']:
        label += f"，待配置 {summary['unconfigured']} 个（{unconfigured_why}）"
    if summary['message']:
        label += f"，跳过 {summary['skipped']} 个；{summary['message']}"
    status = 'error' if summary['errors'] or summary.get('local_error') else 'skipped' if summary['unconfigured'] else 'ok'
    _stage('crawl', 'stopped' if summary['stopped'] else status,
           label, failures=summary['errors'])
    return summary




def export(kind: str, hold_untranslated: bool = False,
           translated: dict | None = None, fetched: dict | None = None):
    """把这个来源待导出的条目写成 vault md。

    返回这一轮真写下去的那几篇,每一篇带着身份(`frozenset[kb.collectors.Fetched]`,
    契约见 `kb.collectors`)。注解不写死那个类型是为了不在模块顶层 import 它。
    """
    # 整段在维护锁里:不和存量清理互斥的话,清理删掉行之后导出会按自己那份快照把文件写回去,
    # vault 里留下一篇没有 feed_items 行的孤儿(见 `kb.maintenance`)。
    with maintenance_lock():
        return _export(kind, hold_untranslated, translated, fetched)


def _export(kind: str, hold_untranslated: bool = False,
            translated: dict | None = None, fetched: dict | None = None):
    # hold_untranslated:还排在翻译队列里的条目这一轮不写 vault(否则未译完的内容先以英文
    # 落盘)。翻译整个跳过时(没配 key)不能拦,否则这些条目永远进不了知识库。
    # translated / fetched:这一轮翻译、正文补抓的成品摘要(`translate.translate_pending` /
    # `fulltext.fetch_pending` 的返回值)。导出是这条链上最后一个报阶段状态的,两者的失败
    # 必须在这里汇总,否则收尾那行 `_stage` 会把阶段刷成绿色。
    queue = 'FROM feed_items WHERE kind=?'
    base = queue + ' AND exported_hash<>content_hash'
    args: list = [kind]
    held = stuck = shipped = shipped_stuck = 0
    fresh_new = shipped_new = 0
    unfetched = unfetched_bad = refetch = refetch_bad = 0
    fetch_fresh_new = fetch_shipped_new = 0
    # 还排在正文补抓队列里的条目这一轮不写 vault(见 `kb.feeds.fulltext`):body 还是跳转壳。
    # 队列有出口(试满 `fulltext.MAX_TRIES` 就按壳导出),所以这里不留开关。
    # 收窄 base 的那一句必须排在所有统计之后(翻译那道同):统计语句各自只带 `kind` 一个
    # 占位符、按 `(*args, *extra)` 拼参数,先往 `args` 里追加会让绑定数对不上。
    fetch_cond, fetch_args = fulltext.queued_sql()
    with reg.db() as c:
        # 四档分开数(和翻译那边同形):积压、这一轮的故障、此前的故障、已经降级出队。
        #   fresh(exported_hash='') 还没入库,导出闸门确实扣着它
        #   bad(fulltext_error<>'') 抓过、报了错、还可以再试
        ftally = c.execute(
            f"SELECT exported_hash='' AS fresh, fulltext_error<>'' AS bad,"
            f' count(*) AS n {queue} AND ({fetch_cond}) GROUP BY fresh, bad',
            (*args, *fetch_args)).fetchall()
        # 取 `fetch_pending` 这一轮真失败的那几个 key 再回库查一次,不直接用摘要里的计数:
        # 试满 `fulltext.MAX_TRIES` 已经按壳入库的是设计好的降级出口,不该判红。
        fetch_fresh_new, fetch_shipped_new = _new_failures(
            c, queue, fetch_cond, args, fetch_args,
            list((fetched or {}).get('failed_keys') or []), 'fulltext_error')
    for t in ftally:
        if t['fresh']:
            unfetched += t['n']
            unfetched_bad += t['n'] if t['bad'] else 0
        else:
            refetch += t['n']
            refetch_bad += t['n'] if t['bad'] else 0
    if hold_untranslated:
        cond, extra = translate.queued_sql()
        with reg.db() as c:
            # 数的是整个翻译队列,不是"待导出"集合:按英文导出过、内容没变的条目不在待导出
            # 集合里,可照样排在队列里等补译,它们的失败也要数得出来。
            #   fresh(exported_hash='') 还没入库,导出闸门确实扣着它
            #   bad(translate_error<>'') 译过、报了错、还可以再试
            # 判据和来源面板那三档是同一个(见 `registry.items`)。
            tally = c.execute(
                f"SELECT exported_hash='' AS fresh, translate_error<>'' AS bad,"
                f' count(*) AS n {queue} AND ({cond}) GROUP BY fresh, bad',
                (*args, *extra)).fetchall()
            # 本轮新失败单独数:tally 里的 `translate_error` 是累计的。口径同上面补抓那一道
            # (回库查本轮失败的 key;试满 MAX_TRIES 按原文入库的不判红,见
            # `translate.queued_sql`)。
            fresh_new, shipped_new = _new_failures(
                c, queue, cond, args, extra,
                list((translated or {}).get('failed_keys') or []))
        for t in tally:
            if t['fresh']:
                held += t['n']
                stuck += t['n'] if t['bad'] else 0
            else:
                shipped += t['n']
                shipped_stuck += t['n'] if t['bad'] else 0
        base += f' AND NOT ({cond})'
        args += extra
    base += f' AND NOT ({fetch_cond})'
    args += fetch_args
    # 交付层自己说一句「这一世没有被搁置」,不靠队列的反集推:搁置加在两个队列的正向判据
    # 里,取反之后变成放行 —— 离开某个队列不等于获准进入下一个环节。同样排在所有统计之后。
    base += f' AND {shelf.free_sql()}'
    with reg.db() as c:
        rows = c.execute(f'SELECT * {base}', args).fetchall()
    # written:这一轮新落下的那几篇,带着身份(`Fetched`),回执交给上层记进当日抓取账本
    # (见 `kb.collectors` 的 materialize 契约)。判据见下面 `fresh` 那一行。
    from kb.collectors import Fetched
    written: set[Fetched] = set()
    # refused:交付闸门拒掉的那几篇(这一轮中途被暂缓 / 不再收录),不混进 `done` 和 `errors`。
    errors, done, refused = [], 0, 0
    root = config.vault_root() / 'source' / kind
    root.mkdir(parents=True, exist_ok=True)
    for item in rows:
        if _state.get('stop_requested'):
            break
        path = config.vault_root() / export_path(kind, item['key'])
        rel = str(path.relative_to(config.vault_root()))
        title, body = translate.display(item)
        # 标题被译了也算"这一篇是译文"(只有标题的短动态整条可读内容就是标题)。
        # 名字不能叫 translated:那是本函数的形参,收尾处还要读它。
        is_zh = body != item['body'] or title != item['title']
        meta = dict(source=kind, title=title, account=item['author'], published=item['published'],
                    url=item['url'], fetched_at=item['fetched_at'], content_kind=item['content_kind'])
        if is_zh:
            meta.update(lang='zh', translated_from='en')
            # 标题真译了才留这一行:它是按英文名找回这条的入口。
            if title != item['title']:
                meta['original_title'] = item['title']
        # 留在最后:writeback_tags 是往 frontmatter 末尾追加 tag 的,tags 不在末尾的话新 tag
        # 会落进别的键下面。
        kept = _kept_meta(path)
        if item['extract_stale']:
            # 正文刚被整篇换过:旧文件里的 `topic/`、`entity/` 是按壳算出来的,要摘掉
            # (`writeback_tags` 只追加)。人工 tag 和 `flag/软广` 照留(口径在 `keep_tags`)。
            if tags := fulltext.keep_tags(kept.get('tags')):
                kept['tags'] = tags
            else:
                kept.pop('tags', None)
        meta.update(kept)
        text = '---\n' + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + '---\n'
        # Keep the parsed text intact for the vault, indexing and extraction.
        # HTML safety belongs to the reader (textContent / DOMPurify).
        text += item_body_md(item)
        temp = None
        # 「头一回落进 vault」要两道一起:库里 `feed_items.path` 还空着,而且这个路径上此刻
        # 没有文件。只看那一格:确认失败时它还空着,重导同一篇又算「头一回」。只看文件在
        # 不在:老文章重写同一个路径、存量清理删过的那篇都会被报成新抓到的。
        # `exported_hash` 当不了判据(译文回写清它)。
        fresh = not item['path'] and not path.exists()
        try:
            with tempfile.NamedTemporaryFile('w', dir=root, suffix='.tmp', encoding='utf-8', delete=False) as f:
                temp = Path(f.name)
                f.write(text)
            # 落盘这一下要可以退回去(`Delivery`:覆盖之前把旧那一份硬链到旁边):人在取数
            # 之后点「暂缓 / 不再收录」时,已经入库的那一篇不许被覆盖掉。见 `export_commit`。
            delivery = Delivery(path)
            delivery.replace(temp)
            # 回执排在入库确认前面:文件进了 vault 就是既成事实,确认失败不许把它从成果里
            # 抹掉(见 docs/decisions/daily.md)。
            receipt = Fetched(f'{kind}:{item["key"]}',
                              str(item['fetch_round'] or ''), rel) if fresh else None
            if receipt:
                written.add(receipt)
            with reg.db() as c:
                # 确认的是「刚落盘的这一份」(回执绑我们渲染的那个 hash,WHERE 里也认它),
                # 不是 UPDATE 跑到时库里那一份:这中间正文可能被换过(`grab.replace` 不持
                # 这把维护锁),写成 `exported_hash=content_hash` 会把新正文的导出欠账消掉,
                # 而且没有路径回来重试。`rowcount == 0` 不是失败:欠账留着,下一轮导出自然
                # 选中它。见 docs/decisions/link-grab.md 第一节的同名约束,fulltext.md 有
                # 一行互指(改这一句两份都要看)。
                # 搁置那一道也在这条 WHERE 里,这一句就是交付层的互斥点:取数时带过的
                # `shelf.free_sql()` 之后还隔着渲染和落盘,「取数时获准」不是「一直获准」。
                claimed = c.execute(
                    # `exported_at` 和回执同一笔写下(理由在 `kb/feeds/schema.py` 那一列的注释)。
                    'UPDATE feed_items SET exported_hash=?,path=?,exported_at=? '
                    f'WHERE key=? AND content_hash=? AND {shelf.free_sql()}',
                    (item['content_hash'], rel, reg.now(), item['key'],
                     item['content_hash'])).rowcount
                # 拒了之后再问一句是哪一道拒的,两档善后相反:正文被换过那一档文件照旧留在
                # vault 里,被搁置那一档才收回。这不是准入检查(准入由上面那条 UPDATE 的
                # WHERE 定),只是归因,判错的两个方向都安全。
                shelved = not claimed and not c.execute(
                    f'SELECT 1 FROM feed_items WHERE key=? AND {shelf.free_sql()}',
                    (item['key'],)).fetchone()
            if shelved:
                # 退回到这次交付之前的样子:覆盖过的换回旧那一份,头一回落盘的删掉。回执
                # 跟着撤掉(文件没留在 vault 里,就不是这一轮的成果)。
                delivery.refuse()
                if receipt:
                    written.discard(receipt)
                refused += 1
            else:
                # 获准了,或者只是「正文这期间被换过」(文件照旧留着,欠账还在)。
                delivery.settle()
                # 文件确实落了盘,所以照旧算进这一轮写了几篇。
                done += 1
        except Exception as e:
            errors.append(failure(item, e, kind, 'export'))
        finally:
            if temp:
                temp.unlink(missing_ok=True)
    # 正文被整篇换过的那几篇:让知识库里按旧壳算出来的提取结果作废(见
    # `fulltext.retire_stale`)。接住异常:这一步失败只是"摘要还是旧的",不该把导出阶段连同
    # 后面的 index/extract 带崩;待办留在 `extract_stale` 上,下一轮导出再来。
    try:
        fulltext.retire_stale(kind)
    except Exception as e:               # noqa: BLE001
        errors.append({'title': '让补抓条目的旧摘要作废', 'reason': str(e)[:300]})
    note = f'已保存 {done} 条到知识库'
    if refused:
        note += f'，{refused} 条在这一轮里被暂缓或不再收录（没有写进知识库）'
    # 补抓那几档的拆法和下面翻译那几档逐字对应:本轮故障 / 此前故障(排队重试)/ 还没轮到。
    if fetch_fresh_new:
        note += f'，本轮 {fetch_fresh_new} 条原文抓取失败（暂未入库）'
    if unfetched_bad - fetch_fresh_new > 0:
        note += f'，{unfetched_bad - fetch_fresh_new} 条此前原文抓取失败（排队重试，暂未入库）'
    if unfetched - unfetched_bad > 0:
        note += f'，{unfetched - unfetched_bad} 条待补抓原文正文（抓到正文再入库）'
    # 已经按壳入库的那一档:库里躺的是跳转壳,本轮新失败的照样判红,文案说清库里此刻是什么。
    if fetch_shipped_new:
        note += f'，本轮 {fetch_shipped_new} 条原文抓取失败（库里仍是链接内容）'
    if refetch_bad - fetch_shipped_new > 0:
        note += (f'，{refetch_bad - fetch_shipped_new} 条此前原文抓取失败'
                 f'（排队重试，库里仍是链接内容）')
    if refetch - refetch_bad > 0:
        note += f'，{refetch - refetch_bad} 条等待原文正文覆盖'
    if settled := (fetched or {}).get('settled'):
        note += f'，{settled} 条读不到原文（按订阅自带的内容入库）'
    # 失败那两档各拆成「本轮」和「此前」:混成一个数说不清这一轮出没出故障。
    if fresh_new:
        note += f'，本轮 {fresh_new} 条翻译失败（暂未入库）'
    if stuck - fresh_new > 0:
        note += f'，{stuck - fresh_new} 条此前翻译失败（排队重试，暂未入库）'
    if held - stuck > 0:
        note += f'，{held - stuck} 条待翻译（译完再入库）'
    # 已经按原文入库的那一档:库里还是外文,本轮新失败的照样判红,文案说清原文还在。
    if shipped_new:
        note += f'，本轮 {shipped_new} 条补译失败（库里仍是原文）'
    if shipped_stuck - shipped_new > 0:
        note += (f'，{shipped_stuck - shipped_new} 条此前补译失败'
                 f'（排队重试，库里仍是原文）')
    if shipped - shipped_stuck > 0:
        note += f'，{shipped - shipped_stuck} 条等待中文译文覆盖'
    # 只有本轮新失败才判红。两类不算:已经试满 MAX_TRIES 按原文入库的(设计好的退让);
    # 此前失败、还排在队列里等重试的(下一轮会被优先取走,让它们染红每一轮,红点就不再
    # 指向任何一次真实故障)。文案里照样如实列着。补抓那两档同理,所以共用 `_new_failures`。
    bad = fresh_new + shipped_new
    fetch_bad = fetch_fresh_new + fetch_shipped_new
    fails = errors + ([] if not bad else (translated or {}).get('errors') or [])
    # 补抓的失败明细也要进 failures:它是面板卡片里可展开的那一份。
    fails += [] if not fetch_bad else (fetched or {}).get('errors') or []
    _stage('export', 'error' if errors or bad or fetch_bad else 'ok', note, failures=fails)
    # 成果回执。判红不影响它:已经落盘的那几篇是真落盘了。
    return frozenset(written)
