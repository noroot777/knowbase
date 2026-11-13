"""分段加载(React 流式渲染)的页面:有一段内容还悬着时,读到的字不算确认过的正文。

被测的是 `readable_stream.pending` 和它在 `readable.read` / `grab_page.admit` 上的后果。要守住的
一件事:**树上既有占位、又有等着换上去的内容时,同一个位置有两份,显示哪一份要浏览器跑过脚本
才知道 —— 这里不猜,也不看脚本怎么写。** 猜错的后果是原网页明明显示着的一段被换掉、换成的
那一段当正文落库,没有任何提示;说「确认不了」的后果只是这一条挂起,等人从浏览器里补。

按一整类钉:
- `NeverGuessedTests`:同一张页面(一句警告是占位期间露着的替身,藏着的是另一段),后面跟什么
  脚本都一样 —— 真会换的、带错误参数不换的、运行时被改写成空函数的、指令只印在注释和字符串里
  的、什么脚本都没有的。结果只有一种:不交正文,说「确认不了」。脚本的写法不参与判断,所以
  往这张表里加多少种写法都不该有第二种结局。
- `ShapeTests`:认的是这套协议自己的形状(占位和内容的 `id`),两样都在才算。反过来钉:只有
  藏着的内容、只有占位、编号不是这套写法、字样只出现在注释和代码示例里的,照普通页面读。

骨架夹具 `streamed_hidden_article.html` 是一张真实页面缩出来的。
"""
import unittest
from pathlib import Path

from bs4 import BeautifulSoup

from kb.feeds import grab_page, readable, readable_stream

FIXTURES = Path(__file__).parent / 'fixtures' / 'readable'

# 页面自带的那段运行时(逐字抄的):第三个实参非空时不换,把后到的内容扔掉、留着替身。
RC = ('$RC=function(b,c,e){c=document.getElementById(c);c.parentNode.removeChild(c);var a=document.'
      'getElementById(b);if(a){b=a.previousSibling;if(e)b.data="$!",a.setAttribute("data-dgst",e);else{'
      'e=b.parentNode;a=b.nextSibling;var f=0;do{if(a&&8===a.nodeType){var d=a.data;if("/$"===d)if(0===f)'
      'break;else f--;else"$"!==d&&"$?"!==d&&"$!"!==d||f++}d=a.nextSibling;e.removeChild(a);a=d}while(a);'
      'for(;c.firstChild;)e.insertBefore(c.firstChild,a);b.data="$"}b._reactRetry&&b._reactRetry()}}')
CALL = '$RC("B:0","S:0")'
WARNING = 'WARNING: never deploy while a migration is active.'
SAY = '分段加载'


def sentences(tag: str, count: int) -> str:
    return ''.join(f'<p>{tag} sentence number {n} says one plain thing about the subject at hand.</p>'
                   for n in range(count))


def page(tail: str = '', *, spot: str = '<template id="B:0"></template>',
         held: str = '<div hidden id="S:0"><p>Demo replacement placeholder.</p></div>') -> str:
    """一篇文章,文末那句警告是占位期间露着的替身;`held` 是等着换上去的内容,`tail` 跟在最后。"""
    return (f'<html><body><article><h1>Streaming tutorial</h1>{sentences("ESSAY", 20)}'
            f'<!--$?-->{spot}<p>{WARNING}</p><!--/$--></article>{held}{tail}</body></html>')


# 占位和内容后面跟着的东西。浏览器里有的会换、有的不会换,有的要看别的脚本 —— 都不归我们判。
TAILS = {
    '什么脚本都没有': '',
    '真会换的': f'<script>{RC};{CALL}</script>',
    '带错误参数,运行时自己不换': f'<script>{RC};$RC("B:0","S:0","server-render-failed")</script>',
    '运行时是个空函数': f'<script>$RX=function(){{document.body.insertBefore}};$RC=function(){{}};{CALL}</script>',
    '运行时中途被改写': f'<script>{RC}</script><script>window.$RC=function(){{}};</script><script>{CALL}</script>',
    '运行时定义在外链脚本里': f'<script src="/runtime.js"></script><script>{CALL}</script>',
    '指令在注释里': f'<!-- example only: {CALL} -->',
    '指令在代码示例里': f'<pre><code>{CALL}</code></pre>',
    '指令在脚本的字符串里': f"<script>window.example = '{CALL}';</script>",
    '指令在不执行的脚本里': f'<script type="text/plain">{RC};{CALL}</script>',
    '指令在没被调用的函数里': f'<script>{RC};function later(){{{CALL}}}</script>',
    '调的是没定义过的函数': f'<script>{CALL}</script>',
}


class NeverGuessedTests(unittest.TestCase):

    def test_whatever_the_scripts_say_the_page_is_not_confirmed(self):
        for name, tail in TAILS.items():
            with self.subTest(name):
                seen = readable.read(page(tail))
                self.assertTrue(seen.text)                         # 读到了字,
                self.assertIn(SAY, seen.doubt)                     # 可是不算确认过的正文
                self.assertEqual(('', ''), readable.extract_or_reason(page(tail)))

    def test_the_scripts_do_not_change_what_was_read(self):
        # 脚本的写法不参与:同一张页面换着脚本读,读到的字是同一份。
        texts = {readable.read(page(tail)).text for tail in TAILS.values()}
        self.assertEqual(1, len(texts))

    def test_admission_holds_the_page(self):
        # 落到两条写库链路共用的那一道(`grab_page.admit`):正文是空的,那句话在 `unsure` 上。
        for name, tail in TAILS.items():
            with self.subTest(name):
                seen = grab_page.admit('https://example.org/tutorial', page(tail))
                self.assertEqual(('', ''), (seen.body, seen.gate))
                self.assertIn(SAY, seen.unsure)
        # 对方这次明说拦了:关卡说得出下一步,听它的,两句不同时给。
        gated = grab_page.admit('https://example.org/tutorial', page(), headers={'cf-mitigated': 'challenge'})
        self.assertTrue(gated.gate)
        self.assertEqual(('', ''), (gated.body, gated.unsure))

    def test_it_does_not_depend_on_where_the_subject_is(self):
        # 悬着的分段让整棵树都说不准:主体认没认出来、在替身里还是在后到的内容里,结论都是这一句。
        late = '<div hidden id="S:0">' + sentences('LATE', 30) + '</div>'
        shapes = {
            '没有主体': f'<div><!--$?--><template id="B:0"></template>{sentences("SHOWN", 12)}<!--/$--></div>{late}',
            '主体就是替身': f'<article><!--$?--><template id="B:0"></template>{sentences("SHOWN", 12)}<!--/$--></article>{late}',
            '主体在后到的内容里': ('<main><!--$?--><template id="B:0"></template><p>Loading</p><!--/$--></main>'
                          f'<div hidden id="S:0"><article>{sentences("LATE", 30)}</article></div>'),
        }
        for name, body in shapes.items():
            with self.subTest(name):
                seen = readable.read(f'<html><body>{body}</body></html>')
                self.assertTrue(seen.text)
                self.assertIn(SAY, seen.doubt)

    def test_the_pass_that_drops_hidden_text_still_knows(self):
        # 头一遍什么都没读出来时会剔掉带 `hidden` 的再读一遍,后到的内容那时已经不在树上了。
        # 问「有没有悬着的分段」得在剔东西之前:不然这一遍读到的替身就成了确认过的正文。
        links = ''.join(f'<a href="/t/{n}">Topic number {n} in the long site directory</a> ' for n in range(200))
        html = (f'<html><body><!--$?--><template id="B:0"></template>{sentences("SHOWN", 12)}<!--/$-->'
                f'<div hidden id="S:0">{links}</div></body></html>')
        self.assertEqual('', readable._extract(html, lenient=False).text)             # 前提:头一遍读不出
        seen = readable.read(html)
        self.assertIn('SHOWN sentence number 7', seen.text)
        self.assertIn(SAY, seen.doubt)

    def test_a_pending_page_with_nothing_to_read_is_just_unreadable(self):
        # 反过来钉一边:「确认不了」说的是读到的字。什么都没读出来的页面照旧是读不懂,不多一句。
        html = ('<html><body><div><!--$?--><template id="B:0"></template><p>Loading</p><!--/$--></div>'
                '<div hidden id="S:0"><p>Short.</p></div></body></html>')
        self.assertEqual(readable.Reading(), readable.read(html))

    def test_the_real_page_is_held(self):
        # 真实页面的骨架:占位、藏着的内容的写法都是原样。
        html = (FIXTURES / 'streamed_hidden_article.html').read_text(encoding='utf-8')
        self.assertTrue(readable_stream.pending(BeautifulSoup(html, 'html.parser')))
        seen = readable.read(html)
        self.assertGreaterEqual(len(seen.text), readable.MIN_CHARS)
        self.assertIn(SAY, seen.doubt)
        self.assertEqual('', readable.extract(html))


def pending(html: str) -> bool:
    return readable_stream.pending(BeautifulSoup(html, 'html.parser'))


class ShapeTests(unittest.TestCase):

    def test_the_ids_of_the_protocol_are_what_is_recognised(self):
        # 编号是十六进制,前面可以带应用配的前缀;分段里再分段的占位叫 `P:`。认的只是 `id`:
        # 换的那段脚本按 `id` 找节点,占位是不是 `<template>`、内容带不带 `hidden` 它都不查。
        shapes = {
            '最常见的': {},
            '十六进制': dict(spot='<template id="B:1f"></template>', held='<div hidden id="S:1f"><p>Late.</p></div>'),
            '带前缀': dict(spot='<template id="app-B:0"></template>', held='<div hidden id="app-S:0"><p>Late.</p></div>'),
            '冒号前缀': dict(spot='<template id=":r0:B:a"></template>', held='<div hidden id=":r0:S:a"><p>Late.</p></div>'),
            '分段里的占位': dict(spot='<template id="P:2"></template>', held='<div hidden id="S:2"><p>Late.</p></div>'),
            '编号对不上也算': dict(spot='<template id="B:0"></template>', held='<div hidden id="S:7"><p>Late.</p></div>'),
            '占位不是 template': dict(spot='<div id="B:0"></div>'),
            '内容没带 hidden': dict(held='<div id="S:0" style="display:none"><p>Late.</p></div>'),
            '内容装在表格里': dict(held='<table hidden id="S:0"><tbody><tr><td>Late.</td></tr></tbody></table>'),
            '内容写在占位前面': dict(spot='<div hidden id="S:0"><p>Late.</p></div><template id="B:0"></template>', held=''),
        }
        for name, parts in shapes.items():
            with self.subTest(name):
                html = page(**parts)
                self.assertTrue(pending(html))
                self.assertIn(SAY, readable.read(html).doubt)

    def test_what_is_not_this_shape_is_read_as_any_other_page(self):
        # 反过来钉一边:两样都在才算悬着。少一样,或者只是印着这几个字,照普通页面读 ——
        # 页面上显示着的那句警告读得到,不多一句「确认不了」。
        shapes = {
            '什么都没有': dict(spot='', held=''),
            '只有占位,内容没到': dict(held=''),
            '只有藏着的内容,没处可换': dict(spot=''),
            '编号不是十六进制': dict(spot='<template id="B:xyz"></template>', held='<div hidden id="S:top"></div>'),
            '别的 id 里碰巧有这几个字': dict(spot='<template id="B:0-wrap"></template>', held='<div hidden id="S:0-wrap"></div>'),
            '大小写不对': dict(spot='<template id="b:0"></template>', held='<div hidden id="s:0"></div>'),
            '写在注释里': dict(spot='<!-- <template id="B:0"></template> -->', held='<!-- <div hidden id="S:0">x</div> -->'),
            '写在代码示例里': dict(spot='<pre><code>&lt;template id="B:0"&gt;&lt;/template&gt;</code></pre>',
                            held='<pre><code>&lt;div hidden id="S:0"&gt;…&lt;/div&gt;</code></pre>'),
            '写在别的属性上': dict(spot='<template data-id="B:0"></template>', held='<div hidden class="S:0"></div>'),
        }
        for name, parts in shapes.items():
            for tail in ('', f'<script>{RC};{CALL}</script>'):
                with self.subTest(name, script=bool(tail)):
                    html = page(tail, **parts)
                    self.assertFalse(pending(html))
                    seen = readable.read(html)
                    self.assertIn(WARNING, seen.text)
                    self.assertEqual('', seen.doubt)

    def test_a_hidden_copy_with_nowhere_to_go_is_read_by_the_usual_rules(self):
        # 藏着一段摘要、页面上没有占位:它没处可换,文章自己在 `<article>` 里、末尾多一句例外。
        # 摘要藏着、跟文章大半相同,都不是「它就是整篇」的依据 —— 文章整篇读出来。
        summary = f'<div hidden="" id="S:0">{sentences("ESSAY", 24)}</div>'
        article = f'<article>{sentences("ESSAY", 30)}<p>EXCEPTION: never on a Friday.</p></article>'
        for html in (f'<html><body>{summary}<div class="layout-sidebar">{article}</div></body></html>',
                     f'<html><body><div class="layout-sidebar">{article}</div>{summary}</body></html>'):
            with self.subTest(html[12:40]):
                seen = readable.read(html)
                self.assertIn('EXCEPTION', seen.text)
                self.assertIn('ESSAY sentence number 29', seen.text)
                self.assertEqual('', seen.doubt)


if __name__ == '__main__':
    unittest.main()
