"""模型服务出毛病的那几轮,不许把内容的翻译额度赔光。

被测的那件事(`translate.translate_pending` 的记账):**每一次请求的归属由它自己的错误说了
算**。服务明说是它的事(`llm.Unavailable`:限流、5xx、连不上)就**最多占掉一次额度** ——
服务停几天、限流多少轮,旁边有没有别的条目译成,内容都还排在队列里,恢复之后自己补上。
只有没等到回复的那一档(`llm.NoReply`:超时、空回包)要另看服务通不通:通着(同一轮里
别的条目译成了,或者收尾时问的那一句有人答)就是这一条自己的,照旧一次一次计、试满按
原文入库;不通就同样只占一次。失败不在服务那一侧的照旧每轮计次。

脚手架借 `test_translate_retry.RetryCase`(临时 registry + 临时 vault + 一份
隔离的阶段状态),它自己不带 test 方法。
"""
import json
import threading
from unittest.mock import Mock, patch

from kb import llm
from kb.collectors.feeds import FeedCollector
from kb.feeds import registry as reg, translate
from tests.test_translate_retry import OK, RetryCase

DOWN = llm.Unavailable('Claude 调用失败: 503 no available account')
STALL = llm.NoReply('Claude 调用失败: Request timed out.')


class OutageCase(RetryCase):

    def row(self, title):
        with reg.db() as c:
            return dict(c.execute('SELECT * FROM feed_items WHERE title=?', (title,)).fetchone())

    def vault_has(self, title):
        return (self.root / 'vault' / 'source' / 'rss' / (self.key_of(title) + '.md')).exists()


class OutageAccountingTests(OutageCase):

    def test_days_of_outage_cost_one_try_and_the_item_recovers_by_itself(self):
        self.put('Post one', 'Body one in English.')
        self.put('Post two', 'Body two in English.')
        with patch.object(llm, 'chat', Mock(side_effect=DOWN)):
            for _ in range(translate.MAX_TRIES + 2):
                summary = translate.translate_pending('rss')
                # 每一轮都如实报失败:这一轮确实没有内容译成。
                self.assertEqual(2, summary['failed'])
        for title in ('Post one', 'Post two'):
            row = self.row(title)
            self.assertEqual(1, row['translate_tries'])
            self.assertIn('503', row['translate_error'])
        self.assertEqual(2, translate.pending('rss'))            # 还排着队
        with patch.object(llm, 'chat', Mock(return_value=OK)):
            self.assertEqual(2, translate.translate_pending('rss')['done'])
        self.assertEqual('中文正文。', self.row('Post one')['body_zh'])
        self.assertEqual(0, translate.pending('rss'))

    def test_the_outage_round_is_red_and_nothing_ships_untranslated(self):
        self.put('Held back', 'Body that must not ship in English.')
        with patch.object(llm, 'chat', Mock(side_effect=DOWN)):
            FeedCollector('rss').materialize()
        stage = self.stage()
        self.assertEqual('error', stage['status'])
        self.assertIn('本轮 1 条翻译失败（暂未入库）', stage['detail'])
        self.assertIn('503', json.dumps(stage.get('failures'), ensure_ascii=False))
        self.assertFalse(self.vault_has('Held back'))
        with patch.object(llm, 'chat', Mock(return_value=OK)):
            FeedCollector('rss').materialize()
        self.assertEqual('ok', self.stage()['status'])
        self.assertTrue(self.vault_has('Held back'))

    def test_it_still_counts_as_failed_wherever_failed_is_asked(self):
        # 「失败过」全仓按 `translate_tries>0` 认(面板那行提示、「重试失败项」的
        # 范围、取数的失败优先)。记成 0 次的话这条内容在这些地方全部隐身。
        self.put('Seen as failed', 'Body in English.')
        with patch.object(llm, 'chat', Mock(side_effect=DOWN)):
            translate.translate_pending('rss')
        self.assertEqual(1, translate.stuck('rss')['failed'])

    def test_a_refusal_next_to_a_success_is_still_not_the_items(self):
        # 间歇性限流的常态:这一条撞上 503,同一轮里别的条目译成了。别的请求成了只说明
        # 另一次请求在另一个时刻成了 —— 连着撞几轮,它都还排着队,服务一松就补上。
        self.put('Unlucky post', 'Body that keeps hitting the overloaded gateway.')
        unlucky = [True]

        def chat(prompt, *a, **k):
            if 'overloaded gateway' in prompt and unlucky[0]:
                raise DOWN
            return OK

        with patch.object(llm, 'chat', chat):
            for n in range(translate.MAX_TRIES + 2):
                self.put(f'Lucky post {n}', f'Lucky body {n} in English.')
                summary = translate.translate_pending('rss')
                self.assertEqual((1, 1), (summary['done'], summary['failed']))
            self.assertEqual(1, self.row('Unlucky post')['translate_tries'])
            self.assertEqual(1, translate.pending('rss'), '只撞过服务故障的条目被推出了队列')
            unlucky[0] = False
            translate.translate_pending('rss')
        self.assertEqual('中文正文。', self.row('Unlucky post')['body_zh'])

    def test_a_timeout_next_to_a_success_is_the_items_own(self):
        # 反过来那一边:没等到回复、而同一轮里别的条目译成了 —— 服务是通的,这一条照常
        # 计次,不然一条长到必然超时的内容会永远排在队首。
        self.put('Always times out', 'Body that the provider chokes on.')
        self.put('Fine post', 'Body that translates fine.')
        self.mark_failed('Always times out', tries=1)            # 失败优先:它先被取

        def chat(prompt, *a, **k):
            if 'chokes on' in prompt:
                raise STALL
            return OK

        with patch.object(llm, 'chat', chat):
            summary = translate.translate_pending('rss')
        self.assertEqual((1, 1), (summary['done'], summary['failed']))
        self.assertEqual(2, self.row('Always times out')['translate_tries'])
        with patch.object(llm, 'chat', chat):
            translate.translate_pending('rss')
        self.assertEqual(translate.MAX_TRIES, self.row('Always times out')['translate_tries'])
        self.assertEqual(0, translate.pending('rss'))            # 试满出队,按原文入库

    def test_alone_in_the_queue_it_still_runs_out(self):
        # 队列里只剩它一条时没有「别的条目译成」可看,靠收尾问的那一句:有人答,
        # 这一条的失败就是它自己的。不然它每天把导出染红一次,永远不出队。
        self.put('Always times out', 'Body that the provider chokes on.')

        def chat(prompt, *a, **k):
            if 'chokes on' in prompt:
                raise STALL
            return '在的'

        with patch.object(llm, 'chat', chat):
            for _ in range(translate.MAX_TRIES):
                translate.translate_pending('rss')
        self.assertEqual(translate.MAX_TRIES, self.row('Always times out')['translate_tries'])
        self.assertEqual(0, translate.pending('rss'))

    def test_a_stopped_round_does_not_count_what_it_could_not_judge(self):
        from kb import pipeline_state
        self.put('Interrupted', 'Body in English.')
        self.mark_failed('Interrupted', tries=1)
        probes = []

        def chat(prompt, *a, **k):
            if 'Body in English' not in prompt:
                probes.append(prompt)
                return '在的'
            pipeline_state._state['stop_requested'] = True
            raise STALL

        with patch.object(llm, 'chat', chat):
            translate.translate_pending('rss')
        self.assertEqual([], probes)
        self.assertEqual(1, self.row('Interrupted')['translate_tries'])

    def test_without_a_success_the_same_item_keeps_its_count(self):
        # 上一条的另一边:同样是 tries=1 的条目、同样没等到回复,只是服务确实不通(收尾问的
        # 那一句也没人答)—— 额度原样不动。明说的拒绝不用问,同样不动。
        for error in (STALL, DOWN):
            with self.subTest(error=type(error).__name__):
                self.put(f'Already failed once {error}', 'Body in English.')
                self.put(f'Another post {error}', 'Another body in English.')
                self.mark_failed(f'Already failed once {error}', tries=1)
                with patch.object(llm, 'chat', Mock(side_effect=error)):
                    translate.translate_pending('rss')
                self.assertEqual(1, self.row(f'Already failed once {error}')['translate_tries'])
                self.assertEqual(1, self.row(f'Another post {error}')['translate_tries'])

    def test_a_refusal_does_not_need_the_closing_question(self):
        # 明说的拒绝归谁不看服务此刻通不通,收尾那一句不用问(少花一次调用)。
        self.put('Refused', 'Body in English.')
        asked = []

        def chat(prompt, *a, **k):
            if 'Body in English' not in prompt:
                asked.append(prompt)
                return '在的'
            raise DOWN

        with patch.object(llm, 'chat', chat):
            translate.translate_pending('rss')
        self.assertEqual(([], 1), (asked, self.row('Refused')['translate_tries']))

    def test_a_failure_that_is_not_the_service_counts_every_round(self):
        self.put('Rejected', 'Body the provider rejects.')
        bad = llm.CallFailed('Claude 调用失败: 400 invalid request')
        with patch.object(llm, 'chat', Mock(side_effect=bad)):
            for _ in range(translate.MAX_TRIES):
                translate.translate_pending('rss')
        self.assertEqual(translate.MAX_TRIES, self.row('Rejected')['translate_tries'])
        self.assertEqual(0, translate.pending('rss'))

    def test_a_cut_reply_is_asked_to_fail(self):
        # 半截译文存下来之后这一条就永久「已译为中文」了。翻译要的是整段。
        self.put('Long post', 'Body in English.')
        chat = Mock(return_value=OK)
        with patch.object(llm, 'chat', chat):
            translate.translate_pending('rss')
        self.assertIs(True, chat.call_args.kwargs['whole'])


class OutageBreakerTests(OutageCase):
    """连着败在服务那一侧就别再发了:余下的留到下一轮,一个字不动。"""

    TOTAL = 10

    def run_outage(self):
        """单线程 + 两条就断。模型调用等主循环把前面的结果都处理完才返回,所以
        「断路之后还发了几条」只取决于代码,不取决于线程谁跑得快。"""
        for n in range(self.TOTAL):
            self.put(f'Post {n}', f'Body {n} in English.')
        handled = threading.Semaphore(0)
        calls = []

        def chat(prompt, *a, **k):
            if 'in English' not in prompt:
                raise DOWN                           # 收尾问的那一句:服务确实不通
            if calls:
                self.assertTrue(handled.acquire(timeout=30), '主循环没有处理上一条结果')
            calls.append(prompt)
            raise DOWN

        with patch.object(translate, 'WORKERS', 1), \
                patch.object(translate, 'OUTAGE_AFTER', 2), \
                patch.object(llm, 'chat', chat):
            summary = translate.translate_pending(
                'rss', progress=lambda done, total: handled.release())
        return summary, calls

    def test_the_rest_of_the_round_is_not_sent(self):
        summary, calls = self.run_outage()
        # 断路那一刻最多还有一条已经过了闸(单线程)。
        self.assertLessEqual(len(calls), 3)
        self.assertEqual(len(calls), summary['failed'])
        self.assertEqual(self.TOTAL - len(calls), summary['left'])
        self.assertIn('503', summary['outage'])
        self.assertIn('模型服务这一轮不可用', translate.summarize(summary))
        with reg.db() as c:
            untouched = c.execute("SELECT count(*) FROM feed_items WHERE translate_tries=0"
                                  " AND translate_error=''").fetchone()[0]
        self.assertEqual(self.TOTAL - len(calls), untouched)
        self.assertEqual(self.TOTAL, translate.pending('rss'))

    def test_a_slow_request_at_the_head_does_not_hide_the_failures_behind_it(self):
        # 结果按取数顺序交回主循环:排在前面的一条迟迟不回时,后面的失败主循环一条都
        # 看不见。熔断要在失败发生的那一刻数,不然故障那一轮照样把整批请求发完。
        for n in range(self.TOTAL):
            self.put(f'Post {n}', f'Body {n} in English.')
        started, everyone_in, calls = [], threading.Event(), []

        class State(dict):
            # 每一条派发时都先问一句停没停:借它数「派发过几条」,全派发完再放行那条慢的。
            def get(self, key, default=None):
                started.append(key)
                if len(started) >= OutageBreakerTests.TOTAL:
                    everyone_in.set()
                return super().get(key, default)

        def chat(prompt, *a, **k):
            calls.append(prompt)
            if len(calls) == 1:
                everyone_in.wait(timeout=30)
            raise DOWN

        with patch.object(translate, '_state', State()), \
                patch.object(translate, 'OUTAGE_AFTER', 2), \
                patch.object(llm, 'chat', chat):
            summary = translate.translate_pending('rss')
        self.assertLessEqual(len(calls), 1 + 2 + translate.WORKERS)
        self.assertEqual(self.TOTAL - len(calls), summary['left'])

    def test_a_healthy_round_never_trips_it(self):
        for n in range(self.TOTAL):
            self.put(f'Post {n}', f'Body {n} in English.')
        with patch.object(translate, 'OUTAGE_AFTER', 2), \
                patch.object(llm, 'chat', Mock(return_value=OK)):
            summary = translate.translate_pending('rss')
        self.assertEqual((self.TOTAL, 0, ''), (summary['done'], summary['left'], summary['outage']))
