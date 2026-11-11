# -*- coding: utf-8 -*-
"""账本写不上、进程硬退出、几条线程一起写:**哪一种都不许变出一个看着确定的偏小值。**

账本的每个动作是一笔事务,要么整笔提交、要么一行不留。在这之上故障分三档,各有
各的说法:

- **会物化的运行登记不上 → 不往下抓**(`NoEvidence`),而且这次尝试盘上、内存里都
  不留痕:继续抓会产生一批永远不进账的文章(重导时它们已经不算新文件);留痕的话
  故障修好后光读一次页面,那次没起跑的尝试就成了「今天第 1 次抓取」。
- **不物化的运行登记不上 → 不拦**(它一篇都落不进 vault),那一行先欠着,下一次写
  或者面板下一次读时补上;欠着期间只答「不可确认」。
- **登记之后哪一笔没写上 → 不抛**(展示账本不该把抓取带红),这一轮从此只报下界,
  后来的结束行解除不了。欠着那一笔期间同样只答「不可确认」。

进程在交结束行之前没了,那次运行登记过而没结束,同样只是下界。

判据一律落在面板上那个数(`today()` 的整份回答),以及「采集器到底跑没跑」。**每一档
都反过来钉一边**:该拦的拦住,不该拦的照旧放行;该降级的降级,不相干的轮次不受牵连。
库文件本身坏了在 tests/test_fetch_broken.py,账本本体在 tests/test_fetch_rounds.py。
"""
import sqlite3
import threading
import unittest
from unittest.mock import Mock, patch

from kb import fetch_rounds, pipeline, pipeline_stages
from kb import pipeline_state as ps
from tests.fetch_rounds_fixture import BOOK, T, _Base

DAY = '2026-09-29 09:00'

# 硬退出那一例的子进程:真的 `_run_crawl` / `_run_export`,采集器真写出一篇之后
# `os._exit`。**不能用抛异常代替** —— `finally` 还能跑的进程和「连收尾的机会都没有」
# 是两回事。
_KILLED_MID_EXPORT = '''
from unittest.mock import Mock, patch
from kb import pipeline_stages
from kb import pipeline_state as ps
ps._state.update({'running': True, 'batch': 'batch-a', 'run_id': 'run-2',
                  'planned_stages': ['crawl', 'export'], 'stop_requested': False,
                  'log': [], 'stages': {s: {'status': '', 'detail': ''}
                                        for s in ps.STAGES}})


class Producer:
    name = label = 'rss'

    def fetch(self, scope):
        pass

    def materialize(self):
        one = 'source/rss/b.md'
        target = config.VAULT_ROOT / one
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('---\\ntitle: b\\n---\\n第二个运行真写出来的那篇\\n',
                          encoding='utf-8')
        if DIES:
            os._exit(23)
        return frozenset({Fetched('rss:' + one, 'batch-a', one)})


with patch.object(pipeline_stages, 'crawl_channels',
                  Mock(return_value=[{'channel': 'rss', 'accounts': []}])), \\
        patch.object(pipeline_stages, 'active_collector', Mock(return_value=Producer())):
    pipeline_stages._run_crawl()
    pipeline_stages._run_export()
os._exit(0)
'''


def _crawl(batch, run_id, producer, planned=('crawl', 'export')):
    """真走 `pipeline_stages._run_crawl`(开轮那道闸在它里面),只换采集器。"""
    with patch.dict(ps._state, {'running': True, 'batch': batch, 'run_id': run_id,
                                'planned_stages': list(planned)}), \
            patch.object(pipeline_stages, 'crawl_channels',
                         Mock(return_value=[{'channel': 'rss', 'accounts': []}])), \
            patch.object(pipeline_stages, 'active_collector',
                         Mock(return_value=producer)):
        pipeline_stages._run_crawl({'channel': 'rss'})
    return producer


class ARefusedStartLeavesNoTraceTests(_Base):
    """**会物化的运行登记不上:采集器一次都不许跑,这次尝试一行都不许留下。**"""

    def _first_run(self):
        fetch_rounds.open_round('batch-a', T(DAY), seg='run-1')
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        fetch_rounds.note_end('batch-a', 'run-1')
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))

    def test_a_round_that_cannot_register_does_not_fetch_and_is_not_a_round(self):
        """登记不上 → `fetch` 一次都没跑;故障修好之后**光读一次页面**,那次没起跑
        的尝试不许变成当天的一次抓取(服务常驻,内存里留着什么就会被补写成什么)。

        留痕的后果:面板写「第 1 次抓取 · 至少 0 条」,而采集器一个请求都没发;
        随后真正第一次同步完成,它又变成「第 2 次」。"""
        producer = Mock(name='rss')
        with self.clock(DAY):
            with self.ledger_down() as down:
                with self.assertRaises(fetch_rounds.NoEvidence) as refused:
                    _crawl('batch-refused', 'run-1', producer)
                self.assertIsNone(fetch_rounds.today())      # 故障还在:答不出来
            down.assert_called()
            self.assertIn('没有往下抓', str(refused.exception))
            self.assertEqual(0, producer.fetch.call_count)
            self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today())   # 修好了,只读一次
            self.assertEqual([], self.rows('SELECT key FROM rounds'))
            self.assertEqual(BOOK(0, 0, ''), self.restart_today(DAY))
            # 真正的第一次抓取才是「第 1 次」
            _crawl('batch-real', 'run-2', producer)
            fetch_rounds.note_new('batch-real', ())
            fetch_rounds.note_end('batch-real', 'run-2')
            self.assertEqual(1, producer.fetch.call_count)
            self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today())

    def test_a_refused_run_does_not_lower_the_round_it_belongs_to(self):
        """同一个业务身份底下第二个运行被拒:它不许留下一个永远不交结束行的登记,
        把第一个运行交完的那个确定数永久压成「至少」—— 它压根没抓。"""
        self._first_run()
        producer = Mock(name='rss')
        with self.clock(DAY), self.ledger_down(), \
                self.assertRaises(fetch_rounds.NoEvidence):
            _crawl('batch-a', 'run-2', producer)
        self.assertEqual(0, producer.fetch.call_count)
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))
        self.assertEqual(BOOK(1, 1, '09:00'), self.restart_today(DAY))
        self.assertEqual([('run-1', 1)], self.rows('SELECT seg, ended FROM segs'))

    def test_a_refusal_keeps_what_earlier_writes_still_owe(self):
        """**反过来钉一边**:拒绝只撤自己这一次尝试。之前丢过一笔的轮次、还没登记
        上的不物化轮次,它们欠着的东西一个都不许顺手清掉 —— 清掉就是把一个真缺口
        说成确定值。"""
        self._first_run()
        with self.ledger_down():
            fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/b.md'))
            fetch_rounds.open_round('fetch-only', T('2026-09-29 08:00'),
                                    materializes=False)
            with self.assertRaises(fetch_rounds.NoEvidence):
                fetch_rounds.open_round('batch-a', T(DAY), seg='run-2')
        # 08:00 那一轮补登记上了(今天两轮);09:00 那一轮丢过一笔,只是下界
        self.assertEqual(BOOK(2, 1, '09:00', True), fetch_rounds.today(T(DAY)))

    def test_a_registration_that_failed_half_way_leaves_no_round(self):
        """登记是**一笔**事务:开轮那一句成了、登记运行那一句没成,盘上一行都不留。

        只落下开轮行的话,它既够算一次抓取、又没有任何运行要等 —— 一次没起跑的
        尝试成了「第 1 次抓取 · 确定 0 条」。**反过来钉一边**:不物化的运行用不到
        坏掉的那一句,照旧登记得上。"""
        broken = patch.object(fetch_rounds, '_ENLIST',
                              'INSERT INTO no_such_table (key, seg) VALUES (?, ?)')
        with broken:
            with self.assertRaises(fetch_rounds.NoEvidence):
                fetch_rounds.open_round('batch-a', T(DAY), seg='run-1')
            self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T(DAY)))
            fetch_rounds.open_round('batch-b', T(DAY), materializes=False)
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(T(DAY)))

    def test_a_data_directory_that_went_away_refuses_and_then_recovers(self):
        """数据目录的位置被占成一个普通文件:登记不上就拦,此刻只能说不可确认;
        故障过去、再点一次同步,这一轮照常登记、照常计数,而且是第 1 次。"""
        data = self.root / 'data'
        data.write_text('占住目录位置', encoding='utf-8')
        with patch.object(fetch_rounds, 'DATA_DIR', data):
            with self.assertRaises(fetch_rounds.NoEvidence):
                fetch_rounds.open_round('batch-a', T(DAY))
            self.assertIsNone(fetch_rounds.today(T(DAY)))
            data.unlink()
            fetch_rounds.open_round('batch-a', T(DAY))
            fetch_rounds.note_new('batch-a', self.caught(
                'batch-a', 'source/rss/a.md', 'source/rss/b.md'))
            fetch_rounds.note_end('batch-a')
            self.assertEqual(BOOK(1, 2, '09:00'), fetch_rounds.today(T(DAY)))

    def _pipeline(self, stages, batch='batch-a'):
        """起跑到收尾都走真的 `_run_pipeline`,返回 `(异常, crawl 卡片, 日志)`。"""
        with patch.object(ps, '_STATE_FILE', self.root / 'pipeline_state.json'), \
                patch.dict(ps._state, {
                    'run_id': 'run-1', 'batch': batch, 'running': True, 'log': [],
                    'planned_stages': list(stages), 'stop_requested': False,
                    'current_stage': '', 'finished_at': '', 'seq_gen': 1,
                    'stages': {name: {'status': 'pending', 'detail': ''}
                               for name in ps.STAGES}}):
            try:
                pipeline._run_pipeline(list(stages), {'channel': 'rss'})
                raised = None
            except Exception as exc:                     # noqa: BLE001 - 就是在取它
                raised = exc
            return raised, dict(ps._state['stages']['crawl']), '\n'.join(ps._state['log'])

    def test_the_refusal_is_written_on_the_stage_card_and_nothing_is_exported(self):
        """拦住的那句话要出现在抓取那张卡片上(这道闸的代价全押在「误报看得见」),
        而且后面的导出阶段不许跑 —— 它才是真往 vault 落文章的那一步。"""
        producer = Mock(name='rss')
        scope = [{'channel': 'rss', 'accounts': []}]
        with self.ledger_down(), \
                patch.object(pipeline, 'crawl_channels', Mock(return_value=scope)), \
                patch.object(pipeline_stages, 'crawl_channels', Mock(return_value=scope)), \
                patch.object(pipeline_stages, 'active_collector',
                             Mock(return_value=producer)):
            raised, card, log = self._pipeline(['crawl', 'export'])
        self.assertIsInstance(raised, fetch_rounds.NoEvidence)
        self.assertEqual('error', card['status'])
        self.assertIn('没有往下抓', card['detail'])
        self.assertIn('抓取没有起跑', log)
        self.assertEqual(0, producer.fetch.call_count)
        self.assertEqual(0, producer.materialize.call_count)

    def test_a_runtime_error_from_the_collector_is_not_called_a_refusal(self):
        """**反过来钉一边(编排那一侧)**:只有登记不上那一档才算「抓取没有起跑」。

        拿 `RuntimeError` 当判据的话,采集器自己抛的运行时错误(连接炸了、远端返回
        畸形)也会被说成「没有起跑」—— 而它明明跑了一半,那句话会把人引到磁盘和
        权限上去。"""
        with patch.object(pipeline, '_run_crawl',
                          Mock(side_effect=RuntimeError('采集通道炸了'))):
            raised, card, log = self._pipeline(['crawl'], batch='')
        self.assertIsInstance(raised, RuntimeError)
        self.assertNotIn('没有起跑', card['detail'])
        self.assertNotIn('没有起跑', log)
        self.assertIn('流程中断', card['detail'])        # 收尾补的那句通用说法


class AFetchOnlyRoundIsOwedNotRefusedTests(_Base):
    """**不物化的运行登记不上:不拦,那一行先欠着,欠着期间只答「不可确认」。**"""

    def test_it_is_not_refused_and_the_next_read_registers_it(self):
        """账本连不上时只勾了抓取的运行照旧往下跑(它没有会被少记的成果);面板
        这期间说「不可确认」,账本一好,下一次读自己把那一行补上 —— 不必等下一次
        抓取。补上之后另一个进程读出来也是这一轮。"""
        producer = Mock(name='rss')
        with self.clock(DAY):
            with self.ledger_down() as down:
                _crawl('batch-a', 'run-1', producer, planned=('crawl',))
                self.assertIsNone(fetch_rounds.today())
            down.assert_called()
            self.assertEqual(1, producer.fetch.call_count)   # 没被拦
            self.assertEqual([], self.rows('SELECT key FROM rounds'))
            self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today())
        self.assertEqual(BOOK(1, 0, '09:00'), self.restart_today(DAY))

    def test_while_it_is_owed_the_answer_is_not_the_previous_rounds_count(self):
        """今天确实又抓过一次,而盘上最新的还是上一次那一轮:拿上一轮的数当答案,
        就是把上一次的成果说成这一次的。所以这一档只能答「不可确认」。"""
        fetch_rounds.open_round('batch-a', T(DAY))
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        fetch_rounds.note_end('batch-a')
        later = T('2026-09-29 14:00')
        with self.ledger_down():
            fetch_rounds.open_round('batch-b', later, materializes=False)
            self.assertIsNone(fetch_rounds.today(later))
        self.assertEqual(BOOK(2, 0, '14:00'), fetch_rounds.today(later))

    def test_the_next_write_registers_it_under_its_own_start_time(self):
        """欠着的那一行由下一次**写**补上(哪一轮的写都行),而且按它**自己的**
        起跑时刻归位:补登记落库比 12:00 那一轮晚,它仍然是 11:00 开的那一轮。"""
        with self.ledger_down():
            fetch_rounds.open_round('fetch-only', T('2026-09-29 11:00'),
                                    materializes=False)
        self.elsewhere('''
fetch_rounds.open_round('later-round', T('2026-09-29 12:00'), seg='run')
one = 'source/rss/later.md'
fetch_rounds.note_new('later-round', [Fetched('rss:' + one, 'later-round', one)])
fetch_rounds.note_end('later-round', 'run')
''', clock='2026-09-29 12:00')
        fetch_rounds.note_new('later-round', ())         # 本进程的下一次写
        self.forget()                                    # 这之后进程没了也不要紧
        self.assertEqual(BOOK(2, 1, '12:00'),
                         fetch_rounds.today(T('2026-09-29 13:00')))
        self.assertEqual([('2026-09-29 11:00',)], self.rows(
            "SELECT at FROM rounds WHERE key='fetch-only'"))


class AWriteThatDidNotLandIsALowerBoundTests(_Base):
    """**登记之后哪一笔没写上:不抛,这一轮从此只报下界。**"""

    def _open(self, key='batch-a', at=DAY):
        fetch_rounds.open_round(key, T(at), seg='run-1')

    def test_a_lost_receipt_is_unknown_now_and_a_lower_bound_from_then_on(self):
        """回执写不上:此刻说「不可确认」(不是 0 条);账本好了之后结束行照常落下,
        **而这一轮不许因此回到确定值** —— 文章已经入库,那 3 条没进账。

        重交一遍只把条数补回来,下界那一位不撤;另一个进程读出来也是下界。"""
        self._open()
        lost = self.caught('batch-a', *(f'source/rss/{c}.md' for c in 'abc'))
        with self.ledger_down() as down:
            fetch_rounds.note_new('batch-a', lost)           # 不抛
            self.assertIsNone(fetch_rounds.today(T(DAY)))
        down.assert_called()
        fetch_rounds.note_end('batch-a', 'run-1')
        self.assertEqual(BOOK(1, 0, '09:00', True), fetch_rounds.today(T(DAY)))
        fetch_rounds.note_new('batch-a', lost)
        self.assertEqual(BOOK(1, 3, '09:00', True), fetch_rounds.today(T(DAY)))
        self.forget()
        self.assertEqual(BOOK(1, 3, '09:00', True), self.restart_today(DAY))

    def test_every_kind_of_lost_write_leaves_the_same_mark(self):
        """回执、不可确认标记、结束行,丢了哪一种都一样:欠着时不可确认,补上之后
        是下界 —— 丢的是结束行、随后又成功交了一次,也不解除。

        **面板下一次读自己就把那一位落到盘上**(不必等下一次抓取):读过之后进程
        没了,随后交上来的结束行照样解除不了它。"""
        for name, lose in (
                ('回执', lambda: fetch_rounds.note_new('batch-a', ())),
                ('不可确认标记', lambda: fetch_rounds.note_unknown('batch-a')),
                ('结束行', lambda: fetch_rounds.note_end('batch-a', 'run-1'))):
            with self.subTest(name):
                self.reset()
                self._open()
                with self.ledger_down():
                    lose()
                    self.assertIsNone(fetch_rounds.today(T(DAY)))
                self.assertEqual(BOOK(1, 0, '09:00', True), fetch_rounds.today(T(DAY)))
                self.forget()
                fetch_rounds.note_end('batch-a', 'run-1')
                self.assertEqual(BOOK(1, 0, '09:00', True), fetch_rounds.today(T(DAY)))

    def test_a_lost_write_for_a_round_nobody_opened_invents_nothing(self):
        """**反过来钉一边**:写不上、这一轮又压根没开过(只勾了导出的运行在交成果)
        —— 账本好了之后什么都不记:不多出一次抓取,也不留认不回轮次的行。"""
        with self.ledger_down():
            fetch_rounds.note_new('ghost', self.caught('ghost', 'source/rss/a.md'))
            fetch_rounds.note_end('ghost', 'run-1')
            self.assertIsNone(fetch_rounds.today(T(DAY)))
        self.assertEqual(BOOK(0, 0, ''), fetch_rounds.today(T(DAY)))
        self.assertEqual([], self.rows(
            'SELECT key FROM rounds UNION ALL SELECT key FROM segs '
            'UNION ALL SELECT key FROM items'))

    def test_a_lost_write_does_not_taint_another_round(self):
        """**反过来钉一边**:丢过一笔的是 09:00 那一轮;10:00 那一轮每一笔都写上了,
        它照旧是确定的 2 条。把缺口记成全局的话,一次写故障之后当天永久「至少」。"""
        self._open()
        with self.ledger_down():
            fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        fetch_rounds.note_end('batch-a', 'run-1')
        self.assertEqual(BOOK(1, 0, '09:00', True), fetch_rounds.today(T(DAY)))
        later = '2026-09-29 10:00'
        self._open('batch-b', later)
        fetch_rounds.note_new('batch-b', self.caught(
            'batch-b', 'source/rss/b.md', 'source/rss/c.md'))
        fetch_rounds.note_end('batch-b', 'run-1')
        self.assertEqual(BOOK(2, 2, '10:00'), fetch_rounds.today(T(later)))

    def test_a_mark_owed_for_a_retired_round_does_not_haunt_today(self):
        """常驻进程欠着三天前那一轮的一笔,那一轮随后过了保留窗口退役:补写时它
        已经不在了,**今天的答案不许因此永久「不可确认」**,也不留认不回轮次的行。"""
        self._open('old-round', '2026-09-26 09:00')
        with self.ledger_down():
            fetch_rounds.note_new('old-round', self.caught('old-round', 'source/rss/o.md'))
        self._open('today-round')                         # 这一下顺带让旧那一轮退役
        fetch_rounds.note_new('today-round', self.caught('today-round', 'source/rss/t.md'))
        fetch_rounds.note_end('today-round', 'run-1')
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))
        self.assertEqual([('today-round',)], self.rows(
            'SELECT key FROM rounds UNION SELECT key FROM segs UNION SELECT key FROM items'))

    def test_a_write_lost_while_another_thread_catches_up_is_not_forgotten(self):
        """面板那一跳正在替欠着的那一笔补写,管道线程这时又丢了**另一轮**的一笔:
        补写成功只许划掉它自己写下去的那几笔。

        一句「全清」的后果:后丢的那一笔再也没人知道,而它那一轮随后交了结束行,
        面板报一个确定的偏小值。交错是摆出来的,不靠撞运气。"""
        fetch_rounds.open_round('batch-a', T(DAY), seg='run-a')
        later = T('2026-09-29 10:00')
        fetch_rounds.open_round('batch-b', later, seg='run-b')
        with self.ledger_down():
            fetch_rounds.note_new('batch-a', ())             # 第一笔:batch-a 欠着
        entered, release, seen = threading.Event(), threading.Event(), []
        real = fetch_rounds._connect

        def staged():
            if threading.current_thread().name != 'panel':
                raise sqlite3.OperationalError('database is locked')
            if not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('放行等超时了')
            return real()

        with patch.object(fetch_rounds, '_connect', staged):
            panel = threading.Thread(
                name='panel', target=lambda: seen.append(fetch_rounds.today(later)))
            panel.start()
            self.assertTrue(entered.wait(10))                # 面板正卡在补写里
            fetch_rounds.note_new('batch-b', ())             # 第二笔:batch-b 也丢了
            release.set()
            panel.join(10)
            self.assertFalse(panel.is_alive())
        self.assertEqual([None], seen)       # 还欠着一笔:这一跳不许给确定值
        fetch_rounds.note_end('batch-a', 'run-a')
        fetch_rounds.note_end('batch-b', 'run-b')
        self.assertEqual(BOOK(2, 0, '10:00', True), fetch_rounds.today(later))


class AProcessThatVanishedTests(_Base):
    """**进程在交结束行之前没了:那次运行登记过而没结束,只报下界。** 各进程、各
    线程各开各的连接,谁写下去的都在同一个库里。"""

    def _first_run(self):
        fetch_rounds.open_round('batch-a', T(DAY), seg='run-1')
        fetch_rounds.note_new('batch-a', self.caught('batch-a', 'source/rss/a.md'))
        fetch_rounds.note_end('batch-a', 'run-1')
        self.assertEqual(BOOK(1, 1, '09:00'), fetch_rounds.today(T(DAY)))

    def test_a_hard_exit_in_the_real_stages_leaves_a_lower_bound(self):
        """整条阶段走真的、另一个进程**硬退出**(`os._exit`,`finally` 一句都跑
        不到):它真往 vault 写出了第二篇,回执和结束行都没来得及交 —— 第一个运行
        那个确定的 1 条必须退成「至少 1 条」。"""
        self._first_run()
        self.elsewhere('DIES = True\n' + _KILLED_MID_EXPORT, expect=23, clock=DAY)
        self.assertTrue((self.vault / 'source/rss/b.md').exists())
        self.assertEqual(BOOK(1, 1, '09:00', True), fetch_rounds.today(T(DAY)))
        self.assertEqual(BOOK(1, 1, '09:00', True), self.restart_today(DAY))

    def test_a_run_that_finished_in_another_process_is_a_certain_count(self):
        """**反过来钉一边**:那个进程把回执和结束行都交了才退出 —— 结论回到确定值,
        而且数上了它那一篇。永久「至少」等于把这句提示作废。"""
        self._first_run()
        self.elsewhere('DIES = False\n' + _KILLED_MID_EXPORT, clock=DAY)
        self.assertEqual(BOOK(1, 2, '09:00'), fetch_rounds.today(T(DAY)))

    def test_writers_on_separate_threads_lose_nothing(self):
        """八条线程各交一篇回执、八条各开一轮,其中一次开轮还顺带让过期那一轮
        退役:一篇不丢、一轮不少,也没有哪一笔因为抢不到写锁被记成缺口。"""
        fetch_rounds.open_round('batch-a', T(DAY), seg='run')
        fetch_rounds.open_round('stale', T('2026-09-20 09:00'), materializes=False)
        gate, errors = threading.Barrier(16), []

        def guarded(work, *args):
            try:
                gate.wait(10)
                work(*args)
            except Exception as exc:                     # noqa: BLE001 - 交给主线程判
                errors.append(exc)

        def receipt(i):
            fetch_rounds.note_new('batch-a', self.caught('batch-a', f'source/rss/p{i}.md'))

        def opener(i):
            fetch_rounds.open_round(f'side-{i}', T('2026-09-29 08:00'), materializes=False)

        threads = [threading.Thread(target=guarded, args=(work, i))
                   for i in range(8) for work in (receipt, opener)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual([], errors)
        fetch_rounds.note_end('batch-a', 'run')
        self.assertEqual(BOOK(9, 8, '09:00'), fetch_rounds.today(T(DAY)))
        self.assertEqual([], self.rows("SELECT key FROM rounds WHERE key='stale'"))


class TwoThingsAtOnceTests(_Base):
    """面板那一跳和管道线程撞在一起时,谁都不许因此拿到一个错的答案。"""

    def test_two_first_connections_at_once_both_get_through(self):
        """库还没建好(头一次用、或者坏库刚被挪开)时,面板那一跳和开轮同时连上。

        两边都该等到对方建完再继续:开轮不许因此被拦(`NoEvidence` = 这一次同步
        不抓了),面板也不该答「不可确认」。这是真并发,单次不一定撞上,所以连摆
        六十局。"""
        refused, unknown = [], []
        for i in range(60):
            gate = threading.Barrier(2)

            def panel():
                gate.wait(10)
                if fetch_rounds.today(T(DAY)) is None:
                    unknown.append(i)

            def sync():
                gate.wait(10)
                try:
                    fetch_rounds.open_round('batch-a', T(DAY))
                except fetch_rounds.NoEvidence:
                    refused.append(i)

            with patch.object(fetch_rounds, 'DATA_DIR', self.root / f'fresh-{i}'):
                threads = [threading.Thread(target=panel), threading.Thread(target=sync)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(30)
        self.assertEqual(([], []), (refused, unknown),
                         '头一次建库时并发的连接被当成「登记不上 / 读不出来」了')

    def test_a_round_owed_during_a_read_is_not_answered_as_no_fetch_yet(self):
        """面板那一跳开始时谁都不欠,读到一半管道线程有一轮不物化的抓取没登记上。

        欠着期间只许答「不可确认」—— 当天已经有轮次时这一跳确实这么答(收尾那一道
        「还欠不欠」),而当天一轮都还没有时它提前返回了确定的「今天还没有抓取」。
        交错是摆出来的。"""
        entered, release, seen = threading.Event(), threading.Event(), []
        real = fetch_rounds._connect

        def staged():
            if threading.current_thread().name != 'panel':
                raise sqlite3.OperationalError('database is locked')
            if not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('放行等超时了')
            return real()

        with patch.object(fetch_rounds, '_connect', staged):
            panel = threading.Thread(
                name='panel', target=lambda: seen.append(fetch_rounds.today(T(DAY))))
            panel.start()
            self.assertTrue(entered.wait(10))
            fetch_rounds.open_round('batch-a', T(DAY), materializes=False)   # 欠着
            release.set()
            panel.join(10)
        self.assertEqual(BOOK(1, 0, '09:00'), fetch_rounds.today(T(DAY)))   # 前提:真欠过
        self.assertEqual([None], seen)


if __name__ == '__main__':
    unittest.main()
