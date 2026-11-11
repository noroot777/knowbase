# -*- coding: utf-8 -*-
"""库文件本身坏了(不是一个数据库、内容损坏):**展示账本不许把抓取永久拦住,也
不许假装那一天的账还在。**

- 读的那一侧只答「不可确认」,一个字节都不动它。
- 下一次开轮把坏文件**挪开**(留着,不删)、重建、照常登记放行 —— 这一档不拦:
  文章、库、日报都不在这份账本里,拦下去就是每一次同步都起不来。
- 重建的那一天从此答不出来(今天抓过几次我们不知道了),第二天恢复正常。
- **只是暂时写不进去的库不算坏**(被别的进程攥着写锁、此刻打不开):那一档照旧按
  「登记不上」处理,一个文件都不许挪 —— 挪了就是把一份好账本连同当天的记录扔掉。

写不上 / 硬退出 / 并发在 tests/test_fetch_faults.py,旧账本(JSONL)导入时读不全在
tests/test_fetch_legacy.py。
"""
import os
import sqlite3
import unittest
from unittest.mock import Mock, patch

from kb import fetch_rounds, pipeline_stages
from kb import pipeline_state as ps
from tests.fetch_rounds_fixture import BOOK, T, _Base

DAY = '2026-09-29 09:00'


class ABrokenBookIsSetAsideTests(_Base):
    def _round(self, key, at, *names):
        fetch_rounds.open_round(key, T(at), seg='run')
        fetch_rounds.note_new(key, self.caught(
            key, *(f'source/rss/{name}.md' for name in names)))
        fetch_rounds.note_end(key, 'run')

    def test_a_broken_book_is_unknown_and_reading_leaves_it_alone(self):
        """账本坏了要说「不可确认」:当成空的话面板笃定地说「今天还没有抓取」,
        而今天确实抓过 9 条。读和交回执都不抛,也都不动那个文件。"""
        self._round('batch-a', DAY, *(f'p{i}' for i in range(9)))
        junk = self.break_book()
        self.assertIsNone(fetch_rounds.today(T(DAY)))
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/late.md'))
        fetch_rounds.note_end('batch-a', 'run')
        self.assertIsNone(fetch_rounds.today(T(DAY)))
        self.assertIsNone(self.restart_today(DAY))
        self.assertEqual(junk, self.book().read_bytes())
        self.assertEqual([], self.set_aside())

    def test_the_next_round_sets_it_aside_and_the_collector_still_runs(self):
        """走真的 `_run_crawl`:坏掉的展示账本不许把这一轮拦在采集器之前。坏文件被
        挪到一边、**字节原样留着**(删掉就再也查不了它是怎么坏的),这一轮登记在
        新库里;而今天的次数答不出来 —— 不许把它报成「第 1 次」。"""
        self._round('batch-a', DAY, 'a')
        junk = self.break_book()
        producer = Mock(name='rss')
        with self.clock('2026-09-29 10:00'):
            with patch.dict(ps._state, {'running': True, 'batch': 'batch-b',
                                        'run_id': 'run-2',
                                        'planned_stages': ['crawl', 'export']}), \
                    patch.object(pipeline_stages, 'crawl_channels',
                                 Mock(return_value=[{'channel': 'rss', 'accounts': []}])), \
                    patch.object(pipeline_stages, 'active_collector',
                                 Mock(return_value=producer)):
                try:
                    pipeline_stages._run_crawl({'channel': 'rss'})
                except Exception as exc:                 # noqa: BLE001 - 判据是后果
                    self.fail(f'坏掉的展示账本把抓取拦住了:{type(exc).__name__}')
            self.assertEqual(1, producer.fetch.call_count)
            fetch_rounds.note_new('batch-b', ())
            fetch_rounds.note_end('batch-b', 'run-2')
            self.assertIsNone(fetch_rounds.today())
        self.assertIsNone(self.restart_today('2026-09-29 10:00'))
        self.assertEqual([junk], [path.read_bytes() for path in self.set_aside()])
        self.assertEqual([('batch-b',)], self.rows('SELECT key FROM rounds'))

    def test_the_day_it_broke_stays_unknown_and_the_next_day_is_normal(self):
        """重建那一天之后再抓几次都还是「不可确认」(坏掉之前抓过几次已经不知道
        了);第二天的账是完整的,照常给确定的数 —— 而回头问重建那天仍然答不出来。"""
        self._round('batch-a', DAY, 'a')
        self.break_book()
        self._round('batch-b', '2026-09-29 10:00', 'b')
        self._round('batch-c', '2026-09-29 15:00', 'c1', 'c2')
        self.assertIsNone(fetch_rounds.today(T('2026-09-29 15:00')))
        next_day = '2026-09-30 09:00'
        self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T('2026-09-30 08:00')))
        self._round('batch-d', next_day, 'd1', 'd2')
        self.assertEqual(BOOK(1, 2, '09:00'), fetch_rounds.today(T(next_day)))
        self.assertEqual(BOOK(1, 2, '09:00'), self.restart_today(next_day))
        self.assertIsNone(fetch_rounds.today(T('2026-09-29 23:00')))

    def test_a_fetch_only_round_rebuilds_it_too(self):
        """不物化的运行碰上坏库也是挪开重建、当场登记上,不是欠着:欠着的话那一行
        永远补不上(每一次补写都撞在同一个坏文件上),面板从此一直「不可确认」。"""
        self.break_book()
        fetch_rounds.open_round('batch-a', T(DAY), materializes=False)
        self.assertEqual(1, len(self.set_aside()))
        self.forget()                                    # 就算进程这时没了
        self.assertEqual([('batch-a',)], self.rows('SELECT key FROM rounds'))
        self.assertIsNone(fetch_rounds.today(T(DAY)))    # 重建那天:答不出来
        next_day = T('2026-09-30 09:00')
        fetch_rounds.open_round('batch-b', next_day, materializes=False)
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(next_day))

    def test_a_book_that_is_only_busy_is_not_set_aside(self):
        """另一个进程攥着写锁超过了等待上限(真的锁,不打桩):这是「登记不上」,
        不是坏库。会物化的照拦、不物化的欠着,**账本一个文件都不许挪** —— 锁一放,
        之前确认过的那一轮原样还在,被拒的那一次不在,欠着的那一轮补上。

        顺带钉住读不受写锁牵连:没有欠账时,面板照旧读得出那个确定的数。"""
        self._round('batch-a', DAY, 'a')
        holder = sqlite3.connect(self.book())
        self.addCleanup(holder.close)
        holder.execute('BEGIN IMMEDIATE')
        with patch.object(fetch_rounds, '_BUSY_SECONDS', 0.05):
            with self.assertRaises(fetch_rounds.NoEvidence):
                fetch_rounds.open_round('batch-b', T('2026-09-29 10:00'))
            self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))
            fetch_rounds.open_round('batch-c', T('2026-09-29 11:00'), materializes=False)
            self.assertIsNone(fetch_rounds.today(T('2026-09-29 11:00')))
        holder.rollback()
        self.assertEqual([], self.set_aside())
        self.assertEqual(BOOK(2, 0, '11:00'), fetch_rounds.today(T('2026-09-29 11:00')))
        self.assertEqual([('batch-a', 1), ('batch-c', 0)], self.rows(
            'SELECT key, (SELECT count(*) FROM items WHERE items.key = rounds.key)'
            ' FROM rounds ORDER BY key'))

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0,
                     'root 不受文件权限限制,这一档摆不出来')
    def test_a_book_we_cannot_open_right_now_is_not_set_aside(self):
        """此刻打不开(权限、目录暂时不可用)同样不是坏库:拦住这一轮,读的那一侧
        说「不可确认」,文件留在原处;权限一恢复,原来那个确定的数一个字不变。"""
        self._round('batch-a', DAY, 'a')
        self.book().chmod(0o000)
        self.addCleanup(self.book().chmod, 0o644)
        with self.assertRaises(fetch_rounds.NoEvidence):
            fetch_rounds.open_round('batch-b', T('2026-09-29 10:00'))
        self.assertIsNone(fetch_rounds.today(T(DAY)))
        self.assertEqual([], self.set_aside())
        self.book().chmod(0o644)
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))


class ARebuildThatFailedHalfWayTests(_Base):
    """坏文件挪开之后、重建登记之前出了岔子:「那天答不出来」这句话不许跟着丢。"""

    def test_a_rebuild_whose_registration_failed_still_leaves_the_day_unknown(self):
        """坏文件已经挪开,紧接着重建那一笔没写上(那一下库又连不上)。

        这一轮被拦住是对的;但**今天的账断过**这件事不许跟着丢:之后第一个连上来
        的人会建出一个干净的空库,面板把坏掉之前抓过的那几次说成「今天还没有
        抓取」,下一次同步又成了「第 1 次」。"""
        fetch_rounds.open_round('batch-a', T(DAY))
        fetch_rounds.note_end('batch-a')
        self.break_book()
        real_aside, real_connect, fail = fetch_rounds._set_aside, fetch_rounds._connect, []

        def aside_then_trouble(at):
            real_aside(at)
            fail.append(1)

        def connect():
            if fail:
                fail.clear()
                raise sqlite3.OperationalError('database is locked')
            return real_connect()

        with patch.object(fetch_rounds, '_set_aside', aside_then_trouble), \
                patch.object(fetch_rounds, '_connect', connect), \
                self.assertRaises(fetch_rounds.NoEvidence):
            fetch_rounds.open_round('batch-b', T('2026-09-29 10:00'))
        self.assertEqual(1, len(self.set_aside()))           # 前提:坏文件确实挪开了
        self.assertIsNone(fetch_rounds.today(T('2026-09-29 10:00')))
        fetch_rounds.open_round('batch-c', T('2026-09-29 11:00'))
        fetch_rounds.note_end('batch-c')
        self.assertIsNone(fetch_rounds.today(T('2026-09-29 11:00')))


if __name__ == '__main__':
    unittest.main()
