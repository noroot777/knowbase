"""第二遍放行谁:看的是它跟页面明说的那篇文章的关系,不是布局容器之间谁大谁小。

被测的是 `readable.extract`(`_admit` / `_subject` 和两遍结果怎么取舍)。要守住的一件事:
**页面圈出来的那篇文章,不许因为版式把它排成了几块、给其中几块起了布局类的名字,就悄悄
少掉一截。** 少一截比读不出来更坏 —— 读不出来会留着原来那份壳,少一截是一份看起来成功的
残文。

按「一整类」钉,不按页面钉:
- `EveryPartOfOneArticleTests`:一篇文章切成几段,任意几段套上布局名字的容器(并排、嵌套、
  名字随便换),读出来的都得是全部几段。提取器只要有一处在布局容器之间二选一,这里就红。
- `NamingChangesNothingTests`:同一件事换个问法 —— 文章里的一块叫不叫布局名字,读到的是同一份。
  文章旁边没人圈的字多长多短、第一遍先读到了什么,都不许让这一块没人认领。
- `OtherSubjectsTests`:反过来钉 —— 文章旁边的「热门文章」、回帖、侧栏不因此进来;几块摘要
  凑在一起再长,也顶不掉单独一篇文章。
- `UntrustedSubjectTests`:页面上圈着的只是卡片时,不许拿卡片当主体把真正的正文剔掉。
- `NothingStatedTests`:页面什么都没圈时,没有依据在几块之间取舍,那就一块都不丢。

文字是现造的、每一句都不一样(`prose`):两遍结果是按「有多少是新的字」比的,重复同一句话
在那道判据里不算数。
"""
import hashlib
import itertools
import unittest
from unittest import mock

from kb.feeds import readable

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


class Case(unittest.TestCase):

    def assert_reads(self, body: str, kept=(), left_out=()):
        text = read(body)
        self.assertEqual((list(kept), []),
                         ([tag for tag in kept if tag in text], [tag for tag in left_out if tag in text]),
                         f'读到 {len(text)} 字')


# 一篇文章的四段:长短不一,每一段单拿出来都够当一篇正文(够不上的小块按名字剔,那是剔噪本身)。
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

    def test_what_disowns_itself_stays_out_even_inside_the_article(self):
        # 反过来钉一边:评论、相关阅读、订阅框待在 `<article>` 里面也不是这篇文章;不够一段
        # 正文的小块(分享条那一类)照旧按名字剔。
        for name, sentences in (('post-comments', 40), ('related-posts', 40),
                                ('newsletter-signup', 40), ('share-toolbar', 4)):
            with self.subTest(name):
                self.assert_reads('<article>' + part('ESSAY', 30) + block('overflow-hidden', part('BOXED', 10))
                                  + block(name, part('OTHER', sentences)) + '</article>',
                                  kept=('ESSAY', 'BOXED'), left_out=('OTHER',))


class NamingChangesNothingTests(Case):
    """第一遍读出了字的那一半:文章被剔走几块之后,剩下的连同圈外的字照样够一篇,提取不会为空。"""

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

    def test_a_teaser_too_short_to_be_an_article_vouches_for_nothing(self):
        # 侧栏里圈着的那张卡片不够当一篇正文:它不是主体,包着它的侧栏不因为它进来。
        self.assert_reads('<div class="page">' + f'<div class="post">{part("REAL", 40)}</div>'
                          + block('widget', f'{card("TEASER", 4)}{part("SIDE", 2)}') + '</div>',
                          kept=('REAL',), left_out=('TEASER', 'SIDE'))

    def test_a_body_the_first_pass_read_is_not_traded_for_cards(self):
        self.assert_reads(f'<div class="entry">{part("REAL", 30)}</div>' + block('widget', cards(8, 14)),
                          kept=('REAL',))


class NothingStatedTests(Case):

    def test_parallel_blocks_are_all_kept_when_nothing_tells_them_apart(self):
        for name, count in itertools.product(LAYOUT, (2, 3, 5)):
            with self.subTest(name=name, count=count):
                tags = [f'PIECE{n}' for n in range(count)]
                body = '<h1>The essay</h1>' + ''.join(
                    block(name, part(tag, 9 + 7 * n)) for n, tag in enumerate(tags))
                self.assert_reads(body, kept=tags)
                self.assert_reads(f'<div class="post">{body}</div>', kept=tags)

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
