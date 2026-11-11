# 软广筛选(kb/extract.py 的 promo,落库与交付在 kb/extract_promo.py,回写在 kb/extract_writeback.py)

管提取阶段顺带做的软广判定:prompt 口径(`_PROMO_RULES`)、判定落库与交付(`kb/extract_promo.py`)、md 回写
(`kb/extract_writeback.py`)、存量补判(`scripts/promo_backfill.py`),以及检索 / 条目化 / 图鉴怎么消费
`documents.promo_level`。同一阶段的「正文为空」那道判定口径在 `body-gap.md`,本文末尾只留一份索引式的摘要。

## 硬约束

### 判定口径

- **软广判定搭在提取阶段,不单开一个 LLM 阶段**(正文已经在 prompt 里,单开一步等于把同一篇正文再买一遍)。喂进去的是
  **头 4800 + 尾 1200**:转化钩子基本都在文末,只截开头一个都看不到。
- **三档 none / soft / hard,只有 hard 被当成广告处理。** soft 是有推广性质但技术信息仍有用的(厂商通稿、带返利的推荐)。
  判定认不出时一律落 none —— 错杀会让一篇正常文章连同它的实体从条目化和检索里一起消失,漏判只是留着一篇广告。
- **hard 的两条边界是拿真实样本调出来的,别删**:①只看正文主体,不看文末的固定推广位(号主每篇都挂的加群 / 课程尾巴)
  —— **但「借壳」是它的例外**;②**推广对象是开源项目时一律不判 hard**,最多 soft。
- **「借壳」判 hard:正文整篇搬别人的稿当壳、文末接一段代充值 / 代开会员 / 卖号 / 中转站额度的交易。** 边界①放过的是
  「这个号自己写的东西 + 它每篇都挂的尾巴」,不是这个;「代充值」不许同时出现在 hard 清单和「可忽略的尾巴」里(规则
  自相矛盾时模型只能抛硬币)。**判据落在那段推广自己在卖什么,不落在正文多正经、也不落在出现过「充值」两个字**:要有
  具体对接方式(prompt 原文是「微信号、二维码、落地页地址」)加上「办理 / 代充 / 代开 / 续费」的动作。
- **借壳的反面要连同口径一起写进 prompt,少一条就误杀**:正文在报道中转站泄露事件、介绍镜像源监控项目、拿「中转站」
  作比喻(「学术走向产业的中转站」「人肉中转站」)、文末那串是本号历史文章导航而某条标题带「怎么买、怎么充值」、
  正文在讲官方订阅档位怎么选、文末只是加本号社群或加作者好友(哪怕写了「加微信」),全都不算。
- **口径只有一份**(`_PROMO_RULES`),提取阶段的完整 prompt 和存量补判的轻量 prompt 共用。改它之后顺手核一次
  `PROMPT_OVERHEAD`(只用于 scan 的费用预估,偏小会让人按虚低的报价决定要不要跑几千篇)。
- **口径改了存量要重判**(`--recheck`),否则新文章一套标准、存量另一套。

### 落库与改判

- **没拿到结论的「兜底 none」不许覆盖已有判定,闸在落库那一层,所有路都从那一句过**(`save_promo`)。`normalize_promo`
  认不出 level 时填一个 none 并标 `fallback`:还没判过时那是对的保守值,但**提取那条路同样会覆盖已有判定** —— 补抓回
  正文后 `fulltext.retire_stale` 只清 `extracted_at`、明确保留 promo(绿泡泡正文回填 `pipeline_retry` 同理),一篇已判
  hard 的广告重新排进提取,一个缺 promo 字段的回包就把它擦成 none,而 `extracted_at` 非空、它掉出所有待办。全量提取
  不能开 strict(绝大多数是第一次判,一个坏回包不该把 entity / topic / summary 整份丢掉)。**反面:明确的 none 照旧
  放行**,不然 hard 再也改不回来。
- **重判这条路上两道闸,缺哪一道都是「把判出来的 hard 静默擦成 none」。** 重判是去覆盖一个已有结论,擦掉之后
  `extracted_at` 还在、`pending_docs` 是空的,再同步多少轮也不会自己纠正。
  - ①**没拿到合法 level 不许当成「不是广告」**:重判要开 `judge_promo(require_verdict=True)`(`normalize_promo` 的
    strict)—— 回包里没有合法 level 也算进那一次重试,两次都拿不到就抛、整组记失败、旧结论一个字不动。**反面:模型明确
    说 none 时照旧改判、照旧摘 flag。**
  - ②**旧正文的判定不许盖掉新正文的结论**:判据钉在 `save_promo` 那条 UPDATE 自己的 WHERE 里(`content_hash`),而喂给
    模型的那三样(标题、账号、正文)和它们所属的那一版从 `store.doc_input_snapshot` **一条语句**里取 —— 分两次读,
    候选里可能是旧标题配新正文,而条件写拿到的是新版本号、照旧放行。0 行 = 这期间换版了 = 这一轮跳过。
- **判定针对的那组输入(标题 + 账号 + 正文),必须同时是「索引里那组」和「磁盘上那组」—— 三者同一才允许固化,而且
  这道判据要落在落库之前。** `version_seen`(= `documents.content_hash`)只证明索引记录没换版:导出和索引各自取锁、
  分两个阶段跑(`feeds.sync` → `pipeline_stages`),补判可以插在两者之间,那时磁盘上已是新正文而条件写照旧放行。
  所以 `commit_promo` 在锁内、落库之前两道一起问:①`disk_input_indexed`(磁盘上那组输入进索引了吗)②`_input_moved`
  关掉第一道(索引里那组换版了吗)。**拦下来就是一个字都没写**,库里和 md 里仍是原来那份判定、彼此一致。
- **「磁盘上那组输入进索引了吗」的判据是模型输入那三样 —— 既不是整个文件的 hash,也不止正文**
  (`disk_input_indexed`,用 `kb.doc_rewrite.index_input_matches`)。整文件 hash 会把只改别的 frontmatter 字段(翻译回写
  summary、tag 回写、wiki 追加图谱尾区,都是常态)算成「没进索引」,拦掉一次输入没动的合法改判;只比正文则放行
  「标题被换、正文没动」,把旧标题下判出的 hard 固化到新标题上。三样各走索引自己那条路:标题和账号按
  `scanner.frontmatter_input` 读(和索引 upsert 进库同一份口径),正文按 `normalize_body` → `split_chunks`(和
  `cli.cmd_index` 同一对函数)再和库里比。
- **补判的回写不许传输入指纹,和提取那三条路的差别别照抄。** 提取拿整文件 hash 当判据、作废整份结果是安全的(下一轮
  `pending_docs` 会再提一遍);补判一旦 `promo_level` 非空就再也不进默认候选,作废 = 永久漏摘。
- **`save_promo` 只返回「写进去了没有」,统计按它报。** 换版跳过的那几篇算进 hard / soft 计数就是报一个没发生的结果,
  而那是人决定「要不要接着跑几千篇」时唯一看得到的东西。它不再返回「要不要摘 flag」的一次性信号(已删,别加回来,
  见下面「幂等对齐」)。**整组都没拿到判定时退出码非 0**(「一篇都没判成」和「判完了」是两件事)。
- **`refresh_content_hash` 不许替别人那份还没索引的改动签一张「已索引」的收据。** `content_hash` 是索引判「要不要重建」
  的唯一依据;回写之前文件已经和库里记的不一样时无条件刷新,`doc_needs_reindex` 从此说「未变」,那份改动永远进不了
  chunks。所以带 `expect`(= 我动手之前读到的那份文件 hash)的条件写,**判据待在 UPDATE 自己的 WHERE 里;0 行不是
  失败**,这一篇继续带着「待索引」。
  - **`expect` 没有默认值,也不许再加一个无条件分支**(「自己刚写完紧接着刷」的单线程脚本
    `backfill_youtube_summaries`、`wiki/wiki_daily` 手里一直有写之前读的那份原文;「单线程」排除不掉另一个进程里的导出)。
  - **`expect` 这一道自己也不够,它只证明「库没换版」。** 「登记 `content_hash` = 声明已索引」的完整判据(再加
    「登记的是本次写出去的那一份」和「这一份现在重新索引一次库里不会变」)见 `maintenance-lock.md`。
  - **那两道判据不是一道**:`index_input_matches` 比的是模型输入那三样,够判「能不能固化一个判定」;登记收据要的是
    `index_projection_matches`(真实索引从这份文件派生出来的每一样都没变:`doc_tags` / `url` / `published` / `source` /
    `chunk.heading`、逐块而不是拼接的正文、upsert 之后写的 `documents.summary` 和实体 kind,而且拿「索引消费的那一份
    原文」判)。回归 `tests/test_doc_rewrite_roster.py` 钉着「登记那边没有退回来用模型输入那一道」。

### 交付:判定、`doc_tags`、md 那行

- **`flag/软广` 是双写的:DB 的 `doc_tags` + md frontmatter,两边都得跟着判定走。** `doc_tags` 每次 `upsert_document` 都
  按 frontmatter 重建,只写库的标记下次重索引就没了;反过来 hard 改判成 none / soft 时 md 里那行也必须摘掉
  (`remove_writeback_tag`),否则重索引又把误判带回库里。
- **四条路(管道 `_extract_pass`、`kb extract --writeback`、`scripts/extract_parallel.py`、补判)的 tag 回写只能有一份
  实现**(`extract.writeback_extraction`);各拼各的,旁路上不是写不进 md 就是改判摘不掉。`PROMO_TAG` 在 slug **之后**
  追加(跟着 `_topic_slug` / `_tag_slug` 过一遍会被改写成别的 tag)。回写改了文件就同步 `refresh_content_hash`(带
  `expect`)。
- **判定、`doc_tags`、md 那行必须在同一个协调区间里对齐**(`extract_promo.commit_promo`,形状同提取那三条路的
  `commit_extraction`):模型请求留在锁外、交付在维护锁内、进锁之前先 flush(锁序是维护锁 → SQLite 写锁,反过来会把
  持锁的清理卡死)、锁内先问一次这一篇还在不在(`doc_tags` 对 `documents(path)` 是外键,等锁期间被清理掉就安静跳过)。
  粒度按篇。**落库在锁外、只有摘 md 那一下在锁内的话,中间插进一次合法的索引就把改判毁掉**:`upsert_document` 按还没摘
  的 frontmatter 把 flag 重新插回 `doc_tags`,回写只摘 md 并把 `content_hash` 刷成当前文件的,下一轮索引报「未变」——
  错的那行永久留在库里,唯独按 `flag/软广` 过滤仍捞得到这篇已纠正的文章。
  - `maintenance_lock` 对同一个线程可重入,所以验这件事的回归必须用**另一个线程**跑那趟索引。
- **md 那行按「库里那份判定」幂等对齐,不按「上一次是不是 hard」**(`extract_promo.align_promo_tag`)。一次性信号只在
  「这一次恰好改判了」时为真,一次失败之后就再也没有第二次机会(第二次重判时库里已是 none,不会去碰文件)。幂等对齐
  是谁来调、调几次末态都一样;代价是补判那条路每篇多读一次 md。`promo_level = ''`(还没判过)两样都不做:那时 md 那行
  是提取阶段写进去的唯一记录。
- **对齐完要回读确认,而且按索引的读法**(`promo_tag_in_md` 走 `scanner.parse_frontmatter` + `frontmatter_tags`,也就是
  `yaml.safe_load`)。这道确认问的是「索引下一轮会不会把它读回库里」,不能另写一套读法:按行删的正则覆盖不到
  flow-style(`tags: [flag/软广]`),而 `remove_writeback_tag` 返回的 False 跟「本来就没有」长得一样。**对不上就抛
  `PromoTagNotAligned`,不许返回「摘干净了」**;`read_text` 的 `OSError` 也不许静默换成 False。引号项
  (`- "flag/软广"`)那条正则自己认。
- **交付跨两个存储,所以待办是「判定提交前的协议」,不是失败之后的记账**(`documents.promo_tag_pending`,写它的口径只有
  `mark_promo_tag_pending` 一份)。kb.db 的事务管不着 vault 文件,而判定落库之后这一篇按 `promo_level <> ''` 掉出所有默认
  候选,没有待办就没人再回来看它。
  - **落待办和判定在同一个事务里**(`save_promo` 的最后一句);**清它要等 md 那行写回并回读确认之后**
    (`align_promo_tag`)。只挂在 `except` 上的那种挡不住头号时序:判定提交之后、写 md 之前进程被 `SIGKILL`,末态是库里
    none + md 里挂着 flag + 待办 0。
  - **出口是 `promo_backfill sync-tags`**:目标状态就是库里那份判定,不花钱。脚本把这一档和成功**分开报**(`unsynced`)。
  - **反面:没被打断的那一次不许留着待办**,不然 `sync-tags` 每次把整库重走一遍,真被打断的那几篇淹在里面。
- **「欠一次对齐」看的是「这次会去对齐 ∧ 库里有明确判定」,不是「这次写进去了没有」**(`extract_promo.promo_tag_owed`,
  口径只有这一份)。`save_promo` 返回 False 的两档(兜底 none 不盖已有结论、这一版换过版)都仍留着一份明确判定要对齐,
  回写照旧按库里那份去对齐 md;把登记挂在「写进去了」上,这两档撞上一次 `OSError` 就是库里 hard + md 里没那行 +
  待办 0。登记发生在**提取那个事务里**(`commit_extraction` 的 `BEGIN IMMEDIATE`)。**反面**:产物里压根没有 promo 字段
  的那条路(pre_tagged)不碰 md 那行,不该替它登记 —— 没有人会回来清这条待办。
- **改 md frontmatter 一律原子替换,不许就地截断**(`extract_writeback.replace_md`:同目录临时文件 → `flush` + `fsync`
  → `os.replace`,两个 tag 写点都走它)。`Path.write_text` 先把原文件截成 0 字节再写,那中间进程没了磁盘上剩一个空
  文件,待办认不出(它存的是目标标签不是原文),再索引一次把空正文收进库,正文永久没了;维护锁防不了本进程自己没了。
  - **临时文件后缀是 `.tmp` 不是 `.md`**(索引扫 `rglob("*.md")`,残骸不许被当成一篇文档);**权限位沿用原文件**
    (`mkstemp` 给 0600 会让别的工具读不了它)。
  - 测试里**注入写失败要用「目录只读」,不能用「文件只读」**(`os.replace` 只要目录的写权限)。
- **索引重建 `doc_tags` 时,`flag/软广` 那一行以库里的判定为准,不以 frontmatter 为准**(`store._align_promo_tag`,判据
  待在两条写语句自己的 WHERE 里)。`upsert_document` 把 doc_tags 整表删掉按 md 重建而不碰 `promo_level`,md 里一行过时的
  flag(回写失败、手工改 frontmatter)就能被一次合法的索引插回库里;所以判据不能是「上一次回写成功了没有」。
  **反面:库里判 hard 而 md 那行缺着时要补上。** `promo_level = ''` 两样都不做(那时 md 那行是唯一的记录)。
- 回归 `tests/test_promo.py`、`tests/test_promo_delivery.py`、`tests/test_promo_todo.py`。

### 存量补判(`scripts/promo_backfill.py`)

- 存量补判走 `scripts/promo_backfill.py`(scan / run / report / sync-tags),只判软广、不重跑整套 extract,按**同稿归组**
  每组只判一篇、结论广播给同组(8857 篇存量里 2357 篇是同一份稿子的副本)。
- **同稿归组键是「喂给模型的那三样逐字相同」:账号 + 标题 + 正文,直接用 `extract.input_fingerprint`。** 组内任一篇的
  prompt 和代表篇一个字节都不差,所以广播结论不是推断。
  - **长度桶这种近似判据不许当成共享结论的依据**:同号同题(「每日资讯」)、长度只差几十个字的两篇不同文章会落进同一
    个桶,带交易段那篇的 hard 被广播给另一篇正常教程(连实体带条目从检索和图鉴里消失);反过来已有的 hard 会被盖成
    none。
  - **正文不做空白规范化、长度也不入键**:折叠空白后 `clip_body` 的截断点会跟着漂,喂进去的内容未必相同。漏并一组的
    代价是一次调用(约 $0.004),并错一组是一篇正常文章被永久隐藏。
  - **账号留在键里**:它本来就是 prompt 的一部分(判定要看「这个号在卖什么」);不带账号时搬运号判出的 hard 会广播给
    被搬的原创那一篇。
  - **「两篇喂给模型的是不是同一组输入」这个判据只有一份**:归组和落库校验(`_input_moved`)比的是同一个函数,各算
    一遍的话广播出去的判定会全被拦在门外,而脚本照旧报「软广 ×N」。
- **广播时每篇各按自己那一版的号判**,不许整组共用代表篇那一版:副本的 frontmatter 各带自己的 url 和落库时间,
  `content_hash` 天生不同,共用就是一篇都写不进去。
- **`--recheck`(重判已判过的)必须配 `--account`。** 守卫在 `_scope_args`,不在 SQL 里(越早拦住越不会跑了一半才发现
  范围错了);无目标跑一次会把所有历史结论(含人工核对过的)一起盖掉。`accounts` 传空列表当「没给」:解释成「哪个号
  都不要」的话,一次参数失误会静默变成「一篇都没判」而脚本照旧报成功。**不给 `--recheck` 时取数范围一个字不许变**,
  否则每轮管道的存量补判会把全库判定重跑一遍。

### 消费方:检索、条目化、图鉴

- **消费方一律读 `documents.promo_level`,不要各自再判一遍**:条目化 gate 读到 hard 直接否掉(省 gate + transcribe 两次
  调用),检索(`search.Filters.exclude_promo`)和枚举(`aggregate`)默认挡掉 hard。**软广子句不进 `_filter_sql`** ——
  后者的返回值还被 `_vec_leg` 用来判断「召回有没有被缩到小子集」,混进去会让每次普通检索都误判。transcribe 那侧**按
  当前判定再拦一道**(存量补判之前 gate 放行过的 state 记录还是 `project_article=true`)。
- **hard 原文的衍生条目(`dr-gzh-projects`)按 `url` 一起挡掉**,口径只有 `store.promo_exclude_sql()` 一份;只挡原文的话
  拆出来的条目仍带着广告产品的实体留在库里。里面那句 `pm.url <> ''` 不能省(几十篇没有 url 的文档会互相匹配上、集体
  消失)。
- **「有效档位」只有一份口径**(`store.promo_level_sql` / `effective_promo_levels`):自己判过用自己的,没判过(条目化
  衍生条目永远是空的)按 `url` 从原文继承,同 url 取最重的一档。
- **soft 是「留着 + 降权 + 打标」,不是第二个 hard。** 检索里乘 `search.SOFT_PROMO_WEIGHT`(0.85;RRF 分数挤在窄带里,
  约等于往后平移 `(1/w - 1) * (RRF_K + 1)` ≈ 11 名)。要调松紧改这一个数,别动 `RRF_K`。**降权必须在截断 top_k 之前
  做**(排完再降只是在这 k 篇里换位置,被压下去的仍占着名额);`Hit.score` 报降权后的分。
- **打标要覆盖四个展示面**(搜索结果、问答引用、图鉴卡片与时间线),统一走 `core.js` 的 `promoBadge()`,别在各处各判
  一次 level。**图鉴是唯一不走 search / aggregate 的面**(按 vault 文件聚合),所以 `projects._apply_promo` 补这一道,
  **过滤放在分组之前**;查库失败就降级成「全部保留、不打标」。
- **图鉴的缓存签名必须带上软广状态**(`projects._promo_sig`):补判改的是**原文**那一行,衍生条目文件一个字节没动,
  签名不变就是「跑完 backfill 刷新图鉴,刚判 hard 的工具还在原地」。签名取**逐篇 (path, promo_level, url) 的摘要,不能
  是聚合量**(分档计数 + MAX(promo_at) 在「两篇同一秒对调」时逐字相同);不带 `promo_at`。取签名和重建共用一条连接。

### 正文为空的两档(口径在 `body-gap.md`,这里只留摘要)

- **`store.doc_body()` 返回空串有两种原因,下一步完全相反**(`body_gap`):`empty` = md 正文自己就是空的,进「需回填」
  清单;`no_text` = 正文有内容、只是一个字都没有(整篇一张长海报图、纯表格),回填救不了它。不分档它会被**永动地**
  每轮重报、把 extract 标红。
- **判据是「md 正文照 chunker 自己那套规则剥完还剩不剩字」**(`parse_frontmatter` + `normalize_body` + chunker 的
  `strip_markup`),而且要在剥掉阅读装饰之后问(`wikilib.linkify_doc` 对空壳照样追加图谱尾区)。**剥完还剩字、却一个
  chunk 都没有的不许落终态**,按最保守的 `empty` 办;读不到文件同理。
- **终态存的是当时那份 `content_hash`,不是一个布尔**(`documents.no_body_hash`),`no_body_hash <> ''` 那半不能省。写回
  带条件,**正文和它的版本号要在同一个快照里读出来**(`store.doc_input_snapshot`,经 `extract.model_input` 取)。
- **`pending_docs` 是唯一口径。** 新那档的文案里**不许出现「正文空」三个字**(`retry_failed_plan` 按这三个字决定要不要
  跑回填脚本);它不判红、不进 failures 明细,落终态时把这一篇的旧失败计数一起清掉。
- **新增那一列在老库上是 ALTER 补的,「读列集合」和 ALTER 要在同一把写锁里**(`store_migrate.add_columns`:缺列才
  `BEGIN IMMEDIATE`,并在锁里重新读一次列集合)。常态不取锁。
- **面板上的「当前待处理 N 项」不能只在 running→idle 那个跳变上刷新**(`pipe.js` 另按「出现了一轮新的已结束运行」判,
  不弹「已结束」那句 toast);那次刷新不许被在途的积压查询吞掉(`pipePendingWanted`,真的应用上去才算刷新完);回包
  「是哪一轮的」认 `run_id`,不拿 `started_at` 当身份。
- **三条提取路径共用同一份判定。** `extract_parallel.py` 的预筛循环按「试过几次」提交、不按「写进去几条」(条件 UPDATE
  返回 0 行时也开着事务,而后面的回写要先取维护锁)。
- 想真正读到这类文章的内容只能 OCR / 多模态读图,那是按篇计费的另一笔开销,没做。
