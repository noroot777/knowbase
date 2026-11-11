# kb.db 的维护互斥锁

管 `kb/maintenance.py`(`maintenance_lock()`)和所有取这把锁的写入口,以及「改一篇已索引 md 再登记
`content_hash`」的那一层(`kb/doc_rewrite.py`、`kb/extract_writeback.py`)和索引的删除授权(`scanner.scan_all` 的
`ScanReport`、`store.remove_missing_documents`)。

## 硬约束

### 谁取这把锁、圈多大

- **写 kb.db + vault 的几条路共用一把跨进程独占锁**(`maintenance_lock()`,flock 在 `data/feeds-trim.lock` 上):
  存量清理脚本、订阅同步的存盘(`sync._save_result`)与导出(`sync.export`)、索引的两条入口
  (`pipeline_stages._run_index`、`cli.cmd_index`)、条目化的就地入库(`pipeline_stages._ingest_pretagged_sources`)、
  提取的 tag 回写(`extract.writeback_extraction`,**四个**调用方:管道 `_extract_pass`、`kb extract --writeback`、
  `scripts/extract_parallel.py`、软广补判经 `sync_promo_tag` 进来的)、提取结果的交付(`extract.commit_extraction`)。
  每一条都是「先读一份快照 → 过一会儿再按它写盘」,不互斥就能用删除之前的快照把另一边刚删掉的东西复活(搜得
  到、点开没有原文,重跑清理只说「无事可做」)。
- **口径是「凡是写 kb.db 或 vault 文件的入口」,不是「两条索引入口」,也不按「谁来按回车」分。** 判据只有:
  **写哪张表** + **写不写 vault 里的文章文件**。条目化那条自称「只增不删」,可它末尾调的 `embed_pending_chunks`
  补的是**全库**待编码的 chunk;手工一次性运维脚本同样要取(「人在边上看着」挡不住另一个进程里的定时同步)。
  全仓 `upsert_document` 三处(`_index_pass` / `_ingest_pass` / `cli._index_pass`)、`insert_vectors` 只有
  `embed_pending_chunks` 一个入口,都在锁里。
- **粒度是整趟,不是只圈写的那几句**(竞态的那一半在「读」),scan → upsert → remove 一整段都在锁里。**向量
  编码也在锁里**:`chunk_vec` 是 sqlite_vec 虚表、**没有外键级联**,清理在中间删掉 chunk 的话后面几批会按不
  存在的 chunk id 插回向量,这些孤儿行**照样占着语义检索的候选名额**。代价是一轮大编码攥着锁几分钟,这是统一
  互斥的标价。
- **提取 tag 回写的粒度是「每篇各取一次」,不是整趟提取**,模型请求留在锁外(否则攥着锁等几十次 LLM 往返)。
- **不会抱死**:这是唯一一把跨进程维护锁,没有任何路径持着它再去取别的锁;同线程重入直接放行(flock 认的是
  open file description)。锁的是 `data/` 下**单独的 lockfile**,只创建不删除;**文件名沿用 `feeds-trim.lock`**,
  改名等于在升级窗口里让两个持锁者同时写。
- **测试里必须把 `maintenance.DATA_DIR` 指到 tmp**(`tests/feed_trim_fixture.py`,以及会真走 `sync.export` 的
  那几个测试)—— 不指的话会去 flock **生产**那个 lockfile,被 kb-web 正在跑的索引挂住几分钟。

### 等锁:上限、出声、停止

- **等待有上限,而且等的时候要出声**(`KB_MAINT_LOCK_WAIT`,默认 900 秒;`on_wait` 立刻一次、之后每
  `NOTIFY_EVERY`(60)秒一次)。超时抛 `LockBusy`,一律「什么都没动」收场:index 阶段标红写明原因、`kb index`
  退 2、清理脚本退 2 且一个字节没改。**无限等更坏**:管道是单例,一个卡住的持锁者会把面板同步、定时同步和
  日报一起冻死;不出声则面板像卡死。
- **等锁期间还认「停止」,而且认它的回调跟出声那个分开**(`_lock_waiter`:`on_poll` 每 `_POLL`(0.25)秒一次,抛
  `_StopWhileWaiting` 让阶段落 `stopped` 而不是红)—— 挂在同一个回调上,那一下最坏 60 秒后才被看见。
- **`flock` 一成功就返回,所以拿到锁之后还要再认一次停止,但只在真等过锁时才补这一次**
  (`waited["on"] and stop_requested`)—— 无条件检查会把刚放进 index 的那一轮当场顶成 stopped。
- **补判等不到锁时 `LockBusy` 照常抛出去、整轮中止**(`_flag_in_vault` 只接 `OSError`)。
- **给原来不取锁的路新加取锁,就是新开一个失败口子,都不许把「什么都没做」报成成功。** `rewriting(...,
  on_wait=)` 默认打一行「等维护锁」。**`step_linkify` 等不到锁只收住这一步**:打一行 + `break`,退出码还是 0、
  pages/index/图谱照跑(双链化按 GRAPH_MARK 幂等,下一轮补回来)。**`backfill_youtube_summaries.py` 把已补上的
  提交掉再退 2**(退 0 等于说「都补齐了」)。

### 索引的删除授权

- **扫描产出不是删除授权。** 两个全量索引入口必须把 `scanner.scan_all(report=...)` 完整消费后的 `ScanReport`
  交给 `store.remove_missing_documents`;裸路径集合和提前停止的扫描一律拒绝。读失败、解码失败、未完成/非法
  frontmatter、空白占位、已有来源根不可用、子目录无法枚举或扫描期间目录变化时,保留相关来源全部存量。其它
  无异常来源照常增量索引与清理,身份连续的合法空目录仍可证明该范围中文件确实删除。
- **删除授权按扫描覆盖的路径范围判,不是只按文档的 source 标签判。** 未扫描、停用、`skip_dirs`、符号链接子树
  和来源 root 改名后遗留的旧范围都不授权清理;先完成所有候选文件的缺失探测,再重验目录,最后按最终范围状态
  统一冻结删除集合。后发现的错误撤销该范围之前的全部候选,重叠范围中任一范围不授权就不删。CLI 有扫描异常
  退 1,周期索引的 index 阶段报 error 并列出保留原因,不许把缺口报成一次绿色同步。
- **每个已知目录的物理身份跨轮保存。** `index_scan_directories` 随成功读取的文档记录新目录的设备号/inode,
  `index_scan_roots` 保留旧根身份兼容。根或子目录实体变化、已知子目录消失且仍有未观察到的存量时,即使存在
  同名空壳也不授权删除,重复运行和重启不能自动采信它。全部存量重新被观察到后才接纳新目录,或由显式清理移除
  旧存量后继续。无法区分整棵子树真删与离线时保守保留,但同一目录内真实删文件仍正常清理。单篇入库只补尚未
  记录的目录,整轮无误的范围才补全空目录、在全部存量核实后更新已有身份;不能用眼前空目录补造旧文档的历史。
- **文档与其目录凭据同事务持久化。** `document_scan_evidence` 绑定文档路径、来源、整文指纹及从来源根到文件
  父目录的完整设备号/inode 链。扫描在读取原文前后核验该链,`upsert_document` 在同一保存点写文档、派生索引和
  凭据,失败撤回本篇而不替调用方提交。CLI 提前提交、周期索引、带其它读失败的扫描和只增不删的条目入库都共享
  此契约,不依赖整轮扫描成功才保存已交付文档的证据。没有有效凭据的新版本写入撤销旧凭据,不得借用旧版本的
  授权。
- **缺证据默认保留,不是默认删除。** 缺失清理必须核对每篇已提交文档的凭据及完整目录链,缺失、损坏、版本不符
  或任何目录无法核实时撤销相关范围全部候选;升级旧数据也如此,全局目录表有记录也不能替未知文档作证。三个
  入库入口成功读回同路径、同来源、同整文指纹的未变原文时可建立安全基线,SQL 写入仍带这三个条件;不为补凭据
  重建 chunk/向量或覆盖模型摘要,看不到原文时不得自动采信空壳。
- **从未初始化的可选来源不是同步失败。** 仅根目录不存在、没有目录历史、既无该来源也无该路径范围存量时,该
  来源不报错但也没有删除授权。曾观察到的空根属于已有来源,失联必须报错;权限错误不能降成未初始化,更不能为
  消除告警擅自创建来源目录。
- **显式清理不能伪造全库 alive 集。** 历史清理与永久排除只把已获授权的路径交给 `remove_documents`,不得借
  `remove_missing_documents` 绕过扫描凭据。扫描判定的真实缺失留下可撤销收藏关联,显式删除则取消相应恢复
  资格;见 `fav-snippets.md` 的「扫描缺失的可撤销关联」。

### tag 回写与取锁前的事务

- **提取的 tag 回写也在锁里,而且锁内要先确认这一篇还在**(`_still_indexed`:文件在 + `documents` 有行;不在
  就返回 False、**不抛异常**)。`writeback_tags` 是整份读改写,清理在中间把这一篇删干净的话那次写回**把 md
  文件重新创建出来**,之后谁也收不掉(外键级联只管表);抛异常则会把用户主动清理掉的文章记成提取失败。管道里
  存量提取那条并发路径在 index 之前就被 join 掉了(`pipeline._run_pipeline`)。
- **取锁之前必须先把写事务落盘,而这件事由共用入口自己负责**(`writeback_extraction` 和 `commit_extraction`
  里的 `if conn.in_transaction: conn.commit()`)—— **SQLite 的写锁不认这把维护锁**,攥着没提交的写事务去等锁,
  持锁的清理卡在自己的 DELETE 上、到 busy 超时半途退出,搜索里留着刚删掉的旧文。判据是**两层**:共用入口自己
  flush + 调用点时序照旧写明白(`promo_backfill.cmd_run` 整组判定先 `conn.commit()`、再逐篇
  `_flag_in_vault`);另有一条回归钉住全仓调用点的名单。

### 改一篇已索引 md 的展示层

- **只有一个入口:`kb.doc_rewrite.rewriting()`**(读原文 → 变换 → 写回 → 登记 `content_hash` → 提交,整段在
  锁里、全程**同一份快照**,一个协调区间只许写回一次)。`wiki_daily.step_linkify` 和
  `scripts/backfill_youtube_summaries.py` 都走它;自己 `write_text` + 刷 hash 的话,另一个进程在两步之间换掉
  正文,未索引的新正文就被认证成「已索引」,之后每轮索引都报未变。
- **`step_linkify` 必须用 `wikilib.linkify_text(u, p, text)`(接受调用方给的那一份文本),不许用自己读文件的
  `linkify_doc(u, p)`** —— 后者又是两份快照。
- **`Rewriting.write` 写回走原子替换,口径和 tag 回写同一份**(`extract_writeback.replace_md`:同目录临时文件 →
  `flush` + `fsync` → `os.replace`;见 `promo.md`)。`write_text` 先截成 0 字节再写,中间进程没了就剩个空文件,
  而**这条路连待办都没有**,那篇正文永久没了。
- **写 `documents.content_hash` 的语句全仓只许有两处**:`store.upsert_document` 和
  `doc_rewrite.register_written`。`extract_writeback.refresh_content_hash` 只是转发。

### 「登记已索引」的三样证明

- **登记 `content_hash` = 声明「这份文件已经索引过了」,要三样证明,都在 `doc_rewrite.register_written` 这一个
  边界上,不许在调用者里自证**:①登记的是调用方**本次真正写出去的那一份**(交付写出快照,退出前再读一次磁盘
  比对;管别人插进来改了文件);②这一份现在重新索引一次,**库里从文件来的东西不会变**
  (`index_projection_matches`;管变换自己越界);③库里记的还是**动手之前那个 hash**(条件 UPDATE 自己的
  WHERE)。**不满足就保留待索引,不是认证**(0 行正是想要的末态)。
- **③ 的 `expect` 就是 `hash(before)`,`before` 交的是「索引消费的那一份原文」本身、不是它的 hash**
  (`register_written(conn, path, before, written)`)—— 分开传会对不上,② 就拿着一份不是索引消费的原文去判。
  `before=None` 一律拒绝。
- **「刚读到」不许充当「刚写出」。** 登记用的 hash 和 ① 比的那一份都取自调用方交付的写出快照。所以写 md 的
  函数一律**返回写出去的整文**(`writeback_tags`、`remove_writeback_tag`、`align_promo_tag`、`Rewriting.write`
  存的 `new_text`),`refresh_content_hash` 必传 `written`、自己不读磁盘(回归
  `tests/test_extraction_body_version.py`)。
- **`register_written` 里读几张表 + 那句条件 UPDATE 要在同一个事务里**(`BEGIN IMMEDIATE`;调用方已在写事务里
  就沿用)。跨四张表没法把判据塞进一句 WHERE;锁序仍是维护锁 → SQLite 写锁。
- **「拿不准就保守拒绝」在这里不是安全侧。** 拒签一次 = 下一轮重建,而重建对 `doc_tags` 是**先删全部再只从
  文件重建**、对 summary/entities 是按文件重新派生 —— 库里专有的提取标签和模型给的摘要/kind 当场永久没了
  (`extracted_at` 非空,不会重提)。所以每一道闸都得问「索引这一趟到底会不会动这个值」,并分清差异的**方向**和
  **归属**(归属只有拿 `before` 比才问得出来)。判据比的是两份**文件快照**,所以拒签不会死循环。
- **「动了」不等于「该拒」:动了而且已经进库的必须照旧登记得上**(摘要回填:同一个协调区间里写 `summary:`
  并更新 `documents.summary`)。kind 那一段同一个取舍,目前没有消费方,**不删它**。**合法回写(落库 → 提交 →
  回写 md)同理** —— 误报的代价是每轮索引把这批文章重切重编码,外面看不出来。

### ② 的投影判据怎么比

- **比的是整份索引投影,不是模型输入那三样。** `index_input_matches`(标题/账号/拼接正文)**只给软广补判用**;
  拿它签「已索引」会漏掉 `doc_tags` / `url` / `published` / `source` / `chunk.heading` 和分块边界。投影走
  `scanner.doc_from_text`(**和索引同一个函数**);`tests/test_doc_rewrite_roster.py` 按它的 SQL 枚举列名。
- **要连 upsert 之后那一步一起比。** 三个索引入口都在 upsert 之后跑 `parse_pretagged` → `save_extraction`,把
  frontmatter 的 `summary` 和 `project` / `kind` 写进 `documents.summary` 和 `entities`;漏掉它们,外来编辑改了
  这两样时收据照签,库里一直是旧值。名单那一侧钉住「这一趟都调了哪些函数」。
- **只许问「文件自己声明的那句话动没动」,不许问「库里和文件一样吗」**(模型提取写进库的摘要和 kind,md 里
  可能压根没有那几行,「不等」是常态)。**撤回也算动**,所以比两份快照。
- **「文件改了那句话」和「解析被新加的标签激活了」是两件事。** `parse_pretagged` 没有 topic/entity 标签就整体
  返回 None,第一次回写补上标签时它的输出从无到有,而 frontmatter 一个字没动 —— 拿它的输出比,一次正常的提取
  交付就被拒签重建。**`_extraction_claims` 一律读 frontmatter 和标签本身**;激活单独放在 `active` 里,只给
  summary 那一段当闸。
- **分三句话判,不许混**:**summary 那一行**改了(含撤回)、而且这一份会触发提取那一步,才要求
  `documents.summary` 已跟上;**实体成员**(声明了哪几个 `entity/*`)新声明/撤销了哪个,就问 `entities` 里
  **在不在**、**不问 kind**(那行是模型给的 kind);**`project` / `kind` 那句话**它自己改了才要求指到的那几行
  kind 跟上,而且只问文件现在还声明着的那个实体。
- **`doc_tags` 里有 `entity/*` 不是「这个实体已入库」的证明**(`save_extraction` 对 `doc_tags` 只增不删、对
  `entities` 先删再重建,「历史标签在、实体行没了」是常规状态)。实体成员按 `entities` 问。
- **标签不是集合全等,分三段判**:①**文件上有的,库里得都有**(反方向不能要求:`kb extract` 不带 `--writeback`
  时结果只落 `doc_tags`,是合法状态,拒它恰好触发把这批标签永久删掉的重建);②**文件上刚删掉的,库里得也
  没了 —— 要 `before` 才判得出来**(末态上两种来源长得一样,只有看它在不在原文里才分得开);③**`flag/软广`
  按落库那份判定归一化,规则和索引同一份**(`store.promo_tag_wanted`:hard 该有、none/soft 该没有、还没判过
  `''` 就跟着文件)。那条规则有**两份实现**(纯函数 + `_align_promo_tag` 的两句 SQL),有一条回归真跑
  `upsert_document` 和纯函数对账。
- **来源名按路径推**(`source_name_of`:`source/<name>/...`),**不去遍历 `config.SOURCES` 比 root**(那张表在
  模块加载时把 root 算死了,夹具打桩 `VAULT_ROOT` 之后全部失配、判据退化成「永远不一致」)。路径不是那个形状
  时退回库里那个值。`scanner.doc_from_text` 因此接受 `rel_path`。

### 回归怎么写

- 回归文件:`tests/test_index_lock.py`(写 kb.db)、`tests/test_writeback_lock.py`(写 vault 文件;摆盘
  `tests/feed_trim_fixture.py`);登记那一层 `tests/test_doc_rewrite.py`、`test_doc_rewrite_tags.py`、
  `test_doc_rewrite_derived.py`、`test_doc_rewrite_roster.py`(摆盘 `tests/doc_rewrite_fixture.py`)。
- **末态断言排在过程观察之前**(只验「锁取了没有」,一个什么都没防住的实现也能全绿);竞态里清理抛的异常要
  收下来记成一个值。**被 race 的线程必须在打桩还生效的时候跑完**,否则回写读的是生产 `VAULT_ROOT`。
- **①② 互为备份,想分辨哪一道还在取决于注入时点**:外来进程插在写回之后,① 拦;插在写入函数读文件之前,
  只有 ② 拦得住。**两种时点各要有一组**(`rival_slips_in_after_the_main_writeback` /
  `rival_slips_in_before_the_main_writeback_reads`)。①-独有那一档的摆盘要挑索引压根不读的 frontmatter 键
  (`note:` 那类)。
- **夹具要摆生产那个形状**:`run_main_writeback` 带 `entity=`(生产里 `--writeback` 两样都写);手工摆盘要把
  md 上那组 tag 一起插进 `doc_tags`。**每条「该拒」都配一条「合法的照旧登记得上」。** 没有端到端红的那几段
  (撤销的实体、summary 的激活闸、kind 的声明闸、kind 已落库那一半)按单元形状钉着,别因此删它们。
- **反向验证的替换要自己证明落地了**(`assert old in s`)—— 没落地的替换和一道真冗余的防线,输出一模一样。

### 已知遗留

- **`save_extraction` 的重建语义本身是有损的**:任何一次重建都会在 md 有 topic/entity 标签时按文件重新派生
  `documents.summary` 和 `entities`,模型给的那两样被盖掉且不会重提。修它要给这两样加来源归属,动的是提取与
  索引的语义;这一层只保证自己的几条路不会无谓地触发它。
- **`test_feed_translate.ColumnBackfillTests.test_two_first_accesses_both_succeed` 是已知的负载敏感 flaky,红了
  先别当回归。** 判据是报错内容:`duplicate column name` 才是它要抓的回归,`database is locked` 是 `reg.db()`
  在 `BEGIN IMMEDIATE` 之前那两句 DDL/PRAGMA 上的争锁窗口(真实的产品行为;要修得动 `reg.db()` 的锁序,单独
  立项)。
