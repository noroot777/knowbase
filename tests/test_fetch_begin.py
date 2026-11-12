# -*- coding: utf-8 -*-
"""往 vault 落东西之前的那次报到(`fetch_rounds.note_begin`):**盘上先有一行「这次
运行还没交完」,它才许开始导出。**

抓取阶段开过轮的运行,这一行开轮时就留下了。漏掉的是**没抓取就来导出的那种运行**
(一批里只勾了导出、抓取那一步被跳过):它加入的那一轮前面的运行都交完了,盘上写着
「确定 N 条」。事故形态都落在「另一个进程读出来是什么」上:

- 它正往 vault 落文章的整段时间里,面板照旧报那个确定的旧数;
- 它中途没了(硬退出),落下去的那几篇永远不进账,而那个数永远确定;
- 它有一笔回执没写上,「缺了一笔」只记在它自己的内存里,进程一没同上。

所以报到在前:从这一行落盘起这一轮只报下界,交了结束行才重新确定。**留不下这一行
就不往下导**(`NoEvidence`)—— 抓到的内容还在采集器那边,下次照样导得出来。

**反过来钉一边**:没开过的轮次不拦也不记(它不是一次抓取);这一行已经在盘上的不
重复要求;写锁被占而读得出「确定没开过」的照常放行;库文件坏了挪开重建,不拦。

写不上 / 硬退出的其余形态在 tests/test_fetch_faults.py。
"""
import unittest
from unittest.mock import Mock, patch

from kb import fetch_rounds, pipeline, pipeline_sources, pipeline_stages
from kb import pipeline_state as ps
from tests.fetch_rounds_fixture import BOOK, T, _Base

DAY = '2026-09-29 09:00'

# 另一个进程里**只跑导出**的那次运行:真的 `_run_export`,采集器真写出一篇之后
# `os._exit`(`finally` 一句都跑不到)。它没抓取,所以没开过轮。
_EXPORT_ONLY = '''
from unittest.mock import Mock, patch
from kb import pipeline_stages
from kb import pipeline_state as ps
ps._state.update({'running': True, 'batch': 'batch-a', 'run_id': 'run-2',
                  'planned_stages': ['export'], 'stop_requested': False,
                  'log': [], 'stages': {s: {'status': '', 'detail': ''}
                                        for s in ps.STAGES}})


class Producer:
    name = label = 'rss'

    def materialize(self):
        one = 'source/rss/b.md'
        target = config.vault_root() / one
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('---\\ntitle: b\\n---\\n只导出的那次运行真写出来的那篇\\n',
                          encoding='utf-8')
        if DIES:
            os._exit(23)
        return frozenset({Fetched('rss:' + one, 'batch-older', one)})


with patch.object(pipeline_stages, 'crawl_channels',
                  Mock(return_value=[{'channel': 'rss', 'accounts': []}])), \\
        patch.object(pipeline_stages, 'active_collector', Mock(return_value=Producer())):
    pipeline_stages._run_export()
os._exit(0)
'''


class _Joined(_Base):
    def _first_run(self):
        """这一轮的第一个运行抓了、导了、交完了:确定的 1 条。"""
        fetch_rounds.open_round('batch-a', T(DAY), seg='run-1')
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        fetch_rounds.note_end('batch-a', 'run-1')
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))


class ARunThatOnlyExportsReportsInFirstTests(_Joined):
    def test_from_reporting_in_until_its_end_the_round_is_a_lower_bound(self):
        """报到之后、交完之前,哪个进程读都是「至少」;交了结束行才重新确定,而且数上
        了它补导进来的那一篇。"""
        self._first_run()
        fetch_rounds.note_begin('batch-a', 'run-2')
        self.assertEqual(BOOK(1, 1, '09:00', True), fetch_rounds.today(T(DAY)))
        self.assertEqual(BOOK(1, 1, '09:00', True), self.restart_today(DAY))
        fetch_rounds.note_new('batch-a', self.caught('batch-older', 'source/rss/b.md'))
        fetch_rounds.note_end('batch-a', 'run-2')
        self.assertEqual(BOOK(1, 2, '09:00', fresh=1, carried=1), fetch_rounds.today(T(DAY)))
        self.assertEqual(BOOK(1, 2, '09:00', fresh=1, carried=1), self.restart_today(DAY))

    def test_a_hard_exit_in_the_real_export_stage_leaves_a_lower_bound(self):
        """整条导出阶段走真的、另一个进程**硬退出**:它真往 vault 写出了一篇,回执和
        结束行都没来得及交 —— 第一个运行那个确定的 1 条必须退成「至少 1 条」。"""
        self._first_run()
        self.elsewhere('DIES = True\n' + _EXPORT_ONLY, expect=23, clock=DAY)
        self.assertTrue((self.vault / 'source/rss/b.md').exists())
        self.assertEqual(BOOK(1, 1, '09:00', True), fetch_rounds.today(T(DAY)))
        self.assertEqual(BOOK(1, 1, '09:00', True), self.restart_today(DAY))

    def test_one_that_finished_in_another_process_is_a_certain_count(self):
        """**反过来钉一边**:那个进程把回执和结束行都交了才退出 —— 结论回到确定值,
        数上了它那一篇。永久「至少」等于把这句提示作废。"""
        self._first_run()
        self.elsewhere('DIES = False\n' + _EXPORT_ONLY, clock=DAY)
        self.assertEqual(BOOK(1, 2, '09:00', fresh=1, carried=1), fetch_rounds.today(T(DAY)))

    def test_a_receipt_it_lost_is_on_disk_before_the_process_is_gone(self):
        """报到之后有一笔回执没写上,进程随即没了(结束行也没交):「缺了一笔」只在
        那个进程的内存里,**盘上靠的是报到那一行** —— 另一个进程读出来仍然是下界。"""
        self._first_run()
        fetch_rounds.note_begin('batch-a', 'run-2')
        with self.ledger_down() as down:
            fetch_rounds.note_new('batch-a', self.caught('batch-older', 'source/rss/b.md'))
        down.assert_called()
        self.forget()
        self.assertEqual(BOOK(1, 1, '09:00', True), self.restart_today(DAY))
        self.assertEqual(BOOK(1, 1, '09:00', True), fetch_rounds.today(T(DAY)))

    def test_a_round_nobody_opened_is_neither_recorded_nor_refused(self):
        """**反过来钉一边**:只勾了导出的独立运行压根没开过轮 —— 报到什么都不记,
        不多出一次抓取,它交的回执和结束行也照旧不记。"""
        fetch_rounds.note_begin('run-x', 'run-x')
        fetch_rounds.note_new('run-x', self.caught('run-x', 'source/rss/a.md'))
        fetch_rounds.note_end('run-x', 'run-x')
        self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T(DAY)))
        self.assertEqual([], self.rows('SELECT key FROM rounds UNION ALL SELECT key FROM segs'
                                       ' UNION ALL SELECT key FROM items'))

    def test_reporting_in_again_changes_nothing_for_a_run_that_fetched(self):
        """**反过来钉一边**:抓取阶段开过轮的运行,导出进门再报到一次是空操作 ——
        照常交回执、交结束行,确定的 1 条。"""
        fetch_rounds.open_round('batch-a', T(DAY), seg='run-1')
        fetch_rounds.note_begin('batch-a', 'run-1')
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        fetch_rounds.note_end('batch-a', 'run-1')
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))
        self.assertEqual([('run-1', 1)], self.rows('SELECT seg, ended FROM segs'))

    def test_a_finished_run_that_materializes_again_has_to_finish_again(self):
        """交完过的运行又来落东西(不带运行身份的调用方都落在同一个名下):从它报到
        起这一轮重新只是下界 —— 沿用上一次的「交完了」就是拿旧凭据担保新的一段。"""
        fetch_rounds.open_round('batch-a', T(DAY))
        fetch_rounds.note_end('batch-a')
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(T(DAY)))
        fetch_rounds.note_begin('batch-a')
        self.assertEqual(BOOK(1, 0, '09:00', True), self.restart_today(DAY))
        fetch_rounds.note_end('batch-a')
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(T(DAY)))


class ReportingInThatCannotBeWrittenTests(_Joined):
    """**留不下那一行就不往下导;用不着那一行的不拦。**"""

    def test_what_is_on_disk_decides_who_may_go_on_under_a_write_lock(self):
        """写锁被别的连接攥着(真的锁):写不进去,但读得到。三种运行三个去处 ——
        要加入一轮交完了的抓取、而那一行留不下:拦;这一行开轮时已经在盘上:放行;
        这一轮确定没开过:放行(它不是一次抓取,没什么可记)。"""
        self._first_run()
        fetch_rounds.open_round('batch-a', T(DAY), seg='run-2')      # run-2 抓过,还没交完
        with self.write_locked():
            with self.assertRaises(fetch_rounds.NoEvidence) as refused:
                fetch_rounds.note_begin('batch-a', 'run-3')
            fetch_rounds.note_begin('batch-a', 'run-2')
            fetch_rounds.note_begin('run-x', 'run-x')
        self.assertIn('没有往下导', str(refused.exception))
        self.assertEqual([('run-1', 1), ('run-2', 0)],
                         self.rows('SELECT seg, ended FROM segs ORDER BY seg'))

    def test_a_run_that_already_finished_is_refused_under_a_write_lock(self):
        """交完过的那一行不算「已经在盘上」:它说的是上一段交完了,这一段留不下
        「还没交完」就不许开始。"""
        self._first_run()
        with self.write_locked(), self.assertRaises(fetch_rounds.NoEvidence):
            fetch_rounds.note_begin('batch-a', 'run-1')
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))

    def test_a_ledger_that_cannot_even_be_read_refuses(self):
        """连读都读不出来时「这一轮开没开过」说不清:拿不准就拦,不当成没开过。"""
        self._first_run()
        with self.ledger_down() as down, self.assertRaises(fetch_rounds.NoEvidence):
            fetch_rounds.note_begin('batch-a', 'run-2')
        down.assert_called()
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))

    def test_a_broken_book_is_set_aside_not_a_reason_to_refuse(self):
        """库文件本身坏了:挪开重建、照常放行(新库里这一轮没开过),那一天答不出来。
        拦的话只勾导出的同步从此一次都起不来。"""
        self._first_run()
        self.break_book()
        with self.clock(DAY):
            fetch_rounds.note_begin('batch-a', 'run-2')
            self.assertIsNone(fetch_rounds.today())
        self.assertEqual(1, len(self.set_aside()))


class TheExportStageStopsAtTheGateTests(_Joined):
    """编排那一侧:报到被拒,这一步不导,原因写在导出那张卡片上。"""

    def test_the_real_pipeline_exports_nothing_and_says_why_on_the_export_card(self):
        self._first_run()
        producer = Mock(name='rss')
        scope = [{'channel': 'rss', 'accounts': []}]
        with self.ledger_down(), \
                patch.object(pipeline, 'crawl_channels', Mock(return_value=scope)), \
                patch.object(pipeline_stages, 'crawl_channels', Mock(return_value=scope)), \
                patch.object(pipeline_stages, 'active_collector', Mock(return_value=producer)):
            raised, cards, log = self.run_pipeline(['export'], run_id='run-2')
        self.assertIsInstance(raised, fetch_rounds.NoEvidence)
        self.assertEqual('error', cards['export']['status'])
        self.assertIn('没有往下导', cards['export']['detail'])
        self.assertIn('导出没有起跑', log)
        self.assertEqual(0, producer.materialize.call_count)

    def test_with_the_ledger_up_the_same_pipeline_exports(self):
        """**反过来钉一边**:账本好着,同一条管道照常导出,这一轮数上它那一篇。"""
        self._first_run()
        producer = Mock(name='rss')
        producer.materialize.return_value = self.caught('batch-older', 'source/rss/b.md')
        scope = [{'channel': 'rss', 'accounts': []}]
        with patch.object(pipeline, 'crawl_channels', Mock(return_value=scope)), \
                patch.object(pipeline_stages, 'crawl_channels', Mock(return_value=scope)), \
                patch.object(pipeline_stages, 'active_collector', Mock(return_value=producer)):
            raised, _, _ = self.run_pipeline(['export'], run_id='run-2')
        self.assertIsNone(raised)
        self.assertEqual(1, producer.materialize.call_count)
        self.assertEqual(BOOK(1, 2, '09:00', fresh=1, carried=1), fetch_rounds.today(T(DAY)))

    def test_several_sources_at_once_stop_at_the_same_gate(self):
        """勾了好几个来源的那条路(`pipeline_sources._open`)过的是同一道闸:只导出的
        被拒,原因写在导出那张卡片上;要抓取的被拒在开轮,写在抓取那张上。两种都不在
        盘上留下这次没起跑的尝试。"""
        self._first_run()
        for steps, said, card, other in ((['export'], '导出没有起跑', 'export', 'crawl'),
                                         (['crawl', 'export'], '抓取没有起跑', 'crawl', 'export')):
            with self.subTest(steps=steps):
                stages = {name: {'status': 'pending', 'detail': ''} for name in ps.STAGES}
                with patch.dict(ps._state, {'running': True, 'log': [], 'stages': stages,
                                            'planned_stages': steps}), self.ledger_down():
                    with self.assertRaises(fetch_rounds.NoEvidence):
                        pipeline_sources._open(steps, 'batch-a', 'run-2')
                    cards, log = dict(ps._state['stages']), '\n'.join(ps._state['log'])
                self.assertEqual(('error', 'pending'),
                                 (cards[card]['status'], cards[other]['status']))
                self.assertIn(said, log)
                self.assertEqual(BOOK(1, 1, '09:00'), self.restart_today(DAY))

    def test_several_sources_that_also_fetch_register_once_and_have_to_finish(self):
        """**反过来钉一边**:账本好着。要抓取又要导出的那一轮,开轮那一笔已经留下了
        「还没交完」;只导出的那一轮靠报到 —— 两种都从登记起只报下界。"""
        self._first_run()
        for steps in (['crawl', 'export'], ['export']):
            with self.subTest(steps=steps):
                with patch.dict(ps._state, {'running': True, 'planned_stages': steps}), \
                        self.clock(DAY):
                    pipeline_sources._open(steps, 'batch-a', f'run-{len(steps) + 1}')
                self.assertEqual(BOOK(1, 1, '09:00', True), self.restart_today(DAY))
                fetch_rounds.note_end('batch-a', f'run-{len(steps) + 1}')
                self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))


if __name__ == '__main__':
    unittest.main()
