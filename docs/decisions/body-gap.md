# 正文为空的两档(kb/extract.py 的 body_gap)

管提取阶段遇到 `store.doc_body()` 返回空串时怎么分档(`kb/extract.py` 的 `body_gap`)、「无文字」终态怎么存
(`documents.no_body_hash`、`store.mark_no_body`),以及面板上「当前待处理 N 项」怎么跟着刷新(`kb/static/js/pipe.js`)。

## 硬约束

### 判据

- **`store.doc_body()` 返回空串有两种原因,下一步完全相反,不能合成一句话。** `empty` = md 正文自己就是空的(抓取
  失败、转载 stub 留下的壳),重抓有机会补上,进「需回填」清单;`no_text` = md 正文**有内容,只是一个字都没有**(整篇
  一张长海报图、纯表格、纯嵌入块),chunker 剥掉图片引用之后不剩字 —— **回填救不了它**,重抓回来还是同一张图。
  不分档的话它被当成「正文为空,需回填」每轮重报、把 extract 标红、占着「当前待处理」,「重试失败项」每次都去重抓
  那张图;`extracted_at` 永远是 NULL,所以是个**永动**的噪音源。
- **判据是「md 正文照 chunker 自己那套规则剥完还剩不剩字」,不是「md 正文是不是空的」,更不是「有没有图片」**
  (`body_gap` 走 `parse_frontmatter` + `normalize_body` + chunker 的 `strip_markup`)。「为什么一个 chunk 都没有」只能由
  决定 chunk 存不存的那条规则回答,另写一份必然漂;按图片特判也不行(图里套着的表格、纯嵌入块是同一种形态)。
- **「空没空」要在剥掉阅读装饰之后问,整个判定只认 `normalize_body` 之后那份正文**(索引看到的就是它)。
  `wikilib.linkify_doc` 对正文为空的壳子照样追加图谱尾区(`<!-- kb-graph -->`),拿装饰前的原文判空,一篇真需要回填
  的空文章会被那一行顶成非空、落进 `no_text` 终态,从此不再提醒也不再提取 —— wiki 阶段跑过的文章都是这个形态。
- **第三种形态:剥完还剩字、却一个 chunk 都没有 —— 这一档不许落终态**,一律按最保守的 `empty` 办(例:一行小节标题
  加一张图,标题那行字看得见,但那一节清理完是空的、整段被 chunker 丢掉)。落终态等于把看得见的内容藏起来而且从此
  不再提取。**读不到文件**同理落 `empty`:终态会让这一篇从提取队列里消失,判不准就别固化。把标题那行字补成可提取
  正文要动 chunker、影响全库分块和重新嵌入,没做。

### 终态怎么存

- **终态存的是当时那份 `content_hash`,不是一个布尔**(`documents.no_body_hash`,`mark_no_body` 写,`pending_docs` 用
  `NOT (no_body_hash <> '' AND no_body_hash = content_hash)` 排掉)。布尔是永久封死(正文哪天补上了也不再提取);按
  hash 走则是 index 一写新 hash 就自动回队列。`no_body_hash <> ''` 那半不能省:少了它,`content_hash` 恰好也是空串的
  文档会被悄悄排掉。
- **存的是「判定时读到的那一版」,判据待在 UPDATE 自己的 WHERE 里,不许在 Python 那边先读一次 `content_hash` 再比**
  (`mark_no_body(conn, path, version)` → `SET no_body_hash = ? WHERE path = ? AND content_hash = ?`,返回写进去了
  没有)。判定在工作线程、落终态在主线程,而提取不持维护锁;无条件复制当下版本号的话,这期间被索引换成有正文的新版
  会被终态封掉:既不提取也不提醒。**0 行就是「这期间换版了」**:这一轮什么都不记(不落终态、不进 `no_text_paths`、
  不报失败),留在队列里等下一轮按新版重判。
- **正文和它的版本号要在同一个快照里读出来**(`store.doc_input_snapshot`,一条语句;三条提取路一律经
  `extract.model_input` 取)。拆成两句读,读到新版本号配旧的空正文时,上面那道条件 UPDATE 正好命中,等于自己绕过自己。
- **新增那一列在老库上是 ALTER 补的,「读列集合」和 ALTER 要在同一把写锁里**(`store_migrate.add_columns`:缺列才
  `BEGIN IMMEDIATE`,**并在锁里重新读一次**列集合;`migrate_promo` 一并走它)。不持锁的话同时首访老库的连接读到同一份
  旧列集合,后来者的 ALTER 撞 `duplicate column name`,而 `connect()` 是页面 API、提取 worker、CLI 共用的入口。
  **常态不取锁**(列都在时只花一句 PRAGMA)。`migrate_entities` 带数据回填、形状不同,没走这条路。

### 阶段结果与文案

- **`pending_docs` 是唯一口径**,一处改动同时治提取队列和面板那个「当前待处理 N 项」(`pipeline.pending_counts`)。
- **`no_text` 那档的文案里不许出现「正文空」三个字**:`pipeline_retry.retry_failed_plan` 按这三个字决定要不要跑回填
  脚本(两边约好的暗号),而这一档回填每次都是白跑。现在写的是「无正文 N(仅图片等,已记录不再提示)」。
- **它不判红、不进 failures 明细**(明细是「还没做完的事」,这是「做不了也不用再问的事」);数字留在 detail 里,标题
  留在管道日志里。
- **落终态要把这一篇的旧失败计数一起清掉**(`failed_paths` 也 `discard`,同普通成功那一支)。存量轮临时失败、增量轮
  落终态是正常形状,只清 `empty_paths` 和 `failures` 的话收尾按留着的 `failed_paths` 判红,面板写「失败 1」而明细里
  一条都没有。
- **三条提取路径共用同一份判定**(管道 `_extract_one`、`kb extract`、`scripts/extract_parallel.py`);各写各的,命令行
  跑完不落终态、下一轮管道又重报一次,或者拿空串去调模型、按 token 付钱换一份只凭标题编的判定。
- **`extract_parallel.py` 的预筛循环按「试过几次」提交、不按「写进去几条」**:条件 UPDATE 返回 0 行时也开着事务,
  而后面的 tag 回写要先取维护锁,攥着没提交的写事务去等锁会把持锁那边卡死(锁序见 `maintenance-lock.md`)。
- 想真正读到这类文章的内容只能 OCR / 多模态读图,那是按篇计费的另一笔开销,没做(这种形态量很小,修的理由是止住
  永动噪音源)。

### 面板上的「当前待处理 N 项」(`pipe.js`)

- **不能只在 running→idle 那个跳变上刷新**,另按「出现了一轮新的已结束运行」判(`s.run_id || s.finished_at` 变了就
  补拉一次积压数)。这一档一次模型都不调、整轮几百毫秒,比轮询间隔(空闲 6 秒)短得多,页面一次都没见过
  `running=true`,旧数字会一直挂到手动刷新;后台定时跑完的那一轮同理。**这条路不弹「已结束」那句 toast**(用户没
  见它开始)。
- **那次刷新不许被在途的积压查询吞掉**(`pipePendingWanted`:在途时记一笔欠账,等它收尾了补发,**真的应用上去才算
  刷新完**)。「出现了新的一轮」一轮只说一次,在途那次查询只答得了它开跑那一刻的事实;直接 return 的话旧回包又被
  身份那道闸丢掉,面板永久停在旧数字。「应用了才清欠账」今天是冗余带(每一种会让回包作废的变化本身都会再安排一次
  刷新),留着是构造上的不变量。
- **回包「是哪一轮的」认 `run_id`,不拿 `started_at` 当身份**(`pipeRunKey`,和 `pipeDoneRun` 同一个口径)。
  `started_at` 只精确到秒,两轮落在同一秒里时上一轮的积压数会被当成当前事实应用上去,之后没有人来纠正。

回归 `tests/test_extract_no_body.py`(页面那一块驱动 `tests/pipe_pending_probe.mjs`)。
