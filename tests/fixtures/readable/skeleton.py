"""把一张真实网页缩成**结构骨架**,给 `tests/test_readable_wrappers.py` 当夹具。

    uv run --offline python tests/fixtures/readable/skeleton.py 原页面.html 骨架.html

留下的:标签嵌套、`class` / `id` / `role` / `aria-hidden` / `hidden` —— 提取器按名字
剔外围部件、按份额挑正文,认的就是这些。流式渲染的那一套也留着(占位的 `<template>`、
`<!--$?-->` 那几种边界注释、提取器认得出的指令脚本**原样、原位**,见
`kb/feeds/readable_stream.py`):少了它们,藏着的那一段换掉谁就没处查了。留哪几段脚本问的是
提取器自己那一份判据 —— 页面上只是印着指令字样的(注释、代码示例、不执行的脚本)不留,
更不许在这里把它们拼成一句真指令。换掉的:每一段文字换成**差不多等长**的
占位词,原文一个字不进仓库。占位词分两套:落在正文里的用 `BODY`,其余用 `CHROME`
(浏览器会换掉的替身也算其余),用例据此断言「提取出来的是正文那一块,而且基本取全了」。
哪些算正文,取的是生成那一刻提取器在原页面上的结果 —— **所以生成之后要人看一眼原页面
的提取结果对不对**,骨架只负责把这个结论钉住。
"""
import re
import sys
from pathlib import Path

from bs4 import BeautifulSoup, Comment, Doctype

from kb.feeds import readable, readable_stream

KEEP = ('class', 'id', 'role', 'aria-hidden', 'hidden')
DROP = ('style noscript iframe svg canvas video audio source track map area link meta '
        'img picture input head').split()
BODY = ('reader follows quiet line thought across page while each sentence keeps own weight '
        'slowly toward plain ending').split()
BOUNDS = readable_stream._OPENS | readable_stream._CLOSES
CHROME = ('menu login share footer archive latest popular contact privacy terms cookies '
          'subscribe search topics about').split()


def filler(length: int, start: int, words: list[str]) -> str:
    out, used = [], 0
    while True:
        word = words[(start + len(out)) % len(words)]
        if used + len(word) + bool(out) > length:
            break
        out.append(word)
        used += len(word) + (len(out) > 1)
    return ' '.join(out) or 'o' * length


def skeleton(html: str) -> str:
    article = ' '.join(readable.extract(html).split())
    soup = BeautifulSoup(html, 'html.parser')
    scripts = readable_stream.scripts(soup)
    kept = {id(script) for script, _ in scripts}
    spots = {two if kind == 'S' else one for _, calls in scripts for kind, one, two in calls}
    for node in soup('script'):
        if id(node) not in kept:
            node.decompose()
    for node in soup.find_all(string=lambda s: isinstance(s, (Comment, Doctype))):
        if not (isinstance(node, Comment) and node in BOUNDS):
            node.extract()
    for node in soup(DROP):
        node.decompose()
    for node in soup('template'):                # 只留流式渲染的占位,别的模板不是页面上的字
        if node.get('id') not in spots or node.contents:
            node.decompose()
    stand_ins = set()                            # 占位期间露着的替身:浏览器会换掉,不是正文
    for spot in soup('template'):
        for node in readable_stream.fallback(spot):
            stand_ins.update(id(text) for text in
                             ([node] if isinstance(node, str) else node.find_all(string=True)))
    for tag in soup.find_all(True):
        tag.attrs = {k: v for k, v in tag.attrs.items() if k in KEEP}
    for count, text in enumerate(list(soup.find_all(string=True))):
        if isinstance(text, Comment) or text.parent.name == 'script':
            continue
        stripped = ' '.join(text.split())
        if not stripped:
            text.replace_with(' ' if text else '')
            continue
        inside = len(stripped) >= 12 and stripped in article and id(text) not in stand_ins
        text.replace_with(filler(len(stripped), count * 7, BODY if inside else CHROME))
    emptied = True
    while emptied:                       # 没有文字、里面也没东西的装饰壳
        emptied = False
        for tag in soup.find_all(True):
            if tag.name not in ('html', 'body', 'br', 'hr', 'template', 'script') and not tag.get_text(strip=True) \
                    and not tag.find(True):
                tag.decompose()
                emptied = True
    return '<!doctype html>\n' + re.sub(r'\s+', ' ', str(soup)).replace('> <', '>\n<') + '\n'


if __name__ == '__main__':
    source, target = sys.argv[1:3]
    raw = Path(source).read_bytes()
    Path(target).write_text(skeleton(readable.decode(raw, {'content-type': 'text/html'})),
                            encoding='utf-8')
