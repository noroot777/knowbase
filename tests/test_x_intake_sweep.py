"""X 账本的全库清扫(`x_intake_retention.prune`)一轮只做一次。

清扫不分账号,而采集是逐账号调 `store.prepare` 的(一个账号的本地故障不带掉别的)。
被测的两件事:账号再多也只扫一遍;那一遍没提交成(第一个账号撞上本地故障)时,
后面的账号要把它补上 —— 不然这一轮等于没扫。

脚手架借 `test_x_intake.IntakeBase`,它自己不带 test 方法。
"""
import sqlite3
from unittest.mock import patch

from kb.feeds import registry as reg, x_intake_retention as retention, x_intake_store as store
from tests.test_x_intake import IntakeBase

GONE = dict(links=0, batches=0, members=0)


class SweepTests(IntakeBase):

    def orphan(self):
        """一个已经删掉的订阅留在账本里的那几行 —— 清扫要收走的东西。"""
        gone = self.sub('Gone')
        self.gone = gone['id']
        store.prepare([gone], 'browser', self.now)
        store.stage(gone, [self.entry('900', handle='Gone')], phase='history', incomplete='',
                    batch_id='old', end=self.now.isoformat())
        with reg.db() as conn:
            conn.execute('DELETE FROM subscriptions WHERE id=?', (self.gone,))
        self.assertTrue(all(self.left().values()))

    def left(self):
        """那个订阅名下还剩几行(这一轮给在世账号新开的批次不算在内)。"""
        with reg.db() as conn:
            count = lambda sql, *args: conn.execute(sql, args).fetchone()[0]
            return dict(
                links=count('SELECT count(*) FROM x_intake_links WHERE source_id=?', self.gone),
                batches=count('SELECT count(*) FROM x_intake_batches WHERE source_id=?', self.gone),
                members=count("SELECT count(*) FROM x_intake_batch_posts WHERE batch_id='old'"))

    def round(self, sources):
        return self.run_intake(lambda *args, **kwargs: ([], ''), sources)

    def test_many_accounts_share_one_sweep(self):
        self.orphan()
        sources = [self.source, self.sub('Other'), self.sub('Third')]
        with patch.object(retention, 'prune', wraps=retention.prune) as prune:
            self.round(sources)
        self.assertEqual(1, prune.call_count)
        self.assertEqual(GONE, self.left())
        # 每个账号自己的那一段照旧各做各的
        with reg.db() as conn:
            prepared = {row[0] for row in conn.execute('SELECT source_id FROM x_intake_sources')}
        self.assertEqual({source['id'] for source in sources}, prepared)

    def test_a_sweep_that_did_not_commit_is_made_up_by_the_next_account(self):
        self.orphan()
        real, calls = retention.prune, []

        def prune(conn, now):
            calls.append(now)
            if len(calls) == 1:
                raise sqlite3.OperationalError('database is locked')
            return real(conn, now)

        with patch.object(retention, 'prune', prune):
            self.round([self.source, self.sub('Other'), self.sub('Third')])
        self.assertEqual(2, len(calls))
        self.assertEqual(GONE, self.left())

    def test_prepare_on_its_own_still_sweeps(self):
        # 不经采集直接调的那些入口(回补、诊断)默认照旧带清扫。
        self.orphan()
        store.prepare([self.source], 'browser', self.now)
        self.assertEqual(GONE, self.left())
