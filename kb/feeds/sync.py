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
# 选源判据(本文件越过 700 行硬上限时拆出去的,见那边的模块头)。
from kb.feeds.sync_select import pick_sources
# 交付层那道搁置闸门(`_export` 里那一句)。判据只有 `shelf` 那一份。
from kb.intake_diag import shelf
# 新订阅的历史下界那道闸在 `history` 里(本文件越过 700 行硬上限时拆出去的)。
# 这里原地再导出:`_save_result` 调的是本模块这个名字,全仓注释和回归里那些
# `sync._within_history` 的指向也照旧成立。
from kb.feeds.exported import item_body_md
from kb.feeds.exclusion import failure
# 导出那一步的两个零件(frontmatter 归属、本轮新失败怎么数)在 `export_meta` 里
# (本文件越过 700 行硬上限时拆出去的,口径没动)。这里原地再导出:本模块调的是
# 这两个名字,全仓注释和回归里那些 `sync._kept_meta` 的指向也照旧成立。
from kb.feeds.export_commit import Delivery
from kb.feeds.export_meta import _kept_meta, _new_failures, _OWNED_META  # noqa: F401
from kb.feeds.history import _within_history
from kb.feeds.paths import export_path
# 逐条取数之前那两遍整批预取(X 登录态通道、简报)在 `prefetch` 里(本文件越过
# 700 行硬上限时拆出去的,口径没动)。这里原地再导出:`collect` 调的是本模块这两
# 个名字,全仓那些 `patch.object(sync, '_prefetch_x')` 的打桩点也照旧成立。
# **两份预算常量跟着搬**(只有那两个函数读它们);改预算要改 `prefetch` 那一份,
# 本模块这两个名字只是给别处引用用的别名。
from kb.feeds.prefetch import (DIGEST_SECONDS, X_LOCAL_SECONDS,  # noqa: F401
                               _prefetch_digest, _prefetch_x)
# 「那一轮失败之后它还用不用重抓」那两道(当日继承、失败名单收窄)在 `retry_targets`
# 里(本文件越过 700 行硬上限时拆出去的,口径没动)。这里原地再导出:`collect` 调的
# 是本模块这个名字,全仓注释和回归里那些 `sync.still_failing` / `sync._succeeded_today`
# 的指向也照旧成立。**时区常量跟着搬**(只有那两道用它)。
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
    """记一条「这一轮有订阅被跳过」的理由。**三个写入口都过这里。**

    **理由不许互相覆盖。** 同一轮里完全可以既有浏览器通道按了停止、又有它的时间
    预算用完、又有 HTTP 那几条耗尽采集预算:只留最后写进去的那一句的话,面板给出
    的解释由线程池的完成顺序决定 —— 按了停止可能被说成预算不足,反过来也一样
    (审查第 1 轮非阻塞 C)。`skipped` 是各种原因**之和**,那句解释也得是。按出现
    顺序去重,同一个原因跳过几十条也只说一遍。
    """
    if why not in summary['skip_reasons']:
        summary['skip_reasons'].append(why)
    summary['message'] = '；'.join(summary['skip_reasons'])


def _repointed(c, source) -> bool:
    """手里这份结果还属于这条订阅吗? —— 存盘那个事务里现读一次身份再答。

    这一轮的订阅快照是**发请求之前**读的,而中间用户完全可能把这条订阅改指到
    另一个账号/另一个 feed(`registry.save_subscription` 的 `reset`:清 config、
    清条目归属、重算历史下界)。那之后按 `source['id']` 把手里这份写回去就是:
    旧账号的推文记成新账号的内容、旧账号那条 etag/resolved_url 盖在新 feed 上、
    **旧账号的水位写进新账号那个键** —— 最后一条最狠,它让新账号比这个时间更早
    的推文从此任何一轮增量都选不到(2026-10-08 审查实测:改成 NewExample 之后
    库里躺着 `OldExample/status/900`,`next_sync_selection=[]`,而面板报 ok)。

    **判据必须和这次写入同生共死,所以调用方得先拿到写锁(见 `_claim_write`),
    不能在 API 入口先 SELECT 一次。** 入口那道 `intake_api.guard`(忙就 409)
    是**早一道**:它只回答"这一刻在跑吗",答不了"我保存的这一瞬间还没在跑吗"
    —— 已经通过检查、还在途中的那个修改请求照样会落在采集中间(审查就是这么
    复现的:修改先过 guard,随后管道才起跑)。口径同 `collector` 那条"判据就在
    UPSERT 自己的 WHERE 里"和清理脚本那条"真正的互斥是那把锁,问管道忙不忙只是
    早一道":先查后写在两个进程之间压根不成立,而 SQLite 把写入串行化。

    订阅行已经被删掉时同样返回 True:那一轮的结果不该把条目归属重新插回去。
    """
    row = c.execute('SELECT url, feed_url FROM subscriptions WHERE id=?',
                    (source['id'],)).fetchone()
    if not row:
        return True
    return (row['url'], row['feed_url']) != (source.get('url'), source.get('feed_url'))


def _claim_write(c, source) -> bool:
    """先拿写锁、再认身份,返回「这一轮的结果还写不写得进去」。

    **两句的顺序就是这个函数存在的理由。** `reg.db()` 交出来的连接**不在事务
    里** —— 它自己那个 `BEGIN IMMEDIATE` 在初始化/迁移之后就提交了(见
    `registry.db`),而 python 的 `sqlite3` 在 legacy `isolation_level` 下
    **SELECT 压根不开事务、不持任何锁**。所以光把 `_repointed` 搬进
    `with reg.db()` 块里只是把窗口从「整轮采集」缩成「检查到第一笔写入之间」,
    另一个连接的修改照样插得进来,后果和这道判据本来要挡的事故一模一样:
    2026-10-08 第 3 轮审查实测检查那一刻 `in_transaction=false`,随后那次真
    PATCH 以 200 提交,旧账号的 `/status/900` 照样记成了新账号的内容、水位也
    跟着过去(`next_sync_selection=[]`),失败那一侧是旧账号的错误连同 1800 秒
    退避记在了一条从没被访问过的新订阅头上。

    `BEGIN IMMEDIATE` 当场拿到写锁,于是这期间的订阅修改只有两种结局,两种的
    末态都是对的:①赶在取锁之前提交 —— 那就会被这次 `_repointed` 看见,整轮
    作废;②等我们提交之后才落下 —— `save_subscription` 的 `reset` 会把刚写进去
    的条目归属、config(两条通道的水位)、成功时间戳一并清掉,等于用户在一轮
    采集**结束之后**改指,本来就是这个结果。不再有「检查通过了又被串号」这一档。

    **不能反过来写成「先 SELECT 再升级成写事务」**:WAL 下拿不到快照报的是
    `SQLITE_BUSY_SNAPSHOT`,`busy_timeout` 管不着它(口径同清理脚本那条)。
    大V观点那一路的连接(`x_intake_store.save_db`)交出来时已经 `BEGIN IMMEDIATE` 过了。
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
        # 重建这一份也顺手丢掉 `config_patch`(登录态通道的水位):区间补抓读的
        # 是用户点名的那段日期,拿它当增量进度就是宣布中间那段已经收过。
        validators = {k: source[k] for k in ('etag', 'modified', 'resolved_url')}
    x_intake_commit.check_budget(validators)
    # 大V观点那一路也排队等锁,但受停止和整轮截止约束(`x_intake_store.save_lock` / `save_db`):各来源
    # 同时跑时订阅源的导出正攥着它是常态,零等待就是让这一轮的成品平白挪到下一轮。
    x_intake = validators.get('x_intake')
    with (x_intake_store.save_lock(validators, halted) if x_intake else maintenance_lock()):
        if not scope.ranged and not validators.get('x_intake'):
            entries = _within_history(source, entries)
        # **条目、水位、成功时间戳一个事务**。分成两个的话,`put_items` 失败那
        # 一轮水位已经推进了,而这批推文一条都没入库 —— 它们比旧水位新、又比
        # 新水位老,从此任何一轮增量都选不到(见 `x_channels.watermark_patch`)。
        with (x_intake_store.save_db(validators, halted) if x_intake else reg.db()) as c:
            if not _claim_write(c, source):
                # 这条订阅在本轮采集期间被改指到别的源了 —— 手里这份属于旧的那个。
                # 一个字都不写(条目、水位、成功时间戳一样都不写):这一轮作废,
                # 下一轮按新身份重新抓。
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
                 # 区间补抓不改日常增量的任何状态,这条提示也算 —— 清掉它等于替
                 # 日常同步宣布"读完了",而那一边的进度一点没动。
                 source.get('last_note','') if scope.ranged else validators.get('note',''),
                 source.get('last_notice','') if scope.ranged else validators.get('notice',''),
                 source.get('note_at','') if scope.ranged else reg.moment(),
                 source['id']))
    return added


FAILURE_CAP = source_failure.CAP


def _save_failure(source, error, summary) -> bool:
    """失败也要先拿写锁再认身份(见 `_claim_write`),返回这一笔记没记上。

    被改指之后把旧账号那次失败记在新账号头上,是把一条好订阅按别人的毛病推进
    退避(最长 24 小时),面板上还显示"连接失败" —— 而新账号一次都没被访问过。
    """
    with reg.db() as c:
        if not _claim_write(c, source):
            return False
        source_failure.write(c, source, error, now=time.time())
    source_failure.note(summary, source, error)
    return True


def collect(kind, scope):
    started = reg.now()
    # **不可轮询的来源在这一步空转**(手动收录:内容在用户给出链接的那一刻就抓好
    # 入库了,见 `kb/feeds/grab.py`)。它照旧参与后面那半条链 —— export 把积压的
    # 条目写进 vault、index/extract 跟上,所以这一轮不是白跑。
    #
    # **必须在这儿拦住,而不是靠"它没有启用的订阅"**:收件桶是启用着的(面板上
    # 要显示它、`put_items` 要挂在它身上),放过去就会拿桶那个站点首页地址去发
    # 一次 HTTP —— 而 `ADAPTERS` 里压根没有 `manual` 这个适配器。
    if not SOURCE_TYPES[kind].pollable:
        _stage('crawl', 'ok', f'{reg.KINDS[kind]} · 没有要轮询的来源'
                              f'（内容在收录那一刻已经抓好）')
        return {'sources': 0, 'checked': 0, 'added': 0, 'deferred': 0,
                'unconfigured': 0, 'skipped': 0, 'message': '', 'skip_reasons': [],
                'errors': [], 'partial': [], 'notices': [], 'repointed': 0,
                'stopped': False, 'stale': 0, 'failed_ids': [], 'succeeded_ids': []}
    settings = reg.get_settings(kind)
    # 选谁、以及「确认过的那份描述还对得上吗」只有一份口径(`pick_sources`):
    # 对不上的那几条**作废**,不进名单 —— 因此既不算检查过,也不会去结清谁的旧失败。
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
            # 理由按当前通道走(feedgrab 要登录态、浏览器要登录过、attach 要
            # 那个调试开关),所以收尾那行提示也从这里取,不写死某一档的前提。
            unconfigured_why = unconfigured_why or problem.removeprefix('待配置：')
        elif source['retry_at'] > time.time() and not scope.force:
            summary['deferred'] += 1
        else:
            pending.append(source)
    # Budget-limited runs continue with never/least recently attempted sources.
    pending.sort(key=lambda s: (s['last_attempt'], s['id']))
    _prefetch_x(kind, pending, settings, scope)
    _prefetch_digest(kind, pending, settings, scope)
    # 预取可能跑十几分钟(见 X_LOCAL_SECONDS),所以 HTTP 那一侧的预算要在它
    # **之后**才开始算。算在前面的话,预取一跑完每条订阅都已经超了预算,整轮
    # 一条也取不走、全部记成"留待下次"—— 而东西明明已经抓在手里了。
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
                        # 这条订阅在采集期间被改指到别的源(见 `_repointed`):
                        # 这一份结果作废,既不算新增也不算检查过 —— 说"检查过"
                        # 等于替新账号宣布它同步过了。
                        summary['repointed'] += 1
                        continue
                    summary['added'] += saved
                    x_intake_commit.saved(summary, source, result[1])
                    # **「没读完」不是失败,但也不许静默**:抓到的照旧入库、水位
                    # 留在原处(下一轮接着读),可"停在时间线半中间"和"全读完了"
                    # 在面板上不该长得一模一样。记成 error 更不对 —— 那会显示
                    # "连接失败"并让这条订阅进退避重试,而连接好得很。
                    if note := result[1].get('note'):
                        summary['partial'].append({'title': source['name'], 'reason': note})
                    if notice := result[1].get('notice'):
                        summary['notices'].append({
                            'title': source['name'], 'reason': notice,
                            'count': result[1].get('notice_count', result[1].get('unavailable_count', 0)),
                            'items': result[1].get('unavailable', [])})
                except CollectionBudgetExceeded as e:
                    # **跳过的理由由抛出那一侧说**:HTTP 那条路上它是光秃秃抛的
                    # (`_fetch_with_budget`),那时才回落到"预算不足"。登录态通道
                    # 带着自己那句话过来(`x_channels.take` 把 `skipped` 原样转成
                    # 这个异常):可能是这一轮的时间预算用完,也可能是按了停止。
                    # 一律写成"预算不足"会把人引去调大预算,而那改不了按停止那件事。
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
    # 把这一轮失败的那几条留给「重试失败项」。**一条都没失败也要记**:那份空名单
    # 本身就是"这个来源这一轮扫完了、没有要重抓的"这句话,而「压根没留下名单」另有
    # 含义 —— 整批失败,按原范围重跑(见 `note_retry_targets`)。
    #
    # 被停掉、或者有订阅因为预算/退避没轮到的那一轮,名单里只有**真失败过**的那几
    # 条:没轮到的不是失败项,它们照旧按 `last_attempt` 轮转,下一轮常规同步自己会
    # 补上(水位一个字没动),不该借这颗按钮把整个来源再抓一遍。
    # 时刻用 `reg.now()`:它要和 `subscriptions.last_success` 比(见 `still_failing`),
    # 两边必须是同一套格式。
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
        # **这一句要说清「没跑」**:说成「检查过」等于替改完之后那一条宣布它同步过了。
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
    # 整段在维护锁里:导出是「选出待导出的行 → 逐篇写 vault」,存量清理是
    # 「删 feeds.db 行 → 删 vault 文件」。不互斥的话清理删掉行、导出随后按
    # 自己那份快照把文件写回去,而 feed_items 里已经没有这一条——vault 里从此
    # 躺着一篇谁也管不着的旧文,索引照样收它,下一次清理也找不到它
    # (见 `kb.maintenance`)。
    with maintenance_lock():
        return _export(kind, hold_untranslated, translated, fetched)


def _export(kind: str, hold_untranslated: bool = False,
            translated: dict | None = None, fetched: dict | None = None):
    # hold_untranslated:还排在翻译队列里的条目这一轮不写 vault。翻译失败或
    # 同步被停止时，不拦的话未译完的内容会先以英文落盘，索引等也会按英文
    # 处理。翻译整个跳过时(没配 key)不能拦,否则这些条目永远进
    # 不了知识库 —— 那时英文总比没有强。
    #
    # translated:这一轮翻译的成品摘要(`translate.translate_pending` 的返回值)。
    # 导出是这条链上**最后**一个报阶段状态的人,翻译失败必须在这里汇总:只写
    # 进日志的话,这一行 _stage 随后把阶段刷成绿色,而实测那一轮确实有新文章
    # 因为翻译 503 一篇都没进知识库,日报那头照样记「同步完成」
    # (2026-09-30 审查实测)。
    #
    # fetched:这一轮正文补抓的成品摘要(`fulltext.fetch_pending` 的返回值)。
    # 理由和 translated 逐字相同 —— 它原来只写进日志,而 `_stage` 随后把这个
    # 阶段刷成绿色:实测一条新条目的原文回 403,面板报「已保存 0 条到知识库,
    # 1 条待补抓原文正文」、阶段 ok、failures 空,而那篇文章一个字都没进知识库
    # (2026-10-09 审查实测)。补抓是这条链上最前面那一步,它失败和翻译失败一样
    # 要在收尾处汇总。
    queue = 'FROM feed_items WHERE kind=?'
    base = queue + ' AND exported_hash<>content_hash'
    args: list = [kind]
    held = stuck = shipped = shipped_stuck = 0
    fresh_new = shipped_new = 0
    unfetched = unfetched_bad = refetch = refetch_bad = 0
    fetch_fresh_new = fetch_shipped_new = 0
    # **还排在正文补抓队列里的条目这一轮不写 vault**(见 `kb.feeds.fulltext`)。
    # 它们此刻的 body 是 feed 给的跳转壳,正文马上要被整条换掉 —— 先按壳落盘
    # 的话,索引、提取打标、检索、日报全都按那几十个字处理过一遍,而一轮之后
    # 同一篇又要重做。队列有出口(试满 `fulltext.MAX_TRIES` 就按壳导出),所以
    # 一个付费墙后面的链接不会让这条内容永远进不了知识库。
    #
    # 这里不留开关:补抓不需要任何配置,抓不动会自己出队(翻译没配 key 时会永久扣着)。
    #
    # **收窄 base 的那一句排在所有统计之后**(和下面翻译那道同一个位置):
    # `queue`/`cond` 那几条统计语句各自只带 `kind` 一个占位符,拼参数时用的是
    # `(*args, *extra)` —— 在它们之前往 `args` 里追加,绑定数当场对不上,
    # 整个导出阶段抛 `ProgrammingError`(写这段时就是这么先红的一次)。
    fetch_cond, fetch_args = fulltext.queued_sql()
    with reg.db() as c:
        # 四档,和翻译那边同一个形状:**积压、这一轮的故障、此前的故障、已经
        # 降级出队**是四件事,合成一个数就既说不清这一轮出没出故障,也说不清
        # 那个数字为什么天天不变。
        #   fresh(exported_hash='') 还没入库,导出闸门确实扣着它
        #   bad(fulltext_error<>'') 抓过、报了错、还可以再试
        # 已入库那一档(旧链接后来才打开补抓开关)照旧读得到,可库里躺的是那个
        # 几十字的跳转壳 —— 说成「同步完成」和翻译那一档一样是谎报。
        ftally = c.execute(
            f"SELECT exported_hash='' AS fresh, fulltext_error<>'' AS bad,"
            f' count(*) AS n {queue} AND ({fetch_cond}) GROUP BY fresh, bad',
            (*args, *fetch_args)).fetchall()
        # 口径取 `fetch_pending` 这一轮真失败的那几个 key 再回库查一次,不直接用
        # 摘要里的 `failed`/`empty` 计数:本轮失败之后试满 `fulltext.MAX_TRIES`
        # 的条目已经离开队列、按壳入库了,那是设计好的降级出口,不该判红
        # (见 `fulltext.queued_sql`)。回查天然把它们排除在外。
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
            # 数的是**整个翻译队列**,不是下面那个"待导出"集合。按英文导出过、
            # 内容又没变的条目 exported_hash==content_hash,压根不在待导出集合
            # 里,可它们照样排在队列里等补译 —— 拿待导出集合去数,这一档的补译
            # 失败一条也数不出来,导出阶段绿、日报记「同步完成」,而素材清单里
            # 还躺着英文标题(2026-09-30 第 2 轮审查实测)。
            #
            # 两个维度各回答一件事,四档都得分开说:
            #   fresh(exported_hash='') 还没入库,导出闸门确实扣着它
            #   bad(translate_error<>'') 译过、报了错、还可以再试
            # 合成一个数就等于把故障说成积压,或者把"库里还是外文"说成"读不到"。
            # 判据和来源面板那三档是同一个(见 `registry.items`)。
            tally = c.execute(
                f"SELECT exported_hash='' AS fresh, translate_error<>'' AS bad,"
                f' count(*) AS n {queue} AND ({cond}) GROUP BY fresh, bad',
                (*args, *extra)).fetchall()
            # **本轮新失败**要单独数出来。上面那份 tally 数的是队列里所有
            # `translate_error` 非空的条目,而那是**累计**的:一条失败过一次
            # 的内容会一直带着这行错误待在队列里,直到轮到它重试。两者合成
            # 一个数的后果实测过 —— 63 条陈年失败让导出阶段天天判红、天天报
            # 同一个数字,而那一轮一次模型调用都没失败(2026-10-08)。
            #
            # 口径取 `translate_pending` 这一轮真失败的那几个 key,再**回库
            # 里查一次**,不直接用摘要里的 `failed` 计数:本轮失败之后试满
            # MAX_TRIES 的条目已经离开队列、按原文入库了,那是设计好的出口,
            # 不该判红(见 `translate.queued_sql`)。回查天然把它们排除在外。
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
    # **交付层自己说一句「这一世没有被搁置」,不靠队列的反集推。**
    # 上面两道收窄用的是队列的**反集**(「不在补抓队列里」「不在翻译队列里」),
    # 而搁置是加在那两个队列的**正向**判据里的 —— 取反之后它变成**放行**:人点完
    # 「暂缓 / 不再收录」,这一条当场两个队列都不在,导出照旧把它写进知识库
    # (审查第 1 轮 F01 实测:三条未导出的内容全标成「不再收录」,真跑一次
    # `_export` 之后 vault 里出现 3 篇 md、三条 `exported_hash` 全从空变成非空)。
    # **离开某个队列不等于获准进入下一个环节**,所以这一句不能省,也不能改成
    # 「从列表上消失」那种修法。位置同上面两道:**排在所有统计之后**(理由见
    # 上面那段注释,在统计之前往 `args` 里追加会让绑定数当场对不上)。
    base += f' AND {shelf.free_sql()}'
    with reg.db() as c:
        rows = c.execute(f'SELECT * {base}', args).fetchall()
    # written:这一轮**新落下**的那几篇,每一篇带着身份(`Fetched`:稳定内容身份
    # + 发现它的那一次抓取 + 这次写的路径),回执交给上层记进当日抓取账本
    # (口径见 `kb.collectors` 的 materialize 契约)。判据见下面 `fresh` 那一行。
    from kb.collectors import Fetched
    written: set[Fetched] = set()
    # refused:交付闸门拒掉的那几篇(人在这一轮中途把它们暂缓 / 不再收录了)。
    # **跳过的如实列出**(元规则),不混进 `done` 也不混进 `errors`。
    errors, done, refused = [], 0, 0
    root = config.vault_root() / 'source' / kind
    root.mkdir(parents=True, exist_ok=True)
    for item in rows:
        if _state.get('stop_requested'):
            break
        path = config.vault_root() / export_path(kind, item['key'])
        rel = str(path.relative_to(config.vault_root()))
        title, body = translate.display(item)
        # 标题被译了也算"这一篇是译文":只有一行标题的短动态(正文为空)整条
        # 可读内容就是标题,不标的话 vault 里这一篇看不出是译文、也丢掉了
        # 回查原标题的入口。
        # 名字不能叫 translated:那是本函数的形参(这一轮的翻译摘要)。同名的话
        # 循环跑完之后摘要已经变成一个布尔值,收尾处 `.get('errors')` 当场
        # AttributeError —— 而那时成功的文章已经落盘、exported_hash 也更新过,
        # 异常却把 materialize 连同后面的 index/extract 一起带崩:同一轮里译成
        # 的新文章一篇都进不了检索和当天日报(2026-09-30 第 2 轮审查实测)。
        is_zh = body != item['body'] or title != item['title']
        meta = dict(source=kind, title=title, account=item['author'], published=item['published'],
                    url=item['url'], fetched_at=item['fetched_at'], content_kind=item['content_kind'])
        if is_zh:
            meta.update(lang='zh', translated_from='en')
            # 标题没跟着译时不写这一行:原标题和 title 一模一样,写上去只是噪音。
            # 真译了才留 —— 正文已经整篇换成中文,想按英文名找回这条只剩这个入口。
            if title != item['title']:
                meta['original_title'] = item['title']
        # 留在最后:writeback_tags 是往 frontmatter 末尾追加 tag 的,tags 不在
        # 末尾的话新 tag 会落进别的键下面。
        kept = _kept_meta(path)
        if item['extract_stale']:
            # 这一条的正文刚被整篇换过(几十字的跳转壳 → 整篇文章),于是旧文件
            # 里那些 `topic/`、`entity/` 是按**那个壳**算出来的。不摘的话重新
            # 提取时 `writeback_tags` 往后追加,`topic/link-only` 这种会永久留
            # 在这篇文章上。人工 tag 和 `flag/软广` 照留(口径在 `keep_tags`)。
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
        # 「头一回落进 vault」要**两道一起**:库里那一格还空着(`feed_items.path`,
        # 首次导出成功时写上、之后没人清它),而且这个路径上此刻确实没有文件。
        # 只看那一格的后果:确认失败时它还空着,下一次业务抓取重导同一篇又算「头
        # 一回」,一篇新文章都没有的那次同步照旧报「+1 条」—— **落地之后的确认成
        # 不成,推不出此前有没有落地**。只看文件在不在的后果:正文补抓、译文回写
        # 会让老文章重写同一个路径(同一篇连着好几天被报成"刚抓到"),存量清理删
        # 过的那篇反过来被当成新抓到的。`exported_hash` 两样都当不了(译文回写清它)。
        fresh = not item['path'] and not path.exists()
        try:
            with tempfile.NamedTemporaryFile('w', dir=root, suffix='.tmp', encoding='utf-8', delete=False) as f:
                temp = Path(f.name)
                f.write(text)
            # **落盘这一下要可以退回去**(`Delivery`:覆盖之前把旧那一份硬链
            # 一份到旁边)。「暂缓 / 不再收录」承诺的是「正文、文件和已经入库的
            # 内容一个字都不动」,而取数之后这一句之前隔着渲染 —— 人在这中间点
            # 下按钮时,**已经入库的那一篇原先会被这一份覆盖掉、而且换不回来**
            # (上一版只删得掉头一回落盘的那种)。理由和另一种顺序为什么更坏,
            # 都在 `export_commit` 的模块说明里。
            delivery = Delivery(path)
            delivery.replace(temp)
            # **回执排在入库确认前面**:文件进了 vault 就是既成事实,后面那次
            # 确认失败不许把它从成果里抹掉(实测形态见 docs/decisions/daily.md)。
            receipt = Fetched(f'{kind}:{item["key"]}',
                              str(item['fetch_round'] or ''), rel) if fresh else None
            if receipt:
                written.add(receipt)
            with reg.db() as c:
                # **确认的是「刚落盘的这一份」,不是「UPDATE 跑到时库里那一份」。**
                # 右侧原先写 `exported_hash=content_hash`:那是 SQL 执行当刻行上的
                # 值 —— 这中间有人换过正文(`grab.replace` 跑在 HTTP 请求里、不持
                # 导出这把维护锁),那一笔就把**新正文**的 hash 盖成了旧文件的完成
                # 回执,新正文的导出欠账(`exported_hash<>content_hash`)当场被消
                # 掉,**而且没有任何路径回来重试**:`known` 从此报 done、重复投递
                # 按成品返回、补导选不中它,vault 和全文检索里永远是旧那一份
                # (第 3 轮审查用 Event 卡在 `os.replace` 前确定性复现)。
                # 口径与证据见 docs/decisions/link-grab.md 第一节的同名约束,
                # fulltext.md 那边有一行互指(改这一句两份都要看)。
                # 判据跟着待在 WHERE 里(元规则):行还是我们渲染的那一版才确认,
                # `rowcount == 0` 说明这期间正文被换过 —— 欠账照旧留着,下一轮
                # 导出自然选中它,**这不是失败**。
                #
                # **搁置那一道也在这一句里,而这一句就是交付层的互斥点。** 上面
                # 取数时带过一次 `shelf.free_sql()`,但那之后还隔着渲染、写临时
                # 文件和 `os.replace` —— 人点「不再收录」拿到成功之后,这一篇照旧
                # 会出现在 vault 里、回执照旧落下(审查第 2 轮 R1 实测:在取数
                # 之后、写文件之前真调一次 `shelf.shelve(...,'exclude')`,拿到
                # `shelved=1`、条目当场分到「已搁置」那一档,而 export 返回之后
                # 文件在、`exported_hash==content_hash`)。判据待在这条写语句
                # 自己的 WHERE 里才和这次写入同生共死(元规则)——「取数时获准」
                # 不是「一直获准」。
                claimed = c.execute(
                    # `exported_at` 和回执同一笔写下:它答的是「知识库里这一份是
                    # 什么时候写下的」,「已完成」那一组靠它盖住纯入库那条路
                    # (理由在 `kb/feeds/schema.py` 那一列的注释)。
                    'UPDATE feed_items SET exported_hash=?,path=?,exported_at=? '
                    f'WHERE key=? AND content_hash=? AND {shelf.free_sql()}',
                    (item['content_hash'], rel, reg.now(), item['key'],
                     item['content_hash'])).rowcount
                # 拒了之后再问一句**是哪一道拒的**:两档的善后方式相反 —— 正文
                # 被换过那一档**文件照旧留在 vault 里**(既成事实,`daily.md` 和
                # `test_grab_store.py` 都钉着),被搁置那一档才收回。
                # **这不是准入检查**(准入由上面那条 UPDATE 自己的 WHERE 一锤定
                # 音),只是给一个已经发生的拒绝归因,所以它判错的两个方向都安全。
                shelved = not claimed and not c.execute(
                    f'SELECT 1 FROM feed_items WHERE key=? AND {shelf.free_sql()}',
                    (item['key'],)).fetchone()
            if shelved:
                # **退回到这次交付之前的样子**:覆盖过的换回旧那一份(已经入库
                # 的那一篇于是一个字节都没变),头一回落盘的删掉。回执跟着撤掉
                # —— 文件没留在 vault 里,它就不是这一轮的成果(`daily.md` 那条
                # 说的是「**留在** vault 里的不许被抹掉」,两句不冲突)。
                delivery.refuse()
                if receipt:
                    written.discard(receipt)
                refused += 1
            else:
                # 获准了(或者只是「正文这期间被换过」那一档 —— 那一档文件照旧
                # 留着,欠账还在、下一轮重渲染一份新的)。
                delivery.settle()
                # 文件确实落了盘,所以这一篇照旧算进这一轮写了几篇(回执排在确认
                # 前面那条同理);确认没成只是说「它已经不是最新那一版了」。
                done += 1
        except Exception as e:
            errors.append(failure(item, e, kind, 'export'))
        finally:
            if temp:
                temp.unlink(missing_ok=True)
    # 正文被整篇换过的那几篇:新 md 已经落盘,现在让知识库里那份按旧壳算出来的
    # 摘要、主题和实体作废,下一轮提取重做一遍(见 `fulltext.retire_stale`)。
    # **接住异常**:这一步失败只是"摘要还是旧的",不该把整个导出阶段带崩 ——
    # 成功的文章已经落盘、`exported_hash` 也更新过了,异常冒上去会把
    # materialize 连同后面的 index/extract 一起带掉(同 `is_zh` 那次事故)。
    # 待办留在 `extract_stale` 上,下一轮导出自己会再来一次。
    try:
        fulltext.retire_stale(kind)
    except Exception as e:               # noqa: BLE001
        errors.append({'title': '让补抓条目的旧摘要作废', 'reason': str(e)[:300]})
    note = f'已保存 {done} 条到知识库'
    if refused:
        note += f'，{refused} 条在这一轮里被暂缓或不再收录（没有写进知识库）'
    # 补抓那几档,拆法和下面翻译那几档逐字对应:本轮故障 / 此前故障（排队重试）
    # / 还没轮到。混成一个「N 条待补抓」的话,一条原文 403 的新文章和一条排在
    # 第 21 位还没轮到的新文章在面板上长得一模一样,而前者这一轮确实出了故障。
    if fetch_fresh_new:
        note += f'，本轮 {fetch_fresh_new} 条原文抓取失败（暂未入库）'
    if unfetched_bad - fetch_fresh_new > 0:
        note += f'，{unfetched_bad - fetch_fresh_new} 条此前原文抓取失败（排队重试，暂未入库）'
    if unfetched - unfetched_bad > 0:
        note += f'，{unfetched - unfetched_bad} 条待补抓原文正文（抓到正文再入库）'
    # 已经按壳入库的那一档:抓取失败不影响"读得到",可库里躺的是那个几十字的
    # 跳转壳 —— 检索搜不到文章里的任何一句话,提取打标判不出实体。所以本轮
    # 新失败的照样判红,只是文案说清库里此刻是什么。
    if fetch_shipped_new:
        note += f'，本轮 {fetch_shipped_new} 条原文抓取失败（库里仍是链接内容）'
    if refetch_bad - fetch_shipped_new > 0:
        note += (f'，{refetch_bad - fetch_shipped_new} 条此前原文抓取失败'
                 f'（排队重试，库里仍是链接内容）')
    if refetch - refetch_bad > 0:
        note += f'，{refetch - refetch_bad} 条等待原文正文覆盖'
    if settled := (fetched or {}).get('settled'):
        note += f'，{settled} 条读不到原文（按订阅自带的内容入库）'
    # 失败那两档各拆成「本轮」和「此前」:它们是两件事,混成一个数就既说不清
    # 这一轮到底出没出故障,也说不清那个数字为什么天天不变(2026-10-08 实测:
    # 63 条陈年失败连着让每一轮导出判红,而那几轮一次模型调用都没失败)。
    if fresh_new:
        note += f'，本轮 {fresh_new} 条翻译失败（暂未入库）'
    if stuck - fresh_new > 0:
        note += f'，{stuck - fresh_new} 条此前翻译失败（排队重试，暂未入库）'
    if held - stuck > 0:
        note += f'，{held - stuck} 条待翻译（译完再入库）'
    # 已经按原文入库的那一档:补译失败不影响"读得到",可库里躺的还是外文,
    # 说成「同步完成」照样是谎报 —— 实测那一轮日报的素材清单里就是英文标题。
    # 所以本轮新失败的照样判红,只是文案说清原文还在。
    if shipped_new:
        note += f'，本轮 {shipped_new} 条补译失败（库里仍是原文）'
    if shipped_stuck - shipped_new > 0:
        note += (f'，{shipped_stuck - shipped_new} 条此前补译失败'
                 f'（排队重试，库里仍是原文）')
    if shipped - shipped_stuck > 0:
        note += f'，{shipped - shipped_stuck} 条等待中文译文覆盖'
    # **只有本轮新失败才判红。** 这一轮确实有内容没能按中文进知识库,那不是
    # "稍后再说"。两类不算:①已经试满 MAX_TRIES、按原文入库的(不在扣留集合
    # 里,留着原文是设计好的退让);②此前失败、还排在队列里等重试的 —— 它们
    # 下一轮就会被优先取走(见 `translate.translate_pending` 的取数顺序),
    # 让它们把每一轮都染红,红点就不再指向任何一次真实故障。文案里照样如实
    # 列着,只是不判红。
    #
    # 补抓那两档同理只认本轮、还留在队列里的,所以两边共用 `_new_failures`。
    bad = fresh_new + shipped_new
    fetch_bad = fetch_fresh_new + fetch_shipped_new
    fails = errors + ([] if not bad else (translated or {}).get('errors') or [])
    # 补抓的失败明细也要进 failures:它是面板卡片里可展开的那一份,只写进运行
    # 日志的话用户看到的是一句没有信息的「1 条原文抓取失败」,点进去什么都没有。
    fails += [] if not fetch_bad else (fetched or {}).get('errors') or []
    _stage('export', 'error' if errors or bad or fetch_bad else 'ok', note, failures=fails)
    # 成果回执。**判红不影响它**:翻译失败、补抓失败说的是「有内容这一轮没能入库」,
    # 而已经落盘的那几篇是真落盘了,它们正是「这次抓取抓了多少」要数的东西。
    return frozenset(written)
