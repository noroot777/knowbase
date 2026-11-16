"""YouTube 一轮同步交给面板的那段话:第一行结论,一件事一行,失败明细先说一句人话原因。

事故形态(用户原话「报错太啰嗦了，格式也不好，看上去一头雾水」):统计、三段耗时、元数据缓存计数、
「1 个频道处理失败」、两段超长跳过、一段 JS 挑战提醒,全拿分号串成一段红字;失败明细直接贴 yt-dlp
原文(可执行文件的绝对路径、`Extracting cookies`、同一句警告重复两遍),真正的原因是网络断了,
一个字都没说。

后果断言落在「面板那几行字」上:第一行是什么、告警是不是各占一行、失败那一条先说的是什么。
反过来钉一边:认不出原因的照旧只露原文,只重试过一次的网络抖动、服务端回了话的 503 都不算「连不上」。
"""

import unittest
from unittest.mock import patch

from kb.collectors import FetchScope
from kb.youtube import collector, discovery, login, report
from kb.youtube.diagnosis import ToolFailure
from tests.youtube_fixture import YouTubeFixture

#: 那一轮 Emergence AI 的原文(只摘警告与错误行,路径换成了 yt-dlp)。
GAVE_UP = ' | '.join((
    'Extracting cookies from chrome',
    'WARNING: [youtube:tab] [SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol '
    '(_ssl.c:1016). Retrying (1/1)...',
    'WARNING: [youtube:tab] UCpXQCYta42oRapc2l-MvnPQ/videos: Unable to download webpage: [SSL: '
    'UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1016). Giving up after 1 retries',
    'ERROR: [youtube:tab] UCpXQCYta42oRapc2l-MvnPQ: Playlists that require authentication may not extract '
    'correctly without a successful webpage download.'))


def summary(**values):
    base = {'checked': 48, 'processed': 7, 'added': 7, 'errors': [], 'message': '',
            'timings': {'discovery_seconds': 279.14, 'metadata_seconds': 41.57, 'processing_seconds': 900.16},
            'metadata': {'reused': 151, 'refreshed': 1, 'pending': 4, 'failed': 0}}
    return {**base, **values}


class Lines(unittest.TestCase):
    def test_conclusion_first_then_one_line_per_thing_then_statistics(self):
        told = summary(errors=[{'title': 'Emergence AI', 'reason': GAVE_UP}])
        report.say(told, report.budget_spent(False, 900))
        report.say(told, 'Lex Fridman：超过单条时长上限 45 分钟未处理')
        lines = report.progress(told, 48).split('\n')
        self.assertEqual('1 个频道没抓成，检查 48/48 个频道，入库 7 条', lines[0])
        self.assertEqual(['视频处理用满了本轮 15 分钟，没轮到的下一轮接着处理',
                          'Lex Fridman：超过单条时长上限 45 分钟未处理'], lines[1:3])
        self.assertTrue(lines[3].startswith('耗时：列表发现 4 分 39 秒'), lines[3])
        self.assertEqual(4, len(lines))
        self.assertNotIn('；', lines[0], '结论那一行又串进别的事了')

    def test_a_clean_round_is_two_lines_and_says_processed_only_when_it_differs(self):
        lines = report.progress(summary(processed=9), 48).split('\n')
        self.assertEqual(['检查 48/48 个频道，处理 9 条，入库 7 条'], lines[:1])
        self.assertEqual(2, len(lines))
        self.assertEqual('检查 48/48 个频道，入库 7 条', report.headline(summary(), 48))

    def test_a_manual_stop_is_not_called_a_spent_budget(self):
        self.assertIn('手动停止', report.budget_spent(True, 900))
        self.assertNotIn('预算', report.budget_spent(True, 900))
        self.assertIn('15 分钟', report.budget_spent(False, 900))

    def test_channels_are_named_only_when_few(self):
        sources = [{'id': n, 'name': f'频道{n}'} for n in range(1, 6)]
        self.assertEqual('频道2 ', report.channels(sources, {'2'}))
        self.assertEqual('4 个频道', report.channels(sources, {'1', '2', '3', '4'}))
        self.assertEqual('1 个频道', report.channels(sources, {'99'}), '认不出名字时不许点错频道')


class Causes(unittest.TestCase):
    def test_a_network_give_up_is_unreachable(self):
        self.assertEqual('unreachable', login.classify(GAVE_UP))
        self.assertEqual('unreachable', login.classify(
            'ERROR: [youtube] c0J2ybA43eI: Unable to download API page: _ssl.c:999: The handshake '
            'operation timed out (caused by TransportError)'))
        self.assertIn('连不上 YouTube', login.cause(ToolFailure('yt-dlp 执行失败', GAVE_UP, 'unreachable'), 'chrome'))

    def test_a_retried_hiccup_or_a_server_answer_is_not_unreachable(self):
        """反过来钉一边:重试过一次又成了的、服务端回了 503 的,都不许说成「连不上」。"""
        retried = ('WARNING: [youtube:tab] _ssl.c:999: The handshake operation timed out. Retrying (1/1)... | '
                   'ERROR: [youtube] abc: Requested format is not available')
        self.assertEqual('unknown', login.classify(retried))
        self.assertEqual('unknown', login.classify('ERROR: Unable to download webpage: HTTP Error 503: '
                                                   'Service Unavailable'))
        self.assertEqual('', login.cause(RuntimeError('随便一句没见过的话'), 'chrome'))

    def test_the_more_specific_verdicts_still_win(self):
        for mark, expected in (('ERROR: HTTP Error 429: Too Many Requests', 'rate_limited'),
                               ('ERROR: Sign in to confirm you are not a bot', 'bot_wall')):
            with self.subTest(expected):
                self.assertEqual(expected, login.classify(mark + ' | ' + GAVE_UP))

    def test_every_verdict_has_its_own_one_line_cause(self):
        """**比值不比有无**:每一档都有、各不相同、都是一句话。"""
        self.assertEqual(set(login.VERDICTS) | {login.CAPPED}, set(login.CAUSES))
        spoken = [login.CAUSES[code] for code in login.CAUSES]
        self.assertEqual(len(spoken), len(set(spoken)))
        for code, text in login.CAUSES.items():
            with self.subTest(code=code):
                self.assertNotIn('。', text.rstrip('。'), '原因要一句话说完')


class FromTheRound(YouTubeFixture):
    """从 `collect` 走一遍:面板拿到的那段话和那一条失败。"""

    def test_the_failed_channel_comes_first_and_carries_its_cause(self):
        self.isolate()
        self.channel()
        with patch.object(discovery, 'fetch', side_effect=ToolFailure(
                    'yt-dlp 执行失败', GAVE_UP, login.classify(GAVE_UP))), \
                patch.object(login, 'readiness', return_value={'ready': True, 'message': '', 'browser': 'chrome'}), \
                patch.object(collector, '_stage') as stages:
            result = collector.collect(FetchScope())
        detail, failures = stages.call_args.args[2], stages.call_args.kwargs['failures']
        self.assertTrue(detail.split('\n')[0].startswith('1 个频道没抓成'), detail)
        self.assertEqual(1, len(failures))
        self.assertIn('连不上 YouTube', failures[0]['cause'])
        self.assertIn('UNEXPECTED_EOF', failures[0]['reason'], '原文不许丢')
        self.assertEqual(result['errors'], failures)
        self.assertNotIn('；', result['message'].split('\n')[0] if result['message'] else '')


if __name__ == '__main__':
    unittest.main()
