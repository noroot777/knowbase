"""Feed-backed sources implement the same pipeline contract as WeChat."""
from kb.collectors import SourceStatus
from kb.feeds import registry as reg
from kb.source_types import SOURCE_TYPES


class FeedCollector:
    def __init__(self, name):
        spec = SOURCE_TYPES[name]
        self.name = name
        self.label = self.channel_label = spec.label
        self.channel_hint = spec.note
        self.range_hint = '按订阅条目的发布时间筛选；来源只提供近期内容，选择历史日期不能补齐未提供的历史。无日期条目仅在不限时间时收录。'

    def status(self, targets: tuple[str, ...] = ()):
        """见 `kb.collectors.SourceCollector.status`。

        就绪在这条来源上是逐个订阅的,给了范围就只按范围内那几条算。范围匹配走 `reg.in_scope`
        (唯一一份口径,`sync.collect` 同款)。
        """
        sources = reg.subscriptions(self.name)
        active = [s for s in sources
                  if s['enabled'] and reg.in_scope(s, targets)]
        settings = reg.get_settings(self.name)
        unconfigured = sum(bool(reg.configuration_error(s, settings)) for s in active)
        errors = sum(bool(s['last_error']) for s in active)
        scoped = '这一轮要抓的' if targets else '已启用'
        return SourceStatus(online=True, ready=len(active) > unconfigured,
                            message=f'{scoped} {len(active)} 个来源 · {unconfigured} 个待配置 · {errors} 个来源上次连接失败',
                            hint=('请在来源设置里配好 X 的取法，或给账号填专用订阅链接' if unconfigured else '连接结果以实际同步为准'),
                            targets=tuple(s['name'] for s in active))

    def fetch(self, scope):
        """见 `kb.collectors.SourceCollector.fetch`。返回这一轮真跑成了哪几条。

        成功的那几条是 `collect` 自己攒的,不按计数反推。`whole` 要四件事同时成立:请求没点名、
        一条都没失败、一条都没被退避/缺配置/预算/改指落在外面、没被停;清空旧账的资格只给
        这一档(见 `Coverage`)。
        """
        from kb.collectors import Coverage
        from kb.feeds.sync import collect
        summary = collect(self.name, scope) or {}
        done = [str(t) for t in (summary.get('succeeded_ids') or [])]
        left = sum(int(summary.get(k) or 0)
                   for k in ('deferred', 'unconfigured', 'skipped', 'repointed'))
        whole = (not scope.targets and not summary.get('failed_ids')
                 and not left and not summary.get('stopped'))
        return Coverage(targets=tuple(done), whole=whole)

    def stable_targets(self, targets):
        """见 `kb.collectors.TargetIdentity`。名字和编号都归到订阅 id 上。

        匹配走 `reg.in_scope`,所以这里认的和真正去抓的必定是同一批。一个都没匹配上的原样留着
        (可能刚被删掉或改了名,摘掉就是漏记),但要摘掉类型前缀(`reg.bare_target`):账本那一侧
        是无类型的字符串空间。
        """
        sources = reg.subscriptions(self.name)
        out, matched = [], set()
        for want in targets:
            hit = [str(s['id']) for s in sources if reg.in_scope(s, (want,))]
            out.extend(hit)
            if hit:
                matched.add(want)
        out.extend(reg.bare_target(t) for t in targets if t not in matched)
        return list(dict.fromkeys(out))

    def id_targets(self, ids):
        """见 `kb.collectors.TargetTyping`。入口点名的是订阅编号。"""
        return [reg.id_target(i) for i in ids]

    def name_targets(self, names):
        """见 `kb.collectors.TargetTyping`。面板名单上勾的是显示名。

        一个都不许跳过:这个字段里的每一个都是名字,类型由字段位置决定(`kb/web/pipeline_api.py`
        的 `_targets`),名字长得像 `id:63` 也不许按编号匹配。
        """
        return [reg.name_target(n) for n in names]

    def retry_targets(self, note):
        """「重试失败项」要重抓的订阅(见 `kb.collectors.RetryNarrowing`)。

        按编号点名(`reg.id_target`):账本里存的是裸 id,裸着当范围目标发出去会把「名字正好等于
        这个编号」的另一条订阅一起抓上。
        """
        from kb.feeds.sync import still_failing
        return [reg.id_target(t) for t in still_failing(self.name, note)]

    def drop_item(self, ref):
        from kb.feeds.exclusion import drop_item
        return drop_item(self.name, ref)

    def document_failure(self, document, reason):
        from kb.feeds.exclusion import failure
        from kb.feeds.paths import document_key, item_key

        document = dict(document)
        if document.get('source') != self.name:
            return None
        relative, url = document.get('path') or '', document.get('url') or ''
        key = document_key(self.name, relative, url)
        if not key and relative and url:
            with reg.db() as conn:
                identity = (item_key(self.name, url), self.name, relative, url)
                item = conn.execute(
                    'SELECT key FROM feed_items WHERE key=? AND kind=? AND path=? AND url=? '
                    'UNION ALL SELECT key FROM feed_item_exclusions '
                    'WHERE key=? AND kind=? AND path=? AND url=? LIMIT 1',
                    identity + identity).fetchone()
            key = item['key'] if item else ''
        snapshot = document | {'key': key}
        return failure(snapshot, reason, self.name, 'document')

    def _manual_retry(self):
        """这一轮是不是用户点的「重新翻译」,以及他点的是哪一条订阅的范围。

        意图跟着管道状态走,不由端点先写进库:它只放在 `start_pipeline` 原子写进去的
        `crawl_filter` 里,占不到管道时库里一个字节都不动(端点必须做到「忙碌拒绝不写库」)。
        真正改库的那一下在 `materialize` 里,和紧跟着的取数在同一个执行体里。
        """
        return self._pipeline_intent('translate_retry')

    def _body_retry(self):
        """这一轮是不是用户在「问题与待办」里点的「立即执行」,他点的是哪几条。

        和翻译意图同一个形状、同一个理由(见 `_manual_retry`):意图只放在 `crawl_filter` 里,
        解挂和归还额度挪到 `materialize`。
        """
        return self._pipeline_intent('fulltext_retry')

    def _pipeline_intent(self, name: str):
        """这一轮的管道状态里有没有给本类来源的这一份点名意图。

        `channel` 那一道不能省:`crawl_filter` 整条管道共用一份,而 `materialize()` 每一类来源
        各跑一次。
        """
        from kb.pipeline_state import get_state
        f = get_state().get('crawl_filter') or {}
        want = f.get(name) if isinstance(f, dict) else None
        if not isinstance(want, dict) or want.get('channel') != self.name:
            return None
        return want

    def materialize(self):
        """落 md,返回这一轮真写下去的那几篇(见 `kb.collectors` 的契约)。"""
        from kb.feeds import fulltext, translate
        from kb.feeds.sync import export
        from kb.pipeline_state import _log, _stage

        # 用户点名的那一轮:先把他点的那些放回队首,再只译这些。两件事必须挨在一起
        # (见 `translate.requeue_failed`)。
        retry = self._manual_retry()
        picked = 0
        if retry is not None:
            try:
                picked = translate.requeue_failed(
                    self.name, retry.get('source_id'), retry.get('scope_sig') or '')
                _log(f'export: 已点名 {picked} 条等待翻译的内容，这一轮只译它们')
            except translate.ScopeChanged as e:
                # 这一轮一条都不译,射程不许放开:`only_manual` 照旧是 True,点名标记已被清场,
                # 取数取到 0 条。端点那一侧有同样的校验,这一道是兜底(中间隔着整个 crawl 阶段)。
                _log(f'export: {e}')

        # 进度每 5 条报一次:_stage 每次都往只留 80 行的运行日志里写一行。
        def progress(done, total):
            if done % 5 == 0 or done == total:
                _stage('export', 'running', f'翻译外文内容 {done}/{total}')

        def fetch_progress(done, total):
            if done % 5 == 0 or done == total:
                _stage('export', 'running', f'补抓原文正文 {done}/{total}')

        # 补抓排在翻译前面:聚合型订阅的 feed 正文只是一个跳转壳,反过来就是同一条内容买两次
        # 模型调用。还排在补抓队列里的条目既不翻译也不导出(两边各认一次
        # `fulltext.queued_sql`)。没开补抓的来源在这里是空转。
        #
        # `finally` 从点名之后就开始,把补抓一起圈进来:补抓阶段抛异常也要清掉点名标记,否则
        # 下一次点重试会把残留一起译掉。进程被 kill 时它跑不到,那一档由 `requeue_failed`
        # 开工前的清场兜住(见 `translate.requeue_failed` 与 `translate.translate_pending`)。
        try:
            # 用户点名的那几条:先在写事务里按现态解除限制,再让它们排在队首(理由见
            # `_body_retry` 和 `fulltext.fetch_pending` 的 `keys`:不插队会排到队尾)。
            # 这一轮的范围照旧是整类来源、由墙钟预算封顶。
            body_retry = self._body_retry()
            named = [str(one) for one in (body_retry or {}).get('keys') or []]
            if named:
                # 意图里带的是「这几世的这几条」:身份交给 `reopen` AND 进它的 WHERE,
                # 对不上就不放回,不许拿旧授权去动新一世。
                lives = (body_retry or {}).get('lives') or {}
                opened = fulltext.reopen(named, self.name, lives=lives)
                _log(f"export: 点名放回补抓队列 {opened['released'] + opened['body']} 条"
                     f"(挂起恢复 {opened['released']} 条、额度归还 {opened['body']} 条)")
            fetched = fulltext.fetch_pending(self.name, progress=fetch_progress,
                                             keys=named)
            if note := fulltext.summarize(fetched):
                _log(f'export: {note}')
            # 摘要一路交给 export:它是这条链上最后一个报阶段状态的,只写日志的话原文取不到时
            # 阶段也会以绿色收尾。

            # 先把外文条目译成中文再落盘:vault 的 md 是索引/提取/日报共同的事实来源。这一轮
            # 没轮到的不导出,留到下一轮;翻译整个被跳过(没配 key)时照旧按原文导出。
            # 点名的那一轮只译带标记、且属于本次范围的条目(付费边界,见 `translate_pending`)。
            # 判据是「这一轮是不是点名的」,不是「点到了几条」:范围被别人译空时射程不许放开成
            # 整个来源。
            summary = translate.translate_pending(
                self.name, progress=progress, only_manual=retry is not None,
                source_id=retry.get('source_id') if retry else None)
        finally:
            # 标记是一次性的,无论成败都要收掉(留着的话下一次常规同步仍然只盯这批)。
            # 译成的那条 `_save` 自己清过了,这里收的是没译成的。
            if retry is not None:
                translate.clear_manual(self.name)
        if note := translate.summarize(summary):
            _log(f'export: {note}')
        # 翻译摘要同样交给 export(见 `sync.export`)。回执原样交上去:那几条身份是
        # `sync.export` 写文件时攒的,不许拿 `done` 之类的计数替它(见 `kb.fetch_rounds`)。
        return export(self.name, hold_untranslated=not summary['skipped'],
                      translated=summary, fetched=fetched)

    def pending(self):
        with reg.db() as c:
            return c.execute('SELECT count(*) FROM feed_items WHERE kind=? AND exported_hash<>content_hash',
                             (self.name,)).fetchone()[0]


def create_collector(name):
    if name == 'youtube':
        from kb.youtube.collector import YouTubeCollector
        return YouTubeCollector(name)
    return FeedCollector(name)
