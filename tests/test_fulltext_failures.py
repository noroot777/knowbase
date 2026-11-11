# -*- coding: utf-8 -*-
"""补抓没能拿到正文时,系统该怎么表现(kb/feeds/readable.py + sync.py)。

两条都是 2026-10-09 自由工作流审查在**生产库里**抓到的,形状相反:
①**拿到了垃圾却报成功** —— 版权声明、作者简介被当成文章正文覆盖掉原内容,
  `fulltext_at` 落下、条目离开重试队列,接着进翻译,页面上标着「已译为中文」。
  这一档**不可恢复**:后面任何一轮同步都不会再碰它。
②**压根没拿到却报绿** —— 原文回 403 时补抓摘要只进运行日志,导出收尾把阶段
  刷成 ok、failures 空,而那篇新文章一个字都没进知识库。

断言一律**先验后果**(正文有没有被覆盖、成功时间有没有落下、有没有进翻译、
阶段是不是红、明细里有没有原因),再验判据返回了什么 —— 只验判据的话,一个
认出来了却照样覆盖正文的实现也能全绿。

**按形状单独一个文件**:`tests/test_feed_fulltext.py` 已经 495 行,这一组连同
那两份真实样本的形态挤进去会越过 700 行上限。脚手架(`FullTextCase` / `page` /
`SHELL` / `PAGE`)复用那一份 —— 各写一份的话两边的前提会各漂各的。
"""
import contextlib
import inspect
import io
import os
import sqlite3
import unittest
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

from kb import llm, pipeline_state
from kb.collectors.feeds import FeedCollector
from kb.feeds import fulltext, readable, registry as reg, sync, translate
from kb.feeds.fetching import FeedError
from tests.test_feed_fulltext import PAGE, SHELL, FullTextCase, page

# 审查在生产库里抓到的那两条成品的真实形态(取自证据目录的
# `fortune-extracted.txt` / `stripe-extracted.txt`)。
LEGAL_TEXT = (
    '© 2026 Fortune Media IP Limited. All Rights Reserved. Use of this site constitutes '
    'acceptance of our Terms of Use and Privacy Policy | CA Notice at Collection and '
    'Privacy Notice | Do Not Sell/Share My Personal Information\n'
    'FORTUNE is a trademark of Fortune Media IP Limited, registered in the U.S. and other '
    'countries. FORTUNE may receive compensation for some links to products and services '
    'on this website. Offers may be subject to change without notice.')
BYLINE_TEXT = (
    'About the authors\n\n/About the authors\n\nAnna Mason\n\nAnna Mason is a technical '
    "writer at Stripe working across the engineering organization.\n\nHow API changes flow "
    "into Stripe's developer products\n\nFormatting an entire 25 million line codebase "
    'overnight: the rubyfmt story\n\nSharadh Krishnamurthy\n\nSharadh Krishnamurthy is the '
    'Engineering Manager of the Agent Foundation team at Stripe.\n\nAnupam Upadhyay\n\n'
    'Anupam Upadhyay is a Software Engineer on the AI Platform team at Stripe.')

# Fortune 那页的形态:文章正文只在 <script> 的 flight payload 里、DOM 里压根没有,
# 于是那个 React slot 成了唯一候选。**它没有 class、id 是 slot 编号**,所以
# `_NOISE` 那道判据对它完全是瞎的 —— 这是内容判据非有不可的依据。
LEGAL_PAGE = ('<html><head><title>LeCun</title></head><body>'
              '<div id="S:0">Latest in AI Most Popular</div>'
              f'<div id="S:1"><p>{LEGAL_TEXT}</p></div>'
              '<script>self.__next_f.push([1,"the real article lives in here"])</script>'
              '</body></html>')
# 一篇**有署名的正常短文**:`<article><header>` 里一行署名,然后是标题和三段
# 正文。逐字取自第 2 轮审查的 `short-article.html` —— 它 580 字,过得了
# MIN_CHARS,却因为开头那句 `Written by` 被整篇判成「只有作者简介」,连抓三轮
# 都只留下链接。署名是文章自己的一部分,不是作者简介区。
BYLINE_ARTICLE = (
    '<html><body><article><header><p>Written by Alice Smith</p>'
    '<h1>A recoverable job queue</h1></header>'
    '<p>The scheduler records each tool call before sending it to a worker. When the worker '
    'crashes, the next worker resumes from that record instead of repeating the whole job.</p>'
    '<p>A job keeps its inputs and outputs together. This lets operators compare two runs and '
    'explain why an unexpected result appeared, without reading every line of the transcript.</p>'
    '<p>The queue applies a deadline to each request and returns unfinished work to the next '
    'round. A short failure does not block unrelated tasks, and retries use the same request '
    'identifier.</p></article></body></html>')

# Stripe 那页的形态:class 自己报了身份,只是写成了 CSS Modules 的驼峰。
BYLINE_PAGE = ('<html><head><title>Knowledge AI</title></head><body><main>'
               "<section><h1>Meet Stripe's Knowledge AI Platform</h1></section>"
               '<div class="BlogPost-module__ifVEqa__aboutAuthor"><h2>About the authors</h2>'
               + ''.join(f'<p>{p}</p>' for p in BYLINE_TEXT.split('\n\n')[2:])
               + '</div></main></body></html>')


def tag(html, **find):
    return BeautifulSoup(html, 'html.parser').find(**find)


class BoilerplateJudgementTests(unittest.TestCase):
    """三道判据各自的射程。各管一类,少哪一道就漏哪一类。"""

    def test_a_page_of_only_legal_text_is_not_an_article(self):
        self.assertEqual('', readable.extract(LEGAL_PAGE))
        self.assertIn('版权', readable.boilerplate_reason(LEGAL_TEXT))

    def test_a_page_of_only_author_bios_is_not_an_article(self):
        self.assertEqual('', readable.extract(BYLINE_PAGE))
        self.assertIn('作者简介', readable.boilerplate_reason(BYLINE_TEXT))

    def test_the_class_judgement_is_blind_to_the_legal_page(self):
        """Fortune 那块没有 class、id 是 React slot 编号 —— 内容判据非有不可。"""
        self.assertFalse(readable._noisy(tag(LEGAL_PAGE, id='S:1')))

    def test_the_content_judgement_is_blind_to_the_bio_container(self):
        """反过来:作者简介那页赢出来的是**容器**,它开头是 `<h2>` 那行抬头,
        而真实页面上抬头常常不在文本最前面 —— class 那道因此非有不可。"""
        self.assertTrue(readable._noisy(
            tag(BYLINE_PAGE, name='div', class_='BlogPost-module__ifVEqa__aboutAuthor')))

    def test_camel_case_class_names_are_recognised(self):
        """CSS Modules / styled-components 的驼峰写法下,整张名单原来全部失效。"""
        for name in ('siteFooter', 'relatedPosts', 'shareBar', 'navMenu', 'sidebarWrap',
                     'aboutAuthor', 'BlogPost-module__xY__aboutAuthor'):
            with self.subTest(name=name):
                self.assertTrue(readable._noisy(tag(f'<div class="{name}">x</div>', name='div')))

    def test_the_reason_travels_with_the_empty_body(self):
        """面板上要说得出是哪一类(口径同 `fetch_one` 对 `html_problem` 那段)。"""
        body, why = readable.extract_or_reason(LEGAL_PAGE)
        self.assertEqual('', body)
        self.assertIn('版权', why)
        # 别的读不懂没有判据可言,两个都是空串 —— 调用方据此退回通用文案。
        self.assertEqual(('', ''), readable.extract_or_reason('<html><body><p>Short.</p></body></html>'))

    def test_an_ordinary_article_is_left_alone(self):
        """反过来钉一边:正常文章照旧提得出来,判据一个字都不许多。"""
        text = readable.extract(PAGE)
        self.assertIn('The runtime schedules tools for coding agents', text)
        self.assertEqual('', readable.boilerplate_reason(text))

    def test_a_long_article_with_a_copyright_footer_is_still_an_article(self):
        """判据是**占比**不是命中次数:长文章末尾挂一段版权声明是常态。"""
        article = ('The runtime replays every tool call from one deterministic log. ' * 40
                   + '\n' + LEGAL_TEXT)
        self.assertEqual('', readable.boilerplate_reason(article))

    def test_a_long_article_ending_in_author_bios_is_still_an_article(self):
        """作者简介那道只看开头,理由同上。"""
        article = ('The scheduler keeps the transcript so a crashed run resumes. ' * 40
                   + '\n\n' + BYLINE_TEXT)
        self.assertEqual('', readable.boilerplate_reason(article))

    def test_a_byline_is_not_an_author_bio_section(self):
        """`Written by` 是**正常文章的标准开头**,不是"下面是作者简介"的声明。

        后果先断言:整篇 580 字正文照旧提得出来(第 2 轮审查实测这一版之前
        它返回空串 + 「只有作者简介」,连抓三轮只留下链接)。
        """
        text = readable.extract(BYLINE_ARTICLE)
        self.assertIn('A recoverable job queue', text)
        self.assertIn('The scheduler records each tool call', text)
        self.assertIn('retries use the same request identifier', text)
        self.assertIn('Written by Alice Smith', text)      # 署名属于正文,留住
        self.assertGreaterEqual(len(text), 400)
        self.assertEqual('', readable.boilerplate_reason(text))

    def test_the_author_bio_headings_still_hold(self):
        """反过来钉一边:真正声明"下面是作者简介"的那几种抬头照旧挡住 ——
        去掉 `written by` 不是把整道判据关掉。"""
        tail = '\n\n' + 'Anna Mason is a technical writer at Stripe. ' * 8
        for head in ('About the authors', 'About the author', 'About the contributors',
                     'Author bio', 'Author bios', '作者简介', '关于作者'):
            with self.subTest(head=head):
                self.assertIn('作者简介', readable.boilerplate_reason(head + tail))


class BoilerplateOutcomeTests(FullTextCase):
    """后果先断言:这两类输入不许覆盖旧正文、不许写成功时间、那段样板文字不许进翻译。

    页面抓到了、读出来的是样板区 —— 同一页再抓一次还是同一页,所以这一条**当轮
    离开补抓队列**,按 feed 原本那份壳走完翻译和导出。
    """

    def _round(self, html, url='https://e.org/post'):
        key = self.put(url=url)
        with patch.object(fulltext, 'request', Mock(return_value=page(html))), \
                patch.dict(pipeline_state._state, stop_requested=False):
            summary = fulltext.fetch_pending('rss')
        return key, summary, self.row(key)

    def test_the_legal_page_leaves_the_shell_untouched(self):
        key, summary, row = self._round(LEGAL_PAGE)
        self.assertEqual(SHELL, row['body'])              # 旧正文一个字没动
        self.assertEqual('', row['fulltext_at'])          # 没写成功时间
        self.assertEqual('summary', row['content_kind'])
        self.assertEqual('', row['translated_at'])
        self.assertEqual(0, summary['done'])
        self.assertEqual(1, summary['empty'])
        self.assertIn('版权', row['fulltext_error'])       # 原因照旧记在这一条上
        # 当轮收场:离开队列、额度一次记满;不进这一轮的失败明细。
        self.assertEqual(0, fulltext.pending('rss'))
        self.assertEqual(fulltext.MAX_TRIES, row['fulltext_tries'])
        self.assertEqual((1, [key], []), (summary['settled'], summary['failed_keys'],
                                          summary['errors']))

    def test_the_bio_page_leaves_the_shell_untouched(self):
        key, summary, row = self._round(BYLINE_PAGE)
        self.assertEqual(SHELL, row['body'])
        self.assertEqual('', row['fulltext_at'])
        self.assertEqual(0, summary['done'])
        self.assertEqual(1, summary['empty'])
        # 这一页是 class 那道判据挡下的(容器整块被剔掉),没有具体原因可给。
        self.assertIn('没有识别出正文', row['fulltext_error'])
        self.assertEqual((0, fulltext.MAX_TRIES), (fulltext.pending('rss'), row['fulltext_tries']))

    def test_the_translator_gets_the_shell_not_the_boilerplate(self):
        """当轮收场之后这两条进了翻译队列 —— 交给模型的是壳,不是页面上那段样板。"""
        for n, html in enumerate((LEGAL_PAGE, BYLINE_PAGE)):
            self._round(html, url=f'https://e.org/boilerplate-{n}')
        self.assertEqual(2, translate.pending('rss'))
        chat = Mock(return_value='###TITLE###\n是的，而且\n###BODY###\n壳的译文')
        with patch.object(llm, 'chat', chat):
            self.assertEqual(2, translate.translate_pending('rss')['done'])
        asked = ' '.join(str(c) for c in chat.call_args_list)
        self.assertIn('HN Points', asked)
        for mark in ('Rights Reserved', 'Anna Mason', 'About the authors'):
            self.assertNotIn(mark, asked)

    def test_a_real_article_still_succeeds(self):
        """反过来钉一边:正常页面照旧补抓成功并进翻译队列。"""
        key, summary, row = self._round(PAGE)
        self.assertEqual(1, summary['done'])
        self.assertIn('The runtime schedules tools', row['body'])
        self.assertNotEqual('', row['fulltext_at'])
        self.assertEqual(1, translate.pending('rss'))

    def test_the_byline_article_is_fetched_not_refused(self):
        """那篇署名短文要真的补进库里,不是只在判据那一层放行。"""
        key, summary, row = self._round(BYLINE_ARTICLE)
        self.assertEqual(1, summary['done'])
        self.assertEqual(0, summary['empty'])
        self.assertIn('A recoverable job queue', row['body'])
        self.assertEqual('content', row['content_kind'])
        self.assertNotEqual('', row['fulltext_at'])
        self.assertEqual(0, fulltext.pending('rss'))       # 不该再排队重试


class RecheckCase(FullTextCase):
    """存量复查那一组的摆盘。自己不带断言。

    **「复查与补抓交错」那一组在 `tests/test_fulltext_recheck_race.py` 里共用
    它** —— 各写一份摆盘的话两边的前提会各漂各的,而那一组要钉的恰恰是"扫描
    读到的那一份"和"写回那一刻库里的那一份"之间的关系。
    """

    def _recheck(self, *argv):
        """跑一趟存量复查脚本。它那几行给人看的提示吞掉,不然测试输出里全是它。"""
        import scripts.feed_fulltext_recheck as mod
        with patch.object(mod.sys, 'argv', ['feed_fulltext_recheck.py', *argv]), \
                contextlib.redirect_stdout(io.StringIO()):
            return mod.main()

    def _already_wrong(self, body, url=None):
        """摆一条「补抓报过成功、正文其实是样板文字」的存量条目 —— 生产库里
        那两条就是这个形态:`fulltext_at` 和 `translated_at` 都非空、已导出。"""
        key = self.put(**({'url': url} if url else {}))
        with reg.db() as c:
            c.execute("UPDATE feed_items SET body=?,content_kind='content',"
                      "fulltext_at='2026-10-09T00:00:00+00:00',title_zh='版权声明',"
                      "body_zh='译文',translated_at='2026-10-09T01:00:00+00:00',"
                      'exported_hash=content_hash WHERE key=?', (body, key))
        return key

    def _backup(self, name, key, body):
        """摆一个备份库。结构同生产那份(回填前自己做的 `hn-fulltext-*`)。"""
        path = reg.db_path().parent / 'backups' / name / 'feeds.db'
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        with conn:
            conn.execute('CREATE TABLE feed_items(key TEXT PRIMARY KEY, body TEXT)')
            conn.execute('INSERT INTO feed_items(key,body) VALUES(?,?)', (key, body))
        conn.close()
        return path

    def _three_rounds(self):
        """复查之后连跑三轮 materialize,原文每一轮都只回那张版权声明页。

        第一轮读出来是样板区,当轮收场;后两轮跑的是「此后它不再被碰」。
        `self.knocks` 是三轮里一共敲了对方几次。

        返回 `(末态阶段, 翻译器真正收到的 prompt, vault 里的 md)`。
        **翻译器的入参必须捕获下来**:桩的返回值证明不了它看到了什么,而
        「那段样板文字还会不会被买一次翻译」正是这条用例要回答的事。
        """
        chat = Mock(return_value='###TITLE###\n标题译文\n###BODY###\n正文译文')
        req = Mock(return_value=page(LEGAL_PAGE))
        stages = []
        for _ in range(3):
            with patch.object(fulltext, 'request', req), \
                    patch.object(sync, '_stage', lambda *a, **k: stages.append((a, k))), \
                    patch.object(llm, 'chat', chat), \
                    patch.dict(pipeline_state._state, stop_requested=False):
                FeedCollector('rss').materialize()
        self.knocks = req.call_count
        asked = ' '.join(str(c) for c in chat.call_args_list)
        md = '\n'.join(f.read_text() for f in (self.root / 'vault').rglob('*.md'))
        return stages[-1][0][1], asked, md


class StaleRecheckTests(RecheckCase):
    """存量复查:已经错误出队的那些要能放回队列(报告点名「不能只修新条目」)。"""

    def test_scan_finds_them_and_changes_nothing(self):
        key = self._already_wrong(LEGAL_TEXT)
        self.assertEqual(1, self._recheck('scan'))
        self.assertNotEqual('', self.row(key)['fulltext_at'])   # 只读,一个字节没动
        self.assertEqual(0, fulltext.pending('rss'))

    def test_run_puts_them_back_in_the_queue(self):
        key = self._already_wrong(LEGAL_TEXT)
        self.assertEqual(0, self._recheck('run', '--yes'))
        row = self.row(key)
        self.assertEqual(1, fulltext.pending('rss'))      # 后果:真的回到队列里了
        self.assertEqual('', row['fulltext_at'])
        self.assertEqual(0, row['fulltext_tries'])        # 额度重新给满
        self.assertEqual('', row['translated_at'])        # 那份译文译的是样板文字
        self.assertEqual('', row['body_zh'])
        self.assertEqual(1, row['extract_stale'])         # 旧摘要等着作废

    def test_the_bio_tier_is_found_too(self):
        self._already_wrong(BYLINE_TEXT)
        self.assertEqual(0, self._recheck('run', '--yes'))
        self.assertEqual(1, fulltext.pending('rss'))

    def test_a_correctly_fetched_item_is_left_alone(self):
        """反过来钉一边:正常补抓成品不许被放回队列、译文不许被清掉。"""
        key = self._already_wrong('The runtime replays every tool call from one log. ' * 12)
        self.assertEqual(0, self._recheck('run', '--yes'))
        self.assertEqual(0, fulltext.pending('rss'))
        self.assertNotEqual('', self.row(key)['fulltext_at'])
        self.assertEqual('译文', self.row(key)['body_zh'])

    def test_without_yes_nothing_changes(self):
        key = self._already_wrong(LEGAL_TEXT)
        self.assertEqual(1, self._recheck('run'))
        self.assertNotEqual('', self.row(key)['fulltext_at'])
        self.assertEqual(0, fulltext.pending('rss'))

    def test_an_unreadable_origin_does_not_feed_the_bad_body_back_in(self):
        """**报告那条拦验收证据的反面。** 隔离之后原文照旧只回那张版权声明页,
        末态必须是「按壳入库」—— 和一条压根没开过补抓的条目待遇完全一样。

        修前(审查三轮实测):第三轮阶段转 ok、报「已保存 1 条到知识库」,而
        `body` 仍是 455 字版权声明、`content_kind='content'`、`body_zh` 重新
        产生、导出的 md 以正文形式收录版权译文,`_suspect` 再也选不中它。
        """
        key = self._already_wrong(LEGAL_TEXT)
        self.assertEqual(0, self._recheck('run', '--yes'))
        status, asked, md = self._three_rounds()
        row = self.row(key)
        # ① 那段文字退出了正文消费链:库里、翻译器入参、vault 三处都没有它
        self.assertEqual('', readable.boilerplate_reason(row['body']))
        self.assertNotIn('Rights Reserved', row['body'])
        self.assertNotIn('Rights Reserved', asked)
        self.assertNotIn('Rights Reserved', md)
        self.assertEqual('summary', row['content_kind'])    # 降级写明了
        # ② 读不出正文那一轮就出队,此后不再敲对方:这是设计好的降级出口,不是故障
        self.assertEqual(fulltext.MAX_TRIES, row['fulltext_tries'])
        self.assertEqual(1, self.knocks)
        self.assertEqual(0, fulltext.pending('rss'))
        self.assertEqual('ok', status)
        self.assertEqual(row['content_hash'], row['exported_hash'])   # 壳这一版真的进了知识库

    def test_the_quarantined_body_is_clean_not_just_unselectable(self):
        """分得清「已经干净」和「只是选不中」:判据不看任何成功标记,所以
        「再扫一遍是 0 条」只能是因为 body 真的换了。成功时间人为填回去也一样。
        """
        key = self._already_wrong(LEGAL_TEXT)
        self._recheck('run', '--yes')
        import scripts.feed_fulltext_recheck as mod
        self.assertEqual([], mod._suspect())
        with reg.db() as c:
            c.execute("UPDATE feed_items SET fulltext_at='2026-10-09T02:00:00+00:00'"
                      ' WHERE key=?', (key,))
        self.assertEqual([], mod._suspect())

    def test_an_item_the_first_round_already_unmarked_is_still_found(self):
        """**生产库此刻就是这个形态**(第 2 轮审查点名「不再被复查选中」):
        第 1 轮版本只清标记不换 body,于是 `fulltext_at` 和 `fulltext_tries`
        都归了零、body 还是那段样板文字 —— 和「从没补抓过」长得一模一样。

        判据因此不许依赖成功标记:后果先断言 —— 再跑一次复查要真的把它收拾掉。
        """
        key = self._already_wrong(LEGAL_TEXT)
        with reg.db() as c:                      # 把第 1 轮那次 run 的末态摆出来
            c.execute("UPDATE feed_items SET fulltext_at='',fulltext_tries=0,"
                      "body_zh='',title_zh='',translated_at='' WHERE key=?", (key,))
        import scripts.feed_fulltext_recheck as mod
        self.assertEqual(1, len(mod._suspect()))
        self.assertEqual(0, self._recheck('run', '--yes'))
        self.assertEqual('', readable.boilerplate_reason(self.row(key)['body']))
        self.assertEqual('summary', self.row(key)['content_kind'])

    def test_a_subscription_without_fulltext_is_never_touched(self):
        """反过来钉一边:没开补抓的订阅一个都不碰 —— 它们的正文是 feed 自己
        给的,不在这个脚本的射程里。放宽判据不等于把射程放宽到全库。"""
        key = self.put(source=self.plain, url='https://solo.example.org/a')
        with reg.db() as c:
            c.execute("UPDATE feed_items SET body=?,content_kind='content' WHERE key=?",
                      (LEGAL_TEXT, key))
        import scripts.feed_fulltext_recheck as mod
        self.assertEqual([], mod._suspect())
        self.assertEqual(0, self._recheck('run', '--yes'))
        self.assertEqual(LEGAL_TEXT, self.row(key)['body'])

    def test_the_original_shell_comes_back_from_a_backup(self):
        """**第 1 轮我断言「原始那份壳救不回来」,那是错的** —— 回填前自己做的
        那份备份里就有(审查在生产备份里实测:Stripe 68 字、Fortune 118 字)。"""
        key = self._already_wrong(LEGAL_TEXT)
        self._backup('hn-fulltext-20261009-154149', key, SHELL)
        self.assertEqual(0, self._recheck('run', '--yes'))
        self.assertEqual(SHELL, self.row(key)['body'])

    def test_a_backup_that_also_holds_boilerplate_is_not_a_shell(self):
        """备份可能是在某一轮错误补抓**之后**做的,里面那份同样是样板文字 ——
        那就不算有效壳,退回按标题和链接重建,不许把它恢复回来。"""
        key = self._already_wrong(LEGAL_TEXT)
        self._backup('after-the-bad-fetch', key, BYLINE_TEXT)
        self.assertEqual(0, self._recheck('run', '--yes'))
        body = self.row(key)['body']
        self.assertEqual('', readable.boilerplate_reason(body))
        self.assertNotIn('Stripe', body)
        self.assertEqual('Yes, and\nhttps://e.org/post', body)

    def test_a_newer_but_useless_backup_is_skipped(self):
        """备份按新旧倒序,但"新而无效"的那个要跳过去接着往更早的找。"""
        key = self._already_wrong(LEGAL_TEXT)
        old = self._backup('older', key, SHELL)
        new = self._backup('newer', key, LEGAL_TEXT)
        os.utime(old, (1, 1))
        os.utime(new, (2, 2))
        self._recheck('run', '--yes')
        self.assertEqual(SHELL, self.row(key)['body'])

    def test_an_explicit_backup_that_is_wrong_does_not_fall_back(self):
        """显式给了 `--backup` 就只认那一个 —— 指错了要当场看出来,不许悄悄回到
        自动发现上去(口径同 `x_channels` 那条「显式指定了就不再去猜别的」)。"""
        key = self._already_wrong(LEGAL_TEXT)
        self._backup('hn-fulltext-20261009-154149', key, SHELL)
        self.assertEqual(0, self._recheck('run', '--yes', '--backup',
                                          str(self.root / 'nope')))
        self.assertEqual('Yes, and\nhttps://e.org/post', self.row(key)['body'])

    def test_the_content_hash_is_the_one_the_fetcher_writes(self):
        """`content_hash` 决定导出闸门开不开。两处各写一遍 sha256 的话,哪天
        这里改了口径,换出来的 hash 和重抓之后的对不上,一条内容会白白多导出
        一轮 —— 所以脚本和 `fulltext._save` 共用 `fulltext.body_hash`。"""
        key = self._already_wrong(LEGAL_TEXT)
        self._recheck('run', '--yes')
        row = self.row(key)
        self.assertEqual(fulltext.body_hash(row['body']), row['content_hash'])
        import scripts.feed_fulltext_recheck as mod
        src = inspect.getsource(mod)
        self.assertIn('fulltext.body_hash', src)
        # 不许在这儿另写一份。查的是**实现痕迹**(自己 import 一个摘要库、自己
        # 调 hexdigest),不是「注释里提没提 sha256 这个名字」—— 后者会在解释
        # 口径的时候误伤自己(`_downgrade` 的注释就得说清那一列有两套口径)。
        for trace in ('hashlib', 'hexdigest', 'import sha'):
            self.assertNotIn(trace, src)

    def test_the_judgement_is_the_same_one_the_fetcher_uses(self):
        """口径只有一份:两处各判一遍的话,放回队列的和以后会被挡掉的不是同一批。"""
        import scripts.feed_fulltext_recheck as mod
        self.assertIn('readable.boilerplate_reason', inspect.getsource(mod))


class FetchFailureStageTests(FullTextCase):
    """补抓失败要进导出的最终状态。报告证据:阶段 ok、failures 空,而文章没入库。

    五类分开说(报告点名「不要把积压、当前故障和正常降级合成一个状态」):
    本轮失败 / 本轮还没轮到 / 此前失败等着重试 / 试满次数正常降级 /
    **再抓也一样、当轮按壳入库**(读不出正文、对方明确不给)—— 最后一类文章
    已经进了知识库,不判红,只在那句汇报里说一声。
    """

    def _materialize(self, side_effect=None, result=None):
        stages = []
        chat = Mock(return_value='###TITLE###\n是的，而且\n###BODY###\n译文')
        req = Mock(side_effect=side_effect) if side_effect else Mock(return_value=result)
        with patch.object(fulltext, 'request', req), \
                patch.object(sync, '_stage', lambda *a, **k: stages.append((a, k))), \
                patch.object(llm, 'chat', chat), \
                patch.dict(pipeline_state._state, stop_requested=False):
            FeedCollector('rss').materialize()
        final = stages[-1]
        return final[0][1], final[0][2], final[1].get('failures') or []

    def _mark(self, key, **cols):
        sets = ','.join(f'{c}=?' for c in cols)
        with reg.db() as c:
            c.execute(f'UPDATE feed_items SET {sets} WHERE key=?', (*cols.values(), key))

    def test_a_first_http_failure_turns_the_stage_red(self):
        key = self.put()
        status, note, failures = self._materialize(side_effect=FeedError('HTTP 403'))
        self.assertEqual('error', status)                     # 报告证据的反面
        self.assertIn('本轮 1 条原文抓取失败', note)
        self.assertIn('暂未入库', note)
        self.assertEqual(['HTTP 403'], [f['reason'] for f in failures])
        self.assertEqual('', self.row(key)['exported_hash'])  # 确实没入库
        self.assertEqual([], list((self.root / 'vault').rglob('*.md')))

    def test_a_timeout_reads_the_same_way(self):
        self.put()
        status, _, failures = self._materialize(side_effect=FeedError('读取超时'))
        self.assertEqual('error', status)
        self.assertIn('读取超时', failures[0]['reason'])

    def _ingested_as_the_shell(self, key, status, note, failures):
        """当轮收场那一类的共同后果:不红、明细空、汇报里说了一声,壳已经在 vault 里。"""
        self.assertEqual(('ok', []), (status, failures))
        self.assertIn('1 条读不到原文', note)
        self.assertNotIn('原文抓取失败', note)
        self.assertNotIn('暂未入库', note)
        row = self.row(key)
        self.assertEqual(row['content_hash'], row['exported_hash'])
        self.assertEqual((SHELL, ''), (row['body'], row['fulltext_at']))
        md = (self.root / 'vault' / 'source' / 'rss' / (key + '.md')).read_text()
        self.assertIn('订阅源提供的摘要', md)
        self.assertEqual(0, fulltext.pending('rss'))
        return row, md

    def test_an_unreadable_page_is_ingested_as_the_shell_and_is_not_red(self):
        """「页面抓到了、认不出正文」再抓一次还是同一页:当轮按壳入库,不判红。"""
        key = self.put()
        row, md = self._ingested_as_the_shell(key, *self._materialize(result=page(LEGAL_PAGE)))
        self.assertIn('版权', row['fulltext_error'])       # 原因留在这一条上
        self.assertNotIn('Rights Reserved', md)

    def test_a_refusal_by_status_is_ingested_as_the_shell_and_is_not_red(self):
        """对方明确答了 403(带状态码,真传输层就是这么抛的):同上。"""
        key = self.put()
        refused = FeedError('订阅服务返回 HTTP 403；请检查来源或填写专用订阅链接', status=403)
        row, _ = self._ingested_as_the_shell(key, *self._materialize(side_effect=refused))
        self.assertIn('HTTP 403', row['fulltext_error'])

    def test_a_server_error_by_status_is_still_red(self):
        """反过来钉一边:带状态码的 503 说的是「等一下再来」,照旧判红、照旧排队。"""
        key = self.put()
        down = FeedError('订阅服务返回 HTTP 503；请检查来源或填写专用订阅链接', status=503)
        status, note, failures = self._materialize(side_effect=down)
        self.assertEqual('error', status)
        self.assertIn('本轮 1 条原文抓取失败', note)
        self.assertNotIn('读不到原文', note)
        self.assertIn('HTTP 503', failures[0]['reason'])
        self.assertEqual(('', 1), (self.row(key)['exported_hash'], fulltext.pending('rss')))
        self.assertEqual([], list((self.root / 'vault').rglob('*.md')))

    def test_an_item_not_yet_reached_is_plain_backlog(self):
        """本轮还没轮到的那些只是积压:不判红、不说成故障。"""
        for i in range(3):
            self.put(url=f'https://e.org/p{i}', title=f'Post {i}')
        with patch.object(fulltext, 'ROUND_SECONDS', 0):
            status, note, failures = self._materialize(result=page(PAGE))
        self.assertEqual('ok', status)
        self.assertIn('待补抓原文正文', note)
        self.assertNotIn('失败', note)
        self.assertEqual([], failures)

    def test_an_earlier_failure_waiting_for_its_turn_is_not_red(self):
        """此前失败、这一轮没碰它的:如实列出来,但不判红 —— 这一轮什么都没坏。"""
        old = self.put(url='https://e.org/old', title='Old')
        self._mark(old, fulltext_error='HTTP 500', fulltext_tries=1)
        self.put(url='https://e.org/new', title='New')
        # 失败过的优先,所以要把墙钟预算卡成 0 才能造出「这一轮没碰它」。
        with patch.object(fulltext, 'ROUND_SECONDS', 0):
            status, note, failures = self._materialize(result=page(PAGE))
        self.assertEqual('ok', status)
        self.assertIn('此前原文抓取失败', note)
        self.assertIn('排队重试', note)
        self.assertNotIn('本轮', note)
        self.assertEqual([], failures)

    def test_the_third_failure_falls_through_as_designed(self):
        """试满 MAX_TRIES 就按壳入库 —— 那是设计好的降级出口,不判红。"""
        key = self.put()
        self._mark(key, fulltext_tries=fulltext.MAX_TRIES, fulltext_error='HTTP 403')
        status, note, failures = self._materialize(side_effect=FeedError('HTTP 403'))
        self.assertEqual('ok', status)
        self.assertNotIn('原文抓取失败', note)
        self.assertEqual([], failures)
        self.assertNotEqual('', self.row(key)['exported_hash'])   # 按壳入库了
        self.assertTrue(list((self.root / 'vault').rglob('*.md')))

    def test_a_shipped_item_failing_now_says_the_library_still_has_the_link(self):
        """已入库的旧链接:读得到,可库里躺的是那个几十字的壳 —— 照样判红,
        只是文案不同(说"暂未入库"对它就是谎报,它此刻读得到)。"""
        key = self.put()
        self._mark(key, exported_hash=self.row(key)['content_hash'],
                   path='source/rss/' + key + '.md')
        status, note, failures = self._materialize(side_effect=FeedError('HTTP 403'))
        self.assertEqual('error', status)
        self.assertIn('本轮 1 条原文抓取失败', note)
        self.assertIn('库里仍是链接内容', note)
        self.assertNotIn('暂未入库', note)
        self.assertEqual(['HTTP 403'], [f['reason'] for f in failures])

    def test_a_shipped_item_that_failed_earlier_is_not_red(self):
        """已入库 × 此前失败:同样只是排队重试。两个维度各回答一件事。"""
        old = self.put(url='https://e.org/old', title='Old')
        self._mark(old, fulltext_error='HTTP 500', fulltext_tries=1,
                   exported_hash=self.row(old)['content_hash'])
        self.put(url='https://e.org/new', title='New')
        with patch.object(fulltext, 'ROUND_SECONDS', 0):
            status, note, _ = self._materialize(result=page(PAGE))
        self.assertEqual('ok', status)
        self.assertIn('此前原文抓取失败', note)
        self.assertIn('库里仍是链接内容', note)

    def test_a_clean_round_stays_green(self):
        """反过来钉一边:都抓成了就别报红,也别留下提示。"""
        self.put()
        status, note, failures = self._materialize(result=page(PAGE))
        self.assertEqual('ok', status)
        self.assertNotIn('原文抓取失败', note)
        self.assertNotIn('待补抓', note)
        self.assertEqual([], failures)

    def test_export_on_its_own_blames_nothing_on_this_round(self):
        """`export` 被单独调用(这一轮压根没跑补抓)时没有"本轮新失败"可言。"""
        key = self.put()
        self._mark(key, fulltext_error='HTTP 500', fulltext_tries=1)
        stages = []
        with patch.object(sync, '_stage', lambda *a, **k: stages.append((a, k))):
            sync.export('rss')
        self.assertEqual('ok', stages[-1][0][1])
        self.assertIn('此前原文抓取失败', stages[-1][0][2])
        self.assertNotIn('本轮', stages[-1][0][2])


if __name__ == '__main__':
    unittest.main()
