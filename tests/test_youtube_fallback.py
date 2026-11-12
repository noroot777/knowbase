"""增量轻量列表与显式日期详细发现、估算数据的写入保护、窗口收口及列频道解析。

**为什么写入保护要有「反过来」那一条**:两条发现路给的东西不一样,逐条解析带真实播放量和
发布时间,flat 列举只有粗日期和 `views=0`。只钉「精确能覆盖估算」是不够的 —— 真正会静默
丢数据的是另一个方向:精确数据先进库,下一轮普通同步的 flat 列表又列到同一条。

**为什么窗口判断要钉「非估算条目不走它」**:逐条解析来的条目在 `ranking.rejection` 已经过了
同一道窗口。两处各判一遍的话,口径就有两份,改一处另一处不跟着走。

工具链(版本比较、装新版怎么不碰正在用的那份)在 `tests/test_youtube_toolchain.py`。
"""
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from kb.collectors import FetchScope
from kb.feeds import fetching, registry as reg
from kb.feeds.fetching import FeedError
from kb.youtube.ranking import TZ
from kb.youtube import (admission, collector, discovery, login, media, notes, products,
                        ranking, storage, sync_window, windowed_discovery)
from kb.youtube.settings import of
from tests.youtube_fixture import YouTubeFixture

class DiscoveryFallback(YouTubeFixture):
    """**全程带登录态**:普通一轮走增量轻量列表,指定日期那一轮逐条解析,公开那份 Atom 不再有入口。

    仓库主人两次点名(「那就全程登录态吧」、「改成 daily-report 那种」),性能代价也如实
    报过、他没收回。所以这里的判据不是「哪条路先成功」,而是**这一轮里公开请求一次都不许
    发出去** —— 发现入口和归属解析两处都算。
    """

    def setUp(self):
        super().setUp()
        self.source = self.channel()
        # handle 订阅:地址里没有 UC…,库里也没缓存过 —— 归属要靠工具自己报的那一份。
        self.handle = self.channel(2, url='https://www.youtube.com/@ai-handle')
        # 主路(带登录态逐条解析)的返回样本:真实日期、真实播放量,没有估算标记。
        self.detailed = [{'video_id': f'{number:011d}', 'title': f'AI agents {number}',
                          'published': (datetime.now(TZ) - timedelta(hours=number)).isoformat(),
                          'description': 'An AI agent writes code.', 'views': 1000 * number,
                          'duration': 700.0 + number, 'channel_id': 'UC' + f'{number:022d}',
                          'url': f'https://www.youtube.com/watch?v={number:011d}'}
                         for number in range(1, 3)]

    def flat(self, owners):
        """照 `--flat-playlist` 的样子印几行,`owners` 是每一行里工具报的归属(空串 = 没报)。"""
        lines = [json.dumps({'_type': 'url', 'id': f'{number:011d}', 'channel_id': owner,
                             'title': f'AI news {number}', 'duration': 600.0 + number,
                             'timestamp': time.time() - 3600 * number})
                 for number, owner in enumerate(owners, 1)]
        lines.append('[download] Finished downloading playlist: fixture')

        def listed(arguments, path, deadline, stopped, **options):
            output = media.unique(path)
            output.write_text('\n'.join(lines))
            return output
        return listed

    def test_a_logged_in_round_never_sends_a_public_request(self):
        """**全程登录态的判据只有一条:这一轮一个无登录态请求都没发出去。**

        原来是「先试公开订阅,失败再带登录态」—— 那每轮都先付一次 404 的风险(那批 47/48
        就是这么来的)和一次重试的时间,而用户要的是另一件事。这里连 handle 订阅一起钉:
        它的归属原先要先解析一次公开主页,**带登录态的工具因此可能还没起跑就被公开请求
        拦住**。归属以工具自己报的那一份为准;工具没报时退回地址里那一份,不许留空也不许
        为它去发请求。
        """
        reported = ['UC' + f'{number:022d}' for number in range(1, 4)]
        for source, owners, expected, label in (
                (self.source, ['', '', ''], [self.source['url'][-24:]] * 3, '/channel/UC… 订阅、工具没报归属'),
                (self.handle, reported, reported, 'handle 订阅、工具报了归属')):
            with self.subTest(source=label):
                asked = []
                prepared = sync_window.prepare(source, FetchScope(), datetime.now(timezone.utc))
                with patch.object(fetching, 'request', side_effect=lambda url, **kwargs: asked.append(url)), \
                        patch.object(media, 'detailed_videos') as detailed, \
                        patch.object(media, 'ytdlp', side_effect=self.flat(owners)) as listing:
                    entries = discovery.fetch(prepared, {'youtube': {}})
                self.assertEqual([], asked, '带登录态的那一轮不许发无登录态请求')
                detailed.assert_not_called()
                listing.assert_called_once()
                self.assertEqual(expected, [entry['channel_id'] for entry in entries])

    def test_lightweight_logged_in_listing_does_not_expand_details(self):
        """普通一轮只列 flat、不逐条展开;flat 给不出的那几项如实标成「估算」,等核实。"""
        prepared = sync_window.prepare(self.source, FetchScope(), datetime.now(timezone.utc))
        with patch.object(media, 'detailed_videos') as detailed, \
                patch.object(media, 'ytdlp', side_effect=self.flat(['', '', ''])) as listing:
            entries = discovery.fetch(prepared, {'youtube': {}})
        detailed.assert_not_called()
        self.assertIn('--flat-playlist', listing.call_args.args[0])
        self.assertEqual(3, len(entries))
        self.assertTrue(all(entry['approximate'] for entry in entries))
        self.assertEqual([0, 0, 0], [entry['views'] for entry in entries])
        self.assertEqual(['', '', ''], [entry['description'] for entry in entries])

    def test_ranged_round_refuses_guesses_but_still_takes_the_logged_in_path(self):
        """**显式日期范围那一轮只禁「估算」那一条,不是禁掉所有退路。**

        在这之前整条退路一起禁:主路取不到的那一轮,这个频道颗粒无收 —— 连库里既有候选
        都不处理(审查实测入选 0、处理 0)。逐条解析拿的是真实日期,那一轮正该走它。
        反过来钉一边:估算那条在这一轮仍然一次都不许起。
        """
        with patch.object(media, 'detailed_videos', return_value=self.detailed), \
                patch.object(windowed_discovery, 'fetch') as listing:
            entries = discovery.fetch(self.source, {'youtube': {}}, estimates=False)
        listing.assert_not_called()
        self.assertEqual(2, len(entries))
        self.assertTrue(all('approximate' not in entry for entry in entries),
                        '这条路的日期是真的,不许打估算标记')
        with patch.object(media, 'detailed_videos', side_effect=RuntimeError('没解析出带发布时间的视频')), \
                patch.object(windowed_discovery, 'fetch') as listing:
            with self.assertRaises(FeedError) as raised:
                discovery.fetch(self.source, {'youtube': {}}, estimates=False)
        listing.assert_not_called()
        self.assertIn('没解析出带发布时间的视频', str(raised.exception))

    def test_listing_gets_the_budget_without_first_waiting_for_details(self):
        with patch.object(discovery.time, 'monotonic', return_value=100), \
                patch.object(media, 'detailed_videos') as detailed, \
                patch.object(windowed_discovery, 'fetch', return_value=[]) as listing:
            discovery.fetch(self.source, {'youtube': {}}, timeout=6)
        self.assertEqual(106, listing.call_args.args[2])
        detailed.assert_not_called()

    def test_listing_failure_is_visible_without_expensive_fallback(self):
        with patch.object(media, 'detailed_videos') as detailed, \
                patch.object(windowed_discovery, 'fetch', side_effect=RuntimeError('没列出任何视频')):
            with self.assertRaises(FeedError) as raised:
                discovery.fetch(self.source, {'youtube': {}})
        detailed.assert_not_called()
        for fragment in ('带登录态增量轻量列表', '没列出任何视频'):
            self.assertIn(fragment, str(raised.exception))


class DiscoveryBudget(YouTubeFixture):
    """**预算要按主路真实的速度定。**

    全程登录态之后每一轮都是逐条解析、单频道半分钟一档(实测每条约 4.3 秒)。单频道预算
    还按原来的 20 秒给的话,乘上它那一段比例只剩十几秒,`media.run` 在它解析完之前就按
    超时掐掉 —— 面板上看是「都没取到」,而它其实差的只是时间。
    """

    def checked_channels(self, total, offset=0):
        """造 `total` 个启用频道(别的全停用),跑一轮,回报每个频道拿到的发现预算。

        `offset` 让同一个用例里多跑几轮时频道地址不撞 —— `isolate()` 只是停用,
        地址仍然占着,重名会被 `save_subscription` 直接拒掉。
        """
        self.isolate()
        sources = [self.channel(offset + number) for number in range(1, total + 1)]
        seen = []

        def record(source, settings, timeout, estimates, notes=None):
            seen.append(timeout)
            return []

        with patch.object(collector.discovery, 'fetch', side_effect=record), \
                patch.object(login, 'readiness', return_value={'ready': True, 'message': ''}), \
                patch.object(collector.notes, 'available', return_value=(True, '')):
            summary = collector.collect(FetchScope())
        return sources, seen, summary

    def test_a_single_channel_round_still_checks_that_channel(self):
        """**额度正好够的那一轮,第一批不许被自己的闸拦住。**

        待查频道数 ≤ 并发数时额度正好是一批的量,「剩下的时间够不够再跑一整批」这道闸
        在第一批就差那几微秒 —— 结果是一轮一个频道都没查、全进 `skipped`,而面板上只说
        「部分频道未轮到」。判据落在**后果**上:查了几个、漏了几个。
        """
        for total in (1, 4):
            with self.subTest(total=total):
                sources, seen, summary = self.checked_channels(total, offset=100 * total)
                self.assertEqual(total, len(seen))
                self.assertEqual(total, summary['checked'])
                self.assertEqual(0, summary['skipped'], '一个都不许静默留到下一轮')

    def test_each_channel_gets_a_bounded_precise_window_listing_budget(self):
        sources, seen, summary = self.checked_channels(5, offset=900)
        self.assertEqual(len(sources), len(seen), '每个频道都该被查一次')
        self.assertEqual({collector.DISCOVERY_PER_SOURCE}, set(seen), '单频道预算只有一份口径')
        self.assertEqual(180, collector.DISCOVERY_PER_SOURCE)
        self.assertEqual(collector.DISCOVERY_CEILING,
                         collector.discovery_budget(len(sources)))


class PartialListing(YouTubeFixture):
    """**一条视频受限、或者预算在第 7 条上到点,前面列到的那几条照旧要收下。**

    审查用两个真实子进程复现过:第一条正常视频整行印了出来,第二条报私有并以 1 退出 ——
    整份输出被删掉,显式日期那一轮这个频道颗粒无收。这里钉的是它在**整轮层面**的后果:
    列到的入库、这条订阅不算失败、而「没列完」这句话要留在面板上(口径同 `feeds.sync`
    的 `partial`:记成 error 会显示「连接失败」并让它进退避,而它明明带回了东西)。
    条目层面那一半在 `tests/test_youtube_media.py`。
    """

    def one_round(self, note=''):
        self.isolate()
        source = self.channel(300 if note else 301)
        # 同步过的老订阅:没成功过的频道走首次 3 天起点,窗口外那条在入库之前就被滤掉了。
        previous = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        with reg.db() as connection:
            connection.execute('UPDATE subscriptions SET last_success=? WHERE id=?', (previous, source['id']))
        source = reg.subscription('youtube', source['id'])

        def fetch(selected, settings, timeout, estimates, notes=None):
            if note:
                notes.append(note)
            # 刻意给一条窗口外的:这一轮不必真处理它,判据落在「入库了没有」上。
            return [self.entry(1, hours=24 * 60)]

        with patch.object(collector.discovery, 'fetch', side_effect=fetch), \
                patch.object(login, 'readiness',
                             return_value={'ready': True, 'message': '', 'browser': 'chrome'}), \
                patch.object(collector.notes, 'available', return_value=(True, '')):
            summary = collector.collect(FetchScope())
        return source, summary

    def test_a_truncated_listing_is_stored_and_said_out_loud_without_a_failure(self):
        note = '只列到 1 条就中断了：yt-dlp 执行失败：ERROR: Private video'
        source, summary = self.one_round(note)
        self.assertEqual([note], [item['reason'] for item in summary['partial']])
        self.assertEqual(['频道 300'], [item['title'] for item in summary['partial']])
        self.assertEqual([], summary['errors'], '没列完不是失败,不许让它进退避重试')
        self.assertEqual([], summary['succeeded_ids'])
        self.assertEqual(source['last_success'], reg.subscription('youtube', source['id'])['last_success'])
        self.assertIn('没列完', summary['message'], '面板上要看得出这个频道停在半路')
        self.assertIn('Private video', summary['message'], '原话要带上,那是唯一的线索')
        self.assertEqual(1, len(storage.rows([source['id']])), '列到的那条照旧入库')

    def test_a_complete_listing_says_nothing(self):
        """反过来钉一边:正常列完的那一轮面板上一个字都不许多。"""
        source, summary = self.one_round()
        self.assertEqual([], summary['partial'])
        self.assertNotIn('没列完', summary['message'])
        self.assertEqual(1, len(storage.rows([source['id']])))
        self.assertEqual([str(source['id'])], summary['succeeded_ids'])


class EstimateNeverOverwritesFacts(YouTubeFixture):
    def setUp(self):
        super().setUp()
        self.source = self.channel()
        self.precise = {**self.entry(1, hours=30, views=5000)}
        self.guess = {'video_id': self.precise['video_id'], 'url': self.precise['url'],
                      'title': self.precise['title'], 'channel_id': '', 'description': '',
                      'published': datetime.now(timezone.utc).isoformat(),
                      'views': 0, 'approximate': True, 'duration': 600.0}

    def stored(self):
        row = storage.rows()[0]
        return row['views'], row['entry'].get('approximate'), row['entry']['published']

    def test_guess_arriving_second_keeps_the_real_numbers(self):
        storage.discover(self.source, [self.precise])
        storage.discover(self.source, [self.guess])
        views, approximate, published = self.stored()
        self.assertEqual(5000, views, '估算把真实播放量清成 0 了,候选榜下一轮就找不到它')
        self.assertIsNone(approximate)
        self.assertEqual(self.precise['published'], published)

    def test_the_listing_says_the_view_count_is_unknown_instead_of_zero(self):
        """**估出来的 `views=0` 是「读不到」,面板不能把它显示成「没人看」。**

        列表那一行没给播放量时写下的 0 不是事实。榜单那一行带上这面旗,前端才知道这条是
        估出来的(日期要标「估算」、播放量要标「约」或「未知」);「知不知道播放量」本身由
        `views_known` 说,见 `tests/test_youtube_listed_views.py`。
        反过来钉一边:精确那条不许带旗,否则真实的 0 播放量也被说成未知。
        """
        storage.discover(self.source, [self.guess])
        self.assertTrue(storage.listing()['items'][0]['approximate'])
        storage.discover(self.source, [self.precise])
        self.assertFalse(storage.listing()['items'][0]['approximate'])

    def test_facts_arriving_second_do_overwrite_the_guess(self):
        """反过来钉一边:精确数据照旧覆盖估算 —— 否则核实元数据或指定日期补抓之后那条永远停在估算值上。"""
        storage.discover(self.source, [self.guess])
        self.assertEqual((0, True, self.guess['published']), self.stored())
        storage.discover(self.source, [self.precise])
        self.assertEqual((5000, None, self.precise['published']), self.stored())


class FactsReplaceEstimates(YouTubeFixture):
    """事实日期一到手就要换掉估算值,**并且重判一次资格**。

    审查定点冒烟复现过:库里一条估 2026-10-27、实际 2026-10-25 的候选,在
    `since=until=2026-10-27` 的补抓里一路走到成品,日期还是 10-27 —— 既收进了别的
    日期的视频,又把估出来的日子当成发布日期落了库。
    **`fallback=False` 挡不住这一类**:它只拦住这一轮新增估算候选,库里上一轮留下的
    那些照旧会被挑中。所以闭环必须在「第一次见到真实时间」那一刻,而不是在发现那一头。
    """

    def setUp(self):
        super().setUp()
        self.isolate()
        self.source = self.channel()

    def guessed(self, published):
        entry = {**self.entry(), 'published': published, 'views': 0, 'approximate': True}
        storage.discover(self.source, [entry])
        return entry

    def stored(self):
        row = storage.rows([self.source['id']])[0]
        return row['entry']['published'][:10], row['entry'].get('approximate'), row['views']

    def test_calibrate_replaces_the_date_the_flag_and_the_view_count(self):
        entry = self.guessed('2026-10-27T10:00:00+08:00')
        calibrated = admission.calibrate({'entry': entry},
                                         {'upload_date': '20261025', 'view_count': 4200})
        self.assertEqual('2026-10-25', calibrated['published'][:10])
        self.assertNotIn('approximate', calibrated, '标记留着的话下一轮还会被当成估算条目')
        self.assertEqual(4200, calibrated['views'], 'flat 列表给的 0 不是「没人看」,是「不知道」')
        self.assertEqual(entry['title'], calibrated['title'], '其余字段照旧')

    def test_unreadable_date_defers_and_stays_reprobeable(self):
        """**读不出事实时间既不放行也不永久排除。** 放行会让一个估出来的日子落库,
        永久排除会把一条好视频钉死在错判上。"""
        for metadata in ({}, {'timestamp': 0}, {'timestamp': True},
                         {'upload_date': '2026-10-26'}, {'upload_date': '不是日期'}):
            with self.subTest(metadata=metadata):
                self.assertIsNone(admission.calibrate({'entry': {}}, metadata))
        self.assertEqual(('window', 'deferred'), (admission.UNDATED.code, admission.UNDATED.state))
        self.assertGreater(admission.UNDATED.retry_seconds, 0)
        self.assertIn('window', admission.TEMPORARY, 'deferred 的 code 不在重探清单里就再也不会复查')

    def test_recalibrate_only_touches_rows_still_marked_as_estimates(self):
        """判据待在语句自己的 WHERE 里。**0 行不是失败** —— 那说明别人已经校准过了。"""
        entry = self.guessed('2026-10-27T10:00:00+08:00')
        fact = {**entry, 'published': '2026-10-25T09:00:00+08:00', 'views': 77}
        fact.pop('approximate')
        storage.recalibrate(entry['video_id'], fact)
        self.assertEqual(('2026-10-25', None, 77), self.stored())
        # 再来一次:库里那条已经不是估算了,这一下什么都不该改。
        storage.recalibrate(entry['video_id'], {**fact, 'published': '2020-01-01T00:00:00+08:00', 'views': 1})
        self.assertEqual(('2026-10-25', None, 77), self.stored())

    def test_ranged_round_rejects_a_video_whose_real_date_is_another_day(self):
        """端到端:指定前一天补抓,候选估在前一天而实际在前两天 —— 不许产出成品,
        库里的日期也要换成事实值。**这是审查冒烟的那一例。**

        日期按今天往回推,不写死:写死的那一版过了几天,事实日期就落出 7 天窗口和订阅
        历史下界,后半段「换成普通一轮能回来」随之红掉,而代码一个字没动。"""
        guessed = (datetime.now(TZ) - timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        actual = guessed - timedelta(days=1)
        entry = self.guessed(guessed.isoformat())
        metadata = {'id': entry['video_id'], 'duration': 600, 'language': 'en',
                    'upload_date': actual.strftime('%Y%m%d'), 'view_count': 4200}
        summary = {'added': 0, 'processed': 0, 'errors': [], 'message': '', 'stopped': False}
        settings = reg.get_settings('youtube')
        scope = FetchScope(since=guessed.date().isoformat(), until=guessed.date().isoformat())
        ranking.score(storage.rows(), of(settings), scope)
        with patch.object(notes, 'available', return_value=(True, '')), \
                patch.object(media, 'probe', return_value=metadata), \
                patch.object(media, 'obtain') as obtain, patch.object(notes, 'build') as build:
            collector.process(storage.rows(), settings, scope, summary, time.monotonic() + 30)
        obtain.assert_not_called()
        build.assert_not_called()
        self.assertEqual(0, summary['processed'])
        row = storage.rows([self.source['id']])[0]
        self.assertEqual(actual.date().isoformat(), row['entry']['published'][:10], '事实日期必须落库')
        self.assertNotIn('approximate', row['entry'])
        # **「这一轮不要」不是「永久不要」**:写成 excluded 的话,下一轮普通同步里
        # `rejection` 那道 `state=='excluded' and not force` 会直接拒掉它,它再也回不来。
        # 落的状态还必须和 `score()` 对同一类拒绝写的那个**一致**(`filtered`),
        # 否则「这一轮没进」在两处是两个状态,恢复路径也就只有一条能走通。
        self.assertEqual('filtered', row['state'])
        self.assertIn('指定日期范围', row['reason'])
        # **接着钉住它真能回来**:换成普通一轮(事实日期两天前,落在默认 7 天窗口里),
        # 同一条候选重新进榜 —— 这是「放宽窗口/换一天还能收」那半边。
        revived = ranking.score(storage.rows(), of(settings), FetchScope())
        self.assertEqual([entry['video_id']], [item['video_id'] for item in revived])
        self.assertEqual('candidate', storage.rows([self.source['id']])[0]['state'])

    def test_one_owner_losing_on_dates_does_not_speak_for_the_others(self):
        """**同一条视频挂在两条订阅下时,一个归属失格不等于这条视频失格。**

        新加的那条订阅历史下界是一天前,老订阅是六天前;视频真实发布时间三天前。代表
        归属(权重高的那条新订阅)按日期该拒,老订阅本来收得到 —— 只重判代表那一个
        归属的话,这条视频会被**全局**判掉:下一轮只同步老订阅时入选 0、处理 0,而且
        状态写成 excluded 之后连放宽窗口都救不回来(审查冒烟的那一例)。
        """
        real = datetime.now(timezone.utc) - timedelta(days=3)
        newer = self.channel(2, youtube={'score_multiplier': 2.0})
        # 下界是 `YYYY-MM-DD`(`reg.history_floor` 会自己再往前推 HISTORY_DAYS 天,
        # 这里要的是最终那个日子,所以直接写)。
        def floor_at(days):
            return (datetime.now(TZ) - timedelta(days=days)).date().isoformat()
        with reg.db() as connection:
            connection.execute('UPDATE subscriptions SET history_floor=? WHERE id=?',
                               (floor_at(1), newer['id']))
            connection.execute('UPDATE subscriptions SET history_floor=? WHERE id=?',
                               (floor_at(6), self.source['id']))
        entry = {**self.entry(), 'published': datetime.now(timezone.utc).isoformat(),
                 'views': 0, 'approximate': True}
        for source in (self.source, newer):
            storage.discover(source, [entry])
        metadata = {'id': entry['video_id'], 'duration': 600, 'language': 'en',
                    'timestamp': int(real.timestamp()), 'view_count': 4200}
        settings = reg.get_settings('youtube')
        ranked = ranking.score(storage.rows(), of(settings), FetchScope())
        self.assertEqual(newer['id'], ranked[0]['source_id'], '代表该是权重高的那条新订阅')
        summary = {'added': 0, 'processed': 0, 'errors': [], 'message': '', 'stopped': False}
        with patch.object(notes, 'available', return_value=(True, '')), \
                patch.object(media, 'probe', return_value=metadata), \
                patch.object(media, 'obtain', return_value={'origin': 'uploaded_captions', 'language': 'en',
                    'segments': [{'start': 0, 'end': 600, 'text': 'An AI agent writes and verifies code.'}]}), \
                patch.object(notes, 'build', return_value={'url': entry['url'], 'title': '中文标题',
                    'summary': '摘要', 'body': '正文', 'published': real.isoformat()}), \
                patch.object(products, 'certify', return_value='ok'):
            # **喂进去的必须是排过名那一份**(生产里就是 `collector.collect` 的做法):
            # 那里头每条已经换成了代表归属,拿 `storage.rows()` 顶替等于把这条用例
            # 退化成「判了老订阅一次」,代表是谁压根没进执行路径。
            collector.process(ranked, settings, FetchScope(), summary, time.monotonic() + 30)
        self.assertEqual(1, summary['processed'], '老订阅合格,这条视频就该继续处理')
        row = storage.rows([self.source['id']])[0]
        self.assertNotEqual('excluded', row['state'], '日期类拒绝不许写成永久排除')
        self.assertEqual(self.source['id'], row['source_id'])

    def test_plain_round_keeps_a_video_whose_real_date_is_inside_the_window(self):
        """反过来钉一边:事实日期落在窗口里的那条照旧往下走,别把闭环写成一道死闸。"""
        entry = self.guessed('2026-10-27T10:00:00+08:00')
        recent = datetime.now(timezone.utc) - timedelta(days=1)
        metadata = {'id': entry['video_id'], 'duration': 600, 'language': 'en',
                    'timestamp': int(recent.timestamp()), 'view_count': 99}
        summary = {'added': 0, 'processed': 0, 'errors': [], 'message': '', 'stopped': False}
        settings = reg.get_settings('youtube')
        ranking.score(storage.rows(), of(settings), FetchScope())
        with patch.object(notes, 'available', return_value=(True, '')), \
                patch.object(media, 'probe', return_value=metadata), \
                patch.object(media, 'obtain', return_value={'origin': 'uploaded_captions', 'language': 'en',
                    'segments': [{'start': 0, 'end': 600, 'text': 'An AI agent writes and verifies code.'}]}), \
                patch.object(notes, 'build', return_value={'url': entry['url'], 'title': '中文标题',
                    'summary': '摘要', 'body': '正文', 'published': entry['published']}), \
                patch.object(products, 'certify', return_value='ok'):
            collector.process(storage.rows(), settings, FetchScope(), summary, time.monotonic() + 30)
        self.assertEqual(1, summary['processed'])
        row = storage.rows([self.source['id']])[0]
        self.assertEqual(recent.astimezone(admission.TZ).date().isoformat(), row['entry']['published'][:10])
        self.assertEqual(99, row['views'])


class ChannelListing(YouTubeFixture):
    def setUp(self):
        super().setUp()
        self.source = self.channel()

    def listing(self, payload):
        def fake(arguments, output, *rest, **kwargs):
            self.arguments, self.kwargs = arguments, kwargs
            # 真实现返回「这次调用自己的」那一份(`media.unique`),消费方认返回值。
            actual = media.unique(output)
            actual.write_text(payload, encoding='utf-8')
            return actual
        return fake

    def test_parses_json_lines_and_asks_for_a_flat_playlist(self):
        lines = '\n'.join([
            'WARNING: 这一行不是 JSON,要跳过',
            json.dumps({'id': '12345678901', 'title': '一', 'duration': 600.0}),
            json.dumps({'id': '12345678901', 'title': '重复的,只算一条'}),
            json.dumps({'id': 'too-short', 'title': '坏 id'}),
            json.dumps({'id': '12345678902', 'title': '二', 'duration': 'bad'}),
            '{坏 JSON',
        ])
        with patch.object(media, 'ytdlp', side_effect=self.listing(lines)):
            entries = media.channel_videos(self.source, {'youtube': {}}, time.monotonic() + 5,
                                           lambda: False, limit=20)
        self.assertEqual(['12345678901', '12345678902'], [item['video_id'] for item in entries])
        self.assertEqual([600.0, None], [item['duration'] for item in entries])
        self.assertIn('--flat-playlist', self.arguments)
        self.assertEqual(['--playlist-end', '20'],
                         self.arguments[self.arguments.index('--playlist-end'):][:2])
        self.assertTrue(self.kwargs['playlist'], '不展开播放列表就列不出频道')
        self.assertEqual('chrome', self.kwargs['spec'])
        self.assertTrue(self.arguments[-1].endswith('/videos'))

    def test_listing_nothing_raises_instead_of_reporting_an_empty_channel(self):
        """**真空频道和列举失败在这条路上分不开。** 抛的代价是重列一次,漏报的代价是这个
        频道从此「今天没有新内容」,而面板上一切正常。"""
        with patch.object(media, 'ytdlp',
                          side_effect=self.listing('WARNING: cannot decrypt v10 cookies: no key found')):
            with self.assertRaises(RuntimeError) as caught:
                media.channel_videos(self.source, {'youtube': {}}, time.monotonic() + 5, lambda: False)
        # **工具原话要跟着异常走。** 只报「没有列出任何视频」的话,`login.classify`
        # 就看不出这其实是 cookie 读不出来 —— 用户会被送去反复登录,而钥匙串那一头没人碰。
        self.assertIn('没有从', str(caught.exception))
        self.assertIn('no key found', str(caught.exception))
        self.assertEqual('cookie_unreadable', login.classify(str(caught.exception)))
