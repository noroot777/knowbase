"""流式渲染(React)的页面:后到的内容照页面自己写明的指令放回占位上(`readable_stream.settle`)。

要守住的一件事:**同一段内容在 HTML 里有两份(占位期间露着的替身、藏着的后到内容)时,读到的
是浏览器里显示的那一份 —— 依据是页面自己的替换指令,不是比哪一份更像正文。** 「藏着」只说了
显示方式,「两份大半相同」证明不了多出来的那一截可以不要:摘要可以藏着,替身可以露着。

两边都钉:认得出的照做(替身拿掉、内容放到占位上、先后次序不变);认不出的(没有指令、两头的
形状不对、收尾的注释配不上)一个字都不丢。标记是照真实页面抄的:`<!--$?-->` 开一段、
`<template id="B:n">` 占位、`<!--/$-->` 收尾、`<div hidden id="S:n">` 装后到的内容、内联脚本里
一句 `$RC("B:n","S:n")`;骨架夹具 `streamed_hidden_article.html` 是一张真实页面缩出来的。
"""
import unittest
from pathlib import Path
from unittest import mock

from bs4 import BeautifulSoup

from kb.feeds import readable, readable_stream

FIXTURES = Path(__file__).parent / 'fixtures' / 'readable'


def streamed(late: str, stand_in: str, before: str = '', after: str = '', *,
             ids: tuple = ('B:0', 'S:0'), close: str = '<!--/$-->', more: str = '', calls: str = '') -> str:
    """一张流式渲染的页面:`stand_in` 是占位期间露着的替身,`late` 是后到的内容。"""
    spot, held = ids
    calls = calls or f'$RC("{spot}","{held}")'
    return (f'<html><body><div id="root">{before}<!--$?--><template id="{spot}"></template>'
            f'{stand_in}{close}{after}</div><div hidden id="{held}">{late}</div>{more}'
            f'<script>$RC=function(b,c,e){{c=document.getElementById(c)}};{calls}</script></body></html>')


def shown(html: str) -> str:
    """照指令换完之后,页面上的字(脚本不算)。"""
    soup = BeautifulSoup(html, 'html.parser')
    readable_stream.settle(soup, html)
    for script in soup('script'):
        script.decompose()
    return ' '.join(soup.get_text(' ', strip=True).split())


def sentences(tag: str, count: int) -> str:
    return ''.join(f'<p>{tag} sentence number {n} says one plain thing about the subject at hand.</p>'
                   for n in range(count))


class SettleTests(unittest.TestCase):

    def test_the_late_content_takes_the_place_of_the_stand_in(self):
        html = streamed('<p>LATE one</p><p>LATE two</p>', '<div><p>SKELETON</p></div>',
                        '<p>BEFORE</p>', '<p>AFTER</p>')
        self.assertEqual('BEFORE LATE one LATE two AFTER', shown(html))
        soup = BeautifulSoup(html, 'html.parser')
        readable_stream.settle(soup, html)
        self.assertEqual([], soup.find_all('template'))
        self.assertEqual([], soup.find_all(hidden=True))         # 装内容的那个壳也不留

    def test_the_stand_in_ends_at_its_own_closing_mark(self):
        # 替身里面还有别的段(各有自己的一对注释):数到配对的那一个为止,不早不晚。
        for opener in ('<!--$-->', '<!--$?-->', '<!--$!-->'):
            with self.subTest(opener):
                stand_in = f'{opener}<p>SKELETON1</p><!--/$--><p>SKELETON2</p>'
                self.assertEqual('BEFORE LATE AFTER',
                                 shown(streamed('<p>LATE</p>', stand_in, '<p>BEFORE</p>', '<p>AFTER</p>')))

    def test_a_stand_in_with_no_closing_mark_is_left_where_it_is(self):
        # 收尾的注释配不上(页面被截断、注释被中间层剥掉):替身到哪为止说不清,那就一个都不拿
        # —— 留着重复,不冒把后面的正文当替身删掉的险。内容照样放上去。
        html = streamed('<p>LATE</p>', '<p>SKELETON</p>', '<p>BEFORE</p>', '<p>AFTER</p>', close='')
        self.assertEqual('BEFORE LATE SKELETON AFTER', shown(html))

    def test_a_segment_goes_into_its_own_slot(self):
        # 后到的内容自己还分段:`$RS("S:1","P:1")` 把 `S:1` 放到 `P:1` 上。两句指令谁先谁后都一样。
        late = '<p>ONE</p><template id="P:1"></template><p>THREE</p>'
        more = '<div hidden id="S:1"><p>TWO</p></div>'
        for calls in ('$RS("S:1","P:1");$RC("B:0","S:0")', '$RC("B:0","S:0");$RS("S:1","P:1")'):
            with self.subTest(calls):
                html = streamed(late, '<p>SKELETON</p>', '<p>BEFORE</p>', '<p>AFTER</p>',
                                more=more, calls=calls)
                self.assertEqual('BEFORE ONE TWO THREE AFTER', shown(html))

    def test_the_ids_may_carry_a_prefix_and_are_hexadecimal(self):
        for ids in (('B:1f', 'S:1f'), ('app-B:0', 'app-S:0'), (':r0:B:a', ':r0:S:a')):
            with self.subTest(ids):
                self.assertEqual('BEFORE LATE AFTER',
                                 shown(streamed('<p>LATE</p>', '<p>SKELETON</p>', '<p>BEFORE</p>',
                                                '<p>AFTER</p>', ids=ids)))

    def test_what_is_not_this_shape_is_not_touched(self):
        # 反过来钉一边。指令点到的两头得是这套写法自己的形状(内容藏在带 `hidden` 的壳里、占位是
        # `<template>`);别的东西碰巧叫了这个 id,不许照着搬。
        late, stand_in = '<p>LATE</p>', '<p>SKELETON</p>'
        pages = {
            '没有指令': streamed(late, stand_in).replace('$RC("B:0","S:0")', ''),
            '指令点的 id 页面上没有': streamed(late, stand_in, calls='$RC("B:7","S:7")'),
            '内容没藏着': streamed(late, stand_in).replace('<div hidden id="S:0">', '<div id="S:0">'),
            '占位不是 template': streamed(late, stand_in).replace(
                '<template id="B:0"></template>', '<div id="B:0"></div>'),
            '不是流式渲染的页面': f'<html><body><div hidden="">{late}</div><p>$RC is a price</p></body></html>',
        }
        for name, html in pages.items():
            with self.subTest(name):
                soup = BeautifulSoup(html, 'html.parser')
                before = str(soup)
                readable_stream.settle(soup, html)
                self.assertEqual(before, str(soup))


def unsettled(html: str) -> str:
    """同一页不做替换时读到的(对照用:证明下面那几页离了替换真的会读错)。"""
    with mock.patch.object(readable, 'settle', lambda soup, html: None):
        return readable.extract(html)


class ReadTests(unittest.TestCase):
    """落到提取结果上:读到的是换完之后的那一页。"""

    def test_a_post_and_its_stand_in_are_read_once(self):
        # 单条帖子页的实际形态:替身里是帖子自己加一排骨架,后到的是帖子连同底下的回帖。
        post = f'<article>{sentences("POST", 12)}</article>'
        html = streamed(f'<div>{post}<article>{sentences("REPLY", 3)}</article></div>',
                        f'<div>{post}<p>Loading the rest of the conversation</p></div>',
                        '<h2 class="sr-only">Conversation</h2>')
        text = readable.extract(html)
        self.assertEqual(1, text.count('POST sentence number 7 '))
        self.assertNotIn('Loading the rest', text)
        self.assertNotEqual(text, unsettled(html))                                    # 对照

    def test_a_stand_in_that_holds_only_part_of_the_article_does_not_stand_in_for_it(self):
        # 替身里只有文章的前一大半,后到的才是整篇、末尾多一句例外。露着的那份跟整篇大半相同,
        # 字数也够一篇 —— 照指令换,读到的是整篇。
        late = f'<article>{sentences("ESSAY", 30)}<p>EXCEPTION: never on a Friday.</p></article>'
        html = streamed(late, f'<article>{sentences("ESSAY", 24)}</article>')
        text = readable.extract(html)
        self.assertIn('EXCEPTION', text)
        self.assertEqual(1, text.count('ESSAY sentence number 7 '))
        self.assertNotEqual(text, unsettled(html))                                    # 对照

    def test_a_hidden_summary_nobody_swaps_in_is_not_the_whole_article(self):
        # 反过来钉一边:藏着一段摘要、没有任何指令说它换掉谁,文章自己在 `<article>` 里、末尾多
        # 一句例外。摘要藏着、跟文章大半相同,都不是「它就是整篇」的依据 —— 文章整篇读出来。
        summary = f'<div hidden="" id="S:0">{sentences("ESSAY", 24)}</div>'
        article = f'<article>{sentences("ESSAY", 30)}<p>EXCEPTION: never on a Friday.</p></article>'
        for html in (f'<html><body>{summary}<div class="layout-sidebar">{article}</div></body></html>',
                     f'<html><body><div class="layout-sidebar">{article}</div>{summary}</body></html>'):
            with self.subTest(html[12:40]):
                text = readable.extract(html)
                self.assertIn('EXCEPTION', text)
                self.assertIn('ESSAY sentence number 29', text)

    def test_the_real_page_is_recognised(self):
        # 真实页面的骨架:指令、占位、注释的写法都是原样。换之前树上有两份够当正文的
        # `<article>`(替身里一份、藏着一份),换之后只剩一份,占位和装内容的壳都没了。
        html = (FIXTURES / 'streamed_hidden_article.html').read_text(encoding='utf-8')

        def bodies(soup) -> int:
            return sum(len(node.get_text(' ', strip=True)) >= readable.MIN_CHARS
                       for node in soup.find_all('article'))

        soup = BeautifulSoup(html, 'html.parser')
        self.assertEqual((2, 1, 1), (bodies(soup), len(soup.find_all('template')),
                                     len(soup.find_all(hidden=True, id='S:0'))))     # 前提
        readable_stream.settle(soup, html)
        self.assertEqual((1, 0, 0), (bodies(soup), len(soup.find_all('template')),
                                     len(soup.find_all(hidden=True, id='S:0'))))


if __name__ == '__main__':
    unittest.main()
