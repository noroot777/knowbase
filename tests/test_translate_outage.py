"""不是内容自己的事的那几轮失败,不许把内容的翻译额度赔光。

被测的那件事(`translate.translate_pending` 的记账):**一次失败算在谁头上,只看这一次请求
自己的错误,而且只有「对这份内容下了结论」的才计次**(`translate.about_the_item`):模型
服务指名按内容拒了它,或者回复交回来了却当不成译文。其余一切 —— 限流、5xx、超时、连不上、
模型不认的参数、笼统的「请求不对」、本机出的岔子、谁都没见过的异常 —— **最多占掉一次
额度**:停几天、错多少轮,内容都还排在队列里,毛病修好之后自己补上。**旁边的请求怎么样都
不算证据**:同一轮里别的条目译成了、别的条目的回包作废了、别的条目败在自己的内容上、队列
里只剩它一条,这一条的归属都不变。

三道边界一起钉:`DefaultSideTests` 钉「默认落在哪一边」(记账认的是哪几种,不是不认哪几
种),`NeighboursTests` 钉邻居那一道(拿 `llm.chat` 打桩),`OverTheWireTests` 让真实 SDK
把网关的状态码和回包变成异常、一路走到库里那一行 —— 归类把一种「请求被拒」错当成「内容
被拒」时,红的是后者。

脚手架借 `test_translate_retry.RetryCase`(临时 registry + 临时 vault + 一份隔离的阶段
状态),它自己不带 test 方法。
"""
import contextlib
import json
import sqlite3
import threading
from unittest.mock import Mock, patch

import httpx

from kb import llm
from kb.collectors.feeds import FeedCollector
from kb.feeds import registry as reg, translate
from kb.intake_diag import shelf
from tests import llm_wire as wire
from tests.test_translate_retry import OK, RetryCase

DOWN = llm.Unavailable('Claude 调用失败: 503 no available account')
REJECTED = llm.CallFailed('GPT 调用失败: 400 content_policy_violation')
CUT = llm.CallFailed('回复在长度上限处被截断')
ROUNDS = translate.MAX_TRIES + 2


class OutageCase(RetryCase):

    def row(self, title):
        with reg.db() as c:
            return dict(c.execute('SELECT * FROM feed_items WHERE title=?', (title,)).fetchone())

    def vault_has(self, title):
        return (self.root / 'vault' / 'source' / 'rss' / (self.key_of(title) + '.md')).exists()

    def queued(self, title) -> bool:
        cond, args = translate.queued_sql()
        with reg.db() as c:
            return bool(c.execute(f'SELECT 1 FROM feed_items WHERE title=? AND {cond}',
                                  (title, *args)).fetchone())


class OutageAccountingTests(OutageCase):

    def test_days_of_outage_cost_one_try_and_the_item_recovers_by_itself(self):
        self.put('Post one', 'Body one in English.')
        self.put('Post two', 'Body two in English.')
        with patch.object(llm, 'chat', Mock(side_effect=DOWN)):
            for _ in range(ROUNDS):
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

    def test_an_already_failed_item_keeps_its_count(self):
        self.put('Already failed twice', 'Body in English.')
        self.mark_failed('Already failed twice', tries=2)
        with patch.object(llm, 'chat', Mock(side_effect=DOWN)):
            translate.translate_pending('rss')
        self.assertEqual(2, self.row('Already failed twice')['translate_tries'])

    def test_a_verdict_on_the_item_counts_every_round(self):
        # 反过来钉一边:服务指名按内容拒了它、或者回复交回来了却当不成译文,照旧一次一次
        # 计,试满出队按原文入库 —— 不然一条永远译不动的内容每一轮都重新付一次费、每天把
        # 导出染红一次。
        fenced = 'Intro paragraph.\n\n```\nprint(1)\n```\n\nOutro paragraph.'

        def untitled(prompt, *a, **k):               # 正文译了,标题怎么问都只回一个空标记
            return '###TITLE###' if '只译下面这一行标题' in prompt else '中文正文。'

        for title, body, outcome in (
                ('Rejected', 'Body the provider refuses.', {'side_effect': REJECTED}),
                ('Cut', 'Body the model never finishes.', {'side_effect': CUT}),
                ('Empty', 'Body the model answers with nothing.', {'return_value': '   '}),
                ('No title', 'Body the model never titles.', {'side_effect': untitled}),
                ('Markers lost', fenced, {'return_value': OK})):
            with self.subTest(title):
                self.put(title, body)
                with patch.object(llm, 'chat', Mock(**outcome)):
                    for n in range(translate.MAX_TRIES):
                        translate.translate_pending('rss')
                        self.assertEqual(n + 1, self.row(title)['translate_tries'])
                self.assertFalse(self.queued(title))

    def test_a_cut_reply_is_asked_to_fail(self):
        # 半截译文存下来之后这一条就永久「已译为中文」了。翻译要的是整段。
        self.put('Long post', 'Body in English.')
        chat = Mock(return_value=OK)
        with patch.object(llm, 'chat', chat):
            translate.translate_pending('rss')
        self.assertIs(True, chat.call_args.kwargs['whole'])


class DefaultSideTests(OutageCase):
    """记账认的是「对这份内容下了结论」的那两种;别的失败长什么样,都不许把内容推出队列。

    钉的是**默认朝哪一边**,不是某几种失败:每一行都是记账没有专门认过的东西,连着
    `ROUNDS` 轮(比 `MAX_TRIES` 多)撞上,内容都得还排着队、毛病一好就自己译上。
    """

    class Novel(Exception):
        pass

    # (说明, 岔子出在哪一步, 抛什么)。`chat` = 模型调用那一步;`permit` = 发请求前回库里
    # 问「这一条还获准吗」那一步;`item` = 整条翻译(拼提示词、拆回包、还原代码块)。
    STRAYS = [
        ('没见过的异常', 'chat', Novel('something new')),
        ('不带类型的运行时错误', 'chat', RuntimeError('boom')),
        ('归类器自己漏出来的错', 'chat', TypeError("unhashable type: 'dict'")),
        ('数据库忙', 'permit', sqlite3.OperationalError('database is locked')),
        ('磁盘读不了', 'permit', OSError('input/output error')),
        ('翻译本体的缺陷', 'item', KeyError('title')),
        ('翻译本体的断言', 'item', AssertionError('unreachable')),
    ]

    def stray(self, where, error):
        def raises(*a, **k):
            raise error

        if where == 'chat':
            return patch.object(llm, 'chat', raises)
        if where == 'item':
            return patch.object(translate, 'translate_item', raises)
        asked = []

        def admitted(key):
            asked.append(key)
            if len(asked) % 2 == 0:                  # 派发前那一问放行,发请求前那一问出岔子
                raise error
            return True

        return patch.object(shelf, 'admitted', admitted)

    def test_whatever_is_not_a_verdict_on_the_item_never_runs_it_out(self):
        for tag, (name, where, error) in enumerate(self.STRAYS):
            with self.subTest(name):
                title = f'Ordinary post {tag}'
                self.put(title, f'Ordinary body {tag} in English.')
                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(llm, 'chat', Mock(return_value=OK)))
                    stack.enter_context(self.stray(where, error))
                    for n in range(ROUNDS):
                        summary = translate.translate_pending('rss')
                        self.assertEqual(1, summary['failed'], f'第 {n + 1} 轮')   # 每一轮都如实报红
                        self.assertEqual(1, self.row(title)['translate_tries'], f'第 {n + 1} 轮')
                self.assertTrue(self.queued(title), '没有哪一次失败说的是这条内容,它却被推出了队列')
                self.assertTrue(self.row(title)['translate_error'])
                with patch.object(llm, 'chat', Mock(return_value=OK)):
                    self.assertEqual(1, translate.translate_pending('rss')['done'])
                self.assertEqual('中文正文。', self.row(title)['body_zh'])

    def test_only_the_two_verdicts_are_about_the_item(self):
        # 判据本身:认的是这两种,不是「除了某几种之外的全部」。
        for error in (REJECTED, CUT, translate.Unusable('模型返回了空译文')):
            self.assertTrue(translate.about_the_item(error), error)
        for error in (DOWN, *(error for _, _, error in self.STRAYS), Exception('x')):
            self.assertFalse(translate.about_the_item(error), error)

    def test_a_local_fault_is_not_called_a_provider_outage(self):
        # 断路器数的是模型服务那一侧的失败。本机出的岔子不算「模型服务这一轮不可用」:
        # 那句话会让人去查中转站。
        for n in range(4):
            self.put(f'Post {n}', f'Body {n} in English.')
        with patch.object(translate, 'OUTAGE_AFTER', 2), patch.object(translate, 'WORKERS', 1), \
                self.stray('item', KeyError('title')):
            summary = translate.translate_pending('rss')
        self.assertEqual((4, 0, ''), (summary['failed'], summary['left'], summary['outage']))


class NeighboursTests(OutageCase):
    """旁边的请求怎么样,都不许改这一条的归属。

    一条只撞过服务故障的内容,连着 `ROUNDS` 轮(比 `MAX_TRIES` 多)都撞上,每一轮旁边
    换一种邻居。任何一种邻居让它多计了一次,它就会在某一轮被推出队列、永久按英文入库。
    """

    UNLUCKY = 'Unlucky post'

    def rounds_next_to(self, neighbour) -> list[dict]:
        """`neighbour(prompt)` 是每一轮新来的那条邻居拿到的回复;None = 队列里只有它一条。
        返回故障那几轮各自的摘要,给用例核对「邻居真的是那种邻居」。"""
        # 标题和正文里只放英文:带一个汉字就判成中文、压根不进翻译队列。
        self.put(self.UNLUCKY, 'Body that keeps hitting the overloaded gateway.')
        down, asked, rounds = [True], [], []

        def chat(prompt, *a, **k):
            asked.append(prompt)
            if 'overloaded gateway' in prompt:
                if down[0]:
                    raise DOWN
                return OK
            return neighbour(prompt)

        with patch.object(llm, 'chat', chat):
            for n in range(ROUNDS):
                if neighbour:
                    self.put(f'Neighbour {n}', f'Neighbour body {n}.')
                summary = translate.translate_pending('rss')
                self.assertIn(self.key_of(self.UNLUCKY), summary['failed_keys'])
                self.assertEqual(1, self.row(self.UNLUCKY)['translate_tries'], f'第 {n + 1} 轮')
                rounds.append(summary)
            self.assertTrue(self.queued(self.UNLUCKY), '只撞过服务故障的条目被推出了队列')
            # 这几轮只问了条目自己:没有哪一句是为了打听「服务此刻通不通」发的。
            self.assertEqual([], [prompt for prompt in asked if 'ody ' not in prompt])
            down[0] = False
            translate.translate_pending('rss')
        self.assertEqual('中文正文。', self.row(self.UNLUCKY)['body_zh'])
        return rounds

    def test_next_to_a_success(self):
        # 间歇性限流的常态:这一条撞上故障,同一轮里别的条目译成了。
        rounds = self.rounds_next_to(lambda prompt: OK)
        self.assertEqual([1] * ROUNDS, [summary['done'] for summary in rounds])

    def test_next_to_a_reply_that_arrived_but_went_stale(self):
        # 邻居的请求还在路上,它的原文被换掉:回包到了、写不进去。回包到了不等于
        # 「服务是通的,所以那一条是它自己的」。
        def stale(prompt):
            with reg.db() as c:
                c.execute("UPDATE feed_items SET body=body||' Edited meanwhile.'"
                          " WHERE title LIKE 'Neighbour %'")
            return OK

        rounds = self.rounds_next_to(stale)
        self.assertEqual([0] * ROUNDS, [summary['done'] for summary in rounds])
        self.assertTrue(all(summary['stale'] for summary in rounds))

    def test_next_to_a_failure_that_names_its_own_content(self):
        def rejected(prompt):
            raise REJECTED

        rounds = self.rounds_next_to(rejected)
        self.assertTrue(all(summary['failed'] >= 2 for summary in rounds))

    def test_alone_in_the_queue(self):
        self.rounds_next_to(None)

    def test_each_request_answers_for_itself_in_the_same_round(self):
        # 同一轮里一条撞服务故障、一条被指名拒绝:各记各的,谁也不替谁。
        self.put('Hit the outage', 'Body that keeps hitting the overloaded gateway.')
        self.put('Named by the provider', 'Body the provider rejects.')

        def chat(prompt, *a, **k):
            raise DOWN if 'overloaded gateway' in prompt else REJECTED

        with patch.object(llm, 'chat', chat):
            for _ in range(translate.MAX_TRIES):
                translate.translate_pending('rss')
        self.assertEqual(1, self.row('Hit the outage')['translate_tries'])
        self.assertEqual(translate.MAX_TRIES, self.row('Named by the provider')['translate_tries'])
        self.assertEqual((True, False),
                         (self.queued('Hit the outage'), self.queued('Named by the provider')))


def gateway(code, error=None):
    return lambda request: httpx.Response(code, json={
        'error': error or {'message': 'gateway says so'}})


# 模型不认我们这一侧拼上去的参数:请求被拒了,可这说的不是哪一篇文章。
UNSUPPORTED = {'message': "Unsupported parameter: 'max_completion_tokens' is not supported "
                          'with this model.', 'type': 'invalid_request_error',
               'param': 'max_completion_tokens', 'code': 'unsupported_parameter'}
TOO_LONG = {'message': 'maximum context length is 16000 tokens, you requested 16500',
            'type': 'invalid_request_error', 'param': 'messages',
            'code': 'context_length_exceeded'}
FLAGGED = {'message': 'Your request was rejected by the safety system.',
           'type': 'invalid_request_error', 'param': None, 'code': 'content_policy_violation'}


def without_choices(error=None):
    return lambda request: httpx.Response(200, json={
        **wire.chat_reply(), 'choices': [], 'error': error})


def native_failed_with(error):
    return lambda request: httpx.Response(200, json=wire.responses_reply(
        status='failed', error=error))


def timed_out(request):
    raise httpx.ReadTimeout('timed out', request=request)


def native_failed(request):
    return httpx.Response(200, json=wire.responses_reply(status='failed', error={
        'code': 'server_error', 'message': 'Temporary internal server error'}))


def chat_ok(request):
    return httpx.Response(200, json=wire.chat_reply(OK))


def native_ok(request):
    return httpx.Response(200, json=wire.responses_reply(OK))


class OverTheWireTests(OutageCase):
    """从网关的回包一路走到库里那一行:真实 SDK 抛什么,记账就按什么记。

    每一行是一种「不是这篇文章的事」的真实形态:服务故障,和**请求被拒却没指名内容**的
    那几种(模型不认的参数、长度预算、笼统的 400)。同一条正常的短文每轮都撞上它,而同一轮
    里另一条照常译成 —— 归类那一头只要错认一种,这条短文就在 `MAX_TRIES` 轮之后离开队列,
    毛病修好也不再回来。
    """

    FAULTS = [
        ('HTTP 503', True, gateway(503)),
        ('HTTP 429', True, gateway(429)),
        ('HTTP 504', True, gateway(504)),
        ('HTTP 524', True, gateway(524)),
        ('HTTP 408', True, gateway(408)),
        ('HTTP 401', True, gateway(401)),
        ('请求超时', True, timed_out),
        ('200 没有 choices', True, without_choices()),
        ('Responses failed:server_error', False, native_failed),
        ('Responses 请求超时', False, timed_out),
        ('HTTP 400:模型不认的参数', True, gateway(400, UNSUPPORTED)),
        ('200 没有 choices:模型不认的参数', True, without_choices(UNSUPPORTED)),
        ('Responses 的 HTTP 400:模型不认的参数', False, gateway(400, UNSUPPORTED)),
        ('Responses failed:模型不认的参数', False, native_failed_with(UNSUPPORTED)),
        ('HTTP 400:上下文超长', True, gateway(400, TOO_LONG)),
        ('HTTP 400:什么都没说', True, gateway(400)),
        ('HTTP 413', True, gateway(413)),
        ('HTTP 422', True, gateway(422)),
        ('HTTP 429 带着内容审核的代码', True, gateway(429, FLAGGED)),
        ('200 没有 choices:代码是个对象', True, without_choices({'code': {'x': 1}})),
    ]

    def setUp(self):
        super().setUp()
        self.line = wire.wire(self, data_dir=self.root)

    def test_a_service_fault_next_to_a_success_never_pushes_the_item_out(self):
        for tag, (name, conversion, fault) in enumerate(self.FAULTS):
            with self.subTest(name):
                unlucky = f'Unlucky post {tag}'
                self.put(unlucky, 'Short ordinary body that keeps hitting the overloaded gateway.')
                healthy = chat_ok if conversion else native_ok
                self.line.conversion = conversion
                self.line.reply = lambda request: (
                    fault if b'overloaded gateway' in request.content else healthy)(request)
                for n in range(ROUNDS):
                    self.put(f'Lucky {tag} {n}', f'Lucky body {tag} {n}.')
                    summary = translate.translate_pending('rss')
                    self.assertEqual((1, 1), (summary['done'], summary['failed']), f'第 {n + 1} 轮')
                self.assertEqual(1, self.row(unlucky)['translate_tries'])
                self.assertTrue(self.queued(unlucky), '只撞过服务故障的条目被推出了队列')
                self.line.reply = healthy
                self.assertEqual(1, translate.translate_pending('rss')['done'])
                self.assertEqual('中文正文。', self.row(unlucky)['body_zh'])
                self.assertEqual(0, translate.pending('rss'))

    def test_content_the_gateway_rejects_by_name_still_runs_out(self):
        # 反过来钉一边:服务指名按内容拒了的(内容审核那一类)照旧试满出队,走哪条途径
        # 回来都一样。
        for tag, (name, conversion, fault) in enumerate((
                ('HTTP 400:内容策略', True, gateway(400, FLAGGED)),
                ('200 没有 choices:内容策略', True, without_choices(FLAGGED)),
                ('Responses failed:invalid_prompt', False, native_failed_with({
                    'code': 'invalid_prompt', 'message': 'flagged prompt'})))):
            with self.subTest(name):
                doomed = f'Doomed post {tag}'
                self.put(doomed, 'Body the provider rejects by name.')
                self.line.conversion = conversion
                self.line.reply = fault
                for n in range(translate.MAX_TRIES):
                    translate.translate_pending('rss')
                    self.assertEqual(n + 1, self.row(doomed)['translate_tries'])
                self.assertFalse(self.queued(doomed))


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
