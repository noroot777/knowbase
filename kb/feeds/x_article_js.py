# -*- coding: utf-8 -*-
"""读一次 X 文章页的那段浏览器脚本(`x_article.browser_fetch` 的后路用它)。

脚本本身住在采集扩展目录里(`kb/static/browser-extension/knowbase-capture/x_article_read.js`),
这里只把那个文件原样读进来:人工补长文那条路(见 `docs/decisions/x-article.md`)要在扩展里
跑同一段脚本,而扩展只拿得到它自己目录下的文件 —— 两边各抄一份就有两份口径。

`x_article` 把它绑成自己的模块全局 `_READ_JS`。
"""

from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / 'static/browser-extension/knowbase-capture/x_article_read.js'
READ_JS = SOURCE.read_text(encoding='utf-8')
