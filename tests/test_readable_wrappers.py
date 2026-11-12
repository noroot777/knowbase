"""名字像外围部件的容器里装着正文时,提取器要读得出来(`readable.extract_or_reason` 的第二遍)。

夹具是 `tests/fixtures/readable/` 下的**真实页面骨架**:标签嵌套和 class/id 原样,文字
换成占位词(正文用一套、其余用另一套,生成办法见同目录的 `skeleton.py`)。每一张都是
线上实际读不出正文的页面 —— 正文连同包着它的那一层(`flex-wrap-footer`、`widget Blog`、
`field-label-hidden`、`overflow-hidden`、`content-sidebar-wrap`…)被按名字整个剔掉了。

两边都钉:该读出来的读得出、而且读出来的是正文那一块;评论区、作者卡、同意弹窗、
藏起来的备用文案哪怕占了页面大半也照旧不当正文。

**「第一遍读出了字」不等于读对了**(`NonEmptyIsNotProofTests`):正文那一层被剔掉之后,旁边
一段够长的站点简介会被当成正文收下 —— 断言落在「拿到的是不是文章那一块」上。反过来钉:
页面用 `<article>` 圈出了正文而大块在圈外、两遍读到的是同一段话的两份,都照旧用第一遍的。
"""
import sys
import unittest
from pathlib import Path

from kb.feeds import readable

FIXTURES = Path(__file__).parent / 'fixtures' / 'readable'
sys.path.insert(0, str(FIXTURES))
from skeleton import BODY, CHROME  # noqa: E402 - 占位词表和夹具是同一份

WRAPPED = ('arxiv_abs', 'blogspot_classic', 'drupal_field_body', 'elementor_single',
           'tailwind_overflow_hidden', 'genesis_content_sidebar_wrap', 'docusaurus_main_wrapper',
           'has_breadcrumb', 'layout_sidebar', 'with_sidebar')

PROSE = ' '.join(f'Sentence number {n} of the essay says something plain and specific.'
                 for n in range(30))
ASIDE = ' '.join(f'Remark {n} left by a visitor who has opinions about the essay.'
                 for n in range(60))
INTRO = ' '.join(f'Note {n} about the publication and the people who keep it running.'
                 for n in range(12))


def page(name: str) -> str:
    return (FIXTURES / f'{name}.html').read_text(encoding='utf-8')


def measure(html: str) -> tuple[float, float]:
    """`(提取结果里正文词的占比, 页面上的正文词取到了多少)`。"""
    words = readable.extract(html).split()
    inside = sum(word in BODY for word in words)
    outside = sum(word in CHROME for word in words)
    whole = sum(word in BODY for word in readable.plain(html).split())
    return inside / max(1, inside + outside), inside / max(1, whole)


def paragraphs(text: str) -> str:
    return ''.join(f'<p>{part}.</p>' for part in text.split('. ') if part)


def wrap(mark: str, inner: str, around: str = '') -> str:
    return f'<html><body>{around}<div {mark}>{inner}</div></body></html>'


class RealPageTests(unittest.TestCase):

    def test_the_body_inside_a_layout_named_wrapper_is_read(self):
        for name in WRAPPED:
            with self.subTest(name):
                purity, recall = measure(page(name))
                self.assertGreaterEqual(purity, 0.9)
                self.assertGreaterEqual(recall, 0.9)

    def test_a_long_comment_section_is_still_left_out(self):
        # 评论区占了这一页六成的文字,第一遍读出来的是文章,不许因为放宽把它带进来。
        purity, recall = measure(page('article_with_long_comments'))
        self.assertGreaterEqual(purity, 0.9)
        self.assertGreaterEqual(recall, 0.9)

    def test_a_body_streamed_into_a_hidden_container_is_still_read(self):
        # 流式渲染的站点把正文先放在 `<div hidden id="S:1">` 里:第一遍不许按
        # `hidden` 属性剔。
        purity, recall = measure(page('streamed_hidden_article'))
        self.assertGreaterEqual(purity, 0.9)
        self.assertGreaterEqual(recall, 0.9)

    def test_a_page_whose_text_all_sits_in_a_hidden_block_stays_empty(self):
        self.assertEqual('', readable.extract(page('hidden_help')))


class WhoMayWrapTests(unittest.TestCase):
    """放行只给布局类的名字;自己就是成段文字的那几类、靠属性声明身份的,占多大都不放。"""

    def test_layout_names_are_let_through(self):
        for mark in ('class="content-sidebar-wrap"', 'class="page has-breadcrumb"',
                     'class="prose overflow-hidden"', 'class="widget Blog"', 'id="main-footer-wrap"',
                     'class="pageNavbar layout"'):
            with self.subTest(mark):
                self.assertIn('Sentence number 7', readable.extract(wrap(mark, paragraphs(PROSE))))

    def test_prose_that_is_not_the_article_is_never_let_through(self):
        for mark in ('class="post-comments"', 'id="disqus_thread"', 'class="aboutAuthor"',
                     'class="byline-block"', 'class="cookie-consent"', 'class="gdpr-notice"',
                     'class="newsletter-signup"', 'class="promo-area"', 'class="modal-body"',
                     'class="manual-ads"'):
            with self.subTest(mark):
                self.assertEqual('', readable.extract(wrap(mark, paragraphs(PROSE))))

    def test_an_element_that_says_it_is_hidden_is_never_let_through(self):
        for mark in ('class="hidden"', 'class="tips sr-only"', 'id="offscreen"',
                     'class="sidebar" aria-hidden="true"', 'class="side-menu" role="navigation"'):
            with self.subTest(mark):
                self.assertEqual('', readable.extract(wrap(mark, paragraphs(PROSE))))

    def test_a_wrapper_holding_less_than_half_the_page_is_still_furniture(self):
        html = wrap('class="sidebar-box"', paragraphs(PROSE[:900]),
                    around=f'<div class="post-comments">{paragraphs(ASIDE)}</div>')
        self.assertEqual('', readable.extract(html))

    def test_furniture_inside_the_wrapper_is_still_dropped(self):
        inner = (f'<div class="content">{paragraphs(PROSE)}</div>'
                 '<div class="sidebar"><p>Popular posts this week and other things to click.</p></div>'
                 f'<div class="comments">{paragraphs(ASIDE[:600])}</div>')
        text = readable.extract(wrap('class="content-sidebar-wrap"', inner))
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Popular posts', text)
        self.assertNotIn('Remark', text)

    def test_text_the_browser_does_not_draw_is_not_the_body(self):
        # 脚本渲染的页面上,HTML 里剩下的常常只有藏着的备用文案。
        template = paragraphs('This suggestion cannot be applied while the request is closed. ' * 20)
        self.assertEqual('', readable.extract(
            wrap('class="Layout Layout--sidebar"', f'<div hidden="">{template}</div>')))

    def test_a_bigger_block_beside_the_article_is_not_let_in(self):
        # 页面用 `<article>` 圈出了正文:圈外那个「widget-area」再大也是外围,不会被放行进来。
        html = (f'<html><body><article>{paragraphs(PROSE)}</article>'
                f'<div class="widget-area">{paragraphs(ASIDE)}</div></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Remark', text)

    def test_the_boilerplate_verdict_survives_an_empty_second_pass(self):
        # 第一遍说得出「这页只有版权声明」,第二遍(藏着的那块被剔了)什么都没有:
        # 原因要留着,面板上那句话比通用文案多知道一件事。
        legal = paragraphs('All rights reserved. Use of this site constitutes acceptance of our '
                           'terms of service and privacy policy. ' * 8)
        body, why = readable.extract_or_reason(
            f'<html><body><div hidden="" id="S:1">{legal}</div></body></html>')
        self.assertEqual('', body)
        self.assertIn('版权', why)


class NonEmptyIsNotProofTests(unittest.TestCase):
    """第一遍剔掉了装着页面大半文字的那一层、却还剩下够长的一段:剩下的不一定是正文。"""

    def test_the_site_blurb_does_not_stand_in_for_the_article(self):
        html = (f'<html><body><div class="layout-sidebar"><article><h1>The essay</h1>{paragraphs(PROSE)}'
                f'</article></div><section>{paragraphs(INTRO)}</section></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text, '文章不见了,收下的是旁边的站点简介')
        self.assertNotIn('Note 3', text)

    def test_the_article_is_kept_when_nothing_on_the_page_is_marked_up(self):
        # 没有 `<article>` 可认时读到的可以是连着简介的一整块,但文章不许丢。
        for outer in ('{}', '<main>{}</main>'):
            with self.subTest(outer):
                html = '<html><body>' + outer.format(
                    f'<div class="content-sidebar-wrap">{paragraphs(PROSE)}</div>'
                    f'<section>{paragraphs(INTRO)}</section>') + '</body></html>'
                self.assertIn('Sentence number 7', readable.extract(html))

    def test_a_wrapper_cut_out_of_the_article_itself_is_put_back(self):
        # 那一层是从 `<article>` 里面剔走的:圈在说它属于文章,剩下的页脚小字不是正文。
        html = (f'<html><body><article><div class="has-sidebar">{paragraphs(PROSE)}</div>'
                f'<div>{paragraphs(INTRO)}</div></article></body></html>')
        self.assertIn('Sentence number 7', readable.extract(html))

    def test_the_same_words_rendered_twice_keep_the_clean_copy(self):
        # 流式渲染:藏着的那份是干净正文,渲染出来的那份夹着页面部件、整段还在读屏标题里重复
        # 一遍。两遍读到的是同一段话,用第一遍的。
        html = (f'<html><body><div hidden="" id="S:1">{paragraphs(PROSE)}</div>'
                f'<div class="app-sidebar-layout"><p>Log in to follow along</p><h1>{PROSE}</h1>'
                f'<section>{paragraphs(PROSE)}</section></div></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Log in', text)
        self.assertEqual(1, text.count('Sentence number 7 '))

    def test_a_hidden_body_is_not_traded_for_an_unrelated_block(self):
        # 第二遍不读藏着的内容,它选中的那块(一段告示)跟被放行的那一层(一大片导航链接)没有
        # 关系:换过去就是拿告示顶掉流式渲染的正文。
        links = ''.join(f'<a href="/topic/{n}">Topic number {n} in the long site directory</a> '
                        for n in range(240))
        notice = paragraphs(INTRO[:460])
        html = (f'<html><body><div hidden="" id="S:1">{paragraphs(PROSE) * 3}</div>'
                f'<div class="sidebar-layout">{links}</div><div>{notice}</div></body></html>')
        # 前提:第一遍选中的只有藏着的那块,第二遍读得出那段告示(否则这条什么都没验)。
        self.assertNotIn('Note 3', readable._extract(html, lenient=False)[0])
        self.assertIn('Note 3', readable._extract(html, lenient=True)[0])
        self.assertIn('Sentence number 7', readable.extract(html))

    def test_comments_holding_most_of_the_page_still_do_not_reopen_it(self):
        html = (f'<html><body><section>{paragraphs(PROSE)}</section>'
                f'<div class="post-comments">{paragraphs(ASIDE)}{paragraphs(ASIDE)}</div></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Remark', text)


if __name__ == '__main__':
    unittest.main()
