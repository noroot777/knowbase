"""把一张真实网页缩成**结构骨架**,给 `tests/test_readable_wrappers.py` 当夹具。

    uv run --offline python tests/fixtures/readable/skeleton.py 原页面.html 骨架.html

留下的:标签嵌套、`class` / `id` / `role` / `aria-hidden` / `hidden` —— 提取器按名字
剔外围部件、按份额挑正文,认的就是这些。分段加载的占位(`<template id="B:n">` 那一种,
见 `kb/feeds/readable_stream.py`)也留着,别的 `<template>` 不是页面上的字。换掉的:每一段
文字换成**差不多等长**的占位词,原文一个字不进仓库。占位词分两套:落在正文里的用 `BODY`,
其余用 `CHROME`,用例据此断言「提取出来的是正文那一块,而且基本取全了」。哪些算正文,取的是
生成那一刻提取器在原页面上读到的字(确认不了的那种也照它读到的标)—— **所以生成之后要人
看一眼原页面的提取结果对不对**,骨架只负责把这个结论钉住。
"""
import re
import sys
from pathlib import Path

from bs4 import BeautifulSoup, Comment, Doctype

from kb.feeds import readable, readable_stream

KEEP = ('class', 'id', 'role', 'aria-hidden', 'hidden')
DROP = ('script style noscript iframe svg canvas video audio source track map area link meta '
        'img picture input head').split()
BODY = ('reader follows quiet line thought across page while each sentence keeps own weight '
        'slowly toward plain ending').split()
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
    article = ' '.join(readable.read(html).text.split())
    soup = BeautifulSoup(html, 'html.parser')
    for node in soup.find_all(string=lambda s: isinstance(s, (Comment, Doctype))):
        node.extract()
    for node in soup(DROP):
        node.decompose()
    for node in soup('template'):                # 只留分段加载的占位
        if readable_stream._SPOT.search(node.get('id') or ''):
            node.clear()
        else:
            node.decompose()
    for tag in soup.find_all(True):
        tag.attrs = {k: v for k, v in tag.attrs.items() if k in KEEP}
    for count, text in enumerate(list(soup.find_all(string=True))):
        stripped = ' '.join(text.split())
        if not stripped:
            text.replace_with(' ' if text else '')
            continue
        inside = len(stripped) >= 12 and stripped in article
        text.replace_with(filler(len(stripped), count * 7, BODY if inside else CHROME))
    emptied = True
    while emptied:                       # 没有文字、里面也没东西的装饰壳
        emptied = False
        for tag in soup.find_all(True):
            if tag.name not in ('html', 'body', 'br', 'hr', 'template') and not tag.get_text(strip=True) \
                    and not tag.find(True):
                tag.decompose()
                emptied = True
    return '<!doctype html>\n' + re.sub(r'\s+', ' ', str(soup)).replace('> <', '>\n<') + '\n'


if __name__ == '__main__':
    source, target = sys.argv[1:3]
    raw = Path(source).read_bytes()
    Path(target).write_text(skeleton(readable.decode(raw, {'content-type': 'text/html'})),
                            encoding='utf-8')
