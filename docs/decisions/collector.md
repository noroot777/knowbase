# collector 采集器

管公众号采集这一块:`collector/`(一次性 CLI、本机绿泡泡库的发现与正文抓取、`accounts` 档案、导出)和
知识库这一侧的适配 `kb/collectors/wechat_local.py`,以及「我的订阅」的公众号视图
(`subs_wechat.js`、`targets.js`)。

## 硬约束

### 通道与就绪

- **公众号只有一条通道 `wechat_local`(读本机绿泡泡数据库)。** 逐号文章凭证的 `wechat_oa` 在 `wechat-oa`
  分支上,主干注册表里压根没有它;「两条通道互斥、选哪条是个设置」那一整套(`collectors.wechat_channel`、
  `POST /api/pipeline/channels/wechat`、面板单选、`kb-wechat-channel` 广播)已删,别加回来。手动请求、
  定时配置和失败重试照旧显式携带 `channel`,不修改进程全局环境。
- **退役的通道名要留成别名,不能当「不认识的来源」丢掉**(`_RETIRED_CHANNELS` =
  `{"wechat_oa": "wechat_local"}`,`resolve_channel` / `known_channels` 是唯一口径,
  `daily_run.load_settings` / `save_settings` / `start` 都过它)。存量 `daily.json` 里写的正是旧名字,丢掉
  的话**公众号从此不再定时同步、不再进日报,而面板上完全看不出少了什么**。配套两条:
  - **退役名也要能翻成人话**(`channel_labels()` 把别名一并给出,API 的 `labels`,前端 `channelLabel()`
    回落查它)—— 历史运行记录里写着的可能正是它,不该显示成一个裸 id。
  - **别名表要发到浏览器**(`/api/pipeline/channels` 的 `aliases`,前端 `adoptChannels` 照它改写
    `kb-sync-channels` / `kb-daily-channels`),**前端不许写死 `wechat_oa`**(同一份退役清单维护两遍)。不改
    写 localStorage 的话,只要还勾着 RSS,「一个都没剩才补默认」那句兜底就不触发,升级后新建同步只剩
    RSS,公众号被静默漏掉。
  - 回归 `tests/test_retired_channel.py`、`tests/retired_channel_probe.mjs`。
- **「我的订阅」的公众号视图不信 `kb-sync-channel` 那份全局选择**(`subs_wechat.js` 的
  `wechatSubsChannel()`:按来源目录声明的通道过别名表解析)。那份存量值可能是 rss / social(合法通道,别名
  迁移不会动它们),沿用的话连接卡、订阅列表、「同步全部」全串到别的来源上。**检查 / 重试入口同理,不依赖
  「某次成功初始化改过全局选择」**:`refreshPipeSource()` 自己按目录现解析通道,「检查连接」重跑整个
  `openWechatSubs`(连接 + 订阅列表一起恢复),失败文案里留「重新读取」入口 —— 否则首次读取 503、恢复后
  点检查,公众号页会顶着「公众号」标题显示 RSS 的「已连接」。
- **逐号「就绪」那套在主干上永久是空的**(采集器一律 `ready=None` / `state=""`;`refresh_readiness` 和
  `POST /api/sources/targets/refresh` 已删)。`Target.ready/tone/state` 和前端那条 `ready === null` 的渲染
  分支留着 —— 契约是通用的,别的来源用得上。别再把「刷新凭证」「去 Mac 绿泡泡里各点开一篇文章」那类文案
  加回来,那是另一条分支上的流程。

### 账号档案(`accounts` 表)

- **公众号列表**存在 `collector/data/wechatoa.db` 的 `accounts` 表,日常维护走 kb-web「我的订阅」页的
  公众号视图,**不要直接改库**;终端等价物是 `cli accounts list|discover|add|remove|enable|disable`,面板走
  的就是它。**添加候选来自本机绿泡泡的会话列表**(`cli accounts discover`):不登录公众平台、不走网络。
- **「翻过、确实没有图文」和「这一次没翻」不是一件事**(`local_accounts.discover` 给每行一个 `probe`:
  `index` / `live` / `none` / `unchecked` / `error`)。裸列时归属只从发现索引里查、一个会话都不翻,给了
  查询词也只翻前 `RESOLVE_LIMIT`(12)个(280 个会话逐个翻是几分钟),剩下的 `fakeid` 是空的 —— 把所有空
  fakeid 一律说成「本机暂无可解析的图文推送」是在报一个没做过的结论,用户看到就不会再试了;单会话读不动
  也别含糊成「没有图文」。文案口径是 `cli._NO_BIZ_STATE`(哪一档)+ `_NO_BIZ_FIX`(下一步)两半,
  `_NO_BIZ_NOTE` 由它们拼出来给终端和面板的 `signature`。**「加号失败」的提示也归这份口径管**
  (`_accounts_add` 的 `_worst_probe`):只有 `none` 那档该去同步一篇,另两档给「缩小关键词再搜,或者用
  `--fakeid` 直接指定」。
- **同名会话里只要有一条没解析出归属,按名字添加就是歧义,一律拒掉**(`_accounts_add` 的 `blind`)。只拿
  「已解析出 `__biz` 的那几个」判歧义的话,会把解出来的那个拿去入库:退出码 0、提示「已添加」,订阅的却是
  另一个号。**归属只认 `__biz`,同名不是线索**。前端配套(`targets.js` 的 `renderTgtCands`):
  - **归属是空的候选不许点添加**(按钮禁用 + 写清下一步)—— 能发上去的只有名字和一个空 id。
  - **「已订阅」只按身份(`byId`,公众号是 `__biz`)认,名字一律不作数** —— 同名的两个会话是两个号;按 id
    认本来就管得住改过名的号,名字兜底不许加回来。
  - 回归 `collector/tests/test_local_accounts.py`(判据是库里一个字都没多,不是提示文案)、
    `tests/retired_channel_probe.mjs`。
- **一个档案名不许改挂到另一个 `__biz` 上**(`enable_crawl_account` 抛 `AccountNameTaken`)。
  `accounts.name` 是主键、`articles.account_name` 是指向它的外键、vault 目录也按它归档,碰上同名就是把
  第一个号的**全部历史文章连同导出目录**接到第二个号身上:外键全合法、提示还是「已添加」。**拒掉是唯一不丢
  东西的做法**(要同时订两个同名号得另起档案键,那个键会成为新的 vault 目录名,不是写库这一步能顺手定
  的);拒绝不是死路 —— 没有历史文章的号移除时整行真删(`remove_account_from_list`),名字让得出来。
  - **判据待在那条 UPSERT 自己的 `DO UPDATE … WHERE` 里,不许在 Python 那边先 SELECT 一次**:先查后写是
    TOCTOU(`tgtBusy` 管不到另一个标签页和独立的 CLI 进程),两个请求都报「已添加」。`cursor.rowcount == 0`
    就是拒绝信号。**不走「`BEGIN IMMEDIATE` 包住读+写」**:这个连接可能已经在别人开的事务里,WAL 下拿不到
    快照报 `SQLITE_BUSY_SNAPSHOT`,`busy_timeout` 管不着。`name_held_by` 只是给错误文案用的读取。
  - **四句豁免缺一不可**:①`excluded.fakeid = ''`,空 fakeid 的调用只是「确保这个名字在采集列表里」,不许
    把已有归属抹成空;②`accounts.fakeid = ''`,归属还没核实的名字不算「另一个号」,真 `__biz` 要填得进去
    (少了它空 fakeid 的行永远订阅不了);③`accounts.fakeid = excluded.fakeid`,同一个号重新订阅只更新;
    ④`import:` 开头的占位键(`upsert_import_account` 留下的)不算「另一个号」。
  - 回归 `collector/tests/test_account_subscription.py`(并发那几条必须是真的两个执行体:两条独立连接、
    两个真 subprocess)。
- **`enable_crawl_account` 先按 fakeid 认号,认出来只更新、不插新行。** 改名后用户必然拿新名字来添加,
  照新名字插一行就是同一个号两套主键、vault 目录裂开,而外键全合法、谁也不报错。它返回**实际入库的档案
  键**,调用方据此区分「新添加」和「这就是那个改了名的号」。
- **公众号改名只更新 `accounts.display_name`,永远不动 `name`**(主键;外键没有 ON UPDATE CASCADE;vault
  markdown 也按它归档)。**主路是本机会话列表**(`local_accounts.refresh_display_names`,每次同步在发现
  阶段之后跑一次,零请求、不限于发了新文章的号);抓正文时读到的 `var nickname = htmlDecode(...)` 照旧写回
  (`extract_account_nickname`),discover 添加时直接采信会话列表上的名字。**别用页里裸的 `nickname:`**
  (可能是推荐位里别人家的号;本机推送的 XML 里也没有昵称)。**按 biz 一一对应,不许「只有一个就配上」**,
  `__biz` 对不上的会话一律跳过,否则两个号的名字会互换。`GZH_DISPLAY_RECHECK_DAYS`、`display_checked_at`
  那套定期单抓旧文章读昵称的路已退役,别加回来。回归 `collector/tests/test_account_rename.py`。

### 文章身份、发现与正文

- **本地库只负责文章发现,正文继续按链接抓取。** 本地读取只能通过已配置的 `rion-wechat-cli`,须确认
  `live_database_read_ok`;不允许通知预览替代、自动获取密钥或操作绿泡泡。归属最终按推送 URL 的 `__biz`
  核实,不能以同名自动匹配。
- **文章身份是 `article_identity` 的 `__biz + mid + idx`,保留已有文章 ID 和归属。** 存量是凭证通道采
  的(ID 另一套规则),本地库再发现同一篇时必须认出来、不能新开一行;用户删除时同时记进链接身份黑名单,
  免得换一种发现方式又把它复活。不要把推送接收时间或带跟踪参数的完整 URL 当成唯一键。
- **「这个身份被永久排除了吗」的判据待在写语句自己的 WHERE 里**(`_repo_exclusion._excluded_clause`,
  挂在 `upsert_article_from_blog` / `set_body_text` / `set_body_html` / `set_fetch_state`;四者都返回
  `bool`,调用方必须跟上 —— **附属状态**那一笔也要带,它的外键指向 `articles`,无判据的写入在文章刚被删掉
  时会抛外键错误)。`prepare_article` 查黑名单那一下**只是早一道,不是互斥**(它和真正写入之间隔着抓正文
  和更新显示名);**最后一道在导出的发布那一步**(`export_obsidian.publish_one`,写事务里复核再写 md)。
  四处用同一组键(`article_identity.exclusion_keys`),详见 `failure-drop.md`。
- **`materialize()` 要交回这一轮新写了哪几篇(成果回执),每一篇带着身份;交不出就返回 `None`。** 上层
  没有别的办法知道「这些文件是谁写的」,扫全库拿差集会把同期别的进程落下的文件算进这一轮。动导出那条链
  (导出脚本逐篇打 `  [item] {id, round, name}`、`cmd_export` 连同输出目录收成事件、`_receipt` 换算成
  vault 相对路径、超时降级那一支返回 `None`)之前先读 `daily.md` 的「归属只能由生产者给」和「『这一次
  抓到的』和『补导进来的』分不开」两节。
  - `round` 是**发现这一篇的那一次业务抓取**(`article_fetch_rounds`,migrations v19);空串是「说不清」,
    不是「不是本次」。**那张表单开一张、不给 `articles` 加列**(库被 `wechat-oa` 分支同时打开)。
  - **它只许在 `upsert_article_from_blog` 里、和首次元数据写进同一个 savepoint**(`INSERT OR IGNORE` 的
    `rowcount == 1` 就是「首次插入」的确证)。来源那一条写失败要 `ROLLBACK TO SAVEPOINT` 把这一篇的文章行
    一起撤掉(只撤这一篇),异常原样抛 —— 调用方逐篇接住异常接着跑,不撤的话收尾的 commit 落下半条记录,
    下一轮来补正文时它已不是首次插入,来源**再也补不回来**。
  - **不许在正文抓完之后补记**:那会把这一次的批次号盖到一篇早就在库里、只是来补正文的文章头上,也会在
    正文之后崩一次时留下一篇有正文、没来源、再也不进采集队列的文章。没有证据的首次来源**保持未知**。
  - **回执的边界是「文件已经落进 vault」,不是「后续记账也成了」**:文件写完就算它,随后已导标记 / 入库
    确认失败只意味着下一轮再导一次;算在后面的话重导时它已不是新文件,这一篇永远补不回账。
  - **清单里一行读不懂就整份作废**(不给 `items` 这个键):挑着收等于交一份少记的清单,而上层把它当确定
    值用。
- **本机推送链接须保留正文校验参数 `chksm`,仅剔除跟踪参数。**
- **发现阶段的游标**:经 Reader 只读 SQL 批量读公众号 Msg 表,用分片 / 表级 `local_id` 游标。**不要用
  timeline 的 after-local-id 做增量分页**(读取器是在 LIMIT 后过滤 ID),**也不能拿发布时间当消息水位**;
  **分页 / 读取失败不推进对应游标**。`local_wechat_sources` 保存数量及首尾指纹,检测到源变化后重扫。先
  维护 `local_wechat_articles`,再按发布时间和启用 / 所选 biz 查询。
- **未选公众号只进本地发现索引**:不下载正文、不写共享 `articles`、不导出,匹配不打印名称。
- **内容异常不阻塞游标**:存 `local_wechat_message_issues`(位置、指纹、原因),后续定向核对异常行、变化
  后再解析;能确认属于未选公众号的异常不进同步提示。整条图文解析失败仍从完整文章 URL 提取唯一 biz,另存
  `local_wechat_issue_biz`,不依赖成功文章才能诊断覆盖。读取失败按稳定的会话 Msg 表名跨分片追溯 biz
  (新分片没有成功文章也能关联到旧分片),必要时仅用同名线索保守阻止对应账号更新时间、不建立文章归属;
  **未知且无关联的失败不冻结其他账号,完全无关联线索的消息不能改变其他账号状态**。
- **诊断与提示的口径**:无 biz 的同名会话只生成「归属待核实」诊断,不能成为文章身份映射;有不可读推送的
  所选账号均列入待处理明细(含已有历史文章),存量条数明确标注,账号诊断排在正文待补之前;同名冲突 / 无
  归属线索的异常只汇总一次,不重复归入各号;只将有具体候选关联的缺口标为覆盖待核实,并在汇总中列候选
  名称。正常未同步账号仅汇总「在绿泡泡关注并同步后可采集」,不生成永久待办;同时存在无归属推送时提示改
  为「未匹配到本机推送」,附条件性的关注 / 同步指引和「可能属于其中某个号」说明。
- **`latest_crawl_at`** 对已有覆盖的账号统一记录最近完成发现检查的时间,不以新文章或隔离坏推送决定是否
  更新。进度 `phase=discovery/download`,正文以篇数计数,保留原通道事件兼容。
- **原始 XML 只在内存中解码**;压缩消息用锁定依赖 zstandard;旧 JSON 映射不再用于同步。
- **正文失败存 `article_fetch_state`,按退避重试,不能用文章发布日期判断删除。** 本地正文暂不可读走
  `body_failures` 待处理明细,不进 `errors`、不使抓取阶段判红。`is_wx_deleted` 的历史自动退休记录允许
  重新入库,用户删除及身份黑名单仍拦截。
- **导出保留 `无正文,跳过` 明细协议**供 CLI 生成 `no_body`,正文缺失不建议标记绿泡泡删除。明细要带**身份**
  (`export_obsidian.py --report` 写的结构化 JSON,`cli._no_body_items` 优先读它),面板据此点开原文、按
  `cli articles drop` 把这一篇永久排除(见 `failure-drop.md`)。**那条删除要带 `--link`**:库里已经没有
  那一行时,缺行不是排除凭据,只有链接算得出跨通道也认的那个身份。

### 安装与运行

- 采集器是**一次性 CLI,不是常驻服务**:`cd collector && ./.venv/bin/python -m cli <命令>`(常用
  `status` / `collect` / `export` / `accounts list|add|remove` / `login`)。**stdout 只出 NDJSON 给程序
  读,人看的提示走 stderr。**
- **`collector/api.py` 不再是 API**:原来的 FastAPI 后端、`server.py` / `web_app.py` / `src/api/` 和 Vue
  前端已删,别加回来;它只剩 CLI 和采集流程共用的三个函数(数正文字数、把一篇文章写进库、抓正文),文件
  名没改是因为 `cli.py` 和 `src/collect/` 里的 `import api` 还指着它。
- **`collector/data` 和 `collector/.venv` 丢了就跑 `./collector/setup.sh`**(两者都是链到仓库外真实目录
  的软链接,新开的 worktree 只带源码,主检出被 `git clean -xd` 扫过也会没;脚本幂等)。缺链时面板顶栏报
  「采集器还没装好 · 缺 .venv、data——跑一次 ./collector/setup.sh」,抓取 / 导出两阶段落 skipped 而不是
  error。**别再让它退回 `sys.executable`**(判定在 `wechat_local._backend_problem()`):那是知识库自己的
  解释器,拿它跑 `-m cli` 必死在 `import requests`,报出来的 traceback 完全指不到 setup.sh。
- **别把 `collector/data` 或 `collector/.venv` 加进版本库。** 它们是符号链接,`data/` 那条带斜杠的规则
  挡不住,.gitignore 里另有不带斜杠的显式两行,别删。
- **接入目录(`KB_WECHAT_RUNTIME`,放访问材料和备份)的路径上只许有 root 的符号链接**
  (`wechat_runtime._foreign_link`)。防的是接入目录或某一级上层被换成链接、把材料引到别处;按内核解析
  顺序逐段走,链接目标里途经的链接一样过判据,Windows 看不出属主一律拦。**别退回「上层任何一级是链接就
  拒」**:macOS 的 `/var`、`/tmp` 是系统链接,`tempfile` 给的目录全在 `/var/folders` 下,那样整块接入在
  `/tmp`、`/var` 下一律报错。回归 `tests/test_wechat_setup.py`。
