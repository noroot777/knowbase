"""页面圈出来的那一篇里,不在链接上的每一句话都算数。

被测的是 `readable.read` / `extract` 在主体里面按内容拿掉东西的那几步(`_strip` 里的小块、
`_thin`)和最后那一道验(`_said` / `_missing`)。要守住的一件事:**「这一块链接占了大半」推不出
「夹在里面的那句话是噪声」。主体里一句不在链接上的话,要么在读到的正文里,要么这一页不交正文
(读不出来,或者「确认不了」)—— 不许交一份少了它的。**

按一整类钉,不按页面钉:
- `MixedBlockTests`:同一篇文章,文末一块里一句提醒混着一串链接。这一块是什么标签、叫不叫布局
  名字、提醒在链接前面后面还是另起一段、链接是一条还是九十条、正文长短、正文有没有自己的容器,
  全部组合起来,结果只有上面那两种。两种结局都得真的走到过。
- `LedgerTests`:最后那一道验不靠前面几步自觉 —— 把「只有链接」的判断整个换成「是」,前面几步
  就会拿掉有话的块,而结果得是「确认不了」,不是一份残文。

链接串本身照旧可以拿掉(那不是话),钉在 `tests/test_readable_scope.py` 的 `SubjectIsWholeTests`。
"""
import itertools
import unittest
from unittest import mock

from kb.feeds import grab_page, readable
from tests.test_readable_scope import block, doubt, part, read

WARNING = 'CRITICAL_WARNING: never run this while a migration is active.'


def links(count: int) -> list[str]:
    return [f'<a href="/ref/{n}">Reference link number {n} with a long title</a>' for n in range(count)]


# 那句提醒和那串链接在一块里怎么摆。
SHAPES = {
    '同一段,话在前': lambda refs: f'<p>{WARNING} {" ".join(refs)}</p>',
    '同一段,话在后': lambda refs: f'<p>{" ".join(refs)} {WARNING}</p>',
    '同一段,话在中间': lambda refs: f'<p>{" ".join(refs[:1])} {WARNING} {" ".join(refs[1:])}</p>',
    '不分段': lambda refs: f'{WARNING} {" ".join(refs)}',
    '话一段,链接一段': lambda refs: f'<p>{WARNING}</p><p>{" ".join(refs)}</p>',
    '话一段,链接一个列表': lambda refs: f'<p>{WARNING}</p><ul>{"".join(f"<li>{ref}</li>" for ref in refs)}</ul>',
    '话是列表里的一条': lambda refs: f'<ul><li>{WARNING}</li>{"".join(f"<li>{ref}</li>" for ref in refs)}</ul>',
    '话在更里面一层': lambda refs: f'<div><span>{WARNING}</span></div><div>{" ".join(refs)}</div>',
    '话和链接都在里面一层': lambda refs: f'<div><div>{WARNING} {" ".join(refs)}</div></div>',
}
# 这一块自己:什么标签、叫什么。后四个是布局类的名字(按名字算外围)。
BOXES = ('{}', '<section>{}</section>', '<div>{}</div>', '<footer>{}</footer>',
         '<section class="references">{}</section>', '<div class="widget">{}</div>',
         '<div class="entry-footer">{}</div>', '<section class="share-toolbar">{}</section>',
         '<div class="page-sidebar-wrap">{}</div>')
# 正文:够长的、刚够一篇的;直接写在 `<article>` 底下的、有自己容器的。
LEADS = {
    '长,无容器': part('LEAD', 24),
    '短,无容器': part('LEAD', 7),
    '长,有容器': f'<div class="text">{part("LEAD", 24)}</div>',
    '短,有容器': f'<div class="text">{part("LEAD", 7)}</div>',
}


def page(lead: str, box: str, shape, count: int) -> str:
    return f'<article><h1>HEADLINE of the piece</h1>{lead}{box.format(shape(links(count)))}</article>'


class MixedBlockTests(unittest.TestCase):

    def test_a_sentence_among_links_is_read_or_nothing_is(self):
        seen = set()
        for (lead, body), box, (shape, make), count in itertools.product(
                LEADS.items(), BOXES, SHAPES.items(), (1, 10, 90)):
            with self.subTest(lead=lead, box=box, shape=shape, count=count):
                html = page(body, box, make, count)
                text, unsure = read(html), doubt(html)
                self.assertTrue(not text or (WARNING in text and 'LEAD' in text and 'HEADLINE' in text),
                                f'读到 {len(text)} 字,少了一截')
                self.assertFalse(text and unsure)
                seen.add('读到' if text else '确认不了' if unsure else '读不出来')
                if count == 1:
                    # 反过来钉一边:只带一条链接的那一块不是链接堆,文章照常读出来。
                    self.assertIn(WARNING, text)
        self.assertEqual({'读到', '确认不了', '读不出来'}, seen)       # 三种结局都真的走到过

    def test_the_reported_page_is_not_admitted_without_its_warning(self):
        # 复现到的那一张,落在两条写库链路共用的那一道上(`grab_page.admit`):一千六百多字的正文
        # 后面一节,一句提醒带着九十条参考链接。
        for lead in LEADS.values():
            for count in (1, 90):
                with self.subTest(lead=lead[:24], count=count):
                    html = f'<html><body>{page(lead, "<section>{}</section>", SHAPES["同一段,话在前"], count)}</body></html>'
                    seen = grab_page.admit('https://example.org/post', html)
                    self.assertTrue(not seen.body or WARNING in seen.body)
                    self.assertEqual(count == 1, bool(seen.body))

    def test_what_is_only_links_may_still_go(self):
        # 反过来钉一边:话和链接各在各的容器里时,链接那一串照旧拿得掉,话留着 —— 上面那条不是
        # 靠「链接多的文章一律不读」过的。
        html = page(LEADS['短,有容器'], '<section>{}</section>', SHAPES['话一段,链接一个列表'], 90)
        text = read(html)
        self.assertIn(WARNING, text)
        self.assertNotIn('Reference link number', text)
        self.assertEqual('', doubt(html))


class LedgerTests(unittest.TestCase):
    """最后那一道验(`_missing`)自己站得住:前面哪一步拿多了,结果都是「确认不了」。"""

    PAGES = {
        '文章里的小块': ('SAID', '<article>' + part('ESSAY', 30) + block('widget', part('SAID', 2)) + '</article>'),
        '链接太多的文章': ('CRITICAL_WARNING', page(LEADS['短,有容器'], '<section>{}</section>',
                                             SHAPES['话一段,链接一个列表'], 90)),
    }

    def test_a_step_that_takes_too_much_ends_in_doubt_not_in_a_shorter_article(self):
        real = readable._links_only
        for name, (mark, html) in self.PAGES.items():
            with self.subTest(name):
                self.assertIn(mark, read(html))                                       # 前提:平时读得到
                # 把有那句话的块也当成「只有链接」:两处拿东西的步骤都会把它拿掉。
                with mock.patch.object(readable, '_links_only',
                                       lambda node, spoken: mark in node.get_text() or real(node, spoken)):
                    self.assertEqual('', read(html))
                    self.assertIn('只读到了一部分', doubt(html))

    def test_only_words_off_the_links_are_on_the_ledger(self):
        # 单子上记的是不在链接上的、带字的文本:链接里的字、光是分隔符的、注释都不算 —— 算上的话,
        # 拿掉一串链接也成了「少了一截」。
        soup = readable.BeautifulSoup(
            '<article><p>Spoken once.</p><a href="/x">Linked <b>words</b></a> · — | '
            '<!-- a comment --><ul><li><a href="/y">More</a></li><li>第二句。</li></ul></article>', 'html.parser')
        self.assertEqual(['Spoken once.', '第二句。'], [str(text) for text in readable._said(soup.article)])


if __name__ == '__main__':
    unittest.main()
