# -*- coding: utf-8 -*-
"""当日抓取账本:今天第几次抓取、那一次往 vault 新落了多少篇。

这一份钉账本**本体**的语义,不碰故障:

- **「抓了多少」是抓取自己的事实**,不是日报这一次能选进去几条,也不是索引那一步
  数出来的文档数。生成一次日报、取材账本写不上,那个数一个字都不许变。
- **一次抓取 = 一个业务批次**:勾了三个来源只算一次;没开过轮的运行(只勾导出/索引)
  落下来的东西不算一次抓取;一篇都没抓到也是抓过一次。
- **「确定 N 条」要登记过的运行全部交了结束行**:收到过回执不算,一个运行交完也
  不算。只勾了抓取的运行压根没有要交的东西,它的 0 条是确定的。
- **第几次按起跑时刻排、按开工那天归属**,同一轮重复开取最早那次;「今天」按
  项目时区。
- **只留两天**:更早的轮次连同它名下的一切一起退役,迟到的回执什么都不记。

断言一律落在面板上那个数(`today()` 的**整份**回答)上。写不上 / 硬退出 / 并发在
tests/test_fetch_faults.py,库文件坏了在 tests/test_fetch_broken.py,旧账本导入在
tests/test_fetch_legacy.py;成果归属(回执由谁交)在 tests/test_fetch_receipt.py,那
一条属于哪一次抓取在 tests/test_fetch_identity.py;前端那几种说法在
tests/daily_probe.mjs。
"""
import sqlite3
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from kb import daily, daily_carry, fetch_rounds, llm, llm_stages
from kb import pipeline_batch, store
from kb import pipeline_state as ps
from tests.fetch_rounds_fixture import BOOK, T, _Base


class RoundBookTests(_Base):
    """几次、几条、算哪一天。"""

    def test_a_second_sync_the_same_day_is_a_second_round(self):
        """当天两轮:第二轮是「第 2 次」,报的是它自己抓了多少,不是两轮的和。"""
        day = T('2026-09-29 09:00')
        fetch_rounds.open_round('batch-a', day)
        fetch_rounds.note_new('batch-a', self.caught(
            'batch-a', *(f'source/rss/p{i}.md' for i in range(9))))
        fetch_rounds.note_end('batch-a')
        self.assertEqual(BOOK(1, 9, '09:00'), fetch_rounds.today(day))
        later = T('2026-09-29 15:30')
        fetch_rounds.open_round('batch-b', later)
        fetch_rounds.note_new('batch-b', self.caught(
            'batch-b', 'source/rss/q1.md', 'source/rss/q2.md'))
        fetch_rounds.note_end('batch-b')
        self.assertEqual(BOOK(2, 2, '15:30'), fetch_rounds.today(later))

    def test_one_business_fetch_across_several_sources_is_one_round(self):
        """勾了三个来源同步 = 一次抓取、三次报到。按报到次数记的话面板会写成
        「今天第 3 次抓取」而用户只点过一次。"""
        day = T('2026-09-29 09:00')
        for _ in range(3):
            fetch_rounds.open_round('batch-a', day)
        fetch_rounds.note_new('batch-a', self.caught(
            'batch-a', *(f'source/rss/{c}.md' for c in 'abcd')))
        fetch_rounds.note_end('batch-a')
        self.assertEqual(BOOK(1, 4, '09:00'), fetch_rounds.today(day))

    def test_a_run_that_did_not_fetch_is_not_a_round(self):
        """没开过轮次的运行(只勾导出/索引)落下来的东西不该凭空变出一次抓取,
        交了结束行也一样;盘上也不留它的行。"""
        fetch_rounds.note_new('run-x', self.caught(
            'run-x', 'source/rss/a.md', 'source/rss/b.md'))
        fetch_rounds.note_unknown('run-x')
        fetch_rounds.note_end('run-x', 'seg-x')
        self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T('2026-09-29 09:00')))
        self.assertEqual([], self.rows('SELECT key FROM items UNION ALL '
                                       'SELECT key FROM segs'))

    def test_an_empty_fetch_still_counts_as_a_fetch(self):
        """什么都没抓到也是抓过一次 —— 用户要能看出「同步跑了,确实没有新的」。

        走生产路径:物化交回来的是一张**空回执**(`note_new(key, ())`),这才是
        「确定 0 条」那句话的依据。"""
        day = T('2026-09-29 09:00')
        fetch_rounds.open_round('batch-a', day)
        fetch_rounds.note_new('batch-a', ())
        fetch_rounds.note_end('batch-a')
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(day))

    def test_a_run_that_will_not_materialize_is_a_certain_zero(self):
        """只勾了抓取的那种运行:一篇都落不进 vault,所以 0 条是**确定**的,
        不是「读不出来」—— 它压根没有物化阶段来交回执。"""
        day = T('2026-09-29 09:00')
        fetch_rounds.open_round('batch-a', day, materializes=False)
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(day))

    def test_a_round_that_should_have_reported_but_did_not_is_a_lower_bound(self):
        """反过来钉一边:会物化、却一条回执都没等到(进程在交回执之前就没了)
        —— 那只是下界。

        混成一句的后果:物化真落了 9 篇、进程随后被 kill,面板笃定地写「第 1 次
        抓取 · 0 条」,用户据此不再重新生成日报,那 9 篇就这么漏掉。"""
        day = T('2026-09-29 09:00')
        fetch_rounds.open_round('batch-a', day)
        self.assertEqual(BOOK(1, 0, '09:00', True), fetch_rounds.today(day))

    def test_yesterdays_rounds_do_not_count_as_today(self):
        """跨自然日自己归零:昨天抓过 30 条,今天面板上是「今天还没有抓取」。"""
        fetch_rounds.open_round('batch-a', T('2026-09-28 22:00'))
        fetch_rounds.note_new('batch-a', self.caught(
            'batch-a', *(f'source/rss/p{i}.md' for i in range(30))))
        self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T('2026-09-29 09:00')))

    def test_a_round_that_finishes_after_midnight_still_gets_its_count(self):
        """23:59 开的轮次,00:01 才物化完 —— 它那一笔得记得上(按**开工那天**
        归属)。按「现在是今天」去找轮次的话,这一轮永远停在 0 条。"""
        fetch_rounds.open_round('batch-a', T('2026-09-29 23:59'))
        fetch_rounds.note_new('batch-a', self.caught(
            'batch-a', 'source/rss/a.md', 'source/rss/b.md', 'source/rss/c.md'))
        fetch_rounds.note_end('batch-a')
        self.assertEqual(BOOK(1, 3, '23:59'),
                         fetch_rounds.today(T('2026-09-29 23:59')))
        # 过了零点:那一轮算在 29 日,30 日这边还没有抓取
        self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T('2026-09-30 00:01')))

    def test_the_day_boundary_follows_the_project_timezone(self):
        """「今天」按项目时区(Asia/Shanghai),不按宿主机。UTC 机器上按宿主机
        算的话,北京时间 00:00~07:59 这八小时会被记进前一天。"""
        at = datetime(2026, 9, 29, 16, 30, tzinfo=timezone.utc)   # 沪 09-30 00:30
        fetch_rounds.open_round('batch-a', at)
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        fetch_rounds.note_end('batch-a')
        self.assertEqual(BOOK(1, 1, '00:30'), fetch_rounds.today(at))
        self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T('2026-09-29 23:00')))
        # 反过来钉一边:不带时区的照旧当项目时区,不再按 UTC 解释一次
        fetch_rounds.open_round('batch-b', T('2026-09-30 09:00'), materializes=False)
        self.assertEqual(BOOK(2, 0, '09:00'),
                         fetch_rounds.today(T('2026-09-30 09:00')))

    def test_the_round_number_does_not_stop_at_a_cap(self):
        """同一天抓很多次时次数照旧往上走,不在某个明细上限处停住。"""
        day = T('2026-09-29 09:00')
        for i in range(205):
            fetch_rounds.open_round(f'batch-{i:03d}', day, materializes=False)
        self.assertEqual(BOOK(205, 0, '09:00'), fetch_rounds.today(day))

    def test_the_count_is_on_disk_not_in_the_process(self):
        """账本在数据目录里:重启 kb-web 之后(另一个进程读)那个数还在。"""
        day = '2026-09-29 09:00'
        fetch_rounds.open_round('batch-a', T(day))
        fetch_rounds.note_new('batch-a', self.caught(
            'batch-a', *(f'source/rss/{c}.md' for c in 'abcde')))
        fetch_rounds.note_end('batch-a')
        self.assertEqual(BOOK(1, 5, '09:00'), self.restart_today(day))

    def test_a_restarted_process_does_not_reuse_a_batch_identity(self):
        """重启之后批次号不许撞上今天已经记过的那一轮 —— 撞上的话第二次同步
        会被当成同一轮(面板停在「第 1 次」,新抓的直接累加进旧那一行)。"""
        day = T('2026-09-29 09:00')
        with patch.object(ps, '_RUN_EPOCH', 'aaaa'):
            first = pipeline_batch.open_batch()
            pipeline_batch.close_batch()
        with patch.object(ps, '_RUN_EPOCH', 'bbbb'), \
                patch.object(pipeline_batch, '_batch_seq', 0):
            second = pipeline_batch.open_batch()
            pipeline_batch.close_batch()
        self.assertNotEqual(first, second)
        for key, n in ((first, 2), (second, 3)):
            fetch_rounds.open_round(key, day)
            fetch_rounds.note_new(key, self.caught(
                key, *(f'source/rss/{key}-{i}.md' for i in range(n))))
        self.assertEqual({'n': 2, 'added': 3}, {k: fetch_rounds.today(day)[k]
                                                for k in ('n', 'added')})

    def test_a_missing_book_is_a_certain_no_not_unknown(self):
        """反过来钉一边:账本还没建立 = 确定今天没抓过,不是「读不出来」。"""
        self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T('2026-09-29 09:00')))


class CompletenessIsEveryRunHandingInTests(_Base):
    """**「确定 N 条」= 这一轮登记过的运行一个不剩都交了结束行。**

    盘上那几行可以全部合法、也收到过回执,却仍然不是「这一轮交完了」:导出阶段进门
    先落一张空回执,多来源里第一个来源交完回执时第二个还没开口;一轮日报里每个来源
    各跑一次导出、共用一个业务身份,第一个运行的结束行证明不了后面那几个也交完。
    把这些当成交完的后果都落在**确定**那一档上 —— 刷新和重试都纠不回来。
    """

    def test_a_receipt_alone_does_not_finish_the_round(self):
        """开轮 + 导出阶段进门那张空回执 = 「刚开始」,不是「确定 0 条」;
        **反过来钉一边**:逐来源循环走完之后交了结束行,它才是确定的 0 条。"""
        day = T('2026-09-29 09:00')
        fetch_rounds.open_round('batch-a', day)
        fetch_rounds.note_new('batch-a', ())
        self.assertEqual(BOOK(1, 0, '09:00', True), fetch_rounds.today(day))
        fetch_rounds.note_end('batch-a')
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(day))

    def test_a_round_that_died_between_two_sources_reports_a_lower_bound(self):
        """勾了两个来源,第一个交回 1 篇、第二个还没开口时进程没了 —— 1 是
        **下界**(面板写「至少 +1 条」),不是确定的总数。"""
        day = T('2026-09-29 09:00')
        fetch_rounds.open_round('batch-a', day)
        fetch_rounds.note_new('batch-a', ())
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        self.assertEqual(BOOK(1, 1, '09:00', True), fetch_rounds.today(day))

    def test_a_later_run_that_has_not_finished_makes_the_round_a_lower_bound(self):
        """第一个运行正常收尾,第二个运行登记之后还没交完 —— 「确定 1 条」要退回
        「至少」;它交齐了才重新确定,而且另一个进程读出来也是这句话。

        注意中间那一刻 `added` 正好等于真实值,只看数字看不出问题:判据必须是
        「这个数确定不确定」,用户照着它决定要不要再花一次模型钱。"""
        day = '2026-09-29 09:00'
        fetch_rounds.open_round('batch-a', T(day), seg='run-1')
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        fetch_rounds.note_end('batch-a', 'run-1')
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(day)))
        fetch_rounds.open_round('batch-a', T(day), seg='run-2')    # 第二个来源开工
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/b.md'))
        self.assertEqual(BOOK(1, 2, '09:00', True), fetch_rounds.today(T(day)))
        self.assertEqual(BOOK(1, 2, '09:00', True), self.restart_today(day))
        fetch_rounds.note_end('batch-a', 'run-2')
        self.assertEqual(BOOK(1, 2, '09:00'), fetch_rounds.today(T(day)))
        self.assertEqual(BOOK(1, 2, '09:00'), self.restart_today(day))

    def test_an_end_only_finishes_the_run_that_handed_it_in(self):
        """两个运行都登记了,其中一个交了结束行:另一个的名字不同,不许被它顶替。
        不带运行身份的结束行同理,只算那个没带名字的运行。"""
        day = T('2026-09-29 09:00')
        fetch_rounds.open_round('batch-a', day, seg='run-1')
        fetch_rounds.open_round('batch-a', day, seg='run-2')
        fetch_rounds.note_end('batch-a', 'run-2')
        fetch_rounds.note_end('batch-a')
        self.assertEqual(BOOK(1, 0, '09:00', True), fetch_rounds.today(day))
        fetch_rounds.note_end('batch-a', 'run-1')
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(day))

    def test_an_export_only_retry_does_not_reopen_the_question(self):
        """**反过来钉一边**:一轮交齐之后,只勾了导出的那种重试又交了一条结束行
        —— 它压根没开过轮、没登记过,结论不许因此退回「至少」。它交结束行时一并
        算登记(盘上有它那一行,而且是交完了的)。"""
        day = T('2026-09-29 09:00')
        fetch_rounds.open_round('batch-a', day, seg='run-1')
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        fetch_rounds.note_end('batch-a', 'run-1')
        fetch_rounds.note_new('batch-a', ())                # 重试那一轮的空回执
        fetch_rounds.note_end('batch-a', 'run-7')
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(day))
        self.assertEqual([('run-1', 1), ('run-7', 1)],
                         self.rows('SELECT seg, ended FROM segs ORDER BY seg'))

    def test_a_run_that_reports_in_again_after_finishing_stays_finished(self):
        """交完了的运行再报到一次(同一次运行里抓取阶段被重跑),不许把它自己那
        一行结束凭证抹掉 —— 抹掉的话这一轮从此永久「至少」。"""
        day = T('2026-09-29 09:00')
        fetch_rounds.open_round('batch-a', day, seg='run-1')
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        fetch_rounds.note_end('batch-a', 'run-1')
        fetch_rounds.open_round('batch-a', day, seg='run-1')
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(day))

    def test_a_materializing_run_joining_a_fetch_only_round_must_still_finish(self):
        """这一轮起先只勾了抓取(确定 0 条),随后同一批里来了一个会物化的运行:
        从它登记那一刻起就得等它,不许沿用「不物化所以确定」那句话。"""
        day = T('2026-09-29 09:00')
        fetch_rounds.open_round('batch-a', day, materializes=False, seg='run-1')
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(day))
        fetch_rounds.open_round('batch-a', day, seg='run-2')
        self.assertEqual(BOOK(1, 0, '09:00', True), fetch_rounds.today(day))
        fetch_rounds.note_end('batch-a', 'run-2')
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(day))


class RoundOrderTests(_Base):
    """**「今天第几次」按起跑时刻排、按开工那天归属 —— 不按谁先写进库。**

    一轮的登记可能晚到(不物化的轮次登记不上时先欠着,另一个进程的下一轮先落),
    同一个业务身份还可能被重复开、跨过零点。答案只许是起跑事实的函数:拿写入先后
    回答的话,面板上的条数和时间都是**上一次**那一轮的,而用户正是靠这个数决定
    要不要再花一次模型钱。
    """

    def _round(self, key, at, *names, seg=''):
        fetch_rounds.open_round(key, T(at), seg=seg)
        fetch_rounds.note_new(key, self.caught(
            key, *(f'source/rss/{name}.md' for name in names)))
        fetch_rounds.note_end(key, seg)

    def test_the_latest_round_is_the_latest_started_not_the_latest_written(self):
        """12:00 那一轮先写进库,11:00 那一轮后写:最后一轮仍是 12:00 那一轮。"""
        self._round('later-round', '2026-09-29 12:00', 'l1')
        self._round('earlier-round', '2026-09-29 11:00', 'e1', 'e2')
        self.assertEqual(BOOK(2, 1, '12:00'),
                         fetch_rounds.today(T('2026-09-29 13:00')))

    def test_two_rounds_inside_the_same_minute_keep_their_order(self):
        """同一分钟内开的两轮也按起跑顺序(定时那一轮刚起,用户紧跟着手点一次)。

        三样东西刻意互相矛盾:写入先后、起跑时刻、key 的字典序。只有按秒以下的
        起跑时刻排,挑中的才是 `aa-late`(1 条);丢掉秒、或者拿 key / 写入先后兜,
        挑中的都是 `zz-early`(2 条)。"""
        self._round('aa-late', '2026-09-29 11:00:59', 's')
        self._round('zz-early', '2026-09-29 11:00:01', 'f1', 'f2')
        self.assertEqual(BOOK(2, 1, '11:00'),
                         fetch_rounds.today(T('2026-09-29 13:00')))

    def test_rounds_started_at_the_same_instant_fall_back_to_the_key(self):
        """同一刻开的两轮没有真实先后可恢复,但答案仍必须是数据的函数:按 key 定,
        两种写入先后给同一个答案。"""
        for name, keys in (('大的先写', ('b-round', 'a-round')),
                           ('小的先写', ('a-round', 'b-round'))):
            with self.subTest(name):
                self.reset()
                for key in keys:
                    self._round(key, '2026-09-29 11:00',
                                *(['b'] if key == 'b-round' else ['a1', 'a2']))
                self.assertEqual(BOOK(2, 1, '11:00'),
                                 fetch_rounds.today(T('2026-09-29 13:00')))

    def test_a_round_opened_twice_keeps_its_earliest_start(self):
        """同一轮被报到两次,起跑时刻取**最早**那一次,和哪一次先写进库无关。"""
        for name, order in (('早的先写', ('10:00', '12:00')),
                            ('晚的先写', ('12:00', '10:00'))):
            with self.subTest(name):
                self.reset()
                for i, at in enumerate(order):
                    self._round('batch-a', f'2026-09-29 {at}', f'p{i}', seg=f'run-{i}')
                self.assertEqual(BOOK(1, 2, '10:00'),
                                 fetch_rounds.today(T('2026-09-29 13:00')))

    def test_a_round_that_started_yesterday_is_not_todays_first(self):
        """同一个业务身份跨零点被报到两次(23:59 一次、00:01 一次):整轮算在
        **开工那天**,两种写入先后同一个答案。

        错的后果不止那行字:用户今天还没同步,面板就说「第 1 次抓取 · +3 条」(那
        3 条是昨天的);今天真的第一次同步之后它又跳成「第 2 次」。"""
        early = ('2026-09-29 23:59', ('a', 'b'), 'early-run')
        later = ('2026-09-30 00:01', ('c',), 'later-run')
        for name, order in (('早的先写', (early, later)), ('晚的先写', (later, early))):
            with self.subTest(name):
                self.reset()
                for at, names, seg in order:
                    self._round('batch-a', at, *names, seg=seg)
                self.assertEqual(BOOK(0, 0, ''),
                                 fetch_rounds.today(T('2026-09-30 00:01')))
                self.assertEqual(BOOK(1, 3, '23:59'),
                                 fetch_rounds.today(T('2026-09-29 23:59')))


class RetentionTests(_Base):
    """**账本只留两天**(今天和昨天):更早的轮次在下一次开轮时退役。

    不能只留今天 —— 23:59 开的那一轮 00:01 才物化完;也不能不清 —— 面板每 15 秒
    读一次。退役是台面下的维护动作,用户只会看到数字自己变了,所以它**不许碰还在
    窗口里的轮次的结论**,也不许留下认不回轮次的行。
    """

    def _round(self, key, at, *names, seg='run', end=True):
        fetch_rounds.open_round(key, T(at), seg=seg)
        fetch_rounds.note_new(key, self.caught(
            key, *(f'source/rss/{name}.md' for name in names)))
        if end:
            fetch_rounds.note_end(key, seg)

    def _keys(self, table):
        return sorted({row[0] for row in self.rows(f'SELECT key FROM {table}')})

    def test_rounds_older_than_yesterday_retire_with_everything_they_own(self):
        """前天的那一轮连同它登记的运行、它的成果一起删掉;**昨天的一行都不动**。"""
        self._round('two-days-ago', '2026-09-27 23:50', 'old1', 'old2')
        self._round('yesterday', '2026-09-28 09:00', 'y1')
        self._round('today', '2026-09-29 09:00', 't1', 't2')     # 这一下触发退役
        for table in ('rounds', 'segs', 'items'):
            self.assertEqual(['today', 'yesterday'], self._keys(table), table)
        self.assertEqual(BOOK(1, 2, '09:00'),
                         fetch_rounds.today(T('2026-09-29 09:00')))
        self.assertEqual(BOOK(1, 1, '09:00'),
                         fetch_rounds.today(T('2026-09-28 09:00')))

    def test_retiring_old_rounds_does_not_change_a_verdict_inside_the_window(self):
        """交完了的照旧确定、没交完的照旧是下界 —— 两个方向都不许被退役改掉。"""
        fetch_rounds.open_round('old', T('2026-09-26 09:00'))
        self._round('done', '2026-09-28 09:00', 'a')
        self._round('open', '2026-09-28 10:00', 'b', 'c', end=False)
        fetch_rounds.open_round('next', T('2026-09-29 10:00'), materializes=False)
        self.assertEqual(['done', 'next', 'open'], self._keys('rounds'))  # 真退役过
        self.assertEqual(BOOK(2, 2, '10:00', True),
                         fetch_rounds.today(T('2026-09-28 10:00')))
        fetch_rounds.note_end('open', 'run')
        self.assertEqual(BOOK(2, 2, '10:00'),
                         fetch_rounds.today(T('2026-09-28 10:00')))

    def test_a_receipt_for_a_retired_round_records_nothing(self):
        """退役之后才到的回执、不可确认标记、结束行:什么都不记。

        留下认不回轮次的行有两种后果:账本从此读不出一个确定的数;或者同一个业务
        身份日后再开时,把上一回的成果带进新的一轮。**反过来钉一边**:还在窗口里的
        昨天那一轮,迟到的回执照旧记得上。"""
        fetch_rounds.open_round('retired', T('2026-09-26 09:00'), seg='run')
        self._round('yesterday', '2026-09-28 23:59', 'y1', end=False)
        self._round('today', '2026-09-29 09:00', 't1')
        fetch_rounds.note_new('retired', self.caught('retired', 'source/rss/late.md'))
        fetch_rounds.note_unknown('retired')
        fetch_rounds.note_end('retired', 'run')
        for table in ('rounds', 'segs', 'items'):
            self.assertEqual(['today', 'yesterday'], self._keys(table), table)
        self.assertEqual(BOOK(1, 1, '09:00'),
                         fetch_rounds.today(T('2026-09-29 09:00')))
        # 同一个身份日后再开:它是一轮全新的抓取,不带回任何旧成果
        fetch_rounds.open_round('retired', T('2026-09-29 10:00'), materializes=False)
        self.assertEqual(BOOK(2, 0, '10:00'),
                         fetch_rounds.today(T('2026-09-29 10:00')))
        # 反过来:昨天那一轮过了零点才交完,照旧记得上
        fetch_rounds.note_new('yesterday', self.caught('yesterday', 'source/rss/y2.md'))
        fetch_rounds.note_end('yesterday', 'run')
        self.assertEqual(BOOK(1, 2, '23:59'),
                         fetch_rounds.today(T('2026-09-28 23:59')))


class FetchFactIsNotReportFactTests(_Base):
    """抓取事实不随日报变 —— 这是整件事的起点。"""

    def setUp(self):
        super().setUp()
        self.db = self.root / 'kb.db'
        connect = store.connect
        self.conn = connect(self.db)
        self.addCleanup(self.conn.close)
        for p in (patch.object(daily, 'VAULT_ROOT', self.vault),
                  patch.object(store, 'connect', lambda *a, **k: connect(self.db)),
                  patch.object(llm_stages, 'stage_model',
                               Mock(return_value=llm.Model('openai', 'm'))),
                  patch.object(daily_carry, 'DATA_DIR', self.root),
                  patch.object(llm, 'chat',
                               Mock(return_value='## 今日要点\n\n- **有事**:说明 [1]'))):
            p.start(); self.addCleanup(p.stop)

    def _doc(self, path, published):
        self.conn.execute(
            'INSERT INTO documents(path,source,title,account,published,url,summary,'
            'indexed_at,extracted_at,promo_level) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (path, 'rss', path, '某号', published, '', '摘要',
             '2026-09-28 09:30', '2026-09-28 09:30', ''))
        self.conn.commit()

    def _two_fetched(self, day):
        fetch_rounds.open_round('batch-a', day)
        fetch_rounds.note_new('batch-a', self.caught(
            'batch-a', 'source/rss/a.md', 'source/rss/b.md'))
        fetch_rounds.note_end('batch-a')          # 物化这一段明确走完了
        self._doc('source/rss/a.md', '2026-09-28 09:00')
        self._doc('source/rss/b.md', '2026-09-28 10:00')
        return daily.pending(first_days=1, now=day)

    def test_generating_a_report_does_not_change_what_was_fetched(self):
        """生成日报不会把「今天抓了 2 条」抹成 0:用户同步完看到数字,生成一次
        之后那个数还在,第二次同步抓回来的东西才有地方显示。"""
        day = T('2026-09-29 08:00')
        info = self._two_fetched(day)
        before = fetch_rounds.today(day)
        daily.generate(since=info['since'], until=info['until'])
        self.assertEqual(before, fetch_rounds.today(day))
        self.assertEqual(BOOK(1, 2, '08:00'), fetch_rounds.today(day))

    def test_a_failed_ledger_write_cannot_invent_new_content(self):
        """日报文件写好了、取材账本没写上 —— 这是**受支持**的降级终态(那一档
        故意倒向「多报一遍」而不是永久写死)。按钮上那个数来自抓取账本,所以它一个
        字都不受影响;拿 `daily_carried` 去反推「今天这份里有什么」的实现会在这里
        凭空报出新增。"""
        day = T('2026-09-29 08:00')
        info = self._two_fetched(day)
        # `daily` 是 `from ... import mark_carried` 进来的,所以要打它那一份名字
        with patch.object(daily, 'mark_carried',
                          Mock(side_effect=sqlite3.OperationalError('disk I/O error'))):
            daily.generate(since=info['since'], until=info['until'])
        self.assertEqual(set(), {r[0] for r in self.conn.execute(
            "SELECT path FROM daily_carried WHERE day<>'#seed'")})  # 账本确实空着
        self.assertEqual(BOOK(1, 2, '08:00'), fetch_rounds.today(day))


if __name__ == '__main__':
    unittest.main()
