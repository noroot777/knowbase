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

**三条按「一整类」钉的**(逐页补用例补不完,上面那些每一条都只是其中一个点):
- `DiscardedTextDecidesNothingTests`:注定要剔的东西(评论、弹窗、页脚……)加多少、加在哪,
  任何一张页面的提取结果一个字都不变。提取器只要有一处拿「整页原有多少字」当分母,这里就红。
- `StatedBodyTests`:`_NOISE` 里每一个布局类的词拿来给 `<article>` 的祖先起名,文章都读得出,
  旁边那段没有标记的文字比它长还是短都一样。词表是从 `_NOISE` 现算的,往里加词自动进来。
- `OneChainTests`:第二遍只放行一条链 —— 正文旁边并排的「热门文章」、包装层里的侧栏不跟进来。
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
# 比文章还长的一段简介。每一句都不一样:重复同一段话在「有多少是新的字」那道判据里不算数。
LONG_INTRO = ' '.join(f'Note {n} about the publication and the people who keep it running.'
                      for n in range(70))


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

    def test_a_named_block_beside_a_bigger_body_is_still_furniture(self):
        # 放行不是「够长就放」:旁边有一块没起布局名字、字更多的正文时,它只是正文旁边的一块。
        html = (f'<html><body><div>{paragraphs(PROSE)}</div>'
                f'<div class="sidebar-box">{paragraphs(INTRO)}</div></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Note 3', text)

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
    """第一遍剔掉了够当一篇正文的那一层、却还剩下够长的一段:剩下的不一定是正文。"""

    def test_the_site_blurb_does_not_stand_in_for_the_article(self):
        html = (f'<html><body><div class="layout-sidebar"><article><h1>The essay</h1>{paragraphs(PROSE)}'
                f'</article></div><section>{paragraphs(INTRO)}</section></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text, '文章不见了,收下的是旁边的站点简介')
        self.assertNotIn('Note 3', text)

    def test_a_long_comment_section_does_not_vouch_for_the_blurb(self):
        # 同一张页面再挂一段比文章还长的评论:评论是注定要剔的,它不许把「剩下的那段简介」
        # 衬托成正文(拿整页原有的字当分母时,包着文章的那一层就「不到一半」了)。
        html = (f'<html><body><div class="layout-sidebar"><article><h1>The essay</h1>{paragraphs(PROSE)}'
                f'</article></div><section>{paragraphs(INTRO)}</section>'
                f'<div class="comments">{paragraphs(ASIDE) * 2}</div></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text, '文章不见了,收下的是旁边的站点简介')
        self.assertNotIn('Note 3', text)
        self.assertNotIn('Remark', text)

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

    def test_a_wrapper_cut_out_of_the_article_two_layers_deep_is_put_back(self):
        # 里层剔走之后外层就空了:「这里剔掉过一块够当正文的」得跟着往外传,不然外层一剔,
        # `<article>` 身上什么记号都没有,剩下的小字就被圈作保成了正文。
        html = (f'<html><body><article><div class="has-sidebar"><div class="overflow-hidden">'
                f'{paragraphs(PROSE)}</div></div><div>{paragraphs(INTRO)}</div></article></body></html>')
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

    def test_the_clean_copy_is_kept_when_the_rendered_one_is_an_article(self):
        # 同上,渲染出来的那份还包在 `<article>` 里(X 的单条推文页就是):它跟着布局名字的那一层
        # 被剔了,可是它说的话第一遍的结果里都有 —— 这不叫「文章主体悄悄没了」,不换。
        html = (f'<html><body><div hidden="" id="S:1">{paragraphs(PROSE)}</div>'
                f'<div class="app-sidebar-layout"><main><article><p>Log in to follow along</p>'
                f'<section>{paragraphs(PROSE)}</section></article></main></div></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Log in', text)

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


# 注定要剔的东西,每一种都归「无条件先剔」那一步管(标签、位置、属性、`_disowned` 的名字)。
DISCARDED = {
    '评论区': '<div class="post-comments">{}</div>',
    'disqus': '<div id="disqus_thread">{}</div>',
    '作者卡': '<div class="author-bio">{}</div>',
    '同意弹窗': '<div class="cookie-consent">{}</div>',
    '订阅框': '<section class="newsletter-signup">{}</section>',
    '推广': '<div class="promo-area">{}</div>',
    'aria-hidden': '<div class="panel" aria-hidden="true">{}</div>',
    'role': '<div role="complementary">{}</div>',
    '自称藏着': '<div class="hidden">{}</div>',
    '导航': '<nav>{}</nav>',
    '站点页脚': '<footer>{}</footer>',
    '站点侧栏': '<aside>{}</aside>',
    '表单': '<form>{}</form>',
}
# 各种形状的页面,`{}` 是往里塞东西的位置。
PAGES = {
    '布局名字的祖先包着 article,旁边一段简介': (
        f'<div class="layout-sidebar"><article><h1>The essay</h1>{paragraphs(PROSE)}</article></div>'
        f'<section>{paragraphs(INTRO)}</section>{{}}'),
    '布局名字的容器直接装着正文,旁边一段简介': (
        f'{{}}<div class="content-sidebar-wrap">{paragraphs(PROSE)}</div><section>{paragraphs(INTRO)}</section>'),
    '只有一个布局名字的容器': f'<div class="page has-breadcrumb">{paragraphs(PROSE)}</div>{{}}',
    '布局名字的容器里只有一小段': f'{{}}<div class="sidebar-box">{paragraphs(PROSE[:900])}</div>',
    'article 旁边一个更大的 widget 区': (
        f'<article>{paragraphs(PROSE)}</article>{{}}<div class="widget-area">{paragraphs(ASIDE)}</div>'),
    '没有任何标记的正文': f'<div>{paragraphs(PROSE)}</div>{{}}',
    '流式渲染:藏着一份、渲染出来一份': (
        f'<div hidden="" id="S:1">{paragraphs(PROSE)}</div>{{}}<div class="app-sidebar-layout">'
        f'<p>Log in to follow along</p><section>{paragraphs(PROSE)}</section></div>'),
    '读不出正文的页面': '<div><p>Please enable JavaScript to view this page.</p></div>{}',
}


class DiscardedTextDecidesNothingTests(unittest.TestCase):
    """注定要剔的东西不参与任何判断:加多少、加在哪,结果一个字都不变。"""

    def test_adding_text_that_is_always_dropped_changes_nothing(self):
        for name, shape in PAGES.items():
            plain_page = f'<html><body>{shape.format("")}</body></html>'
            expected = readable.extract_or_reason(plain_page)
            for kind, mould in DISCARDED.items():
                for copies in (1, 3, 12):                # 比正文短、差不多、长出好几倍
                    with self.subTest(page=name, discarded=kind, copies=copies):
                        extra = mould.format(paragraphs(ASIDE) * copies)
                        html = f'<html><body>{shape.format(extra)}</body></html>'
                        got = readable.extract_or_reason(html)
                        # 不用 assertEqual:红的时候它会给两段几万字的文本算逐字差异,一条要算几分钟。
                        if got != expected:
                            self.fail(f'结果变了:{len(expected[0])} 字 → {len(got[0])} 字,'
                                      f'开头 {got[0][:60]!r}')

    def test_the_pages_it_runs_on_are_read_the_way_they_should_be(self):
        # 上一条只比「加了之后变没变」;这里钉住没加的时候本来就是对的,不然两边一起错也是绿。
        read = {name: readable.extract(f'<html><body>{shape.format("")}</body></html>')
                for name, shape in PAGES.items()}
        self.assertEqual('', read.pop('读不出正文的页面'))
        for name, text in read.items():
            with self.subTest(name):
                self.assertIn('Sentence number 7', text)
                self.assertNotIn('Remark', text)
                self.assertNotIn('Log in', text)


def noise_words() -> list[str]:
    """`_NOISE` 认的全部词,从正则里现取:往名单里加词,下面两条自动把它算进来。"""
    words = readable._NOISE.pattern.split('(?:')[2].split(')')[0].replace("'\n    r'", '')
    return [word for word in words.split('|') if word]


def named(word: str):
    return readable.BeautifulSoup(f'<div class="{word}"></div>', 'html.parser').div


class StatedBodyTests(unittest.TestCase):
    """页面明说的文章主体,不许只因为祖先叫了个布局类的名字就悄悄没了。"""

    def test_the_word_list_is_really_the_one_the_extractor_uses(self):
        words = noise_words()
        self.assertGreater(len(words), 40)
        self.assertTrue(all(readable._noisy(named(word)) for word in words), words)
        self.assertIn('sidebar', words)
        self.assertIn('comments', words)

    def test_an_article_under_any_layout_named_ancestor_is_read(self):
        layout = [word for word in noise_words() if not readable._disowned(named(word))]
        self.assertGreater(len(layout), 20)
        for word in layout:
            for mark in (f'class="{word}"', f'class="page-{word}-wrap"', f'id="{word}"'):
                for blurb in (INTRO, LONG_INTRO):        # 旁边那段没有标记的文字:比文章短、比文章长
                    with self.subTest(mark=mark, blurb=len(blurb)):
                        html = (f'<html><body><div {mark}><article><h1>The essay</h1>'
                                f'{paragraphs(PROSE)}</article></div>'
                                f'<section>{paragraphs(blurb)}</section></body></html>')
                        self.assertIn('Sentence number 7', readable.extract(html))

    def test_the_blurb_really_is_longer_than_the_article(self):
        self.assertGreater(len(LONG_INTRO), 2 * len(PROSE))

    def test_a_short_article_with_many_links_is_still_the_stated_body(self):
        # 文章不长、链接又多,包着它的那一层「不在链接上的字」不到一篇正文的量:它够不够当
        # 正文,要认里面那块页面明说的文章主体,不能只数字数。
        lines = ''.join(f'<p>Sentence number {n} of the short essay. '
                        f'<a href="/s/{n}">See the source for it</a></p>' for n in range(9))
        html = (f'<html><body><div class="layout-sidebar"><article>{lines}</article></div>'
                f'<section><p>{INTRO[:440]}</p></section></body></html>')
        article = readable.BeautifulSoup(f'<article>{lines}</article>', 'html.parser').article
        self.assertLess(readable._prose(article), readable.MIN_CHARS)      # 前提:数字数它不够
        self.assertGreater(readable._score(article), 0)                    # 而它是一块够格的正文
        self.assertIn('Sentence number 7', readable.extract(html))

    def test_an_article_inside_what_disowns_itself_is_still_left_out(self):
        # 反过来钉一边:评论区、弹窗、藏着的容器里写着 `<article>`(逐条评论就是这么标的),照旧不读。
        disowned = [word for word in noise_words() if readable._disowned(named(word))]
        self.assertGreater(len(disowned), 15)
        for word in disowned:
            with self.subTest(word):
                html = (f'<html><body><div class="{word}"><article>{paragraphs(ASIDE)}</article></div>'
                        f'</body></html>')
                self.assertEqual('', readable.extract(html))

    def test_article_cards_in_a_sidebar_do_not_make_it_the_body(self):
        # 卡片不是链接堆(那样靠链接密度就挡住了),是一条条几十个字的导语。
        cards = ''.join(f'<article><p>Remark teaser {n} sums up another story in a line.</p></article>'
                        for n in range(12))
        html = (f'<html><body><div>{paragraphs(PROSE)}</div>'
                f'<div class="sidebar">{cards}</div></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Remark teaser', text)


class OneChainTests(unittest.TestCase):
    """第二遍只放行一条从外到里的链:正文只有一块。"""

    def test_the_popular_posts_beside_the_post_stay_out(self):
        # Blogger 的实际形态:正文和「热门文章」是并排的两个 `widget`,字数几乎一样,
        # 热门文章的每一条还各自包着 `<article>`。
        popular = ''.join(f'<article><p>{ASIDE[at:at + 700]}</p></article>' for at in (0, 700, 1400))
        html = (f'<html><body><main><div class="widget Blog"><article>{paragraphs(PROSE)}</article></div>'
                f'<div class="widget PopularPosts">{popular}</div></main></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Remark', text)

    def test_a_sidebar_inside_the_wrapper_stays_out_however_wordy(self):
        html = wrap('class="content-sidebar-wrap"',
                    f'<div class="content">{paragraphs(PROSE)}</div>'
                    f'<div class="sidebar"><p>{ASIDE[:900]}</p></div>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Remark', text)

    def test_the_chain_runs_through_nested_wrappers(self):
        html = wrap('class="site-footer-wrap"',
                    f'<div class="page has-sidebar"><div class="overflow-hidden">{paragraphs(PROSE)}</div>'
                    f'<div class="related-posts"><p>{ASIDE[:700]}</p></div></div>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Remark', text)

    def test_a_wrapper_full_of_links_around_the_body_is_still_the_one(self):
        # 包着正文的那一层自己链接太多、得 0 分,而旁边一个小部件有分:排名看的是里面最好的
        # 那个正文候选,不是这一层自己。
        links = ''.join(f'<a href="/t/{n}">Topic number {n} in the long site directory</a> '
                        for n in range(120))
        html = (f'<html><body><div class="widget-area"><p>{INTRO[:500]}</p></div>'
                f'<article><div class="widget-area-group"><div>{paragraphs(PROSE)}</div>'
                f'<p>{links}</p></div></article></body></html>')
        text = readable.extract(html)
        self.assertIn('Sentence number 7', text)
        self.assertNotIn('Note 3', text)


if __name__ == '__main__':
    unittest.main()
