"""名字像外围的容器去留看什么:看它跟页面明说的那篇文章的关系,名字排在后面。

被测的是 `readable.read` / `extract`(`_strip` / `_subject` / `_extract` 怎么认主体、怎么选结果)。
要守住的一件事:**页面圈出来的那篇文章,读到的要么是它的整篇,要么明说「确认不了」,不许是
一份看起来成功的残文或者它旁边的另一块。** 少一截比读不出来更坏 —— 读不出来会留着原来那份
壳,少一截落了库就没人知道。

按「一整类」钉,不按页面钉:
- `EveryPartOfOneArticleTests`:一篇文章切成几段,任意几段套上布局名字的容器(并排、嵌套、
  名字随便换),读出来的都得是全部几段。提取器只要有一处在布局容器之间二选一,这里就红。
- `NamingChangesNothingTests`:同一件事换个问法 —— 文章里的一块叫不叫布局名字,读到的是同一份。
  这一块多短、整篇是不是全由短块拼成、话跟前文重复多少、文章旁边没人圈的字多长,都不许让它
  没人认领。对照永远是「同一页把布局名字换成一个不在词表里的名字」。
- `SubjectIsWholeTests`:选结果那一层 —— 主体自己链接太多、旁边一块没人圈的字分数更高时,
  结果照样含着整个主体,或者是空、或者是「确认不了」;没有第四种。
- `OtherSubjectsTests`:反过来钉 —— 文章旁边的「热门文章」、回帖、侧栏不因此进来;几块摘要
  凑在一起再长,也顶不掉单独一篇文章。
- `UntrustedSubjectTests`:页面上圈着的只是卡片时,不许拿卡片当主体把真正的正文剔掉。
- `NothingStatedTests`:页面什么都没圈时,没有依据在几块之间取舍,那就一块都不丢。

分段加载、有一段内容还悬着的页面在 `tests/test_readable_stream.py`。

文字是现造的、每一句都不一样(`prose`),断言靠每一段开头那个词认它在不在。
"""
import hashlib
import itertools
import unittest
from unittest import mock

from kb.feeds import grab_page, readable

LAYOUT = ('overflow-hidden', 'content-sidebar-wrap', 'widget', 'page has-breadcrumb', 'site-footer-wrap')


def prose(tag: str, sentences: int) -> str:
    """`sentences` 句互不相同的话,每句以 `tag` 开头(断言靠它认这一段在不在)。一句约 70 字。"""
    def word(n, m):
        return hashlib.md5(f'{tag}/{n}/{m}'.encode()).hexdigest()[:7]

    return ' '.join(f'{tag} ' + ' '.join(word(n, m) for m in range(8)) + '.'
                    for n in range(sentences))


def part(tag: str, sentences: int = 12) -> str:
    return f'<p>{prose(tag, sentences)}</p>'


def block(name: str, inner: str) -> str:
    return f'<div class="{name}">{inner}</div>'


def read(body: str) -> str:
    return readable.extract(f'<html><body>{body}</body></html>')


def doubt(body: str) -> str:
    """提取器对这一页说的那句「确认不了」(没有就是空串)。"""
    return readable.read(f'<html><body>{body}</body></html>').doubt


class Case(unittest.TestCase):

    def assert_reads(self, body: str, kept=(), left_out=()):
        text = read(body)
        self.assertEqual((list(kept), []),
                         ([tag for tag in kept if tag in text], [tag for tag in left_out if tag in text]),
                         f'读到 {len(text)} 字')


# 一篇文章的四段:长短不一,每一段单拿出来都够当一篇正文(不够的那些在 `NamingChangesNothingTests`)。
PARTS = (('ALPHA', 12), ('BRAVO', 9), ('CHARLIE', 30), ('DELTA', 8))
EVERY = [tag for tag, _ in PARTS]


class EveryPartOfOneArticleTests(Case):

    def test_two_layout_blocks_side_by_side_in_one_article(self):
        # 最小的那一张:一个 `<article>`,标题下面两个并排的版式块,各装半篇。
        self.assert_reads('<article><h1>Compiler report</h1>'
                          + block('overflow-hidden', part('FIRST', 24))
                          + block('overflow-hidden', part('SECOND', 27)) + '</article>',
                          kept=('FIRST', 'SECOND'))

    def boxed(self, mask: int, name: str, depth: int) -> str:
        """四段里 `mask` 点中的那几段各套 `depth` 层叫 `name` 的容器,其余原样。"""
        out = []
        for at, (tag, sentences) in enumerate(PARTS):
            piece = part(tag, sentences)
            if mask >> at & 1:
                for _ in range(depth):
                    piece = block(name, piece)
            out.append(piece)
        return ''.join(out)

    def test_boxing_any_parts_in_any_layout_name_keeps_every_part(self):
        for circle, name, depth, mask in itertools.product(
                ('article', 'main'), LAYOUT, (1, 2), range(1, 2 ** len(PARTS))):
            with self.subTest(circle=circle, name=name, depth=depth, mask=f'{mask:04b}'):
                self.assert_reads(f'<{circle}><h1>The essay</h1>{self.boxed(mask, name, depth)}</{circle}>',
                                  kept=EVERY)

    def test_the_same_holds_under_a_layout_named_wrapper_around_the_article(self):
        # 文章外面再包一层布局名字的容器(第一遍什么都读不出来的那种),里面照样切成几块。
        for wrapper, name, mask in itertools.product(LAYOUT, LAYOUT[:2], (0b0101, 0b1010, 0b1111)):
            with self.subTest(wrapper=wrapper, name=name, mask=f'{mask:04b}'):
                self.assert_reads(block(wrapper, f'<article>{self.boxed(mask, name, 1)}</article>'),
                                  kept=EVERY)

    def test_text_under_a_hidden_attribute_is_not_dropped_on_the_way(self):
        # 第一遍留着的(带 `hidden` 的页签内容)第二遍也得留着:它只许比第一遍多。
        self.assert_reads('<article>' + part('SHOWN', 30) + f'<div hidden="">{part("TAB", 10)}</div>'
                          + block('overflow-hidden', part('BOXED', 10)) + '</article>',
                          kept=('SHOWN', 'TAB', 'BOXED'))
        # 同一件事,落在真要用第二遍结果的页面上:什么都没圈、旁边一块布局名字的容器比它长。
        page = (f'<div class="post">{part("SHOWN", 30)}<div hidden="">{part("TAB", 10)}</div></div>'
                + block('overflow-hidden', part('BOXED', 60)))
        first = readable._extract(f'<html><body>{page}</body></html>', lenient=False)
        self.assertTrue(first.wrapped and 'TAB' in first.text and 'BOXED' not in first.text)   # 前提
        self.assert_reads(page, kept=('SHOWN', 'TAB', 'BOXED'))

    def test_what_disowns_itself_stays_out_even_inside_the_article(self):
        # 反过来钉一边:评论、相关阅读、订阅框待在 `<article>` 里面也不是这篇文章,多长都不是。
        for name, sentences in (('post-comments', 40), ('related-posts', 40),
                                ('newsletter-signup', 40), ('author-card', 3)):
            with self.subTest(name):
                self.assert_reads('<article>' + part('ESSAY', 30) + block('overflow-hidden', part('BOXED', 10))
                                  + block(name, part('OTHER', sentences)) + '</article>',
                                  kept=('ESSAY', 'BOXED'), left_out=('OTHER',))

    def test_only_what_holds_nothing_but_links_is_dropped_by_name_inside_the_article(self):
        # 反过来钉一边:名字像外围、里面除了链接什么字都没有的(分享条、标签串、翻页),在文章里面
        # 也照剔。名字只在内容也这么说的时候才算数,而「内容这么说」= 一句不在链接上的话都没有,
        # 不是「链接占了大半」。
        links = ''.join(f'<a href="/s/{n}">Pass along item {n} to a friend</a> ' for n in range(8))
        essay = '<article>' + part('ESSAY', 30)
        for name in ('share-toolbar', 'post-pagination', 'entry-footer', 'widget'):
            with self.subTest(name):
                # 整块只有链接:剔。同一个名字底下装的是一句话:留。
                self.assert_reads(essay + block(name, links) + block(name, part('SAID', 2)) + '</article>',
                                  kept=('ESSAY', 'SAID'), left_out=('Pass along',))
                # 话和链接各在各的容器里:话留着,只有链接的那一截剔。
                self.assert_reads(essay + block(name, f'<p>NOTE: the build is frozen.</p><ul><li>{links}</li></ul>')
                                  + '</article>', kept=('ESSAY', 'NOTE'), left_out=('Pass along',))
                # 话和链接混在同一段里:分不开,整块留着。
                self.assert_reads(essay + block(name, f'<p>NOTE: the build is frozen. {links}</p>') + '</article>',
                                  kept=('ESSAY', 'NOTE', 'Pass along item 7'))
        # 小块套小块,合起来够一篇正文的本来就不算小块,里面的链接跟着留。
        mixed = block('widget', f'{part("OUTER", 4)} {links * 3}' + block('overflow-hidden', part('INNER', 3)))
        self.assert_reads(essay + mixed + '</article>', kept=('ESSAY', 'OUTER', 'INNER'))


class NamingChangesNothingTests(Case):
    """文章里的块叫了布局名字:单看剩下的字和圈外的字照样够一篇、提取不会为空 —— 所以少一截
    的时候没有任何地方会报错,只能靠跟「不叫布局名字的同一页」逐字对。"""

    @staticmethod
    def page(name: str, lead: int, boxed: tuple, talk: int, outer: str, teasers: int) -> str:
        """一个 `<article>`:开头一段,后面几块各套一层叫 `name` 的容器;文章外面可以跟一段没人圈
        的讨论(类名不在任何词表里)、一排不够当正文的卡片。"""
        body = (f'<article><h1>Title of the essay</h1>{part("LEAD", lead)}'
                + ''.join(block(name, part(f'BOXED{n}', size)) for n, size in enumerate(boxed)) + '</article>')
        if talk:
            body += f'<div class="discussion">{part("TALK", talk)}</div>'
        if teasers:
            body += '<div class="more">' + ''.join(card(f'TEASER{n}', 2) for n in range(teasers)) + '</div>'
        return outer.format(body)

    def test_a_layout_name_on_parts_of_the_article_does_not_change_what_is_read(self):
        # 对照是同一页把布局名字换成一个不在词表里的名字:那一页只跑第一遍。
        shapes = list(itertools.product((8, 30), ((8,), (30,), (12, 12, 12)), (0, 5, 20, 80),
                                        ('{}', '<main>{}</main>', '<div class="page">{}</div>'), (0, 20)))
        plain = {shape: read(self.page('box', *shape)) for shape in shapes}
        for name, shape in itertools.product(LAYOUT, shapes):
            with self.subTest(name=name, shape=shape):
                got, want = read(self.page(name, *shape)), plain[shape]
                self.assertIn('BOXED0', want)
                if got != want:                     # 不用 assertEqual:几万字的差异要算好几分钟
                    self.fail(f'叫布局名字时读到 {len(got)} 字,不叫时 {len(want)} 字;'
                              f'少了 {[tag for tag in ("LEAD", "BOXED0", "BOXED1", "BOXED2") if tag not in got]}')

    @staticmethod
    def essay(name: str, lead: int, parts: tuple, nest: int, around: bool, beside: int) -> str:
        """一个 `<article>`:开头一段,后面几块**不够当一篇正文**的各套 `nest` 层叫 `name` 的容器。
        `around` = 文章外面也包一层(第一遍连文章一起剔掉的那种);`beside` = 旁边一段没人圈的字。"""
        body = f'<article><h1>Title of the essay</h1>{part("LEAD", lead)}'
        for n, size in enumerate(parts):
            piece = part(f'SHORT{n}', size)
            for _ in range(nest):
                piece = block(name, piece)
            body += piece
        body += '</article>'
        if around:
            body = block(name, body)
        return body + (f'<div class="note">{part("NOTE", beside)}</div>' if beside else '')

    def test_a_part_too_short_to_be_an_article_is_still_a_part_of_it(self):
        # 文章里一句结论、一段警告套着布局名字:它短,可它是这篇文章的。一句约 70 字,
        # 这里的每一块都在 `MIN_CHARS` 以下。
        self.assertLess(len(prose('SHORT0', 5)), readable.MIN_CHARS)
        shapes = list(itertools.product((8, 30), ((1,), (4,), (1, 2, 5), (3, 12)), (1, 2),
                                        (False, True), (0, 9)))
        plain = {shape: read(self.essay('box', *shape)) for shape in shapes}
        for name, shape in itertools.product(LAYOUT, shapes):
            with self.subTest(name=name, shape=shape):
                got, want = read(self.essay(name, *shape)), plain[shape]
                self.assertEqual([], [tag for tag in ('LEAD', *(f'SHORT{n}' for n in range(len(shape[1]))))
                                      if tag not in want])
                if got != want:
                    self.fail(f'叫布局名字时读到 {len(got)} 字,不叫时 {len(want)} 字;'
                              f'少了 {[tag for tag in ("LEAD", "SHORT0", "SHORT1", "SHORT2") if tag not in got]}')

    @staticmethod
    def runbook(name: str, count: int, size: int, around: bool, beside: int) -> str:
        """一个 `<article>`:标题之外**全是**不够当一篇正文的小块,各套一层叫 `name` 的容器,没有
        一段不带名字的开头。`around` = 文章外面也包一层;`beside` = 旁边一段没人圈的站点简介。"""
        body = ('<article><h1>Runbook</h1>'
                + ''.join(block(name, part(f'STEP{n:02d}', size)) for n in range(count)) + '</article>')
        if around:
            body = block(name, body)
        return body + (f'<div class="about">{part("BLURB", beside)}</div>' if beside else '')

    def test_an_article_made_only_of_short_blocks_is_still_the_article(self):
        # 十来步操作各占一块、最后一步是警告:每一块都不够当一篇正文,合起来就是这篇文章。认不认
        # 它是主体,量的是它名下全部的字 —— 先把小块拿掉再量,旁边那段简介就成了「正文」。
        self.assertLess(len(prose('STEP00', 3)), readable.MIN_CHARS)
        shapes = list(itertools.product((8, 12), (1, 3), (False, True), (0, 5, 11)))
        plain = {shape: read(self.runbook('box', *shape)) for shape in shapes}
        for name, shape in itertools.product(LAYOUT, shapes):
            with self.subTest(name=name, shape=shape):
                got, want = read(self.runbook(name, *shape)), plain[shape]
                steps = [f'STEP{n:02d}' for n in range(shape[0])]
                self.assertEqual([], [tag for tag in steps if tag not in want])
                if got != want:
                    self.fail(f'叫布局名字时读到 {len(got)} 字,不叫时 {len(want)} 字;'
                              f'少了 {[tag for tag in steps if tag not in got]}')

    def test_the_tag_carrying_the_layout_name_does_not_matter_either(self):
        for tag, inner in (('section', '<p>{}</p>'), ('ul', '<li>{}</li>'), ('ol', '<li>{}</li>'),
                           ('table', '<tr><td>{}</td></tr>'), ('figure', '<figcaption>{}</figcaption>')):
            with self.subTest(tag):
                short = f'<{tag} class="widget">{inner.format(prose("SHORT", 3))}</{tag}>'
                self.assert_reads(f'<article>{part("LEAD", 20)}{short}</article>', kept=('LEAD', 'SHORT'))

    def test_a_part_that_mostly_repeats_the_article_is_not_weighed_by_its_new_words(self):
        # 这一块大半在复述前文的规程,只有最后一句是新的 —— 那一句正是要紧的例外。它算不算
        # 文章的一块,看的是它在不在文章里,不是它带来多少没见过的字。
        common = 'The recommended deployment procedure requires a staged rollout with continuous monitoring. '
        for name, repeats in itertools.product(LAYOUT, (3, 8, 20)):
            with self.subTest(name=name, repeats=repeats):
                ending = common * repeats + 'EXCEPTION: never enable it for accounts in the middle of a migration.'
                self.assert_reads(f'<article><h1>Rollout</h1><p>{prose("LEAD", 70)} {common * 8}</p>'
                                  + block(name, f'<p>{ending}</p>') + '</article>', kept=('LEAD', 'EXCEPTION'))

    def test_replies_nested_in_the_article_do_not_outvote_it(self):
        # 回帖各是一个 `<article>`、套在文章里面,加起来比文章长:它们是这篇文章的评论,不是
        # 跟它争「谁是主体」的另外几篇。
        replies = ''.join(card(f'REPLY{n}', 9) for n in range(6))
        self.assert_reads(f'<article>{part("LEAD", 20)}{block("overflow-hidden", part("BOXED", 12))}{replies}</article>',
                          kept=('LEAD', 'BOXED'))

    def test_a_part_is_not_given_up_to_keep_what_was_read_outside_the_article(self):
        # 第一遍读到的是文章剩下的一段连着圈外的一段附注;把文章的几块放回去之后,选中的是整篇
        # 文章、没有那段附注。少掉的是圈外的字,换;不换的话少掉的是文章自己的一块。
        for lead, boxed, note in ((40, 30, 10), (30, 20, 8), (20, 12, 5)):
            with self.subTest(lead=lead, boxed=boxed, note=note):
                self.assert_reads(f'<main><article>{part("LEAD", lead)}{block("overflow-hidden", part("BOXED", boxed))}'
                                  f'</article><div class="note">{part("NOTE", note)}</div></main>',
                                  kept=('LEAD', 'BOXED'))


def card(tag: str, sentences: int) -> str:
    return f'<article class="post">{part(tag, sentences)}</article>'


def cards(count: int, sentences: int) -> str:
    return ''.join(card(f'CARD{n}', sentences) for n in range(count))


class OtherSubjectsTests(Case):

    def test_popular_posts_beside_the_post_stay_out(self):
        # Blogger 的实际形态:正文和「热门文章」是 `<main>` 里并排的两个 `widget`,热门文章的
        # 每一条各自包着 `<article>`、带近千字的摘要。文章比全部摘要加起来长还是短都一样。
        for sentences in (140, 60, 20):
            with self.subTest(sentences):
                self.assert_reads('<main>' + block('widget Blog', f'<article>{part("POST", sentences)}</article>')
                                  + block('widget PopularPosts', cards(8, 14)) + '</main>',
                                  kept=('POST',), left_out=('CARD1',))

    def test_a_heap_of_summaries_never_outweighs_the_article(self):
        # 十二条摘要凑在一个容器里是文章的好几倍长:比的是单独一篇,不是一个容器装了多少。
        self.assert_reads('<main>' + block('widget summaries', cards(12, 8))
                          + block('content-sidebar-wrap', f'<article>{part("REAL", 20)}</article>') + '</main>',
                          kept=('REAL',), left_out=('CARD1',))

    def test_replies_listed_under_their_own_article_stay_out(self):
        # 论坛的实际形态:回帖整个包在另一个 `<article>` 里,每一条回帖又各是一个 `<article>`。
        # 外面那个 `<article>` 自己名下一个字都没有,不许因为它装得多就当成主体。
        replies = ''.join(f'<li>{card(f"REPLY{n}", 9)}</li>' for n in range(9))
        self.assert_reads('<main>' + block('widget', block('message-sidebar-wrap', f'<article>{part("POST", 30)}</article>')
                                           + f'<div><article>{block("panel-pager-list", f"<ul>{replies}</ul>")}</article></div>')
                          + '</main>', kept=('POST',), left_out=('REPLY1',))

    def test_a_sidebar_next_to_the_article_inside_the_wrapper_stays_out(self):
        self.assert_reads(block('content-sidebar-wrap', f'<article>{part("REAL", 30)}</article>'
                                + block('sidebar', part('SIDE', 12))),
                          kept=('REAL',), left_out=('SIDE',))

    def test_a_small_block_outside_the_article_is_still_dropped_by_name(self):
        # 反过来钉一边:「多短都留」只对文章里面的成立。包着文章的那一层里、文章旁边的小侧栏照剔。
        self.assert_reads(block('content-sidebar-wrap', f'<article>{part("REAL", 30)}</article>'
                                + block('sidebar', part('SIDE', 3))) + block('page-footer', part('FOOT', 2)),
                          kept=('REAL',), left_out=('SIDE', 'FOOT'))

    def test_the_article_is_not_given_up_for_a_main_that_does_not_hold_it(self):
        # 文章跟着包它的那一层被第一遍剔了,剩下的字正好待在一个 `<main>` 里:看上去像是「页面
        # 把正文圈在了被剔的那块外面」,可被剔的就是页面圈出来的那篇文章。
        self.assert_reads(f'<main>{part("INTRO", 8)}</main>'
                          + block('widget', f'<article>{part("REAL", 30)}</article>'), kept=('REAL',))

    def test_a_summary_that_repeats_most_of_the_article_does_not_stand_in_for_it(self):
        # 文章上方一段摘要,复述了正文的前一大半;文章自己在布局名字的容器里、末尾多一句例外。
        # 摘要跟主体说的话大半相同 —— 这证明不了多出来的那一截可以不要;它藏着(带 `hidden`)
        # 还是露着也一样:藏着说的是显示方式,不是「这一份是整篇」。
        told = prose('REAL', 30)
        for mark, share in itertools.product(('', ' hidden=""'), (17, 28)):
            with self.subTest(mark=mark, share=share):
                self.assert_reads(f'<div class="lede"{mark}><p>{prose("REAL", share)}</p></div>'
                                  + block('overflow-hidden',
                                          f'<article><p>{told}</p><p>LASTWORD is here.</p></article>'),
                                  kept=('REAL', 'LASTWORD'))

    def test_junk_nested_in_a_small_block_does_not_make_it_a_body(self):
        # 不够当正文的小块,不因为里面还套着两个更小的就凑够了数:量的是剔完里面之后剩下的字。
        small = block('widget', part('SMALL', 5) + block('sidebar', part('JUNK1', 1)) + block('sidebar', part('JUNK2', 1)))
        self.assert_reads(block('content-sidebar-wrap', f'<div class="entry">{part("REAL", 40)}</div>' + small),
                          kept=('REAL',), left_out=('SMALL', 'JUNK1'))

    def test_a_wrapper_full_of_links_around_the_body_is_still_the_one(self):
        # 包着正文的那一层自己链接太多、得 0 分,连 `<article>` 也是 0 分,而圈外一个小部件有分:
        # 认主体看的是它名下不在链接上的字,不是打分。
        links = ''.join(f'<a href="/t/{n}">Topic number {n} in the long site directory</a> '
                        for n in range(160))
        self.assert_reads(block('widget-area', part('WIDGET', 7))
                          + '<article>' + block('widget-area-group', f'<div>{part("REAL", 30)}</div><p>{links}</p>')
                          + '</article>', kept=('REAL',), left_out=('WIDGET',))


class UntrustedSubjectTests(Case):
    """圈着的只是卡片:信了它,真正的正文就成了「跟主体不沾边的外围」。"""

    def test_a_post_shorter_than_each_card_beside_it_is_still_the_subject(self):
        # 每一张卡片都比文章长:卡片在自己那一格里只是八分之一,文章在它那一格里是全部。
        self.assert_reads('<main>' + block('widget Blog', f'<article>{part("POST", 8)}</article>')
                          + block('widget PopularPosts', cards(8, 14)) + '</main>',
                          kept=('POST',), left_out=('CARD1',))

    def test_a_body_nobody_marked_up_is_not_lost_to_a_lone_card(self):
        # 圈起来的只有一张卡片,正文在另一个布局容器里、没人圈:它里面没人认领的字比卡片多,
        # 不许凭那张卡片把它当外围剔掉。
        self.assert_reads(block('content-sidebar-wrap', f'<div class="entry">{part("REAL", 60)}</div>')
                          + block('widget featured', card('CARD', 12)), kept=('REAL',))

    def test_a_block_holding_exactly_as_much_as_the_card_is_kept_too(self):
        # 「不比主体少才留」的那条线:一样多也是分不出,留。
        self.assertEqual(len(prose('REAL', 12)), len(prose('CARD', 12)))                # 前提
        self.assert_reads(block('content-sidebar-wrap', f'<div class="entry">{part("REAL", 12)}</div>')
                          + block('widget featured', card('CARD', 12)), kept=('REAL', 'CARD'))

    def test_a_part_of_the_main_is_not_lost_to_a_card_inside_it(self):
        # 正文直接写在 `<main>` 里、后半截套着布局名字,`<main>` 里唯一圈起来的是一张卡片。第一遍
        # 读到的是 `<main>` 剩下的那一半 —— 被剔的那一块是从这个圈**里面**剔走的,得复核。
        self.assert_reads(f'<main>{part("LEAD", 30)}{card("CARD", 9)}'
                          + block('overflow-hidden', part('REST', 60)) + '</main>', kept=('LEAD', 'REST'))

    def test_half_a_body_beside_a_lone_card_is_not_passed_off_as_the_article(self):
        # 圈起来的只有侧栏里一张卡片,侧栏链接太多、拖得整页打不上分,打分选中的是没人圈的正文
        # 的前一半。卡片和那半篇哪一块都不能当成确认过的正文交出去:说「确认不了」。
        links = ''.join(f'<a href="/t/{n}">Trending story number {n} with a long headline</a> '
                        for n in range(120))
        page = (block('sidebar', links + card('CARD', 9))
                + f'<div class="one">{part("LEAD", 20)}</div><div class="two">{part("TAIL", 18)}</div>')
        self.assertEqual('', read(page))
        self.assertIn('看不出哪一段是正文', doubt(page))

    def test_a_teaser_too_short_to_be_an_article_vouches_for_nothing(self):
        # 侧栏里圈着的那张卡片不够当一篇正文:它不是主体,包着它的侧栏不因为它进来。
        self.assert_reads('<div class="page">' + f'<div class="post">{part("REAL", 40)}</div>'
                          + block('widget', f'{card("TEASER", 4)}{part("SIDE", 2)}') + '</div>',
                          kept=('REAL',), left_out=('TEASER', 'SIDE'))

    def test_scraps_with_layout_names_do_not_add_up_to_a_subject(self):
        # 一个 `<main>` 里只有一堆零碎的小块(议题页的元信息栏那一类),加起来够了数:它们凑不成
        # 主体,也就不会因为「在主体里面」被留下来当正文。
        scraps = ''.join(block(name, part(f'SCRAP{n}', 2))
                         for n, name in enumerate(('sidebar-section', 'header-meta', 'widget', 'page-footer')))
        self.assertEqual('', read(f'<main><h1>Issue 4521</h1>{scraps}</main>'))

    def test_a_body_the_first_pass_read_is_not_traded_for_cards(self):
        self.assert_reads(f'<div class="entry">{part("REAL", 30)}</div>' + block('widget', cards(8, 14)),
                          kept=('REAL',))


class SubjectIsWholeTests(Case):
    """选结果那一层:页面圈出了主体,结果就得含着它的整篇 —— 不然是空,或者「确认不了」。"""

    LINKS = ''.join(f'<li><a href="/n/{n}">Another headline number {n} from the newsroom today</a></li>'
                    for n in range(40))

    def dense(self, lists: str) -> str:
        """一篇不长的文章:导语、文末一句提醒,中间和后面跟着几串链接(延伸阅读、最新文章)。"""
        return (f'<article><h1>HEADLINE of the piece</h1><div class="standfirst">{part("LEAD", 7)}</div>'
                f'{lists}<div class="body">{part("BODY", 9)}</div>'
                f'<div class="correction"><p>CAVEAT: the figure in the third paragraph was revised.</p>'
                f'<ul>{self.LINKS[:self.LINKS.index("</li>", 400)]}</li></ul></div></article>')

    def test_a_link_heavy_article_keeps_every_part_that_is_not_a_link_list(self):
        # 主体自己链接太多、整个打不上分。只读打分最高的那一块的话,标题、导语、文末那句更正就
        # 悄悄没了;只有链接的容器不管是什么标签、叫不叫布局名字,都不是这篇文章的话。那句更正
        # 自己那一块里也带着几条链接:拿的只是那串链接,那句话所在的一块不许跟着没了。
        for lists in (f'<ul>{self.LINKS}</ul>', f'<div class="more">{self.LINKS}</div>',
                      f'<section><h2>Latest</h2><ol>{self.LINKS}</ol></section>',
                      block('related-sidebar-wrap', f'<ul>{self.LINKS}</ul>') + f'<ul>{self.LINKS}</ul>'):
            with self.subTest(lists[:40]):
                page = self.dense(lists)
                article = readable.BeautifulSoup(page, 'html.parser').article
                self.assertEqual(0, readable._score(article))                         # 前提
                self.assert_reads(page, kept=('HEADLINE', 'LEAD', 'BODY', 'CAVEAT'),
                                  left_out=('Another headline',))
                self.assertEqual('', doubt(page))

    def test_a_link_list_in_an_article_that_reads_fine_is_left_where_it_is(self):
        # 反过来钉一边:拿掉链接串只在主体整个打不上分时才做。读得出的文章里,文末的参考链接
        # 照旧是它的一部分。
        refs = ''.join(f'<li><a href="/r/{n}">Reference entry {n} cited above</a></li>' for n in range(8))
        self.assert_reads(f'<article>{part("ESSAY", 30)}<ul>{refs}</ul></article>',
                          kept=('ESSAY', 'Reference entry 7'))

    def test_an_article_that_is_only_link_lists_is_not_a_body(self):
        # 反过来钉一边:目录页(一个 `<article>` 里全是标题链接,每条带个日期和栏目名)照旧读不出来。
        # 拿掉只有链接的容器得先有一块读得出的正文作证 —— 第二种写法里日期和标题各在各的格子里,
        # 先拿掉标题那一格的话,剩下的日期和栏目名凑够了数,就成了一篇「正文」。
        rows = ''.join(f'<li><a href="/n/{n}">Another headline number {n} from the newsroom today</a>'
                       f' <span>Nov {n % 28 + 1}</span></li>' for n in range(60))
        cells = ''.join(f'<div class="row"><div class="when">Nov {n % 28 + 1}, 2026 · Announcements</div>'
                        f'<div class="what"><a href="/n/{n}">Another headline number {n} from the newsroom'
                        f' today</a></div></div>' for n in range(60))
        for name, listing in (('一行一条', f'<ul>{rows}</ul>'), ('日期和标题分格', cells)):
            with self.subTest(name):
                page = f'<article><h1>Newsroom</h1>{listing}</article>'
                self.assertGreaterEqual(readable._prose(readable.BeautifulSoup(page, 'html.parser').article),
                                        readable.MIN_CHARS)                           # 前提:它算主体
                self.assertEqual(('', ''), (read(page), doubt(page)))

    def test_a_piece_of_a_link_heavy_article_is_read_only_when_nothing_else_is_left_out(self):
        # 链接不在容器里、拿不掉(一段里一百多条内联链接),主体整个还是链接堆,整个交出去就是把
        # 目录当正文。打分选中的是它里面那块正文:外面只剩链接和分隔符时,读它没有少东西;外面
        # 还有一句话时,少没少说不清 —— 说「确认不了」。
        links = ' · '.join(f'<a href="/t/{n}">Topic number {n} in the long site directory</a>'
                           for n in range(160))
        body = f'<div class="text">{part("REAL", 30)}</div><p>{links}</p>'
        self.assert_reads(f'<article>{body}</article>', kept=('REAL',), left_out=('Topic number',))
        self.assertEqual('', doubt(f'<article>{body}</article>'))
        page = f'<article>{body}<p>CAVEAT: one figure above was revised.</p></article>'
        self.assertEqual('', read(page))
        self.assertIn('看不出哪一段是正文', doubt(page))

    def test_a_short_article_inside_the_main_does_not_shed_the_rest_of_the_main(self):
        # `<main>` 是主体(里面那个 `<article>` 自己名下的字不够一篇,不可信),而打分是那个
        # `<article>` 更高:选中的只是主体的一截,交主体整个 —— 圈外那句更正是这一页的话。
        # 主体自己读得出,它里面的出处链接不管是一段还是一个列表都照旧留着(拿掉只有链接的容器
        # 是给链接太多、整个打不上分的主体准备的)。
        sources = [f'<a href="/s/{n}">Source {n} for the claim</a>' for n in range(9)]
        for name, links in (('一段', f'<p>{" ".join(sources)}</p>'),
                            ('一个列表', '<ul>' + ''.join(f'<li>{link}</li>' for link in sources) + '</ul>')):
            with self.subTest(name):
                page = (f'<main><div>CORRECTION: an earlier version misnamed it.</div>'
                        f'<article><p>{prose("POST", 6)[:380]}</p>{links}</article></main>')
                soup = readable.BeautifulSoup(page, 'html.parser')
                self.assertLess(readable._own(soup.article), readable.MIN_CHARS)      # 前提
                self.assertGreater(readable._score(soup.article), readable._score(soup.main))
                self.assertGreater(readable._score(soup.main), 0)
                self.assert_reads(page, kept=('CORRECTION', 'POST', 'Source 8 for the claim'))

    def test_the_block_beside_the_article_is_never_read_in_its_place(self):
        # 一篇不长的文章,旁边一块没人圈的字(站点简介、讨论)比它长得多、分数也高得多。读到的
        # 可以是连着那一块的整页,可以是「确认不了」,**不许是那一块自己**。
        seen = set()
        for essay, paragraphs, each, outer in itertools.product(
                (6, 12), (1, 6, 30), (2, 8), ('{}', '<main>{}</main>', '<div class="page">{}</div>')):
            with self.subTest(essay=essay, paragraphs=paragraphs, each=each, outer=outer):
                blurb = ''.join(part(f'BLURB{n}', each) for n in range(paragraphs))
                page = outer.format(f'<article>{part("ESSAY", essay)}</article><div class="about">{blurb}</div>')
                text, unsure = read(page), doubt(page)
                self.assertTrue('ESSAY' in text or not text, f'读到 {len(text)} 字,里面没有文章')
                self.assertEqual(bool(unsure), not text)
                if unsure:                         # 说的得是这一种:读到的是另一块,不是「少了一截」
                    self.assertIn('不是同一块', unsure)
                seen.add(bool(unsure))
        self.assertEqual({True, False}, seen)          # 两种结局都真的走到过,不然上面什么都没验


class DoubtTests(Case):
    """「确认不了」不是「读不出来」:它要一路走到准入那一层,变成挂起,不许变成成功。"""

    SCRAPS = ''.join(block(name, part(f'SCRAP{n}', 2))
                     for n, name in enumerate(('sidebar-section', 'header-meta', 'widget', 'page-footer')))

    def test_text_beside_a_main_of_scraps_is_not_confirmed(self):
        # `<main>` 里只有一堆带布局名字的小块:分不出那是切碎了的正文还是页面零件。旁边读到了
        # 一段够长的字,也不许当成确认过的正文。
        page = f'<main><h1>Issue 4521</h1>{self.SCRAPS}</main><div class="about">{part("BLURB", 12)}</div>'
        self.assertEqual('', read(page))
        self.assertIn('看不出哪一段是正文', doubt(page))

    def test_a_main_with_a_body_of_its_own_is_confirmed_as_before(self):
        # 反过来钉一边:`<main>` 名下除了小块还有一篇够长的正文,它就是主体,小块跟着读进来。
        page = f'<main><h1>Issue 4521</h1>{part("BODY", 12)}{self.SCRAPS}</main>'
        self.assert_reads(page, kept=('BODY', 'SCRAP0', 'SCRAP2'))
        self.assertEqual('', doubt(page))
        # 小块套小块时里面那个只扣一次:扣两次的话,这篇刚够一篇的正文就「不够」了。
        nested = block('widget', part('OUTER', 5) + block('sidebar', part('INNER', 4)))
        page = f'<main>{part("BODY", 6)}{nested}</main>'
        self.assertLess(len(prose('BODY', 6)) - len(prose('INNER', 4)), readable.MIN_CHARS)   # 前提
        self.assert_reads(page, kept=('BODY', 'OUTER', 'INNER'))
        self.assertEqual('', doubt(page))

    def test_admission_holds_what_the_extractor_could_not_confirm(self):
        # 两条写库链路共用的那一道(`grab_page.admit`):确认不了 = 证据不足,正文是空的。
        page = (f'<html><body><main><h1>Issue 4521</h1>{self.SCRAPS}</main>'
                f'<div class="about">{part("BLURB", 12)}</div></body></html>')
        seen = grab_page.admit('https://example.org/issues/4521', page)
        self.assertEqual(('', ''), (seen.body, seen.gate))
        self.assertIn('看不出哪一段是正文', seen.unsure)
        # 对方这次明说拦了:关卡说得出下一步,听它的,两句不同时给。
        gated = grab_page.admit('https://example.org/issues/4521', page, headers={'cf-mitigated': 'challenge'})
        self.assertTrue(gated.gate)
        self.assertEqual(('', ''), (gated.body, gated.unsure))
        # 反过来:同一段字待在没有疑问的页面上,照常放行。
        fine = grab_page.admit('https://example.org/about',
                               f'<html><body><div class="about">{part("BLURB", 12)}</div></body></html>')
        self.assertIn('BLURB', fine.body)
        self.assertEqual('', fine.unsure)


class NothingStatedTests(Case):

    def test_parallel_blocks_are_all_kept_when_nothing_tells_them_apart(self):
        for name, count in itertools.product(LAYOUT, (2, 3, 5)):
            with self.subTest(name=name, count=count):
                tags = [f'PIECE{n}' for n in range(count)]
                body = '<h1>The essay</h1>' + ''.join(
                    block(name, part(tag, 9 + 7 * n)) for n, tag in enumerate(tags))
                self.assert_reads(body, kept=tags)
                self.assert_reads(f'<div class="post">{body}</div>', kept=tags)

    def test_a_part_cut_out_of_the_article_that_was_read_is_looked_for_again(self):
        # 列表页:四篇里最长的那篇也比不过另外三篇加起来,没有主体;页面上链接太多,整页打不上
        # 分。第一遍读到的是最长那篇剩下的前一半 —— 后一半是从它**里面**剔走的,读到的那一块
        # 待在 `<article>` 里也得再读一遍。
        links = ''.join(f'<a href="/t/{n}">Trending story number {n} with a long headline</a> '
                        for n in range(160))
        page = (links + f'<article>{part("LEAD", 20)}{block("overflow-hidden", part("REST", 26))}</article>'
                + ''.join(card(f'CARD{n}', 16) for n in range(3)))
        first = readable._extract(f'<html><body>{page}</body></html>', lenient=False)
        self.assertTrue(first.wrapped and 'LEAD' in first.text and 'REST' not in first.text
                        and 'CARD' not in first.text)                                 # 前提
        self.assert_reads(page, kept=('LEAD', 'REST'), left_out=('CARD0',))

    def test_what_the_second_pass_read_elsewhere_does_not_replace_the_first(self):
        # 第二遍的结果只在它出自(或含着)被放行的那一层时才用。这里被放行的侧栏链接太多,拖得
        # 包着正文的那一层打不上分,第二遍选中的是旁边另一小段 —— 全是第一遍没读到的字,可它
        # 不是「放回来之后读到的」,不许拿它换掉正文。
        links = ''.join(f'<a href="/t/{n}">Trending story number {n} with a long headline</a> '
                        for n in range(300))
        page = (f'<div class="wrap">{part("LEAD", 100)}{block("sidebar", links + part("SIDE", 9))}</div>'
                f'<div class="two">{prose("TAIL", 6)}</div>')
        first = readable._extract(f'<html><body>{page}</body></html>', lenient=False)
        again = readable._extract(f'<html><body>{page}</body></html>', lenient=True)
        self.assertTrue(first.wrapped and 'LEAD' in first.text and 'TAIL' not in first.text)   # 前提
        self.assertTrue(again.text and not again.wrapped and 'LEAD' not in again.text)         # 前提
        self.assert_reads(page, kept=('LEAD',), left_out=('TAIL', 'SIDE'))

    def test_a_sidebar_beside_a_body_the_first_pass_read_stays_out(self):
        # 反过来钉一边:第一遍读出了正文、页面又什么都没圈时,多出来的那一块分不出是正文的一段
        # 还是侧栏 —— 第一遍的结论不动,侧栏不因为第二遍放宽就进来。
        for name in ('sidebar', 'widget-area', 'page-footer'):
            with self.subTest(name):
                self.assert_reads(f'<div class="post">{part("BODY", 40)}</div>' + block(name, part('SIDE', 12)),
                                  kept=('BODY',), left_out=('SIDE',))


class BudgetTests(unittest.TestCase):
    """嵌套层数和每一层的活都有上限:一页几千层的包装不许把一轮同步拖住,也不许变成异常。"""

    @staticmethod
    def nested(name: str, depth: int) -> str:
        return (f'<html><body>{f"<div class={chr(34)}{name}{chr(34)}>" * depth}'
                f'{part("DEEP", 30)}{"</div>" * depth}</body></html>')

    def test_a_page_nested_past_the_limit_is_declined_not_crashed_on(self):
        for name, depth in itertools.product(('overflow-hidden', 'box'),
                                             (readable.MAX_DEPTH + 1, 1200)):
            with self.subTest(name=name, depth=depth):
                self.assertEqual(('', ''), readable.extract_or_reason(self.nested(name, depth)))

    def test_a_deep_but_real_page_is_still_read(self):
        # 真实页面在 70 层以内。
        for name in ('overflow-hidden', 'box'):
            with self.subTest(name):
                self.assertIn('DEEP', readable.extract(self.nested(name, 120)))

    def test_the_work_per_layer_does_not_grow_with_the_layers(self):
        # 不量时间(机器一忙就随机红),数活:每多一层布局容器,只多打固定几次分。逐层把里面
        # 所有候选重新打一遍分的话,这个数是层数的平方。
        def scored(depth: int) -> int:
            with mock.patch.object(readable, '_score', wraps=readable._score) as score:
                self.assertIn('DEEP', readable.extract(self.nested('overflow-hidden', depth)))
            return score.call_count

        few, many = scored(40), scored(160)
        self.assertLess(many, 6 * few)


if __name__ == '__main__':
    unittest.main()
