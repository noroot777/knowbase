# 来源面板的条目卡片

管 `kb/static/js/sources.js` 的 `renderSourceItems`(条目卡片)与阅读弹窗的标题显示,以及配套的
`.source-entry-title` / `.source-excerpt` 样式。

## 硬约束

- **大V观点那一档不显示标题,别再加回来**(`renderSourceItems`;阅读弹窗同理)。推文没有「标题」这回事:
  采集器把正文前 500 字符原样当成 title(`x_browser._entry` / `x_feedgrab._entry`;走 HTTP 的专用订阅链接走
  `fetching.parse_feed`,源没给标题时回退成正文首行)—— 显示它就是卡片上同一句话连着读两遍,而且标题那个
  `<button>` 继承 base.css 的 `white-space: nowrap`,一条长推文会直接撑出卡片右边界。作者和时间留在 meta 行上,
  「这一条是谁什么时候发的」不会丢。
- **判据是条目自己的 `content_kind === 'post'`,不是「当前视图是不是 social」。** 要回答的是「这一条内容有没有
  标题」,那是内容自己的属性;今天 `sourceKind === 'social'` 和它逐条等价(social 来源的每一条都是 post),但
  同解是会变的。**反过来钉一边**:页脚那句「社交观点 / 订阅正文」问的才是来源,照旧按视图走。前端这道判断的
  前提在采集器那头:两条 X 采集器和走 HTTP 的那条都要给出 `content_kind`,它变了页面上看起来只是「标题又
  回来了」。
- **去掉标题之后正文从 muted 的「摘要」提成次要正文**(`.source-excerpt.is-post`,`--ink-2` + 15px)。它成了
  卡片上唯一的内容,继续按辅助信息显示的话整列卡片全是次要信息、没有主体。**反过来钉一边**:RSS 那一档照旧
  是 muted 摘要。
- **等翻译那一档照旧显示那行状态文案**(`.source-entry-name` 的「外文内容，正在等翻译」)。它回答的是「这张
  卡片为什么没有内容」,不是「这条内容叫什么」;去掉它只剩一行小字,和一条正常推文几乎分不出来。
- **展开阅读只剩页脚那一个入口**(页脚按钮上写着「展开阅读」),标题不再是入口,别为了「可点」把标题加回来。
- **`.source-entry-title` 要 `white-space: normal`,对三类来源都成立。** base.css 给所有 button 设了 nowrap,
  而这个「按钮」是一整行标题 —— nowrap 之下旁边那句 `overflow-wrap:anywhere` 不起作用,中文标题又一个空格
  都没有,长标题照样撑出卡片。大V观点那一档已经没有标题,这条是给另外两类兜底的。
- **探针的断言先验后果**:「有没有东西画到卡片外面」「正文一个字没少」「正文的第一句只出现一遍」排在「DOM 里
  还有没有那个元素」前面 —— 只验元素在不在的话,一个把标题藏起来却仍然撑开卡片的实现(visibility/opacity)
  也能全绿。

回归 `tests/test_source_post_title.py`、`tests/source_post_probe.mjs`。
