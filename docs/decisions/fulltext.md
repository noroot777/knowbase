# 聚合源的正文补抓(kb/feeds/fulltext.py + readable.py)

管 feed 只给跳转壳时顺着原文链接补正文的那条链:`kb/feeds/fulltext.py`(队列、计次、写回)、`readable.py`(正文提取器)、
`grab_page.admit` / `page_gate.py`(准入)、`markdown_source`、`scripts/feed_fulltext_recheck.py`(存量复查)、
`scripts/feed_held_cli.py`(挂起的人工出口),以及提取结果与输入版本绑定那一族(`kb/extract.py` 的
`_input_moved` / `commit_extraction`)。

## 硬约束

### 开关、来源能力与资格

- **feed 只给一个跳转壳时(标题 + 域名 + 得分),顺着原文链接把正文抓回来。** 按壳入库的话 vault 里那篇 md 没有内容:
  检索搜不到、打标判不出实体、日报里只剩一行标题。
- **开关是订阅级的、默认关**(`subscriptions.fulltext`):对本来就给全文的源再抓一次,是拿启发式提取的结果换作者亲手给的
  全文,纯粹的降级。`defaults.json` 里**只标了 HN Buzzing** 一条,别的一个都不顺手打开(它改变的是采集行为和模型开销,
  不该替用户决定);那段只对新库跑,存量库要在面板上点一下。**给 `defaults.json` 加字段必须同时改那条 INSERT**,
  否则 JSON 里那个值一声不响地丢掉。
- **独立一列,不放 `config`。** 换链接时 `save_subscription` 的 `reset` 会把 config 整个清空 —— 那是采集进度该有的下场,
  用户对这条订阅的配置不该因为改一次链接被静默关掉。
- **「这一类条目的正文该不该由通用的 HTTP + 提取器去它外链那一页上取」的判据只有一份**,两种形状同源:布尔
  `permits_link_body()` 给采集期、准入检查、分支选择和订阅那一侧(`_eligible`、`markdown_source.enrich`、
  `browser_capture.target`、`feed_fulltext_recheck._plan`、订阅保存与编辑表单);**SQL 片段 `link_body_sql()` 给真正写库的
  那几条 UPDATE**(判据待在写语句自己的 WHERE 里)。默认关闭,RSS / 网页专栏 / 手动收录显式开放。
- **`SourceType` 上关于「正文从哪来」的位有两个,问的是两个不同的问题,别混成一个许可位。** `body_from_link` 问通用那条路;
  `url_is_origin` 问**这一行的 `url` 指向的是不是它自己的原文**(`permits_origin_body()` / `origin_body_sql()`),落点是人工
  重抓那条路(`grab_store.replace`、`grab_api._recover`、`x_article_backfill.apply_one`)。两者在 RSS / 网页专栏 / 手动收录 /
  简报上答案一致,**在大V观点上分叉**:推文进不了补抓队列(通用提取器对 x.com 无效),但它的 `url` 就是它本人的永久链接。
  混成一个,一边是静默覆盖正文(简报里一条简讯被外链那篇 README 顶掉),一边是静默收走推文残片唯一的人工出路。
  **两位都默认 False**:新增来源在没人想清楚之前不许可(漏报只是少一条出路,误报是静默覆盖、不可恢复)。整张取值表钉在
  `tests/test_fulltext_capability.py`。
- **判据不许靠「记得在每个入口调一次」落实,那是一张人手名单。** 名单由 `tests/test_link_body_entries.py` 维护:它扫 `kb/`、
  `scripts/` 下每一条写 `body` 的 `UPDATE feed_items`,要求逐条声明内容从哪来,**声明集合不等就红**,而且逐函数比
  「**哪一道**闸各几条」,不只比「带没带」(人工重抓那条路挂上通用路那道闸,只比有无时恒绿)。删掉某条的闸会红,
  **给备份恢复那一支加上闸也会红**(那一支要把原文原样装回不许可来源,带闸之后 rowcount 恒 0,存量复查那条出路整条
  失效)。**一处没接上就崩一条内容、而且不可恢复**(公开接口 `POST /api/grab {"refetch": true}` 就够得着)。残留盲区
  一处:`_fail` 的 SET 列表在 Python 里拼,扫描器看不见。不许可来源 × 每一个入口的集合级回归在
  `tests/test_fulltext_capability.py`;**新增入口加进那条用例,别再加实例级的红。**
- **「这一条现在还该不该等全文」只有一份判据**(`fulltext._eligible`),补抓队列、挂起待办、人工恢复、翻译闸门四处都过它。
  它同时核对条目和归属订阅的来源能力,旧库误开的 `fulltext=1` 不授予资格;一条内容同时属于几条订阅时**任意一条开着
  就算有资格**(补到的正文对另一条同样有用),关掉最后一条或把订阅整条删掉(删订阅保留已收录条目)就不再等全文。
  **也不许反过来替用户把那个开关打开。**
  - **资格那一道要排在翻译闸门(`unsettled_sql`)整个并集外面,不是某一半边。** 只在「还排着队」那半边问的话,关掉补抓
    或删掉最后一条归属之后,那一条落进没有出口的夹缝:翻译永久当它「正文还没定下来」、英文摘要再也不译,待办按资格
    排除它、面板上看不见,人点恢复以 `released=0` 拒绝。
  - **资格是读的时候问,不是写的时候固化。** 「关掉开关就把那一列清掉」只盖住一条 PATCH 路径,删订阅那条路照旧留在
    夹缝里;两条归属只关一条时还会把仍要正文的那一条清掉。
  - 不适用来源的原摘要可正常翻译,既有挂起记录不删除。订阅保存拒绝显式开启不适用的开关,省略该字段的编辑把旧误开值
    收敛为关闭;默认订阅种子同样受能力约束。编辑表单隐藏并禁用不适用的开关及说明,切回支持的来源时恢复;订阅行不显示
    失效的补抓标记。
  - 回归 `tests/test_admit_three_ways.py`(判据落在「摘要到底译不译」,关开关、删订阅两条路各钉,反面也钉:还有别的
    归属开着就照旧等全文)。

### 队列、计次与一轮的预算

- **这一步排在翻译之前**(`FeedCollector.materialize`)。反过来是先按壳译一遍、补上正文再译一遍,同一条内容买两次模型
  调用,而第一份译文随后被 `_save` 丢掉。
- **还排在补抓队列里的条目既不翻译也不导出**,两边各认一次本模块的 `queued_sql`(`translate.queued_sql` 里
  `AND NOT (...)`、`sync._export` 里收窄 base)。队列判据只有这一份:①属于某条开了补抓的订阅;②`fulltext_at` 空;
  ③`fulltext_hold=''`(没挂起);④`fulltext_tries < MAX_TRIES`。**出口就是 ④**:试满仍抓不动的按 feed 原本那份壳走完翻译
  和导出 —— 一个付费墙后面的链接不该让这条内容永远进不了知识库。**这里不像翻译那样留「整个被跳过」的开关**:补抓不需要
  任何配置,抓不动会自己计次出队。
- **`sync._export` 里收窄 base 的那一句必须排在所有统计之后。** 那几条统计语句各只带 `kind` 一个占位符,在它们之前往
  `args` 里追加,绑定数对不上,整个导出阶段抛 `ProgrammingError`。
- **失败分两类计次,判据只有 `fulltext._final` 这一份。**
  - **再抓也不会变的,当轮收场**:对方自己说它拦了(`Gated`)、答的不是网页(`Unreadable`,即 `readable.html_problem`)、
    明确的 4xx(`FeedError.status`,408/425/429 除外)、以及抓到一页却提取不出正文。`_fail(settle=True)` 把
    `fulltext_tries` **一次记满**,这一条当轮离开队列、按壳走完翻译和导出,**不判红**(`_new_failures` 只认还留在队列里
    的),导出说明里如实列一句「N 条读不到原文」。原因在那个地址上、不在这一次请求上:让它再占两轮,多出来的只有连着
    几天的同一个红点。
  - **拿不准的照旧一次一次计**:超时、连不上、解析不到、限流、5xx、不带状态码的 `FeedError`。这一轮没抓到照旧判红,
    试满 `MAX_TRIES` 才按壳入库。**往 `_final` 里加一类之前先问「下一次请求会不会不一样」**,答不出来就留在这一档。
  - **「记满」不另立一列**:离开队列、按壳导出、不判红、人把额度还回去(`exhausted_sql`)这四处认的都是
    `fulltext_tries >= MAX_TRIES` 这一个口径。挂起(`Unconfirmed`)是另一个维度,照旧不计次。
  - `summary['settled']` 和 `held` 一样是**加一个说明**(它是 `failed` + `empty` 里当轮收场的那几条),这几条不进
    `summary['errors']`。
- **提取不出来不是故障,是「这一页我们读不懂」**:保留原本那份壳、条目当轮按壳入库(`fulltext_tries` 一次记满,同一页
  再抓一次提取器看到的还是同一页)。宁可少补一篇,也不能把导航栏当正文译了写进知识库(花模型钱,还污染检索)。
- **一轮补抓只由墙钟预算(`ROUND_SECONDS`)封顶,不设条数上限。** 到点没轮到的留给下一轮、不算失败、不扣额度。
  「一轮最多 20 条」(`KB_FULLTEXT_MAX_ITEMS`)已退役,别加回来:HN Buzzing 一次同步进来四五十条壳,超出的那些一次都
  没试过就挂成「待补抓」,面板上却只有真失败那一条的报警。显式 `limit` 只给限量调用方,常规同步不传。回归
  `tests/test_fulltext_round_budget.py`。
- **失败过的优先**(`ORDER BY fulltext_tries DESC, fetched_at DESC, key`)。升序的话重试永远排在「从没试过」后面,几百条
  积压下要几十轮才轮得到;`key` 收尾是为了定序(`fetched_at` 只精确到秒)。
- **`subscription_items` 要一条按 `item_key` 的索引**(主键是 `(subscription_id, item_key)`,按 item_key 查用不上)。队列
  判据对每一行各查一次归属,没有它就是逐行全表扫。
- **`scripts/feed_trim_history.py` 的 `pending_translation` 要把 `translate.queued_sql()` 那段 SQL 真的拿去查(所以它收一个
  `conn`),不在 Python 里照着抄条件。** 照抄的那版认不出「还在等正文」那一档,会把它们当成排在翻译队列里**不可逆删除**。

### 准入:这一页能不能当正文写进库

- **「这一页可以被确认为正文、写进库里」那一道,补抓和手动收录两条链路共用一份**(`grab_page.admit`:提取 + 判据,**连
  先后顺序一起**;判据表和每一道的理由在 `link-grab.md` 第一节)。补抓这头直接拿 `extract_or_reason` 的结果当正文的话,
  一张够长的验证页 / 登录墙会被 `_save` 写进 `body`、写上 `fulltext_at`、退出重试队列,**这一档不可恢复**(后面任何一轮
  同步都不再碰它,「重试失败项」也不碰 `fulltext_at`)。
- **结论分三档,不是「收 / 不收」两档**(`grab_page.Admission`:确认为正文 / 确定关卡 / 证据不足)。把后两档合成一档,
  等于同时断言「份额未达线 ⇒ 这就是正文」和「份额达线 ⇒ 对方拦着你」两件没有证据的事。
  - **确定关卡**(①-⑤:关卡响应头、路由、页面真挂着的关卡组件、生效的登录墙、页面自己的标题)说得出「对方拦着你」,
    抛 `fetching.Gated`,**当轮收场、按壳入库**(`_final`)—— 一道验证页后面的链接不该让这条内容永远进不了知识库。
  - **证据不足**(⑥-⑧:份额、拒绝说明样板、内容确认不了)只说得出「我没能确认这一页哪一段是正文」,抛
    `fulltext.Unconfirmed`,把那半句话记进 `feed_items.fulltext_hold`,**一次就挂起**等人看一眼。写库那一下两档一样严
    (都不写),差别只在落地。
  - **拒绝的那一下一个字节都不改**(两档一样):壳留着、`content_kind` 还是 `summary`、`fulltext_at` 不写。
  - **两档都抛,但不是同一个异常**(`FeedError` / `Unconfirmed`):「抛」保证走 `_fail`,失败明细连同「不再抓取」的句柄
    一起进面板(`sync._export` 的 `fetch_bad`)。`Unconfirmed` 是 `FeedError` 的子类这件事当前没有可观测后果(`fetch_one`
    唯一的生产消费方 `fetch_pending` 捕的是 `except Exception`),是留给将来 `except FeedError` 的安全默认 —— **别把它当
    成一道判据,也不给它写只验 `issubclass` 的红。**
- **该放行的必须照旧放行**:讲关卡的正经文档(地址里带 `cloudflare-challenges`、`<pre>` 里印着那段编排脚本)、评论区挂
  通用验证码小组件的文章、`<template>` 里的登录 demo、页眉常驻的登录框、正文里引一句那种提示的文章。这条批量链路没人在
  旁边看着,误拒一次就是几百条订阅内容集体按壳入库。
- **① 响应身份是唯一一道不靠页面文字的判据,它住在传输层**(`fetching.request` 一拿到响应就问
  `page_gate.response_reason`,认出来抛 `Gated`)。表只有关卡**决策**响应头这一张:`cf-mitigated` / `cf-chl-bypass` /
  `x-amzn-waf-action` / `x-sucuri-block`,值只要求非空、不枚举(枚举等于留一个「新值没进表就漏放」的洞)。
  - **不许放在格式分派的下游。** 两条链路各有两个更早的成功出口(专用原文抓取 `markdown_source.fetch`、`Content-Type`
    协商 `from_response`),放在下游时一个带 `cf-mitigated: challenge` 的 200 响应会把拒绝说明收成正文。出路不是四个出口
    各补一次判断:**响应身份与正文是什么格式无关,格式声明不该撤销更硬的证据。**
  - **关卡必须穿透「换条路试试」那一层。** `markdown_source.fetch` 把普通失败吞成 `None`,但 `Gated` 要 `raise` ——
    吞掉只会让主路拿同一个站点再敲一次门,任何一次「恰好没带关卡头」都会把拒绝说明收成正文。手动收录那一侧,专用抓取
    那一行要和通用抓取**共用同一道错误转换**(落在 `try` 外面的话 `Gated` 逃出 `grab()`,前端收到纯文本 500)。
    **回归钉的是敲门次数,不是「最终被拒」**:只验后者的用例对这一道不敏感。
  - **一个「CDN 在场」的证据都不许进那张表**(`cf-ray`、`server: cloudflare`、`x-datadome: protected`、
    `server: AkamaiGHost`)—— 它们在正常文章的响应上常态出现,进表等于按「这站挂在 CDN 后面」整批拒稿。判据同
    `_GATE_ROUTES`:只收「对方这次真的拦了才会发」的。
  - **状态码一个都不算关卡身份,`response_reason` 只问响应头。** 没有关卡头的 429 是限流、503 是对方不可用,说成「要过
    一道验证」会把人指向一件他做不了的事,还让 `request` 那句「服务限流,请稍后重试」不可达。状态码的分类留在 `request`
    自己的话术里;关卡头认出来时话术换成 `page_gate.SAY_REPLY`(**表和话术只有一份**),4xx/5xx 后面附 `（HTTP nnn）`。
  - **`verdict` 里那一道是冗余带,不是唯一一道**:交进来一份 HTML 加响应头的人不一定经过了传输层(浏览器通道、测试
    夹具)。两处同一张表、同一句话。
- **⑥ 份额判据的句界(`_SENTENCE`)要切 `. ` 并要求它后面跟空白**(`(?<=[.!?;])\s+`;CJK 句读不要求空白)。不切的话
  英文的一个自然段算一句,份额随排版翻转,两侧都漏:提到强措辞的正常英文教程被拒、把拒绝说明页六句话各自分段就漏放。
  代价:英文验证页的份额落到线下,由 ⑤(标题)接住。
  - **份额按句数算,不许换成字数占比**:必须放行的那篇「正经讲 captcha 的文章」按句数 0.50、按字数 0.681,换成字数当场
    越过 `_GATE_SHARE` 误拒。(⑦ 反过来按字数,它问的是「样板占了多少篇幅」。)
  - **也别把 `_SENTENCE` 里的 `\n` 去掉**:英文正文没有 CJK 句读,去掉换行整篇算一句、份额二值化,凡提到一次强措辞的
    英文文章全部被拒。
  - **不许用文字量、去重长度或段落形态给 ⑥ 开豁免。** 那三样只证明「这里有多少字」,证明不了「这一页没在拦正文」:
    开过的豁免把一张句句不同的纯文字拒绝说明页收成了正文。那一类页面由 ⑦ 接住。
- **⑦「这一页是一张访问被拒绝的说明」那张表小而极稳、按占比算不按命中次数**(`_refusal_share`,口径和理由同
  `readable._LEGAL`)。拒绝页的 ⑥ 份额比必须放行的文章还低,分得开它们的是**另一道判据**,不是一条更准的线。
  - **进表的必须是「这一次请求被拒了」那句状态播报本身,不是话题词**:`denied`、`security policy`、`captcha` 这类单词
    一个都不许进,只收整句样板(如「your request was blocked by the security policy configured for this website」)。
  - **它的结论是「证据不足」而不是「确定关卡」,这一条不许松。** 一篇真讲拦截页、原样引着样板句的技术文章(占比 0.322)
    和一张真拒绝页(0.833)在文字上只差一个占比;说成「对方拦着你」是替用户下一个我们并不知道的判断。
- **Markdown 那条路不过这道准入**(`markdown_source`:只认 GitHub README / `.md` 地址,或响应自己声明 `text/markdown`)。
  关卡页回的是 HTML,落不到那条路上 —— 显式边界,不是漏掉的一道。
- **明确的 Markdown 原文先于网页提取**(`markdown_source`):GitHub README / Markdown 文件、直接 Markdown 链接与明确的
  Markdown 响应保留源格式。优先请求和 HTML 回退共用单次预算,二进制或 HTML 冒充的 Markdown 不接收;通用 HTML 提取契约
  不变。
- **调用方那道长度上限必须在 `admit` 里面生效(`limit=`),不许拿到正文之后再截。** 判据要落在最后真写进库的那一份上:
  先判后截的话,一张开头复读几万字的页面过得了 ⑥,截到 `MAX_CHARS` 之后落库的几乎全是重复。事后补一道检查不算修
  (上限和判据就在两处各写一遍)。补抓那一侧 `limit=None`(原样入库)。
- **回归按「期望正确的结果」写,不许拿 `expectedFailure` 把误判写成预期;结论和判据那一层都要钉**(只验结论的话,份额
  又开始随排版抖而两种排版恰好落在同一侧时照旧全绿)。回归 `tests/test_fulltext_admit.py`、
  `tests/test_admit_three_ways.py`。

### 挂起与人工出口

- **挂起这一档不扣确定失败那份预算,`queued_sql` 的 ③ 和 ④ 是两件不同的事。** ④ 是「对方真的拦着 / 真的连不上,试到
  第三次就认了」的预算;③ 是「我**没能判断**这一页是不是正文」—— 再敲同一扇门答案不会变,扣预算的后果是三轮之后
  **静默**退回摘要,面板上只有一句「订阅摘要」。回归按**请求次数**钉:连跑 `MAX_TRIES + 1` 轮同步,原文只该被请求 1 次。
- **`fulltext_hold` 那一列只有三件事动得了它,`_fail` 的 `hold` 参数就是这三值。**
  - **非空**(`Unconfirmed`)= 判出证据不足,写进去、挂起;
  - **`''`**(`Gated`)= 查清了,待办跟着清掉(否则 `held()` 里攒下一堆已查清的行,人就不再看那个列表)。`_save` 成功时
    一起清(留着会把一条已补到全文的条目列成待办);
  - **`None`(缺省)**= 超时、连不上、对方 500、提取器交白卷 —— 什么都没查清,**那一列原样不动**。一次尝试的结果不能
    充当正文身份的最终结论:当成「已判清」的话 hold 归空、`held()` 变空、站点恢复之后一次请求都不发。
- **「证据不足」照旧计进 `summary['failed']`,另外多记一笔 `summary['held']`。** 它确实没补到正文,失败明细照旧列出它;
  `held` 是加一个说明(「其中 N 条看不出是不是正文,已挂起等人看一眼」),不是换一种分类。
- **翻译那道闸门问的是「正文定下来了吗」(`unsettled_sql`),不是「还排着队吗」(`queued_sql`)。** 挂起的条目不在补抓
  队列里,但手里仍是跳转壳;拿 `queued_sql` 当闸门,它一挂起当场进翻译队列,壳被译一遍、按文章导出,正文真补上之后
  `_save` 把译文丢掉重译,同一条内容买两次模型调用。**导出那一侧刻意不用它**:挂起的照旧按壳导出,和「试满额度降级
  出队」一个待遇,正文后来补上时 `content_rev` / `extract_stale` 会让它重新导出。
- **人工出口得是人真点得到的东西,落了盘的状态不算出口。** 判据只有一份(`fulltext.held` / `fulltext.release`),两条路都
  过它:`GET /api/intake/{kind}/held` 列出来、`POST /api/intake/{kind}/held/release` 放回队列(`keys` 空 = 全部);
  `./kb.sh held [来源]` / `./kb.sh held --release <key>...` / `--release-all`(只读库,不起服务、不发请求)。
  - **恢复那一下不抓,下一轮同步才抓**:立刻跑一轮要占住 `pipeline`,绑在一起只会让 409 把恢复一起拒掉。
    **报实际写入结果**:给了 5 个 key 只放回 3 条就说 3。
  - **`./kb.sh held` 用主项目那个解释器(`proj_py`),不许用 `BOOT_PY`。** 后者是给只用标准库的引导脚本准备的,指向
    采集器那个 venv,而这个脚本 import `kb.feeds.fulltext` → bs4 / httpx / feedparser,在正常的双环境安装上直接
    `ModuleNotFoundError`(开发机的 worktree 恰好没有 `collector/.venv`,所以直接跑脚本的回归看不出来)。
  - **那条命令不许套 `env -i`**(`CLEAN_ENV` 那一族是起服务用的):它会把 `KB_DATA_DIR` 一起清掉,**静默**去读仓库内
    的 `data/`,显式隔离过数据目录的人看到一句「没有挂起」。
  - **范围要约束写入本身。** HTTP 端点把路由上的 `kind` 传给 `release(keys, kind=)`(路由名合法不等于请求体里每个
    key 都属于它);**CLI 那一侧刻意不传** —— `--release <key>` 文档写明按 key 跨来源,那是有意的契约。
  - **`release` 的 WHERE 里要有 `fulltext_hold<>''`**,否则已恢复过的、没挂起过的也一律报成功(同一个 key 给三次报
    `released=3`)。同一个 key 在一次调用里重复出现先去掉。
  - **来源面板上没有这一档自己的按钮**,出口就是上面两条(「问题与待办」那一侧的搁置与点名重试见
    `intake-diagnostics.md`);代码注释和文档里别写成「面板那颗按钮」。
- **`release` 要挡得住已经在路上的那一轮:它开一个新的抓取代次。** `feed_items.fulltext_gen` 是 `work_version` 的
  第五道,`release` 和 `reopen` 的耗尽那一支各把它加一 —— 否则 `release` 之前发出去的请求回来之后照旧写得进去,把 hold
  重新写上、还扣一次额度。**代次独立于内容修订号**:放回队列不是换内容,`content_rev` 不许动。回归
  `tests/test_fulltext_work_identity.py`(反面:放回之后那一轮照旧写得回去)。
- **`release` / `reopen` 还认「人看着的那一世」**(可选的 `lives`,口径在 `kb/intake_diag/warrant.py`):按钮或点名意图说
  的是当时那一条,中间它被清理删掉又从同一链接收回来时,放回队列会落在新一世上。带了就 AND 进 UPDATE 自己的 WHERE,
  `rowcount==0` 即拒绝;**没带照旧**(CLI 按 key 跨来源的契约)。

### 提取器(`readable.py`)

- **提取器自己写,不装 readability / trafilatura。** 我们要的输出是**纯文本**,块级边界已经由 `fetching.plain` 定死;
  而且 `pyproject.toml` 一动 `uv run` 就要重建 editable 包。
- **`find_all` 是快照,`decompose()` 之前必须先问「这个节点还在吗」**(`_gone`)。bs4 把被销毁节点的 `attrs` 置成 None,
  嵌套的噪声容器(真实页面常态)会让后代再被碰时抛 `AttributeError`,整条补抓记成失败而页面本身好好的。
- **`header` / `footer` / `aside` 要看位置,不能无条件删** —— 只有落在 `<article>` / `<main>` **外面**的才是站点部件
  (`_DROP_OUTSIDE`);`<article><header>` 里是文章自己的标题、作者和日期。按 class 名剔噪声只对 `div` / `section` 做。
- **提取跑两遍,第二遍在第一遍读不出、或读出来的信不过时才有**(`readable.extract_or_reason` → `_extract(lenient)`)。
  按名字剔外围部件(`_noisy`)认的是 class 里的一截,而布局类的名字常常只是在说页面怎么摆
  (`content-sidebar-wrap`、`has-breadcrumb`、`overflow-hidden`、`field-label-hidden`、`widget Blog`):提取为空的页面里
  四成是正文连同这一层一起被剔了。第二遍对**装着页面大半文字**的那一层放行(`_wraps`,`_WRAP_SHARE`),其余每一道门槛
  原样再过一遍。
  - **「第一遍读出了字」证明不了读对了。** 正文那一层被剔掉之后,旁边一段够长的站点简介会被当成正文收下 ——
    错的内容照常入库、照常翻译,没有任何一处会报。所以第一遍**剔掉过一个装着页面大半文字的容器**时结果要复核,
    三道判据缺一不可:
    - **页面自己把正文圈在了那一大块外面就不复核**:第一遍选中的那块在 `<article>` / `<main>` 里,而那一大块是从圈
      外剔走的(文章旁边再长的 widget 区也是外围)。从圈**里面**剔走的不算 —— 圈在说它属于文章。
    - **第二遍选中的正文要出自(或含着)被放行的那一层**(`_SPARED` 记号)。两遍的结果不同还可能只是因为第二遍不读
      `hidden`:那时换过去就是拿一段不相干的可见文字顶掉流式渲染的正文。
    - **第二遍的结果大半得是第一遍没有的字**(`_adds`,`_NEW_SHARE`)。同一段话在页面上有两份时(藏着的干净正文和它渲
      染出来、夹着页面部件的那份 —— 实测 X 的单条推文页)两遍读到的是同一块内容,照旧用第一遍的。
    - 其余页面的第一遍结果一个字都不许变:不满足这三道的不换。
  - **不放行的三类**:自己就是成段文字却不是文章的(评论、作者卡、同意弹窗、订阅与推广,`_NEVER_WRAPS`);整个名字就是
    「我藏着」的(`_HIDDEN_NAMES`,`class="hidden"` 不放、`overflow-hidden` 放);靠属性声明身份的(`role`、
    `aria-hidden`)。往放行那一侧加东西之前先问:它占了页面大半时,会不会是一段不是文章的话。
  - **带 `hidden` 属性的元素只在第二遍剔**(`_strip(lenient)`)。第一遍剔会把流式渲染站点先放在
    `<div hidden id="S:1">` 里的正文剔掉(读得出的页面变成读不出);第二遍不剔,脚本渲染的页面上赢出来的会是藏着的
    备用文案。两遍取舍相反是因为代价相反:第二遍多剔的后果只是照旧按壳入库。
  - 回归 `tests/test_readable_wrappers.py`,夹具是真实页面的结构骨架(`tests/fixtures/readable/`,文字已换成占位词)。
    加样本用同目录的 `skeleton.py`,生成之后要人看一眼原页面的提取结果对不对。
- **页面大小那条线(`readable.MAX_HTML`)量的是「要建成树的那部分」,不是整份文件有多长**(`readable.markup_size`)。
  `<script>` / `<style>` 的内容整段只落一个文本节点、`_strip` 第一件事就扔掉,算进去等于拿一笔不会花的钱拒稿(绿泡泡
  文章页 3.74 MB 里 3.57 MB 是内联脚本)。**量它要用带状态的线性扫描,不许用一条无上下文的正则**:正则在没有闭合标签
  时退化成平方级(`GRAB_SECONDS` 只随 HTTP 请求走、拦不住本地正则),又认不出注释、属性值里的字面量 `<script>`、
  自闭合的 `<script/>`、引号没收口的开标签,把几 MB 真标记报成个位数字节。**不变量只有一句:扣掉的那部分不许超过真
  解析器会当成原始文本的范围,判不准只许多算、不许少算**;实现上要真走一遍标签流、按 html.parser 的规矩确认开标签收口,
  **不许靠多排除几个子串**。这一层两头用着,判据不挂在任何一个消费方底下。回归 `tests/test_readable_budget.py`
  (形态见 `link-grab.md`)。
- **「抓到了一页东西」不等于「拿到了正文」:版权声明和作者简介块要当成没拿到**(`readable.boilerplate_reason`,两道:
  授权措辞句子占比 ≥ `MAX_LEGAL_SHARE`(0.5),或开头是作者简介区抬头而整块 ≤ `MAX_BYLINE_CHARS`(1500))。这两种页面
  结构上完全正常,放过去就是补抓报成功、离开重试队列、接着买一次翻译,**不可恢复**。
- **署名不是作者简介,`_BYLINE_HEAD` 只认「这一块是作者简介区」的抬头**(`about the author(s)` / `author bios?` /
  `作者简介` / `关于作者`)。`written by` 不许进名单 —— 它是正常文章的标准开头,进了就把有署名的短文整篇拒掉。
  **判据是措辞,不是段落数。**
- **原文链接后面不是网页时按抓取失败处理,绝不把文件语法当成正文**(`readable.html_problem`,抛异常而不是返回空串 ——
  面板上要说得出是哪一类)。把 PDF 字节解成的乱码当正文,就是报成功、离开重试队列、拿乱码去买翻译,不可恢复。
  **三道,各管一类撒谎方式**:①**声明的类型**不在 `_TEXT_TYPES` 里;②**文件头**命中已知魔数(PDF 的首个压缩流常在
  几十 KB 之后,RTF / PostScript 整份都是 ASCII,NUL 那道对它们是瞎的);③头部有 **NUL 字节**,**而且拿 `decode` 真解
  一次之后它还在**(UTF-16/32 的正常文本每隔一个字节就是 `\x00`)。
  - **③ 的判据是「拿真正会用的那个解码器解一次」,不是另开一张编码白名单** —— 白名单和 `decode` 一漂,只带 BOM 不
    声明 charset 的宽编码页面就从「安全失败」变成「乱码当正文 + 成功退出队列」。
  - **`decode` 自己要认 BOM**(`_BOM_CODECS`,排在 HTTP charset 和 meta 前面);**UTF-32 必须排在 UTF-16 前面**
    (`\xff\xfe\x00\x00` 以 `\xff\xfe` 开头);UTF-8 的 BOM 也认(不认的话正文开头多一个 BOM 字符)。
  - `text/plain` 留在放行名单里(大量小站把 HTML 配成它)。BOM 和 charset 两样都没有的宽编码照旧安全失败(拦下并计次
    重试)。**不做「替换字符太多就判失败」**那种新启发式。
  - 回归 `tests/test_fulltext_binary.py`。

### 写回与并发

- **这一轮的结果只许写回它取样的那一版 —— 所有异步交付边界都带判据,而判据是「那一版的身份」,不是「正文还一样」。**
  补抓是「先 SELECT、再等网络、最后写回」,而同一行此刻可能被手动收录的「重新抓一次」换掉(`grab.replace` 跑在 HTTP
  请求线程里、不持这一轮同步的维护锁)。`fetch_pending` 按 `grab_store.work_version` 取样(**不取 `body`**;手动重抓那条
  链用的是同一份口径,见 `link-grab.md` 第一节),`_save` / `_fail` 的 WHERE 带那一版的**五道**(`AND content_hash=? AND
  content_rev=? AND fulltext_url=? AND life=? AND fulltext_gen=?`,口径只有一份:`fulltext_scope.work_version`),
  `retire_stale` 带 `AND content_hash=?`。各道各答一个问题,别互相代入:
  - **`AND body=?` 不够**:替换那条路的版本身份是整份导出负载(`grab_store._VERSION_FIELDS`:标题、正文、作者、发布
    时间),只改标题的手动重抓换了 `content_hash` 却留着同一份正文,按正文相等判的补抓照旧获得覆盖权。
  - **内容指纹也不够,它可以重复**(标题改过去再改回来,`content_hash` 逐字复原)。换内容的两个写入方
    (`grab_store.replace`、`_save`)各把 `content_rev` 加一,代次**只增不复用**。`content_hash` 留着当冗余带(多挡不碰
    代次的 `_downgrade` 和 `scripts/x_article_backfill`;去掉它一条用例都不红);`reclaim_export` 清导出回执、
    `translate._save` 写译文都不动代次。
  - **后三道(`fulltext_url` / `life` / `fulltext_gen`)来自「可复原的输入值不能充当一次工作的身份」**:抓取目标
    A→B→A 逐字复原、删掉重收之后摘要和代次一起复原,而 `life`(哪一世)和 `fulltext_gen`(抓取代次)只能往前走
    (完整形态在 `intake-diagnostics.md` 第一节)。
  - **提取待办那一处比内容就够**(`retire_stale`):它按 path 清知识库里那份旧提取,与代次无关。
  - 三处的 `rowcount == 0` **都不是失败**,是「那一版已经不在了,这次结果作废」。无条件按 key 写的后果:迟到的 `_save`
    把用户刚换回的正文盖成旧内容;迟到的 `_fail` 把「抓取失败」记在新正文头上、扣一次额度;迟到的 `retire_stale` 清掉
    新版本那笔待办,新正文永远不进重新提取队列、旧主题永久留在那一篇上。
  - **统计按实际写入结果报**(`summary['stale']`,`summarize` 里单独一句「N 条在补抓期间已被换新、这次结果作废」;
    算进进度回调,不然面板那一行永远停在 N-1/N)。**`_drop_extraction` 照旧对整批做**(对已换版的那几篇只是多提取
    一次,反过来留着是永久错)。回归 `tests/test_item_version_race.py`。
- **`_save` 要把旧译文一起清掉、`translate_tries` 归零**(旧译文译的是那份壳;留着的话壳的译文被当成中文正文写进
  vault,而 `translated_at` 非空意味着没人再订正它)。**但不许清 `exported_hash`**:导出闸门是
  `exported_hash<>content_hash`,正文一换自然成立;它同时是「这一篇入没入过库」的事实来源(`registry.items` 的两态、
  `sync._export` 的四档都读它),清掉会让一篇已经能展开阅读的旧条目标题连同入口一起消失。(`translate._save` 清它是
  对的:它不改 `content_hash`,没有别的办法触发重导出。)
- **导出确认那一句认的是「刚落盘的那一份」**(`sync._export` 收尾的 `SET exported_hash=?,path=? WHERE key=? AND
  content_hash=?`)。右侧写成 `exported_hash=content_hash` 的话,导出进行中被 `grab.replace` 换掉的**新正文**的欠账会
  消在旧文件上,**永久漏导出**。要动那一句先读 `link-grab.md` 第一节的同名约束。
- **`content_hash` 的口径抽成 `fulltext.body_hash`**,复查脚本和 `_save` 共用;各写一遍 sha256 的话口径一漂,一条内容白白
  多导出一轮。

### 存量复查(`scripts/feed_fulltext_recheck.py`)

- **准入判据只管未来,存量复查只认 `readable.boilerplate_reason`,准入那八道一道都不借。** 这是能力边界:认出一张关卡
  页要的是最终地址、DOM 里的组件、响应头,落库之后只剩纯文字。
  - **误拒的代价按路分三档**:手动收录当场看得见、能点「重新抓一次」;补抓没人在看、额度用完永久退回摘要;存量复查
    是把**已经在库里的**正文换成壳、译文作废、重导出一轮 —— 「把拿到的毁掉」。同一个启发式担不起这三种后果。
  - **不借 `body_confirmed`(不重复字数要过 `MIN_CHARS`)**:`fetch_one` 有两条出口交出 Markdown 原文
    (`markdown_source.fetch`、`from_response`),Markdown 本来就允许重复,正常 README 会被判坏、换成壳、重抓又写回来,
    没有终点;按 `.md` 后缀跳过没用(无后缀地址声明 `text/markdown` 也走那条路)。
  - **不借 `_gate_share`(关卡句份额)**:库里那份文字答得出的只有「它提到过那几个词」,连 feed 自己给的短摘要都会被
    选中。补分句、换措辞表、跳扩展名、加回「报过补抓成功」那道守卫都不解决这件事。
  - **不补一列来源凭据**:不合格的 HTML 正文现在压根写不进来(`admit` 当场拒掉),凭据只会盖在判据永远不成立的行上。
  - **出路是人点「重新抓一次」**(`grab.replace`),不是让脚本去猜。认不出来的代价是库里留着几条瘦正文,认错的代价是
    把正常正文写死。
- **「这一条要不要收拾」的判据只有 `_why` 一处,两边消费**:挑哪几行要收拾(`_suspect`)、从备份里挑哪一份内容当壳
  (`_from_backup`,调的是 `_why` 本身,不是它其中一道)。口径分家的后果:一份同样不合格的较新备份被当成有效原摘要
  装回来(`_backups()` 按 mtime 倒序,「污染之后做的那一份」是默认命中项);或者污染备份被装回它自己头上,`body=?` 的
  CAS 照样 rowcount 1,报「已收拾」而正文没变、译文作废、`content_hash` 改写,每跑一次 `run` 重复一轮、永不收敛。
- **存量复查要连那份 body 一起换掉。** 光清标记的话,重抓三轮失败后它离开补抓队列,那段版权声明会被**重新翻译一遍、
  重新导出**。换完它就是一条「从没补抓过」的普通条目(`content_kind='summary'`、`content_hash` 重算),**是正确的降级**。
  壳的来路两条:备份库(`--backup`,或自动扫 `<data>/backups/*/feeds.db` 按新旧倒序;恢复回来的要**再过一遍 `_why`**,
  不合格就继续往更早的找)、按标题和链接重建(兜底,不编造内容)。**显式给了 `--backup` 就只认那一个**,指错了不许
  悄悄回落到自动发现。
- **老备份缺 `content_kind` 这一列时,只有许可来源还用得上它。** 那一支按「从没补抓过」写 `summary`、放回队列自己重抓;
  不许可来源那一支要把备份里那份原文**原样**装回去、再也不会重抓,判不出这份备份是不是在某一轮错误覆盖之后做的,
  就回落到「收拾不了」由人处理(拿不准就别固化终态)。
- **复查的射程不受来源能力约束,受它约束的是写回时放不放回补抓队列。** 射程(`_covered`)是**两支并集**:①属于某条
  开着补抓的订阅(**不是**「报过补抓成功」—— 后者漏掉的正是这个脚本自己清过标记的中间态;在这一支里「body 是样板
  文字」就是充分判据,feed 给的壳和真正文都过得了它);②这一类来源不许 `body_from_link`、而 `content_kind='content'`
  (那只能来自 `enrich` 或浏览器采集这两条不看订阅开关的路;简报原生 `summary`、大V原生 `post`)。② 是**结构事实**
  不是启发式 —— 被换上去的那篇 README 逐字是一篇正常文章,文字判据永远选不中它。**射程不许接到 `_eligible()` 上**:
  那样简报 / 大V的既有损坏没有任何工具够得着,还以「没有需要复查的条目。」成功退出。
- **射程 ② 只覆盖「会改 `content_kind` 的那几条路」——「扫不中」不等于「确定没有」,空结果那句话必须把这层边界说
  出来**;点名了不走补抓的来源却一条都没选中时也要说(`_nothing`)。`grab_store.replace` 刻意不动 `content_kind`,被它
  换掉正文的简讯在这儿选不中;根治在写入层(`link_body_sql`),不是把射程越铺越宽。
- **别把射程 ② 换成「和备份比 `content_hash`」。** 不许可来源里 hash 与备份不同的全是 social 那一侧合法的长文回填
  (空正文 → 推文自己的长文),选中之后不许可那一支只认备份,会拿短推文盖掉回填好的长文 —— 这是制造破坏。
- **写回按来源能力分两支**(`_downgrade`),**走哪一支读的是算计划那一刻的能力**(`row['requeue']`),不是写回时重新
  问:计划里那份壳是按某一支算出来的,拿去走另一支就是把内容毁掉。
  - **许可来源**:换壳、清那四个标记、**放回队列**,写回带 `_eligible()`(扫描后失去最后一条补抓归属的不得降级)。
  - **不许可来源**:**只从备份装回原文**、`fulltext_at` 一个都不碰、**不拿「标题与链接」顶替**(它不会重抓,顶替就是
    永久毁掉),没有备份就如实报「收拾不了」。
  - **这个脚本自己的内容 CAS 是 `body=?`**(不许可那一支另带 `content_kind=?`),不是 `content_hash`:它问的是「我判坏
    的那份正文还在吗」,而 `content_hash` 在这张表上有两个写入方、两套口径(`registry.put_items` 写整个 entry 的摘要,
    `fulltext.body_hash` 写 `sha256(body)`)。别跟着补抓交付那五道一起改。
  - **判据待在 UPDATE 自己的 WHERE 里,不取维护锁**(补抓那一侧的 `_save` 自己不持维护锁,取了也挡不住)。无条件按
    key 写的话,扫描到写回之间被补抓成功、译好、导出的完整正文会连译文一起变回壳。**0 行是想要的末态**,成功 / 跳过
    按实际更新结果统计、跳过的如实报出;**不就地重判**(新内容要是又一份样板,下一次 scan 自己会选中)。
- **「放回补抓队列」那句话要和 `queued_sql` 的闸逐一对齐,`fulltext_hold` 是最容易漏的一道。** 只清 `fulltext_at` /
  `fulltext_error` / `fulltext_tries` 的话,这一条落进自己走不出来的夹缝:不在补抓队列里(hold 非空),也不在翻译队列里
  (`unsettled_sql`),而脚本已经把它计进「放回补抓队列」那个数。
- **清 hold 不是绕过人工判断,但不许静默清。** hold 问的是上一次抓回来的那份正文,这次写回把它整条换掉了,问题跟着
  失效(另外三个清 hold 的写入点 `_save`、`browser_capture.save`、`release` 同一口径);但那是一条真人待办被覆盖,所以
  `scan` 和 `run` 各报一行「其中 N 条…挂在『等你看一眼』上」。**反面:不许可来源那一支一个 hold 都不许碰**(它的
  `_eligible()` 恒假,hold 在那边既不挡补抓也不挡翻译,清掉只是白抹一条待办)。
- **复查作废译文之后,一份在途的旧翻译回包不许把它写回来**(`translate._save` / `_fail` 的条件写,口径见
  `translate.md`)。
- 回归 `tests/test_fulltext_failures.py`、`tests/test_fulltext_recheck_race.py`、`tests/test_fulltext_admit.py`。

### 提取结果的作废与输入绑定

- **正文从壳换成全文之后,按旧壳算出来的提取结果要作废**(`fulltext.retire_stale`,由 `sync._export` 在导出之后调
  一次)。不作废不是「晚一点更新」:`extracted_at` 非空意味着这一篇**永远**不进 `pending_docs`,摘要、主题、实体永久
  停在那条链接上。四件事:
  - **时点是「新正文真的落了盘」**(`extract_stale=1 AND exported_hash=content_hash`),不是「网络抓到了」—— 提前清的话
    提取阶段拿旧壳再买一次提取、`extracted_at` 又非空了。
  - **做完才把 `extract_stale` 放下,顺序不能反**;失败时标记留在原处下一轮再来,所以它查的**不限于本轮刚落盘的**
    (反过来写这几篇永久停在旧摘要上,没有任何路径回来重试)。
  - **异常要接住**(`sync._export` 里那个 try,记进 `errors`):冒上去会把 `materialize` 连同后面的 index / extract 一起
    带掉,而成功的文章已经落盘。
  - **摘哪些 tag 只有一份口径**(`STALE_TAG_PREFIXES` + `keep_tags`,`sync._export` 摘 frontmatter 和
    `_drop_extraction` 删 `doc_tags` 共用):只摘 `topic/` 和 `entity/`,`flag/软广` 和人工 tag 留着。两处各写一遍的话
    差额会被下一轮索引原样补回去。
  - 不清 `promo_level`(重新提取时 `save_extraction` 会覆盖),也不动 `store.upsert_document` 的 `extracted_at` 语义
    (那是全库行为,公众号文章改一个字就要重买一次提取)。kb.db 的连接现开现关。回归 `tests/test_fulltext_extract_stale.py`。
- **一次提取的结果要和它基于的那组输入绑在一起 —— 标题 + 账号 + 正文,不只是正文**(`extract.input_fingerprint` +
  `save_extraction(..., input_seen=)`)。那两样同样进 prompt,换掉任何一样这个结论就不再是针对当前那篇文章的;而旧
  结论一落库 `extracted_at` 就设上,永久不再纠正。**两道判据各管一种时序、缺一不可**:
  - ①**索引还没扫到当前这份 md**(`store.doc_needs_reindex(conn, path, scanner.file_hash(md))`):「导出完成、索引还没
    跟上」那一档,那一刻 chunks 没动过,② 对它是瞎的;
  - ②**索引里那组输入已经不是我读到的那一组**(`model_input(conn, path)["seen"] != input_seen`):「旧请求在途、回包
    晚于全文更新」那一档,`content_hash` 已对上文件,① 对它是瞎的。
  - **判据待在 `save_extraction` 里,不在调用方各判一遍。** 读 chunks 正文 + 有模型往返的三条路径(`kb/cli.py`、
    `kb/pipeline_stages.py`、`scripts/extract_parallel.py`)必须传指纹;不读正文的两条不传(`extract` 自己改判软广、
    `scripts/pretagged_refresh.py`)。这份名单由回归按全仓全集钉住。
  - **`StaleBody` 不是故障**,三条路径一律归到「跳过」:`extracted_at` 没写、这一篇还在待提取集合里,下一轮重提即可。
- **那三条路的模型输入一律从 `extract.model_input` 一个口子取,四样同属一条语句的快照。** 标题和账号从待提取名单带
  过来、正文稍后另读的话,两次读之间索引可以把这一篇换掉,模型收到旧标题配新正文,而按正文比的判据看不出异常(软广
  那一档最重:一篇已改成普通教程的文章被判 hard 永久隐藏)。**account 也必须传进模型**,三条路都传(口径只有一份)。
- **校验本身给不了保证,它必须和写入在同一个协调区间里**(`extract.commit_extraction`:维护锁 → `BEGIN IMMEDIATE` →
  锁内校验 → 落库 → 提交 → 回写;三条读正文的路径一律走它,不许在外面自己拼 save + writeback)。把正文整篇换掉的
  那条路(补抓 → 翻译 → 导出 → 作废旧提取 → 索引)全程持同一把维护锁,两头圈进去它就进不来;校验在锁外的话,校验
  通过之后新全文进索引、待办清零,旧结论照样落库且再同步也不变。
  - **锁序是先维护锁、再 `BEGIN IMMEDIATE`**,反过来会把持锁的清理卡死在它自己的 DELETE 上。
  - **锁内先问一次「这一篇还在吗」**(`_still_indexed`):`doc_tags` / `entities` 对 `documents(path)` 是外键,等锁期间被
    清理删掉的话落库报外键错、被记成提取失败。
  - **回写那一侧也带版本、锁内复查一次**(`writeback_extraction(..., input_seen=)` 过同一份 `_input_moved`),返回
    False、不抛异常 —— 这是这个公开入口自己的契约。
  - **粒度是每篇各取一次锁、模型请求留在锁外**(整趟圈进去等于攥着锁等几十次模型往返,同步和日报一起冻住)。**不改成
    「等索引跟上了才作废」**(挪去 `retire_stale` 会让正常路径晚一轮同步才重新提取)。
  - **「真的不在了」和「这一刻读不出来」是两档。** 文件真被清理掉(`FileNotFoundError`)不算「版本不对」,照旧放行
    (由锁内那道「还在吗」和外键级联管);**别的读取失败一律拒** —— 「没读到」不等于「证明了没变」,放行会把旧稿的判定
    连同 `extracted_at` 落在新内容上,误报只是下一轮重提一次、漏报是永久的。**索引指纹那一道(②)要问在读磁盘那一道
    (①)前面**:它只读库、一定问得出结果,反过来排,一次读取失败会把它一起跳过。
  - 回归 `tests/test_extraction_body_version.py`、`tests/test_input_unreadable.py`。
- **判「还是不是同一组输入」那一族住在 `kb/extract.py`**(`input_fingerprint` / `model_input` / `_input_moved` /
  `_require_current_input` / `_still_indexed` / `StaleBody`),只有判据;协调在 `commit_extraction`。
- **`documents.content_hash` 的口径是 `scanner.file_hash`**(索引、`refresh_content_hash`、版本校验共用)。**手摆
  `documents` 行的测试摆盘必须按它算 `content_hash`**,否则摆出来的是生产里不存在的「索引还没扫到」状态,落库校验会
  如实把提取作废。`_extract_pass` 的 `stats` 一律用 `pipeline_stages._new_extract_stats()` 构造,不许手抄键集合。

### 面板

- **「在队列里」和「没入库」是两件事,按 `exported_hash` 分两态**(`registry.items` 的 4 `fetching` / 5 `refetching`)。
  打开开关最常见的时机正是「几百条壳已经在 vault 里了」:已导出那一档如实显示库里那份壳、照旧能展开,只在页脚说明
  正文还在补;顶上那句计数也只数还没入库那一档。合成一档等于把一批本来读得到的条目藏起来。
- **待补抓的条目标题照显示**,换掉的只有正文那一段(标题是用户认出这一条的依据)。
- **同步面板失败明细上的「从浏览器采集」按条目此刻的状态标,不写进运行记录**(`kb/pipeline_capture.py`,接口出口处按
  明细自带的 `drop` 身份问 `intake_diag.lanes.capturable`,和「问题与待办」那颗按钮同一份判据)。冻进明细的话,旧一轮
  的失败没有按钮、补成之后按钮又一直挂着。按 `(kind, key)` 整对比,别的来源的档案 ID 撞上同一个 key 不算。
  - **补抓失败说的那一版正文后来被人亲手补的正文取代了的,那一条从明细里拿掉、总数跟着减**
    (`pipeline_failures.remove_where`,和「不再抓取」共用一份)。**判据是版本,不是时刻**:补抓失败时记下那一版的
    `content_rev`(`fulltext._failure` 写进明细的 `body_rev`),此刻正文是人补的(`body_provenance` 的 `method` 是
    `browser_*` / `manual_paste`)而且 `content_rev` 更新,才算取代 —— 拿整轮收尾时刻比,同一秒补好的永远拿不掉。
  - **只认补抓失败**:每条明细都带 `step`(`exclusion.failure` 的第四个参数:`fulltext` / `translate` / `export` /
    `document`);导出、翻译失败不带 `body_rev`,补正文不替它们把事办完,拿掉就是把一条没解决的失败连原因一起藏了。
  - **`step` 和 `body_rev` 都没有的是旧记录,一律不拿掉**(分不出是哪一步;按「这一篇补抓失败过」推定会藏掉一条导出
    失败)。留下来的行在**此刻正文是人补的**时只摘掉「不再抓取」(出口摘掉 `drop`),原因照旧在。
  - 自动补抓补上的不算人办完,行和按钮都不动。阶段结论和「本轮 N 条失败」那句是那一轮的事实,不改。回归
    `tests/test_pipeline_capture.py`。

### 测试

- 基础回归 `tests/test_feed_fulltext.py`;真页面探针 `tests/test_fulltext_browser.py` → `tests/fulltext_probe.mjs`。
- **探针沙箱是 `tests/fulltext_sandbox.py`,单独一个脚本,不往 `daily_sandbox.py` 里加条目** —— 那一份是 daily_probe 和
  subs_probe 的共同依赖,它们认的是「列表第一行」「素材清单第 N 条」,插条目会让别人的探针变红。
