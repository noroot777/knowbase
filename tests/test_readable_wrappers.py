"""名字像外围部件的容器里装着正文时,提取器要读得出来(`readable.extract_or_reason` 的第二遍)。

夹具是 `tests/fixtures/readable/` 下的**真实页面骨架**:标签嵌套和 class/id 原样,文字
换成占位词(正文用一套、其余用另一套,生成办法见同目录的 `skeleton.py`)。每一张都是
线上实际读不出正文的页面 —— 正文连同包着它的那一层(`flex-wrap-footer`、`widget Blog`、
`field-label-hidden`、`overflow-hidden`、`content-sidebar-wrap`…)被按名字整个剔掉了。

两边都钉:该读出来的读得出、而且读出来的是正文那一块;评论区、作者卡、同意弹窗、
藏起来的备用文案哪怕占了页面大半也照旧不当正文;第一遍读得出的页面结果一个字不变。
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

    def test_a_page_that_reads_the_first_time_is_not_reopened(self):
        # 第一遍读得出就用第一遍的:旁边那个更大的「widget-area」不会被放行进来。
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


if __name__ == '__main__':
    unittest.main()
