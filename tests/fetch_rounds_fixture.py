# -*- coding: utf-8 -*-
"""抓取账本那一族用例共用的夹具:临时数据目录 + 临时 vault + 一个假采集器。

`_Base` 用 `config.sandbox` 把数据目录、vault 和来源清单全指到临时目录,并且每条
用例前后都把模块级的那份内存状态收干净(`_gaps` 缺过一笔的轮次)—— 不收的话一条
写失败用例会把后面每一条都拖成「不可确认」。**只 `.clear()`,不换成新对象**:模块里
别处攥着的就是这个对象本身。

它还带着故障模型要用的几样小工具:直接读库核对(`rows`)、让账本这一刻连不上
(`ledger_down`)、让别的连接真的攥住写锁(`write_locked`)、把库文件写坏
(`break_book`)、摆一份旧账本和它的欠账凭证(`legacy` / `owed`)、把「此刻」钉在某一天
(`clock`)、模拟进程没了(`forget`)、真走 `_run_pipeline`(`run_pipeline`),以及**另一个
真进程**里做动作 / 读答案(`elsewhere` / `restart_today`)。

消费方:tests/test_fetch_rounds.py(账本本体)、tests/test_fetch_faults.py(写不上、
硬退出、并发)、tests/test_fetch_begin.py(往 vault 落东西之前的那次报到)、
tests/test_fetch_broken.py(库文件坏了)、tests/test_fetch_legacy.py
(旧账本导入)、tests/test_fetch_receipt.py(回执是谁交的)、
tests/test_fetch_identity.py(回执里那一条属于哪一次抓取),以及
tests/test_fetch_open_issues.py(还没拍板的那几条)。
"""
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from kb import config, fetch_rounds
from kb.collectors import Fetched

REPO = Path(__file__).resolve().parent.parent

# 另一个进程的开场白:只把账本和 vault 指到这条用例的临时目录,别的都是真的。
_ELSEWHERE = '''
import json, os, sys
from datetime import datetime
from pathlib import Path
sys.path.insert(0, {repo!r})
from kb import config, fetch_rounds
from kb.collectors import Fetched
root = Path({root!r})
config.sandbox(data_dir=root, vault_root=root / 'vault', sources=[
    config.Source(name='rss', root=root / 'vault' / 'source' / 'rss')]).start()
T = datetime.fromisoformat
'''


def T(text):
    return datetime.fromisoformat(text)


def BOOK(n, added, at, partial=False, fresh=None, carried=0, unsure=0):
    """面板那段 tooltip 该看到的**整份**事实(`fetch_rounds.today()` 的全部字段)。

    整份比,不挑字段:少比一个键的话,「这一轮全不全」或者那句分解悄悄变了都
    发现不了。`fresh` 默认等于 `added` —— 正常情形就是「这一轮交回来的都是这
    一次新抓到的」,要钉补导/说不清那两档时各自传进来。
    """
    return {'n': n, 'added': added, 'fresh': added if fresh is None else fresh,
            'carried': carried, 'unsure': unsure, 'partial': partial, 'at': at}


class _Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.vault = self.root / 'vault'
        self.forget()
        self.addCleanup(self.forget)
        box = config.sandbox(data_dir=self.root, vault_root=self.vault,
                             sources=self._sources())
        box.start(); self.addCleanup(box.stop)

    def _sources(self):
        """一棵正常树 + 一棵衍生树 + 一棵停用树 + 一个 skip_dirs。"""
        return [
            config.Source(name='rss', root=self.vault / 'source' / 'rss'),
            config.Source(name='dr-youtube-dig',
                          root=self.vault / 'source' / 'dr-youtube-dig',
                          skip_dirs=frozenset({'_graph'})),
            config.Source(name='dr-gzh-projects',
                          root=self.vault / 'source' / 'dr-gzh-projects',
                          derived=True),
            config.Source(name='dr', root=self.vault / 'source' / 'dr',
                          enabled=False),
        ]

    def write(self, *rels, body='正文'):
        """往 vault 落几篇 md(模拟物化那一步真写出来的文章)。"""
        for rel in rels:
            f = self.vault / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f'---\ntitle: {rel}\npublished: 2026-09-28 09:00\n'
                         f'---\n{body}', encoding='utf-8')

    def caught(self, key, *rels):
        """这一轮**新抓到**的那几篇,按真实回执的形状交。

        回执里每一条都带 `(稳定内容身份, 发现它的那一次抓取, 这次写的路径)`;
        传裸路径的话抓取身份是空串,那是另一档事实(「说不清」),不该拿它当
        正常情形的替身。
        """
        return frozenset(Fetched(f'rss:{rel}', key, rel) for rel in rels)

    def nameless(self, *rels):
        """交得出路径、交不出抓取身份的那几篇(存量内容、手工导入的链接)。"""
        return frozenset(Fetched(f'rss:{rel}', '', rel) for rel in rels)

    # ---------- 账本这个文件 ----------

    def book(self):
        return self.root / fetch_rounds.FILE_NAME

    def rows(self, sql, *args):
        """直接读库核对盘上到底留下了什么(库还没建就是空)。

        只给「一行都不许留」这一类断言用;条数、次数、全不全照旧问 `today()`。
        """
        if not self.book().exists():
            return []
        conn = sqlite3.connect(self.book())
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def reset(self):
        """同一条用例里换一局:账本、旧账本、内存里欠着的全部清掉。"""
        for path in self.root.glob('fetch_rounds.*'):
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        self.forget()

    def forget(self):
        """进程没了:内存里欠着的那一份随它消失,盘上留下什么就是什么。"""
        fetch_rounds._gaps.clear()

    @contextmanager
    def write_locked(self):
        """别的连接**真的**攥着写锁、超过了等待上限(不打桩):写不进去,读照旧读得到。"""
        holder = sqlite3.connect(self.book())
        holder.execute('BEGIN IMMEDIATE')
        try:
            with patch.object(fetch_rounds, '_BUSY_SECONDS', 0.05):
                yield
        finally:
            holder.rollback()
            holder.close()

    @contextmanager
    def ledger_down(self):
        """这段时间里账本连不上(另一个进程攥着写锁超过了等待上限)。

        交出那个桩,好让用例自证「故障真的打到了」(`assert_called`)。
        """
        down = Mock(side_effect=sqlite3.OperationalError('database is locked'))
        with patch.object(fetch_rounds, '_connect', down):
            yield down

    def break_book(self):
        """把库文件写成一份不是数据库的东西,返回写进去的那些字节。"""
        Path(f'{self.book()}-journal').unlink(missing_ok=True)
        junk = '这不是一个数据库。'.encode('utf-8') * 400
        self.root.mkdir(parents=True, exist_ok=True)
        self.book().write_bytes(junk)
        return junk

    def set_aside(self):
        """被挪开的坏文件(`fetch_rounds.db.broken-<时间戳>`)。"""
        return sorted(self.root.glob(fetch_rounds.FILE_NAME + '.broken-*'))

    def legacy(self, *lines):
        """摆一份旧账本(JSONL):字典按一行 JSON 写,字符串原样当一行。"""
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / fetch_rounds.LEGACY_NAME).write_text(''.join(
            (one if isinstance(one, str) else json.dumps(one, ensure_ascii=False)) + '\n'
            for one in lines), encoding='utf-8')

    def owed(self, *certs):
        """摆几份旧代码留下的欠账凭证:字典按 JSON 写,字符串原样当文件内容。"""
        folder = self.root / fetch_rounds.LEGACY_OWED
        folder.mkdir(parents=True, exist_ok=True)
        for i, one in enumerate(certs, 1):
            (folder / f'4711-0a1b2c3d-{i}.json').write_text(
                one if isinstance(one, str) else json.dumps(one, ensure_ascii=False),
                encoding='utf-8')
        return folder

    def run_pipeline(self, stages, batch='batch-a', run_id='run-1'):
        """起跑到收尾都走真的 `_run_pipeline`,返回 `(异常, 各阶段卡片, 日志)`。"""
        from kb import pipeline
        from kb import pipeline_state as ps

        with patch.dict(ps._state, {
                'run_id': run_id, 'batch': batch, 'running': True, 'log': [],
                'planned_stages': list(stages), 'stop_requested': False,
                'current_stage': '', 'finished_at': '', 'seq_gen': 1,
                'stages': {name: {'status': 'pending', 'detail': ''}
                           for name in ps.STAGES}}):
            try:
                pipeline._run_pipeline(list(stages), {'channel': 'rss'})
                raised = None
            except Exception as exc:                     # noqa: BLE001 - 就是在取它
                raised = exc
            return raised, dict(ps._state['stages']), '\n'.join(ps._state['log'])

    @contextmanager
    def clock(self, text):
        """把「此刻」钉在 `text`:没传时间的调用(建库导入、挪开坏文件)都按它算。"""
        real = fetch_rounds._now
        with patch.object(fetch_rounds, '_now', lambda now=None: real(now or T(text))):
            yield

    # ---------- 另一个进程 ----------

    def elsewhere(self, body, expect=0, clock=None):
        """在**另一个真进程**里做一串账本动作(`fetch_rounds` / `Fetched` / `T` 现成)。

        `clock` 把那个进程的「此刻」也钉住 —— 不钉的话它按真实日期开轮,保留窗口会把
        用例里摆在固定日期上的轮次当成过期的清掉。
        """
        code = _ELSEWHERE.format(repo=str(REPO), root=str(self.root))
        if clock:
            code += ('_real_now = fetch_rounds._now\n'
                     f'fetch_rounds._now = lambda now=None: _real_now(now or T({clock!r}))\n')
        code += body
        done = subprocess.run([sys.executable, '-c', code], capture_output=True,
                              text=True, timeout=120, cwd=str(REPO))
        self.assertEqual(expect, done.returncode, done.stderr)
        return done

    def restart_today(self, now=None):
        """**另一个进程**读出来的那个数(内存里什么都没有,盘上留下什么就是什么)。"""
        at = f'T({now!r})' if now else ''
        done = self.elsewhere(f'print(json.dumps(fetch_rounds.today({at})))')
        return json.loads(done.stdout.strip().splitlines()[-1])


class _Fake:
    """一个假采集器,**按真实契约交回执**:物化真往 vault 写文件,返回那几篇的
    回执(或者 `None` = 说不出来)。

    只换采集器,逐来源循环走真的 —— 把 `_per_channel` 整个换掉的话,循环本身、
    `finally` 里那次记账、以及「回执由谁给」这件事全都跑不到。
    """

    def __init__(self, case, name, writes=(), body='正文', receipt=True,
                 boom=False, aside=(), carried=(), carried_by='batch-older',
                 nameless=()):
        self.case, self.name, self.label = case, name, name
        self.writes, self.body = list(writes), body
        self.receipt, self.boom, self.aside = receipt, boom, list(aside)
        # carried:这一轮真写下去、但**上一轮才抓到**的那几篇(抓取当天没拿到
        # 正文、隔两天补上才导出,这条路天天走到)。nameless:写下去了、可是
        # 说不清是哪一轮抓到的(存量、手工导入)。
        self.carried, self.carried_by = list(carried), carried_by
        self.nameless = list(nameless)

    def fetch(self, scope):
        pass

    def materialize(self):
        # 只报真**新建**的那几篇(判据和 `sync.export` 同一条:这一篇之前有没有
        # 进过 vault)。真导出器那一侧另有自己的红,见 tests/test_fetch_identity.py
        # 的 `TheRealExporterReportsOnlyFreshFilesTests` —— 只钉夹具等于没钉。
        all_writes = self.writes + self.carried + self.nameless
        fresh = [r for r in all_writes if not (self.case.vault / r).exists()]
        self.case.write(*all_writes, body=self.body)
        # aside:物化**这段时间里**别的进程往同一批树里落的文件(实时 saver、
        # 手工导入、另一条管道)。它们不在这个采集器的回执里。
        for rel in self.aside:
            self.case.write(rel)
        if self.boom:
            raise RuntimeError('某个来源炸了')
        if not self.receipt:
            return None
        # 抓取身份由采集器自己的库给。这里按 `fetch_rounds.round_key()` 取当前
        # 那一轮 —— 真采集器问的是同一个口径(`feed_items.fetch_round` 就是入库
        # 那一刻记下的这个值)。
        mine = fetch_rounds.round_key()
        owner = {**{r: mine for r in self.writes},
                 **{r: self.carried_by for r in self.carried},
                 **{r: '' for r in self.nameless}}
        return frozenset(Fetched(f'{self.name}:{r}', owner[r], r) for r in fresh)
