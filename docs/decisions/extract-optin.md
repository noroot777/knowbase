# 订阅级的提取开关(kb/extract.py 的 pending_docs + extract_optin.py)

管 feeds 那几类来源要不要买提取:`subscriptions.extract` 这一列、`kb/extract.py` 的 `pending_docs` 里那道闸、
`kb/extract_optin.py`(从 kb.db 只读挂上 feeds.db 做 JOIN),以及读不到 feeds.db 时提取阶段怎么收场。

## 硬约束

### 这道闸的口径

- **feeds 那几类来源(rss / social / web / digest)默认不买提取,逐条订阅自己说了算**(`subscriptions.extract`,默认 0)。
  聚合类来源的长文每篇抽出一堆只出现一次的细碎实体(rss 778 篇已提取文档贡献了 1024 种全库独有标签,占全库 5.9%),
  把标签检索和 wiki 主题页稀释成噪声。**污染大户是 rss 不是 social,所以口径必须逐条订阅,整类开或整类关都不对。**
- **不提取 ≠ 进不了知识库。** 索引(FTS + 向量)照旧全量跑,关掉只少了 `entity/` `topic/` 标签、摘要和软广判定。
  **面板上那句说明必须写「不开也能被全文和语义检索搜到」**,否则「不提取」会被读成内容进不了知识库。
- **绿泡泡和别的非 feeds 来源不受这道闸影响**,照旧全量进队列。
- **`pending_docs` 是唯一口径**,一处改动同时治提取队列和面板那个「当前待处理 N 项」(`pipeline.pending_counts`)。
- **一个条目同时属于几条订阅时,判据是「任一归属订阅开着就提取」。** 漏提取可恢复(`extracted_at` 仍是 NULL,开关一开
  自动回队列),多提取只是多几个标签。
- **`limit` 截的是过滤之后的结果。** 反过来的话 `retry_failed_plan` 那句 `pending_docs(conn, limit=1)` 会在「第一条恰好是
  被拦下的 feeds 文档」时报「没有积压」,而绿泡泡那边明明还排着。
- **同步入口不二次把关**:`intake_api.sync` 的阶段里带 `extract`(要不要花钱由订阅级开关回答;没开过开关的库跑到这一步
  是「没有待提取的文档」,一次模型都不调)。`feeds/schedule` 已拆掉(见 `sync-schedule.md`),extract 现在由日报那一轮
  的入库段统一跑一次;这道闸的位置和口径不随「这一轮由哪个入口起的」变。
- **存量不回滚**:已提取的那批留着。想清要双写(`doc_tags` + md frontmatter 的 `tags`,走 `remove_writeback_tag`)并
  重置 `extracted_at`,那是不可恢复的(重提要再付一次钱)。

### 列与迁移

- **老库里的订阅一律补 0**(`kb/feeds/schema.py` 的 `_ADDED_COLUMNS`:`extract INTEGER NOT NULL DEFAULT 0`),这是有意的
  口径收紧。补成 1 会让存量那几十条聚合订阅继续往标签里灌噪声,而用户以为自己拿到的是新规则。新订阅默认关。
- **独立一列、不放 `config`**:换链接时 `save_subscription` 的 `reset` 会把 config 整个清空,那是采集进度该有的下场,
  不是用户配置该有的(理由同 `fulltext`,见 `fulltext.md`)。
- **弹窗要回显这个开关,保存时同一次 PATCH 把 `extract` 和 `fulltext` 都原样带上**,订阅行上标出开着的。「永远渲染成
  未勾」的后果是用户开了提取,过几天改个名字再保存,开关被静默关掉;两个开关挤在同一个弹窗里,「改 A 把 B 静默重置」
  只有摆进同一条用例才看得见 —— 所以探针和补抓开关放在同一个文件(`tests/fulltext_probe.mjs`)。

### 两个库不合并,用只读 ATTACH

- **不把 feeds.db 和 kb.db 合成一个库。** `ATTACH + LEFT JOIN` 整条判据只要几毫秒,合库的代价都是实的:
  - 废掉一个有意设计的并行写窗口 —— `_run_pipeline` 里 crawl 和「存量提取」是并行的两个线程,安全边界正是「提取只写
    kb.db、抓取写 feeds.db」;向量编码攥着维护锁的那几分钟(见 `maintenance-lock.md`)采集也照跑。
  - 两个库的恢复语义相反:kb.db 坏了可以删掉从 vault 重索引;feeds.db 装的是采集水位、etag、翻译成品、补抓状态,
    **重建不了**。
  - feeds 那侧现在裸 `sqlite3` 就能读(collector、脚本、备份都靠这个),kb.db 要加载 sqlite_vec 扩展才能完整打开。
- **ATTACH 只用于只读 JOIN,写入绝不跨库。** WAL 下涉及多个库的事务不是原子的,跨库写会在崩溃点留下半个结果;
  `mode=ro` 把这件事从「约定」变成「物理上做不到」,也保证这一路**不会建出任何东西**。
- **`store.connect` 必须显式 `uri=True`。** ATTACH 认不认 `file:…?mode=ro` 取决于连接有没有带 `SQLITE_OPEN_URI`,不带时
  只能靠 SQLite 编译默认值:Homebrew python3 的 SQLite 开了 `USE_URI`(掩盖这个缺陷),**服务实际用的 `uv run --offline`
  那份没开**,ATTACH 直接 `unable to open database`。后果不止于 feeds:只要候选里有 feeds 来源,整个待提取查询就取不到
  结果,混在里面的绿泡泡积压也跟着不处理。(钉它的那条回归是过程断言,在开了 `USE_URI` 的本机恒绿。)
- **地址要用 `store.db_uri` 的规范 URI,不许手拼 `f"file:{path}"`。** 路径里的 `#` 和 `?` 会被当成 fragment / query ——
  不是报错,是**打开一个名字更短的别的库**,顺带在截断处凭空建一个文件,`mode=ro` 一起失效。`Path.as_uri()` 把这些字符
  一并 percent-encode。**`store.connect` 主库路径同理必须走 `db_uri`**(开了 URI 支持之后主库路径也按 URI 规则解析)。
- **ATTACH 用参数绑定。** 今天是冗余带(`as_uri()` 已把单引号编成 `%27`),留它是构造上的:「地址怎么来的」和「地址
  怎么进 SQL」是两件事。
- **ATTACH 之前先问一句「这一批候选里有没有 feeds 来源的」。** 全新安装、纯绿泡泡的库压根没有 feeds.db,无条件 ATTACH
  会为一个不存在的故障抛异常,而这个函数坐在面板每次刷新那条路上。
- **进来之前先 DETACH 一次**:上一次死在异常里没摘干净的话,同名 ATTACH 报「already in use」。
- **补列迁移要先于这次只读 JOIN。** `subscriptions.extract` 是 ALTER 补出来的,而补列只在 `reg.db()` 里跑;升级后第一条
  命令如果是 `kb extract`(或管道的并行存量提取),JOIN 当场 `no such column: s.extract`,而先打开一次面板再跑就好了。
  补列借一次 `reg.db()`(幂等,口径只有那一份)。
- **顺序是「先只读挂上去看一眼,再决定要不要跑迁移」,不是反过来;判据是挂上来之后有没有 `subscriptions` 表,不是
  文件在不在。** `reg.db()` 会建表、补种默认订阅:`feeds.db` 被截成 0 字节时 `exists()` 为真,先调它就把库重建成全新的
  空库,开着提取的订阅归属没了,JOIN 正常返回 0 条 —— 该让人去恢复备份的状态被解释成「没有待提取的文档」。空库和垃圾
  文件都过不了这道判据,真旧库过得了、只是少一列。常态下(列早补齐)根本不调 `reg.db()`:它每次都要 `BEGIN IMMEDIATE`
  抢 feeds.db 的写锁,而这里是面板刷新路径。

### 两个库之间唯一的接缝

- **`source/<kind>/<item_key>.md` 是一条隐式契约**:由 `sync._export` 落盘(`root / (item['key'] + '.md')`),由
  `extract_optin.FEED_DOC_PATH` 在 SQL 里重建。`_export` 哪天改了落盘路径(换目录、换文件名、加一层子目录),这边会
  **静默**匹配不上:那条订阅即使开着提取也一篇都排不进队列(方向上可恢复,但没人会发现)。回归要真跑一遍
  `sync.export` 再按 SQL 里那个拼法反查,不能只用自己按约定摆的 md。

### 读不到 feeds.db 时

- **抛,不静默放行也不静默拦死。** 静默返回空(当成「一条订阅都没开」)会让所有 feeds 来源的提取悄悄停住,而面板上
  「当前待处理」是 0、阶段是绿的,和「真的没有积压」长得一模一样。库没了而候选里还有 feeds 文档时也要抛,且不许顺手
  把库建回来。三条调用路径各自接住:
  - **`_extract_pass` 把原因记进 `stats["blocked"]`,让收尾去落阶段**,不在这里自己 `_stage` 一次就 return —— 它的调用方
    (`_run_extract` 单轮、管道的存量 + 增量双轮)随后都无条件走 `_finish_extract_stage`,那边按计数全 0 把阶段刷成
    绿色的「没有待提取的文档」,中途那句红字当场被盖掉。
  - **`blocked` 必须单独记一档**(那几个计数数的是「处理过的文档」,这一档一篇都没看到,0 在那句判断里的意思正好
    相反)。`_finish_extract_stage` 里认它的那一句**排在所有计数之前**,并单独给一条 failures 明细。
  - **读到队列就把 `blocked` 清掉,而且要排在「空队列 return」之前。** 两轮共用同一份 stats:只在异常时赋值、不在成功时
    清除的话,存量那轮失败、增量那轮已经恢复之后,收尾仍报那条已恢复的错误;清除放在 return 之后等于没清(后一轮合法
    地读到空队列同样是恢复)。**反面:两轮都失败照旧是红的,不许无条件清。**
  - `pipeline.pending_counts` 本来就包在 try 里,面板那个数显示不出来。
  - **`retry_failed_plan` 照样把 extract 排进计划**:这条路只决定「要不要跑这一步」,诊断归 `_extract_pass`。在这里吞掉
    的话用户收到的是 409「上次运行没有失败项」,指向完全相反的下一步。

### 测试

- 回归 `tests/test_extract_optin.py`;前端在 `tests/test_fulltext_browser.py` → `tests/fulltext_probe.mjs`。
- **脚手架 `OptInCase` 把 `store.connect` 整个换成指向临时库的替身。** 它的默认参数 `db_path=DB_PATH` 在函数定义时就
  绑死了生产路径,而 `_extract_pass` / `_extract_one` 里是裸调 `store.connect()` —— 只 patch `config.DB_PATH` 的话,走进
  管道那几步的用例读的是生产 kb.db(口径同 `tests/test_extract_no_body.py`)。
- **摆 feeds 来源的既有夹具要跟这道闸对齐**,否则红出来指向的地方和它们要钉的事无关:`tests/test_extract_no_body.py`
  摆的是 `dr-gzh`(非 feeds 来源),别改回 `source/rss/*`;`tests/test_feed_fulltext.py` 的 `FullTextCase`、
  `tests/feed_trim_fixture.py` 的 `sub()` 建的 rss 订阅带 `extract: True`;`tests/test_feed_sources.py` 钉住的 stages
  列表是四步。
