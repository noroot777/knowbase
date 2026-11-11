# 「问题与待办」

管「问题与待办」面板:`kb/intake_diag/`(`lanes` 分档、`sources` 来源问题、`actions` 立即执行、`warrant`
凭证、`shelf` 搁置、`ledger` 处理记录)、`kb/web/intake_diag_api.py`、`kb/static/js/diag*.js`。它回答
「近 7 天还有多少条内容在等、卡在哪一环、为什么」。

## 硬约束

### 数什么、叫什么、看多久

- **它和同步中心那个「需处理」答的不是同一个问题,屏幕上不许共用那个词。** 这一份数「**近 7 天**还有多少
  **条内容**没走完收录」(量词是条);同步中心数「这一轮 / 今天那几**步**欠不欠账」
  (`kb.pipeline_retry.today_failed` / `owed_now`)。同一屏两个不同的数配同一句话,人会以为其中一个坏
  了。所以这一组叫**「待决定」**,页头写明「条」,并由**服务端**给一句话说另一份在哪(`overview` 的
  `note`)。**不许反过来改 `pipe_view.js` 的「需处理」**(口径在 `retry-scope.md`)。
- **面板只看近 7 天,窗口只收窄显示,不改任何一条的状态**(`lanes.WINDOW_DAYS` / `window_cutoff` 一份,
  `lanes.shown_where` 给计数和列表共用,已搁置走 `shelf.since_sql`)。不设窗口这一屏迟早是全库清单。
  - 每一组按自己那件事的时刻回看:待决定 / 待执行按**收进来**(`fetched_at`),已完成按**成功**,已搁置
    按**做决定**(`feed_item_shelf.created_at`,原地改写会刷新它),来源问题按**那条事实自己的 `at`**
    (`sources.recent`,不借订阅共用的 `last_attempt`;**记不出时间的照旧列着**)。来源那一侧只收窄
    `source_rows` / `source_accounts` / `source_problems`,`sources` 事实层和 `/run` 现查的那份不过窗口。
  - **「丢弃」不许落成写库**:删搁置记录等于把人说过「不要了」的内容放回队列;给窗口外的待办批量打搁置
    是替人做决定。管道照旧按自己的队列处理窗口外的条目。
  - **窗口只进 `counts` / `rows` / `shelved` 三处显示取数,不许写进 `where` / `exclusive_where`**:分档
    (`split`)、「从浏览器采集」的准入(`capturable`,同步面板失败明细也用)和详情(`one`)答的是「这
    一条此刻在哪一档」,写进去之后一条八天前的内容在失败明细里当场丢了按钮。
  - 回归 `tests/test_intake_diag_window.py`。
- **窗口下界一律自己按项目时区算出来再折回 UTC**(`lanes.resolved_cutoff`、`ledger._cutoff`)。
  `fulltext_at` / `translated_at` / `intake_care_log.at` 存的是 `reg.now()` 的 UTC ISO 带偏移,而
  `datetime('now','-7 day')` 没有 `T`、没有偏移,字符串比较在日界上判反。显示按 Asia/Shanghai。
- **来源连接问题单独报一个数,不混进那几组的「条」数**(`overview` 的 `source_problems`):一条来源问题
  不是一篇文章,同一条订阅还可能同时贡献两条。页签上「待决定」显示两者之和,页头分开说。
- **已搁置里「暂缓」和「不再收录」分别显示,都不计为解决。**

### 分档(`lanes`)

- **每一档的判据都从它真正的主人那里取,这一层只做分组和排序**(`lanes.where`):补抓三档转手
  `fulltext.queued_sql` / `held_sql` / `exhausted_sql`,翻译两档转手 `translate_scope.queued_sql` /
  `RETRY_SQL`。**一条新的 WHERE 都不许发明** —— 否则面板的数字和管道真正会取的那一批分叉,而人照着
  面板做决定。
- **计数、列表、分桶三处用同一份判据**(`lanes.exclusive_where`),**各档互相减掉前面那几档**
  (`lanes.probes` 的顺序就是「一条内容算哪一档」的唯一答案)。原始判据本来就重叠(正文试满额度的英文
  内容按设计带着壳走完翻译和导出,同时满足「重试耗尽」和「待翻译」);屏幕上只能算一条,而且算在**根
  因**那一档。
- **「还没取到全文」「需人工确认」「确定失败、预算耗尽」三档必须分开,不许统称「抓取中」**:下一步分别
  是等一轮调度 / 人看一眼 / 人决定要不要再给额度。耗尽那一档按设计离开队列、带着壳走完导出,不单列
  就在屏幕上一点痕迹都没有。
- **「等着写入知识库」那一档不许要求 `fulltext_at` 非空,挡住重复计数的是档位顺序。** 写进去会把压根不
  需要补抓的内容(自带全文的博客、手动收录、网页专栏,`fulltext_at` 永远空)挡在面板外,一个档位都不
  属于。
- **「已完成」要自己带一句「知识库里就是这一份」**(`exported_hash=content_hash`),不许靠「排在后面」
  推:补抓成功 ≠ 已交付,正文刚补齐、还没导出的那一条库里还是跳转壳。详情里三句话(「还没写进知识库」
  / 「知识库里就是这一份」 / 「知识库里躺着的是它早先那一版」)按这一条自己的导出回执分开说。
- **「已完成」的判据只许落在成功时间戳加交付回执上,绝不许挂在失败计数上**(`fulltext_at<>''` /
  `translated_at<>''` + 时间窗 + 回执)。三条到达成功的路都会把 `*_tries` 清零或压根不碰
  (`release` / `reopen` / `relink` 清零、翻译成功必定清零、人工粘贴不制造失败),要求 `tries>0` 会让
  「重试 → 成功 → 入库」之后那一条一个档位都不属于。回归要从真实 `requeue` → 补抓 / 翻译 → 导出一路
  跑到分档,手工种 `fulltext_tries=1` 的样例证不了这件事。
- **「已完成」要盖住三条到达成功的路,纯入库那条也算。** `feed_items.exported_at` **由交付确认那一句和
  回执同一笔写下**(`sync._export` 那条带判据的 UPDATE),`ingest_recent` 档按它取、**排在另两档之
  后**(不数两遍),照旧自己核 `exported_hash=content_hash` —— 交付之后内容又更新过的要回到待办。老库
  补空串 = 不在任何回看窗口里。
- **往后翻用 `offset` + 定长 `limit`,不是把 limit 加大。** 服务端把 `limit` 夹在 `lanes.PAGE` 封顶,
  加大拿回来的还是第一页,「展开更多」永远看不到后面的。前端把 `offset` 推到已拿到的条数并**追加**(按
  key 去重)。
- 回归 `tests/test_intake_diag_lanes.py`。

### 读路径

- **这块面板的纯读一律走 `reg.read_db()`,不走 `reg.db()`**(`lanes.counts/rows/shelved/one`、
  `sources.problems`)。`db()` 每开一次都在 `BEGIN IMMEDIATE` 里跑建表补列,纯读也排队抢写锁,别人握写
  事务多久概览就卡多久。
  - `read_db` 首访前要确认库已是当前样子(`kb/feeds/read_ready.py`),**这一步本身也不许抢写锁**:进程
    里有过一次 `db()` 就算就绪;否则用只读连接比对表、列、索引、触发器和 `feed_meta` 的迁移记号,标准
    是 `registry._build` 在内存库上从零建一遍(和 `db()` 同一份 `_upgrade`)。只判「库文件在不在」不够。
  - 真缺东西才开 `db()`,**整笔只等到调用方的截止时刻**(`db(deadline=…)`;X 长文那几问是整笔 10 秒)。
    busy 超时管的是每一次争锁,所以建表放进 `BEGIN IMMEDIATE` 那一笔里逐句跑(只剩一个争锁点)。同一个
    库的首访在进程内排队,只迁一次。
  - 回归 `tests/test_intake_diag_read_lock.py`。

### 「立即执行」

- **射程必须说实话,那句话由服务端给**(`actions.scope_of`,前端只显示)。`start_pipeline(stages,
  crawl_filter=…)` **只有 `export` 认 `crawl_filter`**;`index` 是整个 vault 的增量比对;`extract` 按全库
  取数、花模型的钱。**「只执行这一条」做不到,按钮上不许这么写**:顶上那颗叫「立即执行本类」,逐条那颗的
  确认框写「范围是整类来源,不只是你点的 N 条」;`export` 里 `materialize()` 联网补抓并调翻译模型,也要
  写进去。
- **`actions.RUN_STAGES` 必须和 `kb.web.browser_capture_api.CONTINUE_STAGES` 逐字相等**,否则同一句
  「条目化提取不在这一步」在一个页面成真、在另一个页面变谎。
- **本面板任何一条路的阶段清单里都不许出现 `extract`**(`actions.FORBIDDEN_STAGES`,`_signed` 里真写进
  去就 `AssertionError`)。交回既有端点的两条路原本的清单带着它,所以那两个端点拆成薄路由 + 可传阶段
  清单的函数体(`intake_api.sync` / `translate_retry` 公开行为不变;本面板调 `start_sync` /
  `start_translate_retry` 传自己那份)。
- **有现成的起跑路径就不许自己再写一条。** 翻译走既有 `/api/intake/{kind}/translate-retry`(自带额度
  清零、点名、`scope_sig`),来源走既有 `/api/intake/{kind}/sync`,**在服务端直接调那两个函数**(处理
  记录里才有那两笔);只有正文 / 入库那一档用 `actions.run`。
- **混着选时拒绝,不许挑一条路跑**:两份不同的射程写不出一句不说谎的确认。
- **跑不起来的先拒,不要先给一段承诺**(`_refuse_unactionable`;`sources.problems` 把
  `reg.configuration_error` 的结论当 `blocked` 带出,`scope` 和 `run` 两个入口都先拒)。先承诺再被
  `/sync` 以「还没有登录过 X」退回,正好把限流引到「再登一次」。
- **要真的碰到人选的那几条。** 「待人工确认」「重试已停止」本来不在 `fulltext.queued_sql` 里,只传
  `channel` 的话那一轮一次也不会重试它们。点名意图放 `crawl_filter['fulltext_retry']`,由 `export` 的
  `materialize()` 消费:先 `fulltext.reopen` 解除挂起 / 还回额度,再让它们排在补抓队列**最前面**
  (`fetch_pending(keys=)`)。**插队是必需的**(额度清 0 后会排在几百条「从没试过」后面,一轮上限 40);
  **不许改成「多跑一轮点名的」**(同一条会被取两次、扣两次额度)。**意图只放在 `start_pipeline` 原子写
  进去的那份状态里**:占不到管道 = 库里一个字节都没动;先改库再占管道,409 时挂起和额度已被改掉。
- **确认框弹出时签一张计划凭证,提交时按现态再签一张比**(`actions._ticket`,`/run` 的 `plan`)。不绑的
  话等待期间那条换了档,提交时改走另一条路、另一份(可能付费的)射程。凭证绑**整份计划**:路由名(签在
  最前,两条路的票不可能互换)、kind、阶段清单、来源 id、付费射程指纹、选集里这几世的这几条(`key` +
  档位 + `life` + `content_rev`,`lanes.identities`)。**不绑展示数字**(每轮都变)。`/run` 不带凭证
  400,对不上 409 且**什么都不许开始**。
- **翻译那条路的射程指纹只认服务端重签那一份**(`plan['scope_sig']`);`RunRequest` 里刻意没有
  `scope_sig` 这一格。取不到指纹一律 409(那个端点把空串当「脚本直调」放行,而这里是从确认框来的)。
- **来源那一档的票签的是「这条订阅此刻长什么样」,不是它的编号**(`warrant.source_sig` = `source_id` +
  `rev` + 实际通道 + 当前通道的下界 + `actionable`;`subscriptions.rev` 在 `save_subscription` 的
  UPDATE 里 `rev+1`)。`problem_id` 只是编号 + 问题类型,订阅在确认期间被改指后票照旧对得上,重试的是
  另一个来源。**不签 `url` 本身**(A→B→A 逐字复原,代次只往前走);`since` 单独签(它由 `merge_config`
  改、不动 `rev`);**刻意不签 `evidence`**(每轮失败都重写)。
- **下界按这一轮真正会用的那条通道取**(`warrant.source_floor` →
  `x_channels.watermark(source, channel_of(settings))`,和 `x_channels.prefetch` 同一个取法),不许按固定
  顺序取第一个非空值:`timeline` 没有水位键、`attach` 和 `browser` 共用一个。**通道本身也要签进票**(切
  通道 `actionable`、`rev` 都不变,而范围和执行路径整个换了)。
- **验过的那份描述要一路交到执行处,只在入口核一次关不掉窗口。** `/run` 把 `plan['expect']`
  (`{source_id: sig}`)交给 `intake_api.start_sync(expect=…)`,在那份只读一次的
  `reg.subscriptions(kind)` 上比对(对不上 409),再随 `crawl_filter['expect']` 交下去(按
  `reg.id_target` 索引);`pipeline_stages._run_crawl` 从 `_scope_entries` 读进 `FetchScope.expect`,
  `sync_select.pick_sources` 用同一份口径重算再比,对不上**作废这一条**。**作废不是失败也不是「检查
  过」**:退避、水位不动,如实报一个 `stale` 计数。采集那头的改指照旧由 `sync._repointed` /
  `_claim_write` 管。**执行范围那份照旧只有 `channel` / `accounts` 两个键**,描述走 `_scope_entries`,
  不扩 `crawl_channels`(多一个键就会跟着跑进执行和付费边界)。
- **人点那一刻「这几世的这几条」要跟着每一次写入走。** 服务端现取防并发写入方,防不了旧表单(页面开着
  期间内容被删掉又从同一链接收回,key 不变)。`/body`、`/link`、`/shelf`、`/requeue` 各带页面那一刻的
  `life`,「立即执行」带 `fulltext_retry['lives']`;服务端一律过 `warrant.life_sql()` **AND 进写语句的
  WHERE**,`rowcount==0` 即拒绝。**缺了照旧放行**(CLI、脚本、存量页面),**带了就必须比**。
- 回归 `tests/test_intake_diag_scope.py`、`tests/test_intake_diag_warrant.py`、
  `tests/test_intake_diag_api.py`。

### 逐条的写入出口

- **判据待在写语句自己的 WHERE 里,`rowcount==0` 就是拒绝。** 路由上的 kind 合法不等于请求体里每个 key
  都属于它;身份在同一条语句里现取。**分桶按库里此刻的事实**(`lanes.split`),不按前端的说法。
- **统计按实际写入结果报**:给 5 个 key 只放回 3 条就说 3,处理记录的 `affected` 是真写进去的行数;空批
  次、超过 key 上限直接拒,被拒的不记账。
- **不做快照回滚。** 把 `fulltext_tries` 写回 `MAX_TRIES` 是伪造一次没发生过的失败。只有搁置可撤销,
  其余出口记录在案、不给撤销按钮,并在处理记录里明说。
- **「仅重新排队」不许打 `translate_manual`**:那一列是「立即执行」那一轮的付费边界,且每轮重试开始时
  整类清掉。这颗按钮只承诺「下一轮同步会正常轮到它」。
- **「挂起」的恢复必须走既有通道 `fulltext.release`**(WHERE 里钉着「还没补到全文」「还挂着」「订阅
  还开着补抓」三道,见 `fulltext.md`);人工挂起只有 `GET /{kind}/held` +
  `POST /{kind}/held/release` 一个通道,`scripts/feed_held_cli.py` 是它的 CLI。
- **一次工作的身份不能由「可复原的输入值」拼出来**(`fulltext.work_version` 五道:`content_hash` +
  `content_rev` + `fulltext_url` + `life` + `fulltext_gen`)。前三道都能复原(地址 A→B→A;删掉重收后
  hash 相同、rev 从 0 起),旧请求回来会写进另一行。`fulltext_gen` 是**抓取代次**,`relink`、`release`、
  `reopen` 的耗尽那一支各加一;**代次独立于 `content_rev`**(换链接不是换内容)。**取样和三种写回(成
  功、异常、证据不足)同源**:`fetch_pending` 把五列一起选出来。回归
  `tests/test_fulltext_work_identity.py`。
- **「换链接」改的是补抓的工作输入,旧输入产生的结果一律作废**(由 `fulltext_gen` 表达)—— 否则旧地址
  的正文写进来、`fulltext_at` 一置,新地址一次都没去过。**不许动身份那一列**:`item_key` 按原网址算,
  换 `feed_items.url` 会让 `exclusion.failure()` 认不出、「不再抓取」按钮静默消失;新地址写
  `feed_items.fulltext_url`。**这一下不抓**(占管道的 409 会把保存一起拒掉)。**换上来的地址只认网
  页**(PDF 字节解出来的乱码会越过正文门槛、再买一次翻译);正文已定的拒掉。
- **「正文已补入」不算「已入库」**:`POST /body` 只换正文、打 `extract_stale`,那条落在「等着写入知识
  库」。准入和浏览器采集**逐字同一份**(`browser_capture._admit_body`)。
- **正文那三档的主入口是「从浏览器采集」,「手动补正文」是兜底,两颗在一道闸上、只许成对出现。**
  `capture` 在 `lanes.Lane.exits` 里**紧排在 `body` 前面**(元组顺序即按钮顺序,前端只画)。禁用理由
  只有服务端一份(`item` 的 `paste_block` ← `source_types.link_body_refusal`,空串 ⇔ 许可),**既进
  `title` 也就地显示一行**。**交接只带真实 `feed_items.key`**,不捎 `life`(身份由
  `browser_capture._same_life` 一处回答,见 `browser-capture.md`)。**批量栏里不给这一颗。** 回归
  `tests/test_intake_diag_capture.py`。
- 回归 `tests/test_intake_diag_actions.py`。

### 搁置(`shelf`)

- **「不再收录」是可撤销的搁置,不是 `kb/feeds/exclusion.py` 那份永久移除**(那份删行、删 md、装触发
  器让链接再也收不回来)。另开旁表 `feed_item_shelf`,**正文、条目、文件一个都不碰**,恢复 = 删那一行。
- **搁置要 AND 进四族判据:补抓、翻译、待办、交付**(`shelf.free_sql`)。前三族是 `fulltext.queued_sql`
  / `held_sql` / `exhausted_sql` / `release`、`translate_scope.queued_sql` / `RETRY_SQL` /
  `manual_sql`;不带的话「暂缓」只是在屏幕上改了个字。**`fulltext.unsettled_sql` 是例外,刻意不带**
  (带上之后被暂缓的跳转壳变成「正文已定」、排进翻译)。
- **交付那一道方向是反的,必须自己明说。** `sync._export` 的判据是队列的反集(`AND NOT (…queued_sql())`),
  往队列加的正向筛选在这头取反成放行。**离开某个队列不等于获准进入下一环**,交付层要有自己的
  `AND {shelf.free_sql()}`,**且排在所有统计语句之后**(那几条各只带一个占位符,提前追加 `args` 会
  `ProgrammingError`)。
- **交付的放行由那条确认 UPDATE 自己说,文件跟着结论走**(`AND content_hash=? AND {shelf.free_sql()}`,
  `rowcount==0` 即拒绝)—— 只在取数时筛,拦不住取数之后、确认之前点的搁置。**拒绝要归因,两种善后相
  反**:正文被换过 → **文件留在 vault**(既成事实,见 `link-grab.md`、`daily.md`,
  `tests/test_grab_store.py`);被搁置 → 刚写的文件 `unlink`、回执从 `written` 撤掉、计 `refused`,`note`
  如实说「N 条在这一轮里被暂缓或不再收录」。归因在拒绝之后才问,不是准入检查,判错两个方向都安全。
  - **刻意不改成「先占回执再 `os.replace`」**:中途被砍会留下「库里已交付、vault 里没有」,此后再也不
    被选到。现在的顺序每种失败都停在「文件在、回执没占上」。
  - **盖不住的那一种**:已交付过的条目刷新 md 时被搁置,新文件已替换旧文件 —— 文件留着、计 `done`;
    「把已入库的那份也撤回」不是那颗按钮的承诺。
- **在途的正文写回也认搁置**(`fulltext._save` / `_fail` 三种写回同一个 WHERE);作废的代价只是白抓一
  轮。**译文写回(`translate._save`)刻意不带**:那笔模型调用已经付过钱,而它写的列不参与交付。
- **每一次外呼之前现问一遍「现在还获准吗」**(`shelf.admitted`,补抓与翻译 worker 各在发请求前问;
  长文逐段由 `translate._permit` 再问)。**「取样时可执行」不等于「后续一直有执行权」**。拒掉的记
  `summary['shelved']`,收尾如实说「N 条在这期间被暂缓或不再收录、没有去取 / 没有翻译」。保证的是:搁置
  成功之后**不会再开始**新的请求;问完到发出之间那一瞬关不掉(最多多花手上那一笔),**文案不许吹成「一
  点下去就不会再发请求」**。回归 `tests/test_intake_diag_dispatch.py`。
- **搁置分开回答两个问题,各有一列。**
  - **「哪一世」= `feed_items.life`**(`kb/feeds/schema.py`:16 字节随机 → 32 位 hex,由
    `AFTER INSERT … WHEN new.life=''` 触发器发,五条插入路径共用)。`item_key` 按网址算,删掉重收后 key
    不变;**本地可重复的状态(`fetched_at` 只到秒、`content_rev` 从 0 起)不是身份**。ALTER 补列的**回填
    必须在同一笔事务里**(否则存量的 `life` 全是空串,每颗按钮对老内容静默无效);触发器**建在
    `migrate()` 里而不是 `SCHEMA` 里**(`CREATE TRIGGER` 时就解析列名)。
  - **「哪一次决定」= `feed_item_shelf.decision_id`**(每次 `shelve` 新发,原地改写也新发)。恢复要绑
    它,否则旧记录上那颗「恢复」会取消后来的决定(`created_at` 只到秒,顶不了)。**缺编号一律拒,不许
    退化成按 key 删**;`shelf.release` 要求 `decisions` 与 `keys` 一一对应。撤销按钮可用性由
    `shelf.live_decisions` 现查。**两头都要 AND 上「这一行记的就是库里此刻这一世」**。
  - **认不出来就当「没有搁置」/「没有记录」**(`ledger.for_item(key, life)`,`life` 为空返回空集);
    反过来,**同一世里换过正文的照旧算搁置着**。上一世留下的行不必回收(`shelf._match` 认不出,下次
    搁置由 `ON CONFLICT(item_key)` 改写)。
- 回归 `tests/test_intake_diag_shelf.py`、`tests/test_intake_diag_export.py`。

### 来源连接问题与 X

- **来源连接问题不是一篇文章。** 走自己的四步(`sources.SOURCE_STEPS`:访问来源 → 读取时间线 → 检查
  覆盖 → 结束检查);**不提供「不再收录」**(那颗的射程是一条内容),批量勾选里也禁掉,详情里明说为什么
  没有。**来源复查恢复不等于发现了新文章**。重试交既有来源端点、同一份执行凭证,不含条目化提取。
- **屏幕上一个账号只占一行,列最后发生的那一条**(`sources.latest` → `source_rows` /
  `source_accounts`,页头和页签按它数);`sources.problems` 是事实层,各条的身份与原话都留着,重试凭证按
  `id` 现查。
  - **新旧只按每条事实自己的时间比**(行上的 `at`):`subscriptions.error_at`、`note_at`(各和那句话同
    一条 UPDATE 写下)、X 阻断的 `observed_at`、`x_intake_expirations.expired_at`、正文待补
    (`attempted` / `x_intake_candidates.staged_at` / `x_intake_links.linked_at`)、候选待确认
    (`x_intake_links.linked_at`)、历史缺口(`x_intake_sources.gap_at`);后三列只在那件事真的发生时
    写。**不按步骤、拼装顺序、`last_attempt`,也不认 `scan_at` / `history_at`**(扫描和失败记账都会刷新
    它们)。
  - **`error_at` / `note_at` 记到微秒(`reg.moment()`),不用 `reg.now()`**(只到秒,同一秒两笔比出来
    相等)。真的相等才按事实顺序取第一条。
  - **不看时间证据齐不齐**:记不出时间的不拿来比,有带时间的列最新的,一条都没有才列第一条;被挤下去
    的挂在 `undated` 上,详情说「另有 N 条记不出发生时间」。不靠下一次同步自愈。
- **`last_error` 和 `last_note` 按列分流,不许拿关键词去搜 `last_note`**:后者会原样嵌着限流那段文案,
  搜关键词会把「成功但没读完」判成「本轮没读到这个账号」。
- **X 那两类问题绝不许说成「掉登录」;判不准落通用档,通用档一个字都不提登录**(只许否定式「不需要重
  新登录」,祈使式一句都不许有)。
  - 启动限流(`x_page_state.XSessionThrottled`):不是登录过期、不是安全验证。出路是等后端的会话冷却
    (`x_cooldown`:45 秒起,翻倍到最多 180 秒);`x_browser` 已会等冷却并把受影响账号排到队尾重试一
    次,文案不许写「完全没有自动重试」,也不许承诺「冷却结束就会成功」。**冷却由后端统一等**,不许每
    点一次新开一个会话。
  - 旧路径覆盖未完成(`subscriptions.last_note`):浏览器时间线按实际调用的滚动次数和账号预算算,连续
    3 次没长出新内容又没到底也算没读完;原下界
    **不前移**,已取得的照旧入库,下一轮按原下界重抓、按 URL 去重。实现是重新导航、不是续滚,按钮叫
    **「重试此范围」**,**不许承诺断点续传**,并如实说这一次仍可能读不完。
- **自动 X 的阻断事实由采集器结构化交付并持久化**,诊断只消费 `x_intake_store.statuses` 的 `issues`
  (判据在 `kb/feeds/x_intake_diagnostics.py`),不靠 `last_note` 猜、不因 `error` 非空抑制、未知 note
  不发问题。
  - 启动限流、内容限流、安全验证、账号不可用、明确登录失效、会话不可用**分开给原话和出路**;短状态与
    详情原话分开。
  - 阻断按发现 / 历史 / 正文归属,与历史缺口、正文欠账独立;**只有实际观察到阻断的来源带这一事实**,
    未访问账号不继承。正文阻断归 `x_intake_body`,不另造启动 / 连接失败、不扣留发现成功;发现与历史的
    同类阻断保留不同问题身份与阶段位置。卡片按 `kind` 判别,空对象不构成阻断。
  - 恢复读取按阶段及批次令牌清除,旧确认不得擦掉迟到或其他阶段的阻断;恢复清除的回执必须压住旧观
    测,不能清缓存后又复活。维护锁使专用状态写失败时仍消费运行摘要交付的原观测;来源身份 / 通道变化
    不继承旧摘要。
  - **未知 kind 也要成为可读的普通条目**:标题用原始 kind,保留原话、阶段和来源范围,建议留空,不编造
    处置;元数据查找在消费边界兜底,不能让一条新种类令整页 500。已知种类用采集器给的元数据,不复制
    第二份分类表。
  - 历史待追补、正文待补、候选待确认、最近 24 小时超窗各有自己的原因与建议。正文重试仍受单条冷却约
    束,普通来源同步追不回窗口外内容;整轮受限只进轮次汇总,不复制到健康来源。
- **自动 X 的历史覆盖风险用采集预算主人的实时容量模型**:按全量启用的自动来源计数(不把点名同步当成
  只有一个来源);没有持久进度的账号只读展示「尚未轮到」,不伪造尝试、问题或回执。
  - 历史问题判据 `attempted && (gap || capacity_limited === true)`。容量字段来自阶段
    `fits_daily_window` 的布尔值及独立持久观测:已有缺口时实际发现 / 历史尝试达到当前有效窗口、历史
    尚未实际尝试,或正文真实待办超过配置完整切片的窗口服务量。默认预算预测足够时这些事实照样能产生
    风险;实际历史尝试刷新后可关闭年龄风险,不把自适配公式当完成证明。
  - 免责声明或调度说明本身不构成问题;卡片**只在字面布尔 `true` 时**显示容量警告,容量足够时没有固定
    免责声明。容量不足给出切片数、轮数或实际年龄 / 积压事实(默认 51 来源:发现 13 切片、历史 11 切
    片 / 5 轮,正文预留 120 秒;显式历史 120 秒为 6 切片 / 9 轮;正文按当前队列与阶段剩余时间重算,不
    只留一个 25 秒切片)。
  - 建议说明每轮从顶部尽力重扫而非断点续页、不保证补齐;未安排日报同步或配置不可读时如实说调度机会
    未知。已有本轮完整覆盖不冒充当前欠账,风险归现有 `x_intake_history`,不扩大动作范围、不编造连接
    故障。

### 界面(`diag*.js`)

- **来源级那一节的节头按这一节真有的那几档念,不写死**(`careSourceLane(rows)`:每行的 `state` 去重
  拼起来)—— 那一节多半是「正文待补」「已超自动窗口」,写死「来源受限」会和行尾状态各说各的。
- **详情那一屏不加次级标题,也不复述下面排着的按钮**(按钮顺序由 `lanes.Lane.exits` 给)。只留屏幕上
  看不出来的:再试会不会还是同一个结果、壳入没入库、这一下花不花模型的钱、「立即执行」的射程是整类
  来源,以及来源问题为什么没有「不再收录」。
- **批量写请求的规模以服务端 `MAX_KEYS` 为准**(概览的 `batch_max`,前端不另抄)。放回 / 搁置 / 恢复按
  它**依次**分批,一批失败就停、那几条照旧勾着;**立即执行不分批**(第二次起跑 409),超限则禁用并说
  明。**分批之前先冻结整份操作**(勾选那一刻的 key / kind / life / decision),不回头查 `CARE.picked`
  —— 查不到会缺省成空 `life`,而服务端对空 `life` 放行。成功后只去掉**还是这一次勾选**的那几条(按对
  象身份比)。**同一范围上的重取要保住展开深度**(`careScope` / `careDeepen`)。全选只勾屏幕上能勾的
  行(来源问题不进;半选时点一下是补齐;切分组清空);「已完成」那一组没有复选框。
- **写请求一回包弹窗当场关,整屏重读放后台**(`diag_actions.careAfter`),否则提示已弹出而按钮还停在
  「处理中…」。
- **提交失败时表单不许关**(`careFormBox` 的 `submit` 是 async,失败就地显示):关掉后字段级拒绝没有宿
  主,人填的内容也丢了。**对话框只许有一个关闭出口**(遮罩、Esc、取消、成功都走 `shut()`,摘
  `keydown` 监听再 `remove()`),少走一条就留一个到死都在的全局监听器。
- **采集抽屉一关就重读列表,并说一句那一条去哪了;右边那一框不许变成空白**(`careOpenCapture` 交给
  `openCaptureDrawer` 两个口子,契约在 `browser-capture.md`)。
  - `onClose` 里**无条件** `refreshCare(false)`,不等抽屉问服务端;`onSettled` 只在「这一次真采成了」时
    被叫到。**什么都没发生就不要说话。**
  - 让那一行自然离场;**前端不许就地改档位**(判据只有 `lanes.where`)。去向里那一档的名字问服务端
    (`/items/<key>` 的 `lane.stage · lane.state`),问不到就只说做了什么;**不许说成「完成了」**。
  - 右边回到「点左边任意一条」(`careRenderDetail` 把「没选」和「选中那条已不在这一屏」合成一支,并
    **放掉选中状态**);`careRenderList()` 在「这一档一条都没有」那支也要叫它。
- **页头只有一行**(标题 + 事实数字),**按「组」换行不按字换行**:每组「数字 + 量词」是一个 `nowrap`
  的 `<span>`,容器 `flex-wrap: wrap`(只在 `.care-heading` 底下)。按字换行没有横向溢出,宽度检查看不
  出来。
- **`.care-row-main` 是 `button`,要做完整重置**(base.css 给 `button` 一层深松绿填充)。其余照全局
  界面约定:色值走 token、箭头走 `arrow(kind)`、反馈走 `toast` / `confirmBox` / `toastIfFail` /
  `apiFail`、不用原生弹窗、字段级校验用 `.field-err`。
- **新标签页要接 `workspace.js` 的 `workspaceLocated` / `workspaceNavigated`**(口径在
  `link-grab.md`)。面板分节加载**不用 `activeTab` 当闸**,用请求序号防串台。
- 回归 `tests/test_intake_diag_browser.py`、`tests/intake_diag_probe.mjs`、
  `tests/intake_diag_probe_pick.mjs`、`tests/capture_drawer_shell.mjs`。

### 代码组织

- **拆文件一律「原地再导出」,让原来的名字继续成立**(调用点、`patch.object` 打桩点不用改),搬完逐符
  号对过原文。现状:建表与补列在 `kb/feeds/schema.py`(`reg._migrate` 仍可按名字打桩);补抓判据在
  `fulltext_scope.py`;人工三个出口 `held` / `release` / `reopen` 在 `fulltext_manual.py`;整批预取在
  `kb/feeds/prefetch.py`(**改预算改那一份**,`sync` 上的两个名字只是别名);选源判据在
  `sync_select.py`(只回答「选谁」,不发请求、不写字节);面板骨架在 `diag.js` 的 `CARE_SKELETON`。
- **`shelf` / `ledger` 不许在模块层 import `registry`**(`registry.SCHEMA` 拼着它们的 `SCHEMA`,会成
  环),一律函数里延迟 import。
- 测试夹具里 X 的原话从 `x_page_state` 的工厂现取,不手抄(面板的分类也从那里取)。

### 还没做的与有意的取舍

- **`browser_capture._same_life` 还在用 `item_fetched_at` + `content_rev` 认「这一世」**,没并到
  `feed_items.life`(它判错的方向是安全的:认不出就当没有回执)。所以「从浏览器采集」只交 key。
- **动作和记账是两笔事务**(先写库、再 `ledger.record`):中间崩掉是「少记一笔」,账只是旁证、不参与
  任何判据。
- **「手动补正文」成功之后没有「再贴一次」的入口**(落到 `ingest_queued`,出口只有 `run` / `snooze` /
  `exclude`);重采得走补抓页。要不要在那一档开这对出口,留给主人拍板。
- **`/browser-capture` 没有正经的导航入口**(只能从逐条入口进),加侧栏页签留给主人拍板。
- **`offset` 不是稳定游标**:两次请求之间档位变动会跳过或重复几条,代价是多点一次或刷新;判据和出口
  不依赖这个顺序。**逐档取数不是同一个快照**,总数和各档之和可能短暂差一两条。
- **总览和分节共用一个请求序号**(`CARE.seq`),总览刷新会作废在飞的分节请求;**面板空闲时不自己刷
  新**,别处起的同步不会推过来。
- 与演示页不同的三处(顶上那颗改成「立即执行本类」、「撤销」只对搁置开放、来源问题不给批量勾选)是
  按真实管道改的,尚待主人确认。
