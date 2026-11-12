# -*- coding: utf-8 -*-
"""旧账本 `fetch_rounds.jsonl`(连同它的欠账凭证)的导入:**建库那一刻搬一次,之后
不再读它。**

升级那一下盘上正躺着追加式的旧账本,当天可能已经抓过几轮。搬过来之后那几轮的
结论一个字都不许变:

- 行的几种形状都认:开轮(可以自带头一个运行的登记)、回执(`items`,或更老的只有
  路径的 `paths`)、不可确认标记、运行登记、运行交完。
- **读不全就把导入那天记成答不出来**:文件读不出来、有行读不懂时,今天抓过几次
  我们不知道 —— 拿认得出来的那部分冒充完整事实,就是把「读坏了」说成「没抓过」。
  第二天恢复正常。坏掉的旧账本同样不许把抓取拦住。
- 找不到轮次的行略过(它那一轮早就滚出了保留窗口),那不是读不懂。
- 会物化而一个运行都没登记过的老轮次只能报下界:证明不了它交完了。
- **账本那几行全部合法,也不是全部事实**:旧代码把「这几轮还有行没写进账本」另存在
  `fetch_rounds.pending/` 里的凭证上(那个进程多半已经不在了)。凭证指着的那一轮只报
  下界;指着账本里压根没有的轮次、凭证自己读不懂,都是读不全。

断言落在 `today()` 的整份回答上。导入那天按真实日期记,所以要问「那一天答不答得
出来」的用例都把此刻钉住(`self.clock`)。
"""
import unittest

from kb import fetch_rounds
from tests.fetch_rounds_fixture import BOOK, T, _Base

DAY = '2026-09-29 12:00'


def OPEN(key='batch-a', at='2026-09-29 09:00', **more):
    """旧代码写的一条开轮行(带微秒级起跑时刻、会物化)。"""
    return {'day': at[:10], 'key': key, 'at': at[:16],
            't': (at + ':00')[:19] + '.000000', 'ex': 1, **more}


class LegacyImportTests(_Base):
    def _asked(self, *lines, at=DAY):
        """摆一份旧账本、在 `at` 那一刻头一次读(导入就发生在这一下)。"""
        self.reset()
        self.legacy(*lines)
        with self.clock(at):
            return fetch_rounds.today()

    def test_every_line_shape_is_carried_over(self):
        """开轮行自带的运行登记、两种回执、交完的和没交完的运行,一样不落;没交完
        的那个运行由新代码接着交完,这一轮才确定。"""
        got = self._asked(
            OPEN(seg='run-1'),
            {'key': 'batch-a', 'items': [['rss:a', 'batch-a'], ['rss:b', 'batch-older'],
                                         ['rss:c', '']]},
            {'key': 'batch-a', 'paths': ['source/rss/d.md']},
            {'key': 'batch-a', 'seg': 'run-1', 'end': 1},
            {'key': 'batch-a', 'seg': 'run-2'})
        self.assertEqual(BOOK(1, 4, '09:00', True, fresh=1, carried=1, unsure=2), got)
        fetch_rounds.note_end('batch-a', 'run-2')
        self.assertEqual(BOOK(1, 4, '09:00', fresh=1, carried=1, unsure=2),
                         fetch_rounds.today(T(DAY)))

    def test_an_old_shape_receipt_is_a_receipt_not_another_round(self):
        """只有 `paths`、没有身份的旧回执行。**不认它的后果不是少记条数,是凭空多出
        一次抓取**(那一行没有 `day`,被当成开轮行的话「第 1 次」当场变「第 2 次」)。
        条数照旧数得出来,每一条的抓取身份是「说不清」(那时真没记过)。"""
        self.assertEqual(BOOK(1, 2, '09:00', fresh=0, unsure=2), self._asked(
            {'key': 'batch-old', 'day': '2026-09-29', 'at': '09:00', 'ex': 1},
            {'key': 'batch-old', 'paths': ['source/rss/a.md', 'source/rss/b.md']},
            {'key': 'batch-old', 'end': 1}))

    def test_a_round_from_before_runs_were_registered_keeps_its_verdict(self):
        """更老的账本里一条运行登记都没有。有结束行的照旧算确定(不带名字的结束行
        自己就算一个运行);没有的算下界 —— 证明不了它完整,这比笃定地报一个数安全。"""
        opened = OPEN('old-open')
        caught = {'key': 'old-open', 'paths': ['source/rss/b.md']}
        self.assertEqual(BOOK(1, 1, '09:00', True, fresh=0, unsure=1),
                         self._asked(opened, caught))
        self.assertEqual(BOOK(1, 1, '09:00', fresh=0, unsure=1),
                         self._asked(opened, caught, {'key': 'old-open', 'end': 1}))

    def test_whether_an_old_round_would_materialize_decides_its_empty_verdict(self):
        """一条回执、一个运行都没有的老轮次:开轮时说了不物化(`ex: 0`)的是确定的
        0 条;会物化的、连那一位都没写的(按会物化算)都只是下界。"""
        for name, opened, partial in (
                ('不物化', {**OPEN(), 'ex': 0}, False),
                ('会物化', OPEN(), True),
                ('没写那一位', {k: v for k, v in OPEN().items() if k != 'ex'}, True)):
            with self.subTest(name):
                self.assertEqual(BOOK(1, 0, '09:00', partial), self._asked(opened))

    def test_a_partial_mark_is_carried_over(self):
        """旧账本里记过「这一轮不全」的,运行全交完了也还是下界。"""
        self.assertEqual(BOOK(1, 1, '09:00', True), self._asked(
            OPEN(seg='run-1'),
            {'key': 'batch-a', 'items': [['rss:a', 'batch-a']]},
            {'key': 'batch-a', 'partial': 1},
            {'key': 'batch-a', 'seg': 'run-1', 'end': 1}))

    def test_a_missing_fetch_identity_is_unsure_not_a_void_book(self):
        """**反过来钉一边**:抓取身份那一格没给值 = 「说不清」,不是读不懂。

        空串本来就是这一格的合法答案,只有一个元素的旧行读出来也是它 —— 把 `null`
        判成坏数据会把一天的正确条数整份变成「答不出来」。"""
        for one in ('{"key": "batch-a", "items": [["rss:test", null]]}',
                    '{"key": "batch-a", "items": [["rss:test"]]}'):
            with self.subTest(line=one):
                self.assertEqual(BOOK(1, 1, '09:00', fresh=0, unsure=1), self._asked(
                    OPEN(seg='run-1'), one, {'key': 'batch-a', 'seg': 'run-1', 'end': 1}))

    def test_lines_whose_round_is_gone_are_skipped_not_unreadable(self):
        """找不到轮次的回执、登记、结束行、不可确认标记:略过,而且**不算读不全** ——
        它那一轮早就滚出了保留窗口,没有开轮行的轮次本来就不显示。连内容读不懂的
        那一种也一样略过:它不属于任何还在的轮次。"""
        self.assertEqual(BOOK(1, 1, '09:00'), self._asked(
            {'key': 'gone', 'items': [['rss:x', 'gone']]},
            {'key': 'gone', 'items': [[7, 'gone']]},
            {'key': 'gone', 'seg': 'run-9'},
            {'key': 'gone', 'partial': 1},
            OPEN(seg='run-1'),
            {'key': 'batch-a', 'items': [['rss:a', 'batch-a']]},
            {'key': 'batch-a', 'seg': 'run-1', 'end': 1},
            {'key': 'gone', 'seg': 'run-9', 'end': 1}))
        self.assertEqual([('batch-a',)], self.rows(
            'SELECT key FROM rounds UNION SELECT key FROM segs UNION SELECT key FROM items'))

    def test_rounds_keep_the_order_they_started_in(self):
        """「最后一轮」按起跑时刻,不按行在文件里的先后。同一分钟内的两轮刻意摆得
        互相矛盾(行序、起跑时刻、key 的字典序):只有按秒以下的时刻排才挑中
        `aa-late`;更早的 09:00 那一轮写在最后,照样不是最后一轮。"""
        def done(key, *paths):
            return [{'key': key, 'seg': 's'}, {'key': key, 'paths': list(paths)},
                    {'key': key, 'seg': 's', 'end': 1}]

        late = {**OPEN('aa-late', '2026-09-29 11:00'), 't': '2026-09-29 11:00:59.900000'}
        early = {**OPEN('zz-early', '2026-09-29 11:00'), 't': '2026-09-29 11:00:01.100000'}
        self.assertEqual(BOOK(3, 1, '11:00', fresh=0, unsure=1), self._asked(
            late, *done('aa-late', 'source/rss/s.md'),
            early, *done('zz-early', 'source/rss/f1.md', 'source/rss/f2.md'),
            OPEN('first', '2026-09-29 09:00'), *done('first')))

    def test_rounds_without_the_fine_grained_mark_are_ordered_by_the_minute(self):
        """更老的开轮行只有分钟级的 `at`:照旧排得出先后。同一分钟的平局按 key 定
        (那两轮没有真实先后可恢复,而答案必须是数据的函数,不是行序的函数)。"""
        def rough(key, at):
            return {'day': at[:10], 'key': key, 'at': at, 'ex': 1}

        def done(key, *paths):
            return [{'key': key, 'seg': 's'}, {'key': key, 'paths': list(paths)},
                    {'key': key, 'seg': 's', 'end': 1}]

        b = [rough('b-round', '2026-09-29 11:00'), *done('b-round', 'source/rss/b.md')]
        a = [rough('a-round', '2026-09-29 11:00'),
             *done('a-round', 'source/rss/a1.md', 'source/rss/a2.md')]
        early = [rough('early', '2026-09-29 09:00'), *done('early')]
        for name, lines in (('b 在前', b + a + early), ('a 在前', early + a + b)):
            with self.subTest(name):
                self.assertEqual(BOOK(3, 1, '11:00', fresh=0, unsure=1),
                                 self._asked(*lines))

    def test_a_round_opened_on_both_sides_of_midnight_belongs_to_its_first_day(self):
        """同一个业务身份有两条开轮行、跨了零点:整轮算在**开工那天**,而且两条行
        谁在前都是同一个答案;库里那一行记的是最早那一次的起跑事实。"""
        early = [OPEN(at='2026-09-29 23:59'), {'key': 'batch-a', 'seg': 'early'},
                 {'key': 'batch-a', 'paths': ['source/rss/a.md', 'source/rss/b.md']},
                 {'key': 'batch-a', 'seg': 'early', 'end': 1}]
        later = [OPEN(at='2026-09-30 00:01'), {'key': 'batch-a', 'seg': 'later'},
                 {'key': 'batch-a', 'paths': ['source/rss/c.md']},
                 {'key': 'batch-a', 'seg': 'later', 'end': 1}]
        for name, lines in (('晚的在前', later + early), ('早的在前', early + later)):
            with self.subTest(name):
                self.assertEqual(BOOK(0, 0, ''),
                                 self._asked(*lines, at='2026-09-30 00:01'))
                self.assertEqual(BOOK(1, 3, '23:59', fresh=0, unsure=3),
                                 fetch_rounds.today(T('2026-09-29 23:59')))
                self.assertEqual(
                    [('2026-09-29', '2026-09-29 23:59', '2026-09-29 23:59:00.000000')],
                    self.rows('SELECT day, at, t FROM rounds'))

    def test_a_line_that_names_no_day_does_not_touch_the_round(self):
        """只有 `key` 的一行(手改过的、更老的)不是开轮行:它前后那一轮的起跑事实
        一个字不变 —— 被它抹空的话这一轮落不进任何一天,面板永久说「今天还没有
        抓取」。两种先后都要成立。"""
        good = [OPEN(at='2026-09-29 11:00'), {'key': 'batch-a', 'seg': 'g'},
                {'key': 'batch-a', 'paths': ['source/rss/a.md', 'source/rss/b.md']},
                {'key': 'batch-a', 'seg': 'g', 'end': 1}]
        blank = [{'key': 'batch-a', 'ex': 1}]
        for name, lines in (('空的在后', good + blank), ('空的在前', blank + good)):
            with self.subTest(name):
                self.assertEqual(BOOK(1, 2, '11:00', fresh=0, unsure=2),
                                 self._asked(*lines))

    def test_the_old_ledger_is_read_once_and_left_alone(self):
        """导入不动旧文件本身;库建好之后旧账本再怎么变都不重新导入 —— 否则已经
        交完的一轮会被旧行盖回去,多出来的行还会让今天变成「答不出来」。"""
        self.reset()
        self.legacy(OPEN(seg='run-1'))
        old = self.root / fetch_rounds.LEGACY_NAME
        before = old.read_bytes()
        with self.clock(DAY):
            self.assertEqual(BOOK(1, 0, '09:00', True), fetch_rounds.today())
        self.assertEqual(before, old.read_bytes())
        fetch_rounds.note_end('batch-a', 'run-1')
        self.legacy(OPEN(seg='run-1'), OPEN('batch-b', '2026-09-29 10:00', seg='run-1'),
                    '{"这一行": 读不懂')
        self.forget()
        with self.clock(DAY):
            self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today())
        self.assertEqual(BOOK(1, 0, '09:00'), self.restart_today(DAY))

    def test_stale_imported_rounds_retire_like_any_other(self):
        """旧账本里过了保留窗口的轮次导进来之后,下一次开轮照常退役,连同它的成果。"""
        self.assertEqual(BOOK(1, 1, '09:00', fresh=0, unsure=1), self._asked(
            OPEN('stale', '2026-09-20 10:00', seg='s'),
            {'key': 'stale', 'paths': ['source/rss/old.md']},
            OPEN(seg='run-1'), {'key': 'batch-a', 'paths': ['source/rss/a.md']},
            {'key': 'batch-a', 'seg': 'run-1', 'end': 1}))
        fetch_rounds.open_round('batch-b', T('2026-09-29 13:00'), materializes=False)
        self.assertEqual([('batch-a',), ('batch-b',)], self.rows(
            'SELECT key FROM rounds UNION SELECT key FROM segs UNION SELECT key FROM items'))
        self.assertEqual(BOOK(2, 0, '13:00'), fetch_rounds.today(T('2026-09-29 13:00')))


class AnOldLedgerThatCannotBeReadInFullTests(_Base):
    """**读不全 = 导入那天答不出来**,不是「没抓过」,也不是拿读得懂的那部分凑一个数。"""

    GOOD = (OPEN(seg='run-1'),
            {'key': 'batch-a', 'items': [['rss:a', 'batch-a'], ['rss:b', 'batch-a']]},
            {'key': 'batch-a', 'seg': 'run-1', 'end': 1})

    def _import(self, *lines):
        self.reset()
        self.legacy(*lines)
        with self.clock(DAY):
            return fetch_rounds.today()

    def test_a_line_that_cannot_be_read_makes_the_import_day_unknown(self):
        """半截行(写到一半断电)、根不是带 key 的对象、嵌套深到解析器自己炸掉的行:
        导入那天「不可确认」,**而且不往外抛**。读得懂的那几轮照旧搬进来了;第二天
        的账是完整的,照常答。"""
        for name, bad in (('半截行', '{"key": "batch-b", "da'),
                          ('不是对象', '[1, 2, 3]'),
                          ('没有 key', '{"day": "2026-09-29", "at": "2026-09-29 10:00"}'),
                          ('深嵌套', '[' * 1100 + ']' * 1100)):
            with self.subTest(name):
                self.assertIsNone(self._import(*self.GOOD, bad))
                self.assertIsNone(self.restart_today(DAY))
                self.assertEqual([('batch-a', 2)], self.rows(
                    'SELECT key, count(*) FROM items GROUP BY key'))
                self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T('2026-09-30 08:00')))

    def test_a_readable_ledger_is_not_made_unknown(self):
        """**反过来钉一边**:同一份旧账本、没有坏行 —— 导入那天照常给确定的数。"""
        self.assertEqual(BOOK(1, 2, '09:00'), self._import(*self.GOOD))

    def test_a_field_of_the_wrong_type_is_unknown_not_an_identity(self):
        """回执行里某个字段给错了类型:答不出来,不许读成一个身份。

        `str({"not": "an id"})` 是一个**非空**字符串,当抓取身份用会被归进「之前抓到、
        这一次才补导的」;内容身份位置上给错类型则连去重都没法做;`paths` 里的坏值
        同档 —— 路径没有「说不清」这个合法值。"""
        for bad in ('{"key": "batch-a", "items": [[null, "batch-a"]]}',
                    '{"key": "batch-a", "items": [[7, "batch-a"]]}',
                    '{"key": "batch-a", "items": [["rss:test", {"not": "an id"}]]}',
                    '{"key": "batch-a", "items": [["rss:test", 7]]}',
                    '{"key": "batch-a", "items": "rss:test"}',
                    '{"key": "batch-a", "items": [[]]}',
                    '{"key": "batch-a", "paths": [null]}',
                    '{"key": "batch-a", "paths": [{"p": 1}]}',
                    '{"key": "batch-a", "paths": "source/rss/a.md"}'):
            with self.subTest(line=bad):
                self.assertIsNone(self._import(*self.GOOD[:2], bad, self.GOOD[2]))

    def test_an_unreadable_ledger_is_unknown_and_does_not_refuse_the_round(self):
        """旧账本整份读不出来(被写成了二进制),或者里面有一行嵌套深到解析器自己
        炸掉:导入就发生在这一轮开轮的那一下,**不许把它拦住** —— 纯展示层不许
        阻断生产者。这一轮登记在新库里,导入那天「不可确认」,第二天恢复正常。"""
        old = self.root / fetch_rounds.LEGACY_NAME
        for name, put in (
                ('二进制', lambda: old.write_bytes(b'\xff\xfe\x00junk')),
                ('深嵌套', lambda: self.legacy(*self.GOOD, '[' * 1100 + ']' * 1100))):
            with self.subTest(name):
                self.reset()
                put()
                with self.clock(DAY):
                    fetch_rounds.open_round('batch-b', seg='run-1')    # 头一次连库:不抛
                    fetch_rounds.note_new('batch-b', self.caught('batch-b', 'source/rss/n.md'))
                    fetch_rounds.note_end('batch-b', 'run-1')
                    self.assertIsNone(fetch_rounds.today())
                self.assertIn(('batch-b',), self.rows('SELECT key FROM rounds'))
                next_day = T('2026-09-30 09:00')
                fetch_rounds.open_round('batch-c', next_day, materializes=False)
                self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(next_day))

    def test_a_ledger_that_was_never_there_is_a_certain_no(self):
        """**反过来钉一边**:压根没有旧账本 = 确定今天没抓过,不是答不出来。"""
        self.reset()
        with self.clock(DAY):
            self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today())


class CertificatesTheOldCodeLeftBehindTests(_Base):
    """**旧代码的欠账凭证也是那本账的一部分**:只搬 JSONL 的话,一轮「还有行没写进来」
    的抓取在升级那一下变成确定的 N 条 —— 升级之前它明明报的是「至少」。"""

    FIRST = (OPEN(seg='run-1'),
             {'key': 'batch-a', 'items': [['rss:a', 'batch-a']]},
             {'key': 'batch-a', 'seg': 'run-1', 'end': 1})
    OWED = {'day': '2026-09-29', 'keys': ['batch-a']}

    def _import(self, lines, *certs, at=DAY):
        self.reset()
        self.legacy(*lines)
        if certs:
            self.owed(*certs)
        with self.clock(at):
            return fetch_rounds.today()

    def test_a_round_the_old_code_still_owed_lines_for_is_a_lower_bound(self):
        """第一个运行的开轮、回执、结束行都在,第二个运行的登记行还攥在一个已经没了
        的进程手里(它可能已经往 vault 落了文章):升级之后照旧是「至少 1 条」,换
        一个进程读也是;后来再交什么结束行都解除不了。凭证文件原样留着。"""
        self.assertEqual(BOOK(1, 1, '09:00', True), self._import(self.FIRST, self.OWED))
        self.assertEqual(BOOK(1, 1, '09:00', True), self.restart_today(DAY))
        fetch_rounds.note_end('batch-a', 'run-2')
        self.assertEqual(BOOK(1, 1, '09:00', True), fetch_rounds.today(T(DAY)))
        self.assertEqual(1, len(list((self.root / fetch_rounds.LEGACY_OWED).iterdir())))

    def test_no_certificate_means_the_ledger_is_the_whole_story(self):
        """**反过来钉一边**:没有那个目录、目录是空的、里面只有别的文件、凭证早过了
        保留窗口(它指的那一轮早就不在了)—— 同一份旧账本照常给确定的数。"""
        self.assertEqual(BOOK(1, 1, '09:00'), self._import(self.FIRST))
        for name, put in (
                ('空目录', lambda: self.owed()),
                ('别的文件', lambda: (self.owed() / 'README.txt').write_text('不是凭证')),
                ('过期', lambda: self.owed({'day': '2026-09-27', 'keys': ['batch-a', 'gone']}))):
            with self.subTest(name):
                self.reset()
                self.legacy(*self.FIRST)
                put()
                with self.clock(DAY):
                    self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today())

    def test_owing_an_earlier_round_does_not_lower_the_latest_one(self):
        """**反过来钉一边**:欠着行的是 09:00 那一轮,10:00 那一轮每一行都在 —— 面板
        报的是最后那一轮,它照旧确定。昨天那一轮欠着同理(还在保留窗口里,照样认)。"""
        later = (OPEN('batch-b', '2026-09-29 10:00', seg='run-1'),
                 {'key': 'batch-b', 'items': [['rss:b', 'batch-b'], ['rss:c', 'batch-b']]},
                 {'key': 'batch-b', 'seg': 'run-1', 'end': 1})
        yesterday = (OPEN('batch-y', '2026-09-28 22:00', seg='run-1'),
                     {'key': 'batch-y', 'seg': 'run-1', 'end': 1})
        got = self._import(self.FIRST + later + yesterday, self.OWED,
                           {'day': '2026-09-28', 'keys': ['batch-y']})
        self.assertEqual(BOOK(2, 2, '10:00'), got)
        self.assertEqual([('batch-a', 1), ('batch-b', 0), ('batch-y', 1)],
                         self.rows('SELECT key, partial FROM rounds ORDER BY key'))

    def test_a_certificate_for_a_round_the_ledger_never_saw_makes_the_day_unknown(self):
        """凭证指着一轮账本里压根没有的抓取(它连开轮行都没写进去):今天确实又抓过
        一次,而盘上最新的还是上一轮 —— 拿上一轮的数当答案就是把别人的成果说成这
        一次的。导入那天「不可确认」,读得懂的那几轮照旧搬进来;第二天恢复正常。"""
        self.assertIsNone(self._import(
            self.FIRST, {'day': '2026-09-29', 'keys': ['batch-a', 'batch-never-landed']}))
        self.assertIsNone(self.restart_today(DAY))
        self.assertEqual([('batch-a', 1)], self.rows('SELECT key, partial FROM rounds'))
        self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T('2026-09-30 08:00')))
        # 旧账本一行都没有、只剩一份凭证,同样不是「今天还没有抓取」
        self.assertIsNone(self._import((), self.OWED))

    def test_a_certificate_that_cannot_be_read_makes_the_day_unknown(self):
        """读不懂的凭证不是「没有凭证」:半截、根不是对象、没有 `keys`、`keys` 不是
        列表、日子缺了或者不是个日子(排不进保留窗口)、嵌套深到解析器自己炸掉,以及
        那个目录压根列不出来(位置上是个普通文件)。**都不往外抛**,开轮照常登记。"""
        folder = self.root / fetch_rounds.LEGACY_OWED
        for name, bad in (('半截', '{"day": "2026-09-29", "ke'),
                          ('不是对象', '["batch-a"]'),
                          ('没有 keys', '{"day": "2026-09-29"}'),
                          ('keys 不是列表', '{"day": "2026-09-29", "keys": "batch-a"}'),
                          ('没有日子', '{"keys": ["batch-a"]}'),
                          ('日子不是日子', '{"day": "0", "keys": ["batch-a"]}'),
                          ('日子不是文本', '{"day": 20260929, "keys": ["batch-a"]}'),
                          ('深嵌套', '[' * 1100 + ']' * 1100),
                          ('目录是个文件', None)):
            with self.subTest(name):
                self.reset()
                self.legacy(*self.FIRST)
                if bad is None:
                    folder.write_text('占住目录位置', encoding='utf-8')
                else:
                    self.owed(bad)
                with self.clock(DAY):
                    fetch_rounds.open_round('batch-b', seg='run-1')    # 头一次连库:不抛
                    fetch_rounds.note_end('batch-b', 'run-1')
                    self.assertIsNone(fetch_rounds.today())
                self.assertEqual([('batch-a',), ('batch-b',)],
                                 self.rows('SELECT key FROM rounds ORDER BY key'))


class OpenLinesWithoutAStartTimeTests(_Base):
    """旧账本里说不出起跑时刻的开轮行(手改过的、更老的)。"""

    def test_an_old_open_line_without_a_start_time_cannot_erase_a_known_one(self):
        """旧账本里同一轮有两条开轮行,其中一条说不出起跑时刻(没有 `at` / `t`)。

        说不出的不许顶掉说得出的:顶掉之后这一轮几点开的就没了,连 `day` 都是空的
        那一种会让它落不进任何一天 —— 面板说「今天还没有抓取」,而那一轮真抓了。
        两种先后都要成立。"""
        good = [{'day': '2026-09-29', 'key': 'batch-a', 'at': '2026-09-29 11:00',
                 't': '2026-09-29 11:00:00.000000', 'ex': 1},
                {'key': 'batch-a', 'seg': 'g'},
                {'key': 'batch-a', 'paths': ['source/rss/a.md', 'source/rss/b.md']},
                {'key': 'batch-a', 'seg': 'g', 'end': 1}]
        for blank in ({'day': '2026-09-29', 'key': 'batch-a', 'ex': 1},
                      {'day': '', 'key': 'batch-a', 'ex': 1}):
            for name, lines in (('空的在后', good + [blank]), ('空的在前', [blank] + good)):
                with self.subTest(blank=blank, layout=name):
                    self.reset()
                    self.legacy(*lines)
                    self.assertEqual(BOOK(1, 2, '11:00', fresh=0, unsure=2),
                                     fetch_rounds.today(T('2026-09-29 13:00')))

    def test_two_old_open_lines_without_a_start_time_pick_the_earlier_day(self):
        """两条开轮行都说不出起跑时刻时,按**更早那一天**算,而且两种先后同一个
        答案 —— 这一档没有真实先后可恢复,但答案仍必须是数据的函数,不是行序的
        函数;往早的那天算也是安全那一侧(记在今天会让面板多报一次抓取)。"""
        newer = [{'day': '2026-09-29', 'key': 'batch-a', 'ex': 1}]
        older = [{'day': '2026-09-28', 'key': 'batch-a', 'ex': 1},
                 {'key': 'batch-a', 'paths': ['source/rss/a.md']}]
        for name, lines in (('新的在前', newer + older), ('旧的在前', older + newer)):
            with self.subTest(name):
                self.reset()
                self.legacy(*lines)
                self.assertEqual(BOOK(0, 0, ''),
                                 fetch_rounds.today(T('2026-09-29 13:00')))
                self.assertEqual(BOOK(1, 1, '', True, fresh=0, unsure=1),
                                 fetch_rounds.today(T('2026-09-28 13:00')))


if __name__ == '__main__':
    unittest.main()
