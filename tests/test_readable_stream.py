"""流式渲染(React)的页面:后到的内容照页面自己写明的指令放回占位上(`readable_stream.settle`)。

要守住的两件事:
- **同一段内容在 HTML 里有两份(占位期间露着的替身、藏着的后到内容)时,读到的是浏览器里显示的
  那一份 —— 依据是页面自己的替换指令,不是比哪一份更像正文。** 「藏着」只说了显示方式,「两份
  大半相同」证明不了多出来的那一截可以不要:摘要可以藏着,替身可以露着。
- **页面上印着指令那几个字,不等于浏览器执行过它。** 讲流式渲染的教程会把它写在代码示例、注释、
  脚本的字符串里;照着换,原网页明明显示着的那一段就没了。只认会执行的内联脚本里、顶层的那一句,
  而且它调的函数在它之前定义过(`InertTests` 按一整类钉:同一张页面只换指令所在的上下文)。

两边都钉:认得出的照做(替身拿掉、内容放到占位上、先后次序不变);认不出的(没有指令、不会执行、
两头的形状不对、收尾的注释配不上)一个字都不丢。标记和运行时是照真实页面抄的:`<!--$?-->` 开
一段、`<template id="B:n">` 占位、`<!--/$-->` 收尾、`<div hidden id="S:n">` 装后到的内容、内联脚本里
先定义 `$RC` 再调一句 `$RC("B:n","S:n")`;骨架夹具 `streamed_hidden_article.html` 是一张真实页面
缩出来的。
"""
import unittest
from pathlib import Path
from unittest import mock

from bs4 import BeautifulSoup

from kb.feeds import readable, readable_stream

FIXTURES = Path(__file__).parent / 'fixtures' / 'readable'

# 页面自带的那段运行时,三个真实版本(逐字抄的,压缩过的代码就是这个样子)。
RC = ('$RC=function(b,c,e){c=document.getElementById(c);c.parentNode.removeChild(c);var a=document.'
      'getElementById(b);if(a){b=a.previousSibling;if(e)b.data="$!",a.setAttribute("data-dgst",e);else{'
      'e=b.parentNode;a=b.nextSibling;var f=0;do{if(a&&8===a.nodeType){var d=a.data;if("/$"===d)if(0===f)'
      'break;else f--;else"$"!==d&&"$?"!==d&&"$!"!==d||f++}d=a.nextSibling;e.removeChild(a);a=d}while(a);'
      'for(;c.firstChild;)e.insertBefore(c.firstChild,a);b.data="$"}b._reactRetry&&b._reactRetry()}}')
RS = ('$RS=function(a,b){a=document.getElementById(a);b=document.getElementById(b);for(a.parentNode.'
      'removeChild(a);a.firstChild;)b.parentNode.insertBefore(a.firstChild,b);b.parentNode.removeChild(b)}')
DECLARED = RC.replace('$RC=function(b,c,e)', 'function $RC(b,c,e)', 1)
BATCHED = ('$RB=[];$RV=function(a){$RT=performance.now();for(var b=0;b<a.length;b+=2){var c=a[b],e=a[b+1];'
           'null!==e.parentNode&&e.parentNode.removeChild(e);var f=c.parentNode;if(f){var g=c.previousSibling,'
           'h=0;do{if(c&&8===c.nodeType){var d=c.data;if("/$"===d||"/&"===d)if(0===h)break;else h--;else"$"!=='
           'd&&"$?"!==d&&"$~"!==d&&"$!"!==d&&"&"!==d||h++}d=c.nextSibling;f.removeChild(c);c=d}while(c);for(;'
           'e.firstChild;)f.insertBefore(e.firstChild,c);g.data="$";g._reactRetry&&requestAnimationFrame(g.'
           '_reactRetry)}}a.length=0};\n$RC=function(a,b){if(b=document.getElementById(b))(a=document.'
           'getElementById(a))?(a.previousSibling.data="$~",$RB.push(a,b),2===$RB.length&&("number"!==typeof '
           '$RT?requestAnimationFrame($RV.bind(null,$RB)):(a=performance.now(),setTimeout($RV.bind(null,$RB),'
           '2300>a&&2E3<a?2300-a:$RT+300-a)))):b.parentNode.removeChild(b)}')
CALL = '$RC("B:0","S:0")'


def streamed(late: str, stand_in: str, before: str = '', after: str = '', *,
             ids: tuple = ('B:0', 'S:0'), close: str = '<!--/$-->', more: str = '', tail: str = '') -> str:
    """一张流式渲染的页面:`stand_in` 是占位期间露着的替身,`late` 是后到的内容,`tail` 是跟在
    后面的东西(缺省 = 一段定义了运行时、再调一句指令的内联脚本)。"""
    spot, held = ids
    tail = tail or f'<script>{RC};$RC("{spot}","{held}")</script>'
    return (f'<html><body><div id="root">{before}<!--$?--><template id="{spot}"></template>'
            f'{stand_in}{close}{after}</div><div hidden id="{held}">{late}</div>{more}{tail}</body></html>')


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


PAGE = ('<p>LATE</p>', '<p>SKELETON</p>', '<p>BEFORE</p>', '<p>AFTER</p>')


class SettleTests(unittest.TestCase):

    def test_the_late_content_takes_the_place_of_the_stand_in(self):
        html = streamed('<p>LATE one</p><p>LATE two</p>', '<div><p>SKELETON</p></div>',
                        '<p>BEFORE</p>', '<p>AFTER</p>')
        self.assertEqual('BEFORE LATE one LATE two AFTER', shown(html))
        soup = BeautifulSoup(html, 'html.parser')
        readable_stream.settle(soup, html)
        self.assertEqual([], soup.find_all('template'))
        self.assertEqual([], soup.find_all(hidden=True))         # 装内容的那个壳也不留

    def test_every_way_the_runtime_is_really_written_is_recognised(self):
        # 定义和调用在同一段脚本里、定义在前一段脚本里、函数声明的写法、分批换的新版运行时、
        # 语句之间隔着换行、`type` 写明是脚本。
        tails = {
            '同一段': f'<script>{RC};{CALL}</script>',
            '定义在前一段': f'<script>{RC}</script><script>{CALL}</script>',
            '函数声明': f'<script>{DECLARED};{CALL}</script>',
            '分批换的新版': f'<script>{BATCHED};{CALL}</script>',
            '新版,调用在后一段': f'<script>{BATCHED};$RC("B:9","S:9")</script><script>{CALL}</script>',
            '隔着换行和分号': f'<script>\n{RC};\n\n{CALL};\n</script>',
            'type 写明': f'<script type="text/javascript">{RC};{CALL}</script>',
            '带 nonce 和 id': f'<script nonce="r4nd0m" id="_R_" data-n="1">{RC};{CALL}</script>',
            '带第三个实参': f'<script>{RC};$RC("B:0","S:0","")</script>',
        }
        for name, tail in tails.items():
            with self.subTest(name):
                self.assertEqual('BEFORE LATE AFTER', shown(streamed(*PAGE, tail=tail)))

    def test_the_stand_in_ends_at_its_own_closing_mark(self):
        # 替身里面还有别的段(各有自己的一对注释):数到配对的那一个为止,不早不晚。新版运行时
        # 多认两种开头和一种收尾,跟着认。
        for opener, closer in (('<!--$-->', '<!--/$-->'), ('<!--$?-->', '<!--/$-->'), ('<!--$!-->', '<!--/$-->'),
                               ('<!--$~-->', '<!--/$-->'), ('<!--&-->', '<!--/&-->')):
            with self.subTest(opener):
                stand_in = f'{opener}<p>SKELETON1</p>{closer}<p>SKELETON2</p>'
                self.assertEqual('BEFORE LATE AFTER',
                                 shown(streamed('<p>LATE</p>', stand_in, '<p>BEFORE</p>', '<p>AFTER</p>')))

    def test_a_stand_in_with_no_closing_mark_is_left_where_it_is(self):
        # 收尾的注释配不上(页面被截断、注释被中间层剥掉):替身到哪为止说不清,那就一个都不拿
        # —— 留着重复,不冒把后面的正文当替身删掉的险。内容照样放上去。
        html = streamed(*PAGE, close='')
        self.assertEqual('BEFORE LATE SKELETON AFTER', shown(html))

    def test_a_segment_goes_into_its_own_slot(self):
        # 后到的内容自己还分段:`$RS("S:1","P:1")` 把 `S:1` 放到 `P:1` 上。两句指令谁先谁后都一样。
        late = '<p>ONE</p><template id="P:1"></template><p>THREE</p>'
        more = '<div hidden id="S:1"><p>TWO</p></div>'
        for calls in ('$RS("S:1","P:1");$RC("B:0","S:0")', '$RC("B:0","S:0");$RS("S:1","P:1")'):
            with self.subTest(calls):
                html = streamed(late, '<p>SKELETON</p>', '<p>BEFORE</p>', '<p>AFTER</p>',
                                more=more, tail=f'<script>{RC};{RS};{calls}</script>')
                self.assertEqual('BEFORE ONE TWO THREE AFTER', shown(html))

    def test_the_ids_may_carry_a_prefix_and_are_hexadecimal(self):
        for ids in (('B:1f', 'S:1f'), ('app-B:0', 'app-S:0'), (':r0:B:a', ':r0:S:a')):
            with self.subTest(ids):
                self.assertEqual('BEFORE LATE AFTER', shown(streamed(*PAGE, ids=ids)))

    def test_a_dom_that_is_not_this_shape_is_not_touched(self):
        # 反过来钉一边。指令点到的两头得是这套写法自己的形状(内容藏在带 `hidden` 的壳里、占位是
        # `<template>`),而且都写在那段脚本前面;别的东西碰巧叫了这个 id,不许照着搬。
        script = f'<script>{RC};{CALL}</script>'
        pages = {
            '指令点的 id 页面上没有': streamed(*PAGE, tail=f'<script>{RC};$RC("B:7","S:7")</script>'),
            '内容没藏着': streamed(*PAGE).replace('<div hidden id="S:0">', '<div id="S:0">'),
            '占位不是 template': streamed(*PAGE).replace('<template id="B:0"></template>', '<div id="B:0"></div>'),
            '内容写在脚本后面': streamed(*PAGE, tail=' ').replace('<div hidden id="S:0">', script + '<div hidden id="S:0">'),
            '占位写在脚本后面': streamed(*PAGE, tail=' ').replace('<div id="root">', script + '<div id="root">'),
        }
        for name, html in pages.items():
            with self.subTest(name):
                self.assertIn('$RC("B:', html)
                soup = BeautifulSoup(html, 'html.parser')
                before = str(soup)
                readable_stream.settle(soup, html)
                self.assertEqual(before, str(soup))


# 指令那几个字出现在这些地方时,浏览器什么都不换。每一条都是同一张页面,只换 `tail`。
INERT = {
    '没有指令': '<p>The next section explains the protocol.</p>',
    'HTML 注释': f'<!-- example only: {CALL} -->',
    '代码示例': f'<pre><code>{CALL}</code></pre>',
    '转义过的代码示例': '<pre><code>&lt;script&gt;$RC(&quot;B:0&quot;,&quot;S:0&quot;)&lt;/script&gt;</code></pre>',
    '脚本里的字符串': f"<script>{RC};window.example = '{CALL}';</script>",
    '字符串,别的什么都没有': f"<script>window.example = '{CALL}';</script>",
    '双引号字符串里转义着': '<script>' + RC + ';var s="\\"$RC(\\"B:0\\",\\"S:0\\")";</script>',
    'type=text/plain': f'<script type="text/plain">{RC};{CALL}</script>',
    'type=application/json': f'<script type="application/json">{RC};{CALL}</script>',
    'type=text/template': f'<script type="text/template">{RC};{CALL}</script>',
    '模块脚本(延后执行,给没声明的名字赋值会抛)': f'<script type="module">{RC};{CALL}</script>',
    '外链脚本的备用内容': f'<script src="/app.js">{RC};{CALL}</script>',
    'nomodule': f'<script nomodule>{RC};{CALL}</script>',
    'language 不是脚本': f'<script language="vbscript">{RC};{CALL}</script>',
    'for / event': f'<script for="window" event="onunload">{RC};{CALL}</script>',
    '在 template 里': f'<template><script>{RC};{CALL}</script></template>',
    '在 noscript 里': f'<noscript><script>{RC};{CALL}</script></noscript>',
    '在 textarea 里': f'<textarea><script>{RC};{CALL}</script></textarea>',
    '行注释': f'<script>{RC};\n// {CALL}\n</script>',
    '块注释': f'<script>{RC};/* {CALL} */</script>',
    '块注释把两句之间的都包住': f'<script>{RC};$RA=function(a){{/*}};{CALL};$RB=function(a){{*/}}</script>',
    '模板字符串': f'<script>{RC};var s=`{CALL}`;</script>',
    '模板字符串把两句之间的都包住': f'<script>{RC};$RA=`;{CALL};$RB=`</script>',
    '正则': '<script>' + RC + ';var r=/\\$RC("B:0","S:0")/;</script>',
    '正则把两句之间的都包住': f'<script>{RC};$RA=/;{CALL};$RB=/</script>',
    '没被调用的函数体里': f'<script>{RC};function later(){{{CALL}}}</script>',
    '条件不成立的分支里': f'<script>{RC};if(false){{{CALL}}}</script>',
    '短路表达式里': f'<script>{RC};false&&{CALL}</script>',
    '同一段里还有别的语句': f'<script>{RC};throw new Error("stop");{CALL}</script>',
    '运行时没定义过': f'<script>{CALL}</script>',
    '运行时定义在后面': f'<script>{CALL}</script><script>{RC}</script>',
    '名字不是函数': f'<script>$RC=0;{CALL}</script>',
    '定义之后又改成了别的': f'<script>{RC};$RC=null;{CALL}</script>',
    '同名的空函数': f'<script>$RC=function(b,c){{}};{CALL}</script>',
    '搬节点的字样只在字符串里': f'<script>$RC=function(b,c){{return"insertBefore"}};{CALL}</script>',
    '定义当场被调用,名字拿到的是返回值': f'<script>{RC}("x","y");{CALL}</script>',
    '前一句调了没定义的函数': f'<script>{RC};$RX("B:0","");{CALL}</script>',
    # 定义所在的那段脚本有语法错误:整段都不跑,后面那段调的是个没定义的名字。
    '定义那一段引号没收口': f"<script>{RC};$RA='oops</script><script>{CALL}</script>",
    '定义那一段字符串里断了行': f'<script>{RC};$RA="oops\n"</script><script>{CALL}</script>',
    '定义那一段括号没收口': f'<script>{RC};$RA=(1</script><script>{CALL}</script>',
    '定义那一段多一个收括号': f'<script>{RC};$RA=1)</script><script>{CALL}</script>',
    '定义那一段括号先收后开': f'<script>{RC};$RA=1);$RB=(1</script><script>{CALL}</script>',
}
ESSAY = f'<article><h1>Streaming tutorial</h1>{sentences("ESSAY", 20)}'
WARNING = '<p>WARNING: never deploy while a migration is active.</p>'


class InertTests(unittest.TestCase):
    """页面上有指令那几个字,可是浏览器不会照它换:树一下都不许动。"""

    def page(self, tail: str) -> str:
        return (f'<html><body>{ESSAY}<!--$?--><template id="B:0"></template>{WARNING}<!--/$--></article>'
                f'<div hidden id="S:0"><p>Demo replacement placeholder.</p></div>{tail}</body></html>')

    def test_the_tree_is_left_alone(self):
        for name, tail in INERT.items():
            with self.subTest(name):
                html = self.page(tail)
                soup = BeautifulSoup(html, 'html.parser')
                before = str(soup)
                readable_stream.settle(soup, html)
                self.assertEqual(before, str(soup))

    def test_what_the_page_shows_is_what_is_read(self):
        # 落到后果上:原网页显示着的那句警告读得到。
        for name, tail in INERT.items():
            with self.subTest(name):
                self.assertIn('WARNING: never deploy', readable.extract(self.page(tail)))

    def test_the_same_page_with_a_real_call_is_swapped(self):
        # 反过来钉一边:同一张页面,指令真的会执行时照换 —— 上面两条不是因为这张页面本来就换不了。
        html = self.page(f'<script>{RC};{CALL}</script>')
        text = readable.extract(html)
        self.assertNotIn('WARNING', text)
        self.assertIn('Demo replacement placeholder', text)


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
        # 真实页面的骨架:指令脚本、占位、注释的写法都是原样。换之前树上有两份够当正文的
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

    @staticmethod
    def chained(segments: int, layers: int) -> str:
        """后到的内容一段套一段:每一段自己只有 `layers` 层,第 n 段的占位在第 n-1 段的最里面。"""
        def nest(inner: str) -> str:
            return '<div>' * layers + inner + '</div>' * layers

        more = ''.join(f'<div hidden id="S:{n}">'
                       + nest(f'<template id="P:{n + 1}"></template>' if n < segments else sentences('DEEP', 12))
                       + '</div>' for n in range(1, segments + 1))
        calls = ';'.join(f'$RS("S:{n}","P:{n}")' for n in range(1, segments + 1))
        return streamed(nest('<template id="P:1"></template>'), '<p>SKELETON</p>', more=more,
                        tail=f'<script>{RC};{RS};{calls};{CALL}</script>')

    def test_the_depth_limit_is_measured_on_the_tree_after_the_swap(self):
        # 每一段都浅,接起来才深:层数上限量的得是换完之后的那棵树。
        layers = readable.MAX_DEPTH // 3
        deep = self.chained(3, layers)
        self.assertFalse(readable._too_deep(BeautifulSoup(deep, 'html.parser')))      # 前提:没换之前不超
        self.assertEqual(('', ''), readable.extract_or_reason(deep))
        # 反过来钉一边:接起来没过线的照读。
        self.assertIn('DEEP sentence number 7', readable.extract(self.chained(1, layers)))


if __name__ == '__main__':
    unittest.main()
