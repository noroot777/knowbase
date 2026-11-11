# 明细里那一条:点得开、删得掉

管失败明细里的单篇条目怎么点开原文、怎么「不再抓取」:采集器那边真的删(`kb.collectors.ItemDropping`、
`collector/` 的 `cli articles drop`、`kb/collectors/wechat_local.py`、`wechat_documents.py`、
`kb/feeds/exclusion.py`、`kb/feeds/paths.py`),主干管别再显示(`kb/pipeline_failures.py`、
`kb/web/pipeline_api.py`),面板是一条链接 + 一颗按钮(`kb/static/js/pipe_view.js`)。

## 硬约束

### 删除的契约与顺序

- **真正的删除在采集器那边,不在知识库主干**(`kb.collectors.ItemDropping` 的 `drop_item(ref)`)。
  **语义是「永久不再采集」,不是「这一轮跳过」**:实现必须把身份拉黑,再次被发现时照样拦住。做不到的
  来源**别实现这个协议** —— 面板按有没有这个能力决定显不显示按钮,假装支持就是删了一条下一轮又回来。
  公众号那条链:`cli articles drop` → `repo.remove_article(id, account)`,`add_deleted_blacklist` 把链接
  身份记进 `deleted_articles`,再删 `articles` / `article_bodies` / `article_llm_tags` 里那一行。
- **顺序不许反:先让采集器删,成了之后才记账本**(`pipeline_api.pipeline_drop_failure`)。反过来的话
  采集器那一步失败时这条已经从面板消失,一个还在被反复重试的待处理项静默丢掉。
- **账本写不上不许把整件事报成失败**:不可逆的那一步已经成了,报红会让用户反复重试。文案里如实说一句
  (`(面板记录没写成:…)`)。
- **明确拒绝与结果未知不混写。** 普通 4xx = 没有移除,面板保留后端原话;永久排除已提交但文件/索引清理
  未完用 `DropIncomplete` → 409,显示「清理未完成」并留着明细供重试;采集器 CLI 超时用
  `CollectorTimeout` → 504,和断线/客户端超时一样显示「结果未确认」,**不许断言「没删掉」**,说完顺手
  重读一次状态。
- **不可逆操作的等待预算要盖住后端那一串**:POST 45 秒(采集器 CLI 最长 20 秒,里面那把 SQLite 还有
  15 秒 busy timeout)。

### 公众号采集库:排除之后不许复活

- **判据待在写语句自己的 WHERE 里**(`repository._excluded_clause`,挂在 `upsert_article_from_blog` /
  `set_body_text` / `set_body_html`;`cursor.rowcount == 0` 是拒绝信号,三个函数都返回 `bool`,调用方
  必须跟上)。发现那一道(`article_identity.prepare_article`)**只是早一道,不是互斥**:查完黑名单到真正
  写入之间隔着抓正文,用户正好在中间按下按钮,那一篇照旧入库、照旧导出,而面板上已经看不到它。
  - `upsert_article_from_blog` 里**两条写语句都要带**(那条 upsert,以及探「是不是首次插入」的
    `INSERT OR IGNORE … SELECT … WHERE <判据>`,见 `daily.md`);upsert 的 `ON CONFLICT … DO UPDATE` 那
    一半也要带同一个子句。漏一处时被排除的身份照样插进来,而 `rowcount` 是 0,和正常拒绝一模一样。往
    `_write_one_article` 里再加写语句同理。
  - 键取 `article_identity.exclusion_keys`(档案 ID、链接身份、按链接算的稳定 ID),**发现侧和写入侧
    同一份口径**。一个键都算不出来时子句退化成 `"0"`:证明不了没被排除就别写。
- **附属状态的写入和正文用同一份原子判据**(`_repo_exclusion.set_fetch_state`:存在性和排除一起进
  WHERE)。正文没抓到的三支(返回错误字符串、空正文、抛异常)写的是 `article_fetch_state`;各补一个
  「先查再写」的 `if` 是同一个竞争。
- **一轮同步跑着时按下按钮,统计按实际写入结果报**(`local_runner._download`:写入被拒就记
  `excluded_articles`、`continue`)。它不是新增也不是失败,**不许落进 `body_failures` 说「已安排自动
  重试」**;面板写「已永久排除 N 篇(同步期间移除)」。成功那一支和失败那三支都要管住。
- **受限写入影响 0 行也已经开着一个写事务,拒写那一笔自己要收尾。** legacy `isolation_level` 下
  `rowcount == 0` 之后 `in_transaction` 仍为 True,别的连接当场 `database is locked`。**以单篇为事务
  单元**,拒写和异常两条分支都要结束它(`api._persist` 的早退、`body_retry.failed`、
  `backfill_body_html` 每篇的 `finally`、`local_runner._download` 每篇的 `finally`),**任何退避等待、
  网络请求之前必须已经收掉**。底层函数里别盲目 rollback 整个连接(会带掉同一连接上别的调用方的工作)。
- **永久排除的最后一道在导出的发布那一步,它才是真不变量**(`export_obsidian.publish_one`:
  `BEGIN IMMEDIATE` → `repo.publishable(id, link)` 复核 → 写 md → commit)。写进 Vault 的 md 不会自己
  消失,而候选是几分钟前的快照;只把检查挪到循环末尾是同一类 TOCTOU。串行化靠 SQLite 单写者(删除那侧
  也在写事务里),不另开文件锁。**图片下载必须留在临界区外**(攥着整库写锁等网络会把那颗按钮堵到超时)。
- **候选筛选(`load_articles`)按完整身份走,但它是冗余带**:SQL 只比得了 `a.id`,读出来之后再过一道
  `repo.is_excluded(id, link)`,挡存量情形(库被别的路径写过、回退到旧备份)。
- **归属对不上一律拒**(`cli.cmd_articles`:拿 id 查出真正的 `account_name`,和调用方给的不一致就整个
  拒掉)。删错另一个号的文章不可恢复。
- **「按这个档案 ID 查不到」不等于「库里没有这一篇」**(`cli.cmd_articles` →
  `article_identity.existing_article_id`)。同一原文换通道或换采集库后会以另一个档案 ID 保存,查不到时
  **先按链接身份找同文那一行**,找到就当常规删除(归属照旧核对),并**把请求方给的那组键一并记进名单**
  (`remove_article` 只认它删掉的那个 ID)。漏掉的话名单里多了键而库里那一行照旧在,删除之后才启动的
  导出仍把它写进知识库。
- **删除要幂等,但「库里没有这一行」不是排除凭据**(`cli._drop_missing`,前提是按链接也找不到):①名单
  里已有它 → 幂等成功;②名单里没有但给了 `--link` → 把 `exclusion_keys` 整组补写进名单
  (`repo.exclude_identities`;`add_deleted_blacklist` 走不通,它要从已经不在的那一行读链接)再报成功;
  ③两样都没有 → **拒**。只写一个旧档案 ID 挡不住换通道再发现,而明细一旦隐藏这一条就再没有入口;拒的
  代价只是它留在明细里。
- **所以 `link` 要一路带到 CLI**(`_no_body_failure` 的 `drop.link` → `FailureDropRequest.link` →
  `drop_item` 的 `--link`)。**给不出的不许拼成空值**:空串算出来的是一个「谁都命中」的键。

回归 `collector/tests/test_article_drop.py`、`collector/tests/test_export_publish.py`。

### 明细的身份

- **没有身份的条目两样都不许长出来**:给不出 `drop` 就不显示按钮、给不出 `url` 就不显示链接
  (`wechat_local._no_body_failure`、`pipe_view.pipeFailureRow`)。指着另一篇让人删不可恢复;**但那一条
  仍然要列得出来**。
- **`no_body` 明细协议有三种形态,全都要认**:新版 CLI 给 `{name,id,account,title,link}`;读不到结构化
  报告时给带空身份的字典;更旧的 CLI 给 `账号 · 标题` 裸字符串。后两种走「列得出来、不可点、不可删」。
- **`账号 · 标题` 那个字符串只够给人看,不许拿它反查是哪一篇**(标题会重名)。身份走
  `export_obsidian.py --report` 写的结构化 JSON,CLI 优先读它(`cli._no_body_items`)。**报告写不出来
  不许让这几条整个消失**,否则面板显示「导出完成」且明细为空。
- **抓取阶段与导出阶段共用文章明细身份。** `local_runner._download` 在正文待重试与单篇异常两处分发同
  一份 `{name,id,account,title,link}` 工作快照(用 `prepare_article` 确定的实际档案 ID);
  `wechat_local._report` 两路都经 `_no_body_failure`,保留各自原因,待重试仍 `pending=True`、单篇异常
  仍计失败。`errors` 字符串列表和 CLI 失败退出契约不变,`article_failures` 只补结构化身份;面板用它
  替代相同错误的重复文字,**不按错误文本或同名标题反查**。同标题同错误的不同文章各留自己的身份;账号/
  读取器级故障和旧版无身份条目不能伪造按钮。

### 出口过滤与账本(`pipeline_failures`)

- **过滤待在出口一处,那几份运行记录一个字节都不动**(`pipeline_failures.strip`,挂在
  `/api/pipeline/status` 和 `/api/pipeline/runs`)。最新那一轮在内存 `_state`、整批汇总
  (`pipeline_batch`,`last_result()` 优先读它)、状态文件、历史文件里各有一份,挨个改既漏得掉、又会把
  「两份落盘是同一个业务结果的两个投影」撕开(见 `pipeline-history.md`)。记录是只读事实,账本回答的是
  「这一条用户已经处理掉了」。
- **`strip_state` 要过两处**:当前这一轮的 `stages` 和 `last_run`(空闲时面板渲染后者,跑着时渲染顶层)。
- **`failures_total` 要跟着减,但不许掉到清单长度以下;没被截断过的那一轮不许凭空长出这个字段。**
  不减则标题还是原数;压到清单长度以下,余下那几百条连「还有」都不知道。
- **账本读不出来 = 那几条重新显示,不是整份明细不显示。** 重新显示只是多看几行(再点一次是幂等删除)。
- **账本文件从 `pipeline_state._STATE_FILE` 派生**(`pipeline_failures._file()`),不另立模块变量,否则
  漏 patch 的测试去写生产那份账本。
- **账本的「读 → 改 → 整份写回」整段在互斥里**(`pipeline_failures._exclusive`)。否则两条请求各
  append 一条再整份替换,落盘只剩后写的,另一条已不可逆删掉却永远不被隐藏。**一把 flock 就够,不另加
  线程锁**(每次自己 `open` 一个 fd,同进程两条线程也互相挡得住);锁文件从账本路径派生、**只创建
  不删除**。
- **`_write_atomic` 的临时文件名每次都要新的,不许按 pid 固定**(`pipeline_persist`):同进程两条线程
  写同一个 path 时,先 `replace` 的搬走半截内容,后一条撞 `FileNotFoundError`。
- **一条身份要活到「还翻得到它的那几轮」全都不在历史里为止,判据是历史自己,不是另一个条数。** 两份
  保留策略各按自己的条数去猜对方,一边一改另一边就静默失效:账本先忘掉,点过「不再抓取」的那几篇又出现
  在还翻得到的轮次里,而采集侧早就真删了、没有第二颗按钮可点。
  - **第一判据是「还显示得到的结果里实际出现了它」**(`_visible` → `_recycle` 的 `used`):出现了就留,
    `_KEEP` 也不许动它,判不出时刻的旧身份一样受保护。**引用集三处都要收**:历史那几轮、最新那一轮
    (`last_result()`)、正在跑这一轮(`get_state()`)—— 只看历史会漏掉留档失败那一档。
  - 时刻只是第二道宽口径:晚于「最老那一轮」的留着。**那个「最老的时刻」只从留档那几轮取**,活着那
    两份只进引用集;留档里一轮都没有 = 下限未知 = 这一趟不按时间回收。回收时给墙上时钟留一天余量
    (`_RECYCLE_MARGIN_DAYS`)。
  - **判不出时刻的一律留着**;`_KEEP` 只削「判不出时刻、而且当下没人引用」的那一类,最老的先走。
  - **历史走严格读法**(`_history_rounds_strict`),读不出来就一条都不回收 —— 宽口径把读失败变成空
    列表,据它回收是永久遗忘。
  - 时刻表加在旧 `dropped` 列表旁边(`{"dropped": [...], "at": {...}}`),只增不减,`dropped_keys` 的
    旧读法不动。

回归 `tests/test_pipeline_failure_drop.py`、`tests/test_pipeline_history.py`(`_write_atomic` 的并发)。

### 面板

- **删完要作废「当前待处理数」那一路**(`invalidatePipePending` + `refreshPipe(true)`)。删一条不产生
  新的一轮、`result_version` 不变,在途那次查询带回的是删除之前的数字却照旧对得上版本,面板永久停在
  删前那个数。所以另有一条身份闸:**同一轮之内条目集合也会变**。
- **翻历史时也可以按条目身份「不再抓取」。** 它回传的是这一行自己的 `drop`(通道、文章 ID、账号、原文
  链接),不是重新执行哪一轮,不套用「重试失败项」只许在最新视图操作的限制;缺身份仍不给按钮,最新
  一轮正在运行也不影响。**运行记录只读不代表条目不能处理**,历史提示要区分两者(「重试失败项」仍隐藏
  并禁用)。明细渲染只按 `failures` 做签名,同一条目在最新与历史视图里的链接和移除能力一致;移除后重读
  状态、历史和待处理数,**停留在原来查看的那一轮**,同一身份从所有轮次的展示出口一起过滤。
- **事件委托挂在 `#pipe-stages` 上,不许逐个按钮绑定**(明细的 innerHTML 每轮轮询都可能重建)。
- **确认框走 `ui.js` 的 `confirmBox`**,文案写明不可撤销;**标题要把按钮自己那几个字摘掉**
  (`.textContent` 会把「不再抓取」一起念进来)。外链箭头走 `icons.js` 的 `arrow('ext')`。

回归 `tests/pipe_drop_probe.mjs`(`PIPE_DROP_CHANNEL=rss` 切到订阅类来源)。探针要先像人一样点开来源
那一行(同步中心默认一行都不展开,见 `sync-flow.md`),它的 mock 待处理接口要**故意答得慢、按请求到达
那一刻取值**,否则「不被在途旧回包盖回去」那条不敏感。

### RSS 与订阅类来源(`kb/feeds/exclusion.py`)

- **明细沿用工作快照里的身份,不按标题反查。** `exclusion.failure` 供正文补抓、翻译、导出失败共用,保留
  `url`,只有 `key == item_key(kind, url)` 时才给 `drop`。旧历史只留下标题与原因的保持不可操作,不改写
  旧运行事实。
- **来源级错误不能伪造「移除文章」**:订阅连接、列表解析、简报整期抓取失败只给订阅原地址方便检查;
  提取队列不可读、wiki 子进程错误等系统级失败同理。
- **排除是同类来源内的永久文章身份。** `feed_item_exclusions` 与 `feeds.db` 同库,按
  `sha256(kind + ':' + url)[:32]` 记账,不设回收期限;另一条同类订阅发现同一链接仍被拦住,但不跨来源
  类型误删(网页专栏、手动收录的另一份记录);不同 URL 即使同名互不影响。
- **写入层自己拒绝复活。** 加法迁移建排除表和 `BEFORE INSERT` 触发器(命中 `RAISE(IGNORE)`),过了早
  检查的旧插入也写不进去。`registry.put_items` 按**实际插入行数**计数,条目确实存在才建订阅关联 ——
  不许报「新增 1 条」却没有内容,也不许写孤儿关联。正文和翻译的迟到回包只能 UPDATE 到 0 行。
- **归属与链接都要核对。** 拒绝通道和原文不符的请求;条目已不在时,必须有匹配内容身份的原文链接或已
  存在的排除凭据才幂等成功,不给标题查重留出路。
- **删除与导出、索引共用维护锁**,最多等 5 秒,忙碌时明确说「尚未移除」、不改库。锁内先把排除身份、
  导出路径和删除暂存行/订阅关联一并提交,再清对应 Markdown 与搜索文档、分块、全文和向量。显式删除走
  `store.remove_documents`;周期索引的 `remove_missing_documents` 仍保留停用来源保护。
- **路径只能落在当前 Vault 的 `source/<kind>` 内**:越界路径、绝对路径、指向 Vault 外的来源目录符号
  链接都在提交前拒绝。
- **导出位置由一份公式决定,不把回填的 `feed_items.path` 当成事实**(`feeds.paths.export_path` 返回
  `source/<kind>/<key>.md`,导出、清理、文档身份核实共用)。提取失败通过同层 `document_key` 反解规范
  路径并核对 `item_key(kind, url)`,不依赖回执落库、暂存行或排除表存在。文件已发布而确认写库失败或
  命中零行时仍提供永久排除入口。记录列只为历史非规范路径补充凭据,清理时两处都清,全部路径在提交前
  核对。
- **清理失败不撤销永久排除,也不假装全部完成。** 排除表保留导出路径,失败返回明确错误(409),主干不记
  「隐藏明细」的账,历史入口仍可重试、用已保存的路径补清。全部完成后才走出口过滤。
- **手动重新投递已被永久排除的 `inbox` 链接**,数据库仍拒绝写回;收录端明确回复「已设为不再抓取,没有
  重新收录」,不许把 0 行写入说成「已经收过」或启动一轮空的入库处理。

回归 `tests/test_feed_drop.py`、`tests/test_feed_drop_paths.py`、`tests/test_failure_sources.py`。

### 其他来源与提取阶段

- 大V观点、网页专栏、简报、手动收录与 RSS 都由 `feed_types()` 注册为 `FeedCollector`;永久排除、三类
  文章失败明细、已导出内容清理**不按来源另写分支**。
- **提取队列的失败明细**沿用索引查询的 `url` 快照,空正文和模型异常两条分支都用
  `collectors.document_failure`。可选契约 `DocumentFailures` 让采集器核实文档:订阅类来源必须**同时
  匹配来源、路径、原文链接**才给 `drop`,不能凭同名标题、索引路径或别的来源里相同的 URL。没有核实
  能力的采集器(旧资料、外部导入)只保留原文链接,不推断删除身份。**身份查询暂时失败只降级这一颗
  按钮**,原始故障和链接照样保留。
- **提取回包晚于删除时仍要核实得出身份**(规范路径独立核实;历史非规范路径从永久排除凭据核实同一
  来源、路径、链接),让出口账本继续过滤;不能因暂存行已删就降成「无身份明细」,把刚移除的文章挂回
  失败清单。
- **公众号的 `DocumentFailures` 只接受三个历史来源目录内、带可核实公众号原文链接的索引快照。**
  `articles resolve --link` 按采集器共用的链接身份反查实际档案 ID;档案已清理时返回同一套算法算出的
  稳定 ID,删除仍经 CLI 的缺行排除协议兑现,不按标题猜。
- **公众号通过 `ItemAliases` 声明原文的稳定链接身份**:删除成功同时记录档案 ID 与稳定别名,展示过滤和
  账本回收认同一组身份;旧账本的档案 ID 继续有效。主干不自己解析公众号链接。
- **公众号已导出的文章也要真正清掉**:维护锁内先经 CLI 永久排除,再按原文身份核对历史来源及
  `config.SOURCE_GROUPS['gzh']` 内条目化衍生树的 Markdown 与索引,同篇的 `dr-gzh-projects` 产物一起
  移除(含未索引文件和文件已缺失的索引残留);**不动同名不同文、独立订阅或视频衍生树**。提取失败主体
  仍只认三个历史文章来源。清理失败走同一个 409 契约、不隐藏明细。

回归 `tests/test_wechat_document_drop.py`、`collector/tests/test_article_resolve.py`、
`tests/test_failure_sources.py`。

### 已知边界

- **第 50 条之后的那些删不到。** 每轮明细在落盘前截断到前 50 条(`pipeline_state._cap_failures`,
  `_FAILURES_KEEP`),出口 `strip` 只能从这个数组里剔;逐条删完前 50 条之后明细入口会被隐藏
  (`details.hidden = !failures.length`),即便 `failures_total` 还大于 0。有意没改:再跑一次带导出的同步
  会把余下的重新列出来。真要改得做独立的分页查询,挪过滤函数的位置找不回已丢弃的尾部。
- 验「拒写之后放没放掉写锁」的判据是**另一个 `busy_timeout=0` 的连接此刻写不写得进去**;拿业务连接
  (15 秒)来验断言不出任何东西。
