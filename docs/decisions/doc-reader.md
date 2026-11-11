# 文章阅读页的正文渲染

管 `kb/web/pages.py` 的 `/doc/` 阅读页:副标题外链文案、正文里尖括号的显示(`_DOC_LITERAL_JS`)、
正文嵌进内联 `<script>` 的编码(`_script_json`)。

## 硬约束

- **副标题那个外链一律写「原文」,不许写来源的名字。** vault 里有九个原始来源,写死某个来源名会让一条 RSS
  条目在阅读页上挂着别家的名字、点过去却是另一个站。**也不许改成按来源分支写几套文案**:那是在这一页再立
  一份来源名口径(人话标签那份在 `kb.daily._SOURCE_LABEL`),下一个新来源照样会漏;站内另外两个入口
  (`index.html` 的 `reader-src`、订阅阅读器的「打开原文」)本来就只写「原文」。回归要**两种来源各一条** ——
  只验 RSS 那一条的话,「按来源分支」的实现照样全绿。
- **vault 里文章正文按契约已经是纯文本,所以正文里剩下的尖括号一律按字面文字显示**(`_DOC_LITERAL_JS`:
  `marked.use` 把 html token 转义掉)。RSS 走 `kb/feeds/fetching.py` 的 `plain`/`body_text`、公众号走它自己的
  转换器,两边都把标签剥干净了,正文里剩下的 `List<T>`、`<dependency>`、`<system-reminder>` 全是作者写的示例
  文字。交给 marked 默认行为的话它们被当原始 HTML 送进 DOMPurify:`Use List<T>` 显示成 `Use List`,整段只有
  `<script>alert(1)</script>` 的那篇正文一片空白 —— 而同一篇在订阅面板上(`sources.js` 的
  `renderSourceReader` 用 `textContent`)一个字不少,**换个阅读入口内容就少一截**。代码围栏里的 marked 本来
  就当代码显示,不受影响。
- **不是关掉净化,DOMPurify 照旧过一遍。** 改的只是「原始 HTML 怎么渲染」:html token 转义成字面文字,压根
  没有原始 HTML 送到净化器面前,比原来更严。代价是正文里真有一段想渲染的 HTML 时也只显示文字 —— 有意的取舍:
  契约说它不该存在,而「示例文字静默消失」比「示例文字照显示」坏得多。
- **不许改成「渲染前把整份 md 里的尖括号先转义掉」。** 那一刀落在 markdown 解析之前,而代码围栏里的内容是
  字面量:`&lt;script&gt;` 会原样显示成这几个字符,照着复制的命令当场是错的。转义必须发生在 token 层,只对
  「被认成原始 HTML」的那一段生效。
- **不许改成在导出那一侧转义**(`sync.export` 写 md 时)。md 是事实来源:索引/FTS 读的就是它,写成
  `List&lt;T&gt;` 之后全文检索 `List<T>` 再也命中不了;而且那只覆盖 RSS 一个导出器,公众号存量照旧坏着。
  阅读页这一侧改一次,存量和未来、两个管道一起好,不动 md 一个字节、不碰 `content_hash`、不触发重译重导出。
- **只改这一页。** `kb/static/js/core.js` 的 `mdHtml` 渲染的是模型写的 markdown(问答回答、日报正文)和条目
  正文,不是剥过标签的文章原文;日报出处链接那套裁决器(`kb/daily_refs.py`)的方言是按它逐位对齐的
  (`html=True`),动它等于让那份对齐失效。
- **`renderer.html` 的入参两种都要接住**:marked v12 给字符串、v13 起给 token 对象。拿错了是抛异常、正文
  整个空白。
- **正文是嵌进页面内联 `<script>` 的,所以那份 JSON 里的 `<` 一律编码成 `<`**(`_script_json`,`md_json`
  和 `path_json` 共用它),**不是只防 `</script>` 那一种写法**。HTML 的脚本数据状态里,`<!--` 之后再出现
  `<script` 会把分词器推进「双重转义」:那之后的 `</script>` 不结束这个 script 元素,页面末尾全被当成脚本
  内容吞掉 —— 整段脚本一行都没执行(`MD` 没定义、字面 renderer 没注册、正文渲染、纯文本降级和片段收藏全都没
  发生),阅读页**只剩标题**。**放进 markdown 代码围栏里不管用**:故障发生在 markdown 解析之前(HTML 文档的
  内嵌 JSON 那一层)。`<` 全编码掉之后原来那条 `</` 特判被它涵盖;`<` 是合法 JSON 转义,`JSON.parse`
  回来还是同一个字符串,md 一个字节不变。
- **已知遗留:两张图谱页是同形状而没动的**(`scripts/wiki/catgraph_page.py` 只防 `</`、
  `scripts/wiki/build_graph_html.py` 一个字都没防),它们内联的数据里也有文章标题和项目简介这类外部文本。
  不在正文保真链路上,而且改完要重建产物才看得出来(`./kb.sh graph`,从 worktree 跑会拿空库覆盖好页面)。
- **判据不能只是「md 文件里能找到这串字符」** —— 那一关原来就是过的,丢字发生在渲染。回归比的是订阅面板
  展开阅读与同一篇 `/doc/` 页**两边的可读内容逐行相同**(空白规则本来就不同,比的是有没有少字),并钉住:
  段落结构没塌、正文里没有可执行的 script 节点、innerHTML 里没有裸标签、**整段内联脚本真的跑到底了**
  (`typeof MD === 'string'` 且 `#snipbtn` 挂上了 —— 脚本被吞掉时第一个消失的就是它)、围栏里写着脚本开头的
  那篇照旧按代码显示且后面的段落还在。**反过来钉一边**:正常 markdown 照旧渲染成元素(标题/列表/外链/行内
  代码/围栏/表格)。序列化那一头另有不要浏览器的早期信号:不许留裸 `<`、`json.loads` round-trip 不变。

回归 `tests/test_reading_literal.py`(沙箱 `tests/serve_reading.py`)。
