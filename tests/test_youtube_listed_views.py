"""列频道那一行自带的播放量:收下、每天写回、排名直接用它。

**事故形态**:flat 列表的每一行本来就带播放量(频道页上那句「8.5K views」),发现时却写成
`views: 0`,再靠每轮 120 秒的逐条探测补回来 —— 每条约 12 秒,一轮只够 10 条,而候选池有
一百多条。结果是绝大多数候选一直按 0 播放量排名,排不进前十就永远轮不到核实,整个频道
从订阅那天起一条都出不来,面板上一切正常。

所以这里的断言落在**名次**和**库里那一行**上:播放量高的那条排到前面没有、第二天涨上来的
那条翻上去没有、探测那一步还去不去为已知的数字发请求。

反过来那几边一起钉:这一行没给播放量就是「不知道」(不许写成 0 冒充,也不许省掉探测);
列表的约数不许碰发布时间、简介和「是不是估算」;已完成和别的频道的条目不写。
"""
import json
import math
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from kb.collectors import FetchScope
from kb.feeds import registry as reg
from kb.youtube import admission, candidate_metadata, media, ranking, storage, sync_window, windowed_discovery
from kb.youtube.settings import of
from tests.youtube_fixture import YouTubeFixture


def video(number):
    return f'{number:011d}'


class ListedViews(YouTubeFixture):
    def setUp(self):
        super().setUp()
        self.isolate()
        self.source = self.channel()
        self.settings = reg.get_settings('youtube')
        self.scope = FetchScope()

    def listed(self, source, *rows):
        """列一次频道再入库,走的是生产那两步(`lightweight` → `storage.discover`),只是不发请求。

        `rows` 每条是 `(编号, 播放量)` 或 `(编号, 播放量, 标题)`;播放量给 `None` 就是那一行没带。
        """
        output = self.root / f"listing-{source['id']}.jsonl"
        stamp = int((datetime.now(timezone.utc) - timedelta(hours=5)).timestamp())
        lines = []
        for number, views, *title in rows:
            payload = {'_type': 'url', 'id': video(number), 'duration': 600, 'timestamp': stamp,
                       'title': title[0] if title else f'AI agent coding tutorial {number}'}
            if views is not None:
                payload['view_count'] = views
            lines.append(json.dumps(payload))
        output.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        prepared = sync_window.prepare(source, self.scope, settings=self.settings)
        entries = windowed_discovery.lightweight(output, prepared)
        storage.discover(prepared, entries)
        return entries

    def stored(self, number=1):
        return next(row for row in storage.rows() if row['video_id'] == video(number))

    def ranks(self):
        ranked = ranking.score(storage.rows([self.source['id']]), of(self.settings), self.scope)
        return {int(row['video_id']): row['score_rank'] for row in ranked}

    def test_the_count_on_the_listing_row_decides_the_rank(self):
        self.listed(self.source, (1, 120), (2, 250000))
        self.assertEqual(250000, self.stored(2)['views'])
        self.assertEqual({2: 1, 1: 2}, self.ranks(), '列表给了播放量,排名却没用上')

    def test_a_row_without_a_count_is_unknown_not_zero(self):
        """这一行没带播放量(会员专享那类)和「确实 0 次观看」是两件事,面板上也要分得开。"""
        self.listed(self.source, (1, None), (2, 0))
        unknown, zero = self.stored(1), self.stored(2)
        self.assertNotIn('views_seen_at', unknown['entry'])
        self.assertIn('views_seen_at', zero['entry'])
        shown = {item['video_id']: item['views_known'] for item in storage.listing()['items']}
        self.assertEqual({video(1): False, video(2): True}, shown)

    def test_only_a_real_number_counts_as_a_view_count(self):
        for junk in (None, True, -1, math.nan, math.inf, '8500', 2 ** 63):
            self.assertIsNone(admission.counted(junk), repr(junk))
        self.assertEqual(0, admission.counted(0))
        self.assertEqual(8500, admission.counted(8500.0))

    def test_tomorrows_listing_lifts_a_slow_starter(self):
        """发得离采集太近的那条第一天吃亏,第二天列表上的数涨了,名次就该翻上去。"""
        self.listed(self.source, (1, 90), (2, 40000))
        self.assertEqual({2: 1, 1: 2}, self.ranks())
        self.assertEqual([], self.listed(self.source, (1, 900000), (2, 41000)), '已知条目被重复交回了')
        row = self.stored(1)
        self.assertEqual((900000, 900000), (row['views'], row['entry']['views']))
        self.assertEqual({1: 1, 2: 2}, self.ranks(), '第二天的播放量没有写回,慢热的那条永远翻不上来')

    def test_a_listing_without_the_count_keeps_yesterdays(self):
        self.listed(self.source, (1, 5000))
        self.listed(self.source, (1, None))
        self.assertEqual(5000, self.stored()['views'], '这一轮没看到播放量,不许把已知的清成 0')

    def test_the_rounded_count_leaves_dates_and_description_alone(self):
        """约数只换播放量:发布时间、简介、「是不是估算」、精确快照时间一个字都不许动。"""
        precise = {**self.entry(views=5000), 'metadata_checked_at': 1.0}
        prepared = sync_window.prepare(self.source, self.scope, settings=self.settings)
        with patch.object(storage, 'snapshot', side_effect=lambda entry: entry):
            storage.discover(prepared, [precise])
        self.listed(self.source, (1, 9100))
        entry = self.stored()['entry']
        self.assertEqual(9100, entry.pop('views'))
        self.assertIsInstance(entry.pop('views_seen_at'), float)
        self.assertEqual({key: value for key, value in precise.items() if key != 'views'}, entry)

    def test_a_guess_keeps_being_a_guess(self):
        self.listed(self.source, (1, 300))
        before = self.stored()['entry']
        self.listed(self.source, (1, 700))
        after = self.stored()['entry']
        self.assertTrue(after['approximate'])
        self.assertEqual((before['published'], ''), (after['published'], after['description']))

    def test_finished_and_other_channels_rows_are_not_written(self):
        other = self.channel(2)
        self.listed(self.source, (1, 300), (2, 300))
        storage.update(video(1), state='ready')
        self.listed(self.source, (1, 99999))
        self.assertEqual(300, self.stored(1)['views'], '已完成的那条被改了')
        prepared = {**sync_window.prepare(other, self.scope, settings=self.settings),
                    'discovery_views': {video(2): 88888}}
        storage.discover(prepared, [])
        self.assertEqual(300, self.stored(2)['views'], '别的频道的列表写了不属于它的条目')

    def test_exact_metadata_still_lands_after_the_count_was_written_back(self):
        """写回之后那份 entry 还得是 `refresh_metadata` 认得出的文本,否则精确元数据从此写不进去。"""
        self.listed(self.source, (1, 300))
        self.listed(self.source, (1, 700))
        row = self.stored()
        exact = admission.calibrate(row, {'timestamp': int(time.time()) - 7200, 'view_count': 734,
                                          'description': 'An AI workflow walkthrough'})
        self.assertEqual(734, exact['views'], '事实值没有换掉列表的约数')
        self.assertTrue(storage.refresh_metadata(row, exact))
        self.assertEqual((734, 'An AI workflow walkthrough'),
                         (self.stored()['views'], self.stored()['entry']['description']))

    def test_metadata_without_a_count_keeps_the_listed_one(self):
        self.listed(self.source, (1, 8500))
        exact = admission.calibrate(self.stored(), {'timestamp': int(time.time()) - 7200})
        self.assertEqual(8500, exact['views'])

    def test_a_guess_without_a_count_cannot_wipe_one_with(self):
        """同一条视频被第二个频道列出来、而那一行没带播放量:已经知道的那个数留着。"""
        self.listed(self.source, (1, 4200))
        self.listed(self.channel(2), (1, None, 'AI agent coding tutorial, retitled'))
        row = self.stored()
        self.assertEqual((4200, 4200), (row['views'], row['entry']['views']))
        self.assertEqual(2, len(row['owners']), '第二个频道的归属没有记上')

    def test_another_channels_first_listing_still_updates_a_verified_video(self):
        """一条已经核实过的视频被第二个频道**头一次**列出来:精确的那份 entry 原样留着
        (估算不盖精确),可这一行带来的播放量要写进去 —— 「这一轮交回过它」不等于「写了它」。"""
        precise = {**self.entry(views=5000), 'metadata_checked_at': 1.0}
        prepared = sync_window.prepare(self.source, self.scope, settings=self.settings)
        with patch.object(storage, 'snapshot', side_effect=lambda entry: entry):
            storage.discover(prepared, [precise])
        self.assertEqual(1, len(self.listed(self.channel(2), (1, 9100, 'Retitled by the listing'))),
                         '前提:第二个频道没见过这一条,它是当新条目交回来的')
        row = self.stored()
        self.assertEqual((9100, 2), (row['views'], len(row['owners'])))
        entry = row['entry']
        self.assertEqual(9100, entry.pop('views'))
        self.assertIsInstance(entry.pop('views_seen_at'), float)
        self.assertEqual({key: value for key, value in precise.items() if key != 'views'}, entry)

    def test_a_verified_entry_handed_in_keeps_its_own_count(self):
        """**反过来钉一边**:这一轮自己交回的精确条目带的是刚核实的事实值,同一轮列表上的
        约数不许盖它。"""
        precise = {**self.entry(views=8512), 'metadata_checked_at': 1.0}
        prepared = {**sync_window.prepare(self.source, self.scope, settings=self.settings),
                    'discovery_views': {precise['video_id']: 8500}}
        storage.discover(prepared, [precise])
        row = self.stored()
        self.assertEqual((8512, 8512), (row['views'], row['entry']['views']))
        self.assertNotIn('views_seen_at', row['entry'])

    def test_a_guess_with_a_count_replaces_one_without(self):
        """反过来那一边:带着播放量来的估算照旧盖掉不知道的那份,`views` 列跟着走。"""
        self.listed(self.source, (1, None))
        self.listed(self.channel(2), (1, 6100, 'AI agent coding tutorial, retitled'))
        row = self.stored()
        self.assertEqual((6100, 6100, 'AI agent coding tutorial, retitled'),
                         (row['views'], row['entry']['views'], row['entry']['title']))

    def refreshed(self):
        probed = []

        def probe(row, *arguments, **options):
            probed.append(int(row['video_id']))
            return {'timestamp': int(time.time()) - 7200, 'view_count': 4321, 'duration': 600}

        with patch.object(media, 'probe', side_effect=probe):
            prepared = candidate_metadata.refresh(storage.rows([self.source['id']]), self.settings, self.scope,
                                                  time.monotonic() + 30, lambda: False)
        return probed, prepared['stats']

    def test_nothing_is_probed_for_a_count_the_listing_just_gave(self):
        self.listed(self.source, (1, 300), (2, 500))
        probed, stats = self.refreshed()
        self.assertEqual(([], 2, 0), (probed, stats['reused'], stats['pending']))

    def test_a_row_the_listing_said_nothing_about_is_still_probed(self):
        """反过来那一边:不知道播放量的照旧探,拿到的事实值照旧落库。"""
        self.listed(self.source, (1, 300), (2, None))
        probed, stats = self.refreshed()
        self.assertEqual(([2], 1, 1), (probed, stats['reused'], stats['refreshed']))
        self.assertEqual(4321, self.stored(2)['views'])

    def test_a_count_seen_too_long_ago_is_probed_again(self):
        self.listed(self.source, (1, 300))
        row = self.stored()
        self.assertTrue(candidate_metadata.fresh(row))
        later = row['entry']['views_seen_at'] + candidate_metadata.TTL_SECONDS + 1
        self.assertFalse(candidate_metadata.fresh(row, now=later))
