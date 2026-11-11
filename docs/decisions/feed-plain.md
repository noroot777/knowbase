# 订阅正文转纯文本

管 `kb/feeds/fetching.py` 的 `plain` / `body_text` / `entry_body` / `oneline` / `_plain_lines`,以及能直接取得
Markdown 原文时的采集分流 `markdown_source`。阅读页渲染与来源卡片那两块各有一份:`doc-reader.md`、
`source-cards.md`。

## 硬约束

### HTML 转纯文本(`plain`)

- **只有块级元素换行,行内元素一个分隔符都不插**(`fetching.plain`)。别退回 `soup.get_text('\n', strip=True)`:
  那个分隔符对**每一个文本节点**各插一次换行,而 `<a>`/`<em>`/`<code>` 正是把一句话切成多个文本节点的东西,
  每个链接文字独占一行;`<p>` 之间本该是空行,`strip=True` 之下也只剩一个 `\n`,**段落边界跟着一起塌掉**、
  入库那一刻就没了。后果三重、只有第一重看得见:①面板阅读视图按 `white-space: pre-wrap` 一行行照显;②导出的
  vault md 整篇没有空行,渲染时糊成一段;③`translate._split` 按 `'\n\n'` 切块,整篇算一个段落、超过
  `CHUNK`(3000)就从句子中间硬切(判据:`'\n\n'.join(_split(body)) == body`)。
- **边界分三档,各插一个标记,相邻标记合并成最强的那一档**(`\x02` 块级 > `\x03` 换行 > 空格)。前后各插一个
  而不是只插一个,为的是不依赖兄弟节点顺序;合并规则兜住「两个块挨着时留下双倍空行」。分档:`<br>` 和 `<tr>`
  只断行(一张表被空行撑成几十段没法读),`<td>`/`<th>` 同一行里用空格分开(一格一行就把行列结构拍平),
  `<li>` 归块级(vault md 里单换行会被 markdown 合并,几项挤成一行)。
- **`<pre>` 先整块摘出去、最后再放回来**(NUL 占位符)。它的缩进和内部空行是内容,主流程那道 HTML 空白折叠
  会把代码块压成一行。**放回必须排在行清理之后**,否则缩进被当成源码缩进吃掉。**入口先把
  `\x00`/`\x02`/`\x03` 从 html 里清掉** —— 正文里伪造出占位符形状就能把别处的 `<pre>` 内容搬过来。
- **摘 `<pre>` 时换掉的是内容,不是整个标签**(`tag.string = 占位符`,不是 `tag.replace_with(...)`)。整个
  replace 成裸文本之后,后面那趟 `find_all` 找不到这个标签,它自己那道块级边界跟着一起没:相邻两个代码块首尾
  相接成一个、代码和两侧正文之间也不分段,照着复制的命令当场是错的。回归里这两条**不许借 `<p>` 补边界**
  (样本写成 `<p>…</p><pre>…</pre><p>…</p>` 时 `<p>` 会替它遮住这个缺口)。
- **空白折叠要赶在插标记之前做**,否则连自己插的换行一起折叠掉。逐个文本节点替换时判
  `type(x) is NavigableString` 而不是 `isinstance` —— `Comment`/`CData`/`Doctype` 都是它的子类,照样替换会把
  注释内容搬进正文。
- **实现里不许有递归。** `find_all` 和 `get_text` 都是迭代的,畸形 HTML 嵌套几千层只是慢,不会
  `RecursionError` 把整个订阅源的解析带崩。

### 正文类型分流(`body_text`)

- **先问正文是什么类型,再决定怎么解析**(`body_text(value, kind)` 是唯一入口,`entry_body` 负责把每份值和它
  自己那份类型一起取出来)。**纯文本里的换行就是内容**,套上 HTML 空白折叠(`_WS.sub(' ', …)`)会把
  Atom `type="text"` 的分段全抹平,译文、vault md 和阅读页一路继承。纯文本只做最轻的归一(`_plain_lines`:
  统一行尾、去行末空白、三个以上连续换行并成一个空行)。
- **类型要跟着值一起取**:`content` 用 `content[i].type`、`summary` 用 `summary_detail.type`,各有一份,不能
  只认一个。
- **分流只问类型,不看内容长什么样。** 别往 `_is_plain` 里加「内容里有标签就按 HTML 处理」那种嗅探 ——
  「这段文字能被解析成标签」证明不了作者标错了类型:`List<T>`、尖括号写的链接、字面 HTML 示例全是这个形态,
  正是作者声明 `type="text"` 要原样显示的东西。嗅探会把 `<T>` 当标签删掉、真实段落再按 HTML 规则折叠;正文
  只有 `<script>alert(1)</script>` 示例的文章会被 `plain()` 的脚本清理整个掏空,`parse_feed` 当场抛
  `FeedError`,**文章有正常标题和链接却收录不进来**。feedparser 对 RSS 的裸 `<title>` 和 `<description>` 给的
  是 `text/html`;`text/plain` 只出现在 Atom 显式 `type="text"` 和 Atom 不写 type 时,两种都是作者的明确声明,
  不是错标。
- **类型取不到就按 HTML 走,并且容忍 `None`**:content 与 summary 并存时 feedparser 给的
  `summary_detail.type` 就是 `None`(那条路 content 先返回、走不到,但别让它崩)。**反过来钉一边**:类型说是
  HTML 就照样剥标签,别把分流判反。
- **标题和作者走 `oneline`**(plain 之后把换行压成空格):它们是单行字段,`<br>` 在正文里该换行、在标题里只
  该是一个空格。**它也要带上类型** —— 纯文本标题同样不该被当 HTML 解析。

### Markdown 原文(`markdown_source`)

- **能明确取得 Markdown 原文的入口绕过 HTML 转纯文本**:GitHub 仓库 README/Markdown 文件、直接的 Markdown
  文件链接,以及明确返回 `text/markdown` 的网页。标题、代码围栏、列表和表格本来就有明确语法,先转纯文本再靠
  阅读器猜结构会丢失这些边界。
- **普通网页只增加 Accept 协商,不靠正文形状猜类型。** `markdown_source` 是独立的采集分流,不改 `plain` /
  `body_text` 的通用契约;普通 HTML 中的字面尖括号仍按上面的约束处理。
- **沿用原有公网校验、响应大小与时间预算;失败回退现有提取。**
- **订阅只增强新条目,不覆盖已有记录、不悄悄重译。**
- **开启正文补抓的源留到补抓阶段取一次**,避免重复请求,或让后一次 HTML 回退覆盖已取得的 Markdown。

### 存量与相邻两块

- **存量不会自动修复。** `registry.put_items` 是 `ON CONFLICT(key) DO NOTHING`,已入库的条目再抓到也不更新,
  改这里只对新条目生效。要修存量只能重新抓(feed 里早已滚出去的条目救不回来),且 body 一变 `content_hash`
  就变,会连带触发重译和重新导出 —— 那是一笔要单独决定的模型开销。
- **阅读页(`/doc/`)正文里剩下的尖括号一律按字面文字显示**(`kb/web/pages.py` 的 `_DOC_LITERAL_JS`),前提
  正是这里的契约:vault 里文章正文已经是纯文本。不是关掉净化;不许改成渲染前整份 md 预转义(代码围栏里的内容
  是字面量),也不许在导出那一侧转义(md 是事实来源);只改这一页,`core.js` 的 `mdHtml` 不动;
  `renderer.html` 的入参 marked v12 给字符串、v13 起给 token 对象,两种都接住。内联 `<script>` 里那份 JSON
  的 `<` 一律编码成 `<`(`_script_json`),不是只防 `</script>` —— 否则整段脚本不执行、阅读页只剩标题。
  完整条目见 `doc-reader.md`。
- **大V观点那一档不显示标题,别再加回来**(`sources.js` 的 `renderSourceItems`):判据是条目自己的
  `content_kind === 'post'`,不是当前视图;正文提成 `.source-excerpt.is-post`;等翻译那一档照旧显示状态文案;
  `.source-entry-title` 要 `white-space: normal`。完整条目见 `source-cards.md`。

回归 `tests/test_feed_plain.py`。
