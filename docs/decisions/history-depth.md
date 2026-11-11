# 订阅的历史深度(kb/feeds/history.py + registry.py + sync.py)

管新订阅只收最近几天的那道闸(`sync._within_history`、`subscriptions.history_floor`、`kb/feeds/history.py`)、榜单快照
源的时间兜底(`fetching.SNAPSHOT_FEEDS`),以及存量清理脚本 `scripts/feed_trim_history.py`(不可逆删除)。

## 硬约束

### 那道闸

- **新订阅只收最近 `reg.HISTORY_DAYS`(5)天的内容**(`sync._within_history`)。一个刚添加的源常把整个存档一次交出来,
  这些旧文随后逐批翻译、逐批重新导出,每导出一次 `indexed_at` 刷新一次,于是**连着十几天以「补录」的形态占满当天日报**。
- **下界是订阅创建(或改链接重置)那一刻钉死的一个日期**(`subscriptions.history_floor`,由 `reg.history_floor()` 算),
  **不是「距今 N 天」的滑动窗口**(源站停更几天后恢复时会把那几天静默丢掉)。**也不能只拦「第一次抓取」**:第一次之后
  etag 命中 304,等源站下次更新时整份 feed 连同存档又回来了,那时闸门早撤了。
- **下界按 Asia/Shanghai 算**:被比较的 `published` 就是 `fetching.parse_feed` 按这个时区格式化的,两头不同时区每天有
  8 小时窗口会差一整天。
- **老库里的订阅补成空串 = 不设下界,行为逐字不变**(`kb/feeds/schema.py` 的 `_ADDED_COLUMNS`)。它们的存档早抓完了,
  回头钉下界只会在源站补发旧文时静默丢内容。
- **没有发布时间的条目照收**(身上没有任何「很旧」的证据,丢掉是不可恢复的静默损失),日报那边按「补录」接住。
- **区间补抓(`scope.ranged`)不受这道闸限制** —— 那是唯一的逃生口。
- **确认过的「榜单快照」订阅源,条目没写时间时拿整份 feed 声明的时间顶上,只认新鲜的那一份**
  (`fetching.SNAPSHOT_FEEDS` + `_listed_at`,由 `RSSAdapter.parse` 按抓取地址认)。榜单(GitHub Trending)每天整份重生成,
  条目上没有 `pubDate`、只有 channel 上那一个;不顶的话每一条都是「无发布时间」,日报只能整批塞进补录归并成一行。
  - **判据在来源上,不许按条目长相推**:channel 时间只说明整份 feed 更新过,普通博客里不带日期的旧文、「历年项目推荐」
    存档里的老条目顶上就被定成今天、混进当天日报,而 `put_items` 是 `DO NOTHING`,定错了改不回来。往名单里加一个源
    之前先确认它真是快照。
  - **旧过 `LISTED_FRESH`(3 天)就当没有**(快照源停更时退回「无发布时间」只是进补录;不设上限的话会被这道闸和日报的
    回溯上限静默挡掉)。比抓取时刻还晚的压到抓取时刻。只对新条目生效。
  - **简报和社交两条入口不顶**:简报没日期时从期号地址里认一个(`digest.issues`),比整份 feed 的时间准。
  - 回归 `tests/test_github_trending_daily.py`。
- **测试样本的发布日期必须跟着今天走**(`tests/test_feed_sources.py` 的 `_FRESH` / `DAY`),写死日期过几天就被这道闸
  挡住,红的却是一堆和历史下界无关的用例。

### 存量清理(`scripts/feed_trim_history.py`)

- **`_within_history` 只管往后,存量要单独清**(`scan` 只读 / `run --source <id|名字>` 真清)。清理**同时给那个订阅钉上
  `history_floor`** —— 不钉的话下一次同步按空下界把整个存档原样再拉一遍。**清理口径和那道闸必须同一个**(`below_floor`
  与 `_within_history` 互为补集)。低频长文那类订阅的存档很可能正是订阅它们的理由,不要默认清掉。
- **顺序:备份 → 钉下界 → 删 feeds.db 行 → 删 vault md → `store.remove_missing_documents`;feeds.db 要先删**(它是「要不要
  重新导出」的事实来源,后删会留下「文件没了、`exported_hash` 还在」的半状态)。备份是 `data/backups/feedtrim-*`
  (manifest + feed_items JSON + vault md 的 tar);kb.db 那一侧不用备份(能从 vault 重建)。
- **被别的订阅共享的条目只摘归属、不删 `feed_items` 行,而且要连文件和索引一起算**(待删路径按不在 `_shared_keys` 里
  筛,`_live_paths` 再兜一道)。拿整份待清集合去删 md 和 `documents` 的话,另一个订阅仍列着这篇文章却读不到、搜不到,
  再同步也不恢复(导出按 `exported_hash==content_hash` 跳过)。命中收藏或条目被共享时默认拒绝执行,要
  `--allow-favorites` / `--allow-shared` 显式放行;**收藏保护只按真要删的那些判**(共享条目不删文件,拿它拦整趟是假阳性)。
- **下界先校验再用**(`norm_floor`,`--floor` 和库里存着的那一份都过它),非规范写法在备份和任何删除之前就拒掉:比较是
  **字符串**比较,`2026-10-1` 少写一个零就既大于当天那篇、又大于第二天那篇。
- **「给了 `--floor` 没有」问的是 `args.floor is not None`,不许问真值**,也不许给它配 `default=''`。`--floor ""` 是变量
  没赋值那种最常见的 shell 事故,而这是不可逆删除:按真值判,它既绕过互斥检查、又跳过 `norm_floor`,悄悄按默认下界
  删一轮并退 0。显式给了就必须过 `norm_floor`、也算「给了日期」;空串、纯空白和正常日期三种写法配
  `--pending-translation` 都该报互斥那句话。
- **另一条筛选口径 `--pending-translation`**(`trim.pending_translation`):清掉某个源还排在翻译队列里的条目,给服务已经
  停掉的源用。判据直接取 `translate.queued_sql()`,不在清理脚本里另写一遍。**这一路不钉 `history_floor`**(`_cut_feeds`
  认 `plan['mode']`;筛的维度不是日期,顺手钉一个会在这个源重新启用时把它的存档永久挡在门外)。备份、维护锁、三步
  续跑、收藏护栏照走原来那条路。
- **`--pending-translation` 和 `--floor` 不能一起用,这道互斥检查必须排在所有副作用之前 ——「续上没做完的那一份」和取锁
  都算副作用**(口径在 `cmd_run` 的第一句,**不在 `_run_locked` 里**)。排在续跑后面的话,带两个开关重跑会先把那份
  已备份、没删完的计划续完(feeds 行、md、`documents`、索引、下界全动了),然后才打印「不能一起用」并退 2。判据是
  「有旧计划时也一个字节不动、计划留着能接着续」,不是「提示对不对」。
- **有没做完的计划时,这一趟只续它、续完就 `return 0`,不许接着按这次命令行的口径再开一轮**(`_run_locked` 里续跑那个
  `if left:` 块末尾)。`--yes` 批准的是「把那份已备份、删了一半的计划做完」,不是再启动另一种清理;一次调用只做一件
  事。否则照 `scan` 给的恢复提示(`run --source N --yes`,不带筛选开关)恢复一份翻译队列口径的计划,续完之后紧接着
  按默认日期口径又清一轮。计划自带它要删的 keys 和 paths,`_apply` 认计划里的 `mode`,筛选开关只用来**建**新计划 ——
  所以恢复提示不带开关是对的,提示里另外写出这份计划当初的口径(翻译队列 / 下界 X)供人判断要不要续。
- **删除分三步、每一步做完记一笔**(`progress.json` 落在备份目录里,`_apply` 按 feeds → vault → index,各步幂等,重跑先
  把没做完的续完)。feeds.db 是先提交的,不记进度的话后两步中断之后重跑按 feeds 查出来的待清集合已空,打印「无事
  可做」而 md、`documents`、FTS 都还在。没做完的那一份 `scan` 单独列一行;续跑同样要 `--yes`。
- **没有旧文可清 ≠ 不用钉下界**:`--yes` 确认过就把合法下界存下来(空集合提前返回的话,空下界的老订阅等源站补发旧文
  照样整批收)。**没带 `--yes` 一个设置都不改**(退 1 并打印要做什么)。已经钉着同一个下界时才是真的「无事可做」。
- **`--source` 是纯数字时只按 id 查,不许退回名字**(`trim.find_source`;`id=? OR name=?` 时名字恰好叫「62」的订阅会抢
  在 id=62 前面被清掉)。**名字命中多条时拒绝执行、要求改用 id**(注册表允许重名)。
- **备份目录要原子地占一个唯一名字**(`_backup` 走 `tempfile.mkdtemp`,前缀带订阅 id)。「slug + 秒」加 `exist_ok=True`
  时,同名订阅同一秒清理会复用同一个目录,前一个的备份和没做完的计划被覆盖;slug 归一化还会让不同名字撞到一起。

### 清理与同步、收藏之间的互斥

- **清理和同步、索引之间有一把跨进程锁**(`kb.maintenance.maintenance_lock()`,`sync._save_result` 的存盘、`sync.export`、
  索引的整趟扫描写库、条目化的就地入库和提取的 tag 回写都认它,见 `maintenance-lock.md`)。开工时问一次管道状态答不了
  「接下来会不会有人起跑」:备份期间起跑的同步能拿着空下界的旧快照把刚删的旧文存回来,导出也会按自己的行快照把文件
  写回去(vault 里从此躺着一篇谁也管不着的旧文)。
- **锁之外还要「下界现读」**(`sync._stored_floor`,`_within_history` 用它而不是快照里那一份)。锁管住持锁双方的交错,
  现读连不持锁的旁路一起挡住 —— 两道各管一段,缺任何一道都会复发。
- **问不到管道状态一律拦下,只有连接被拒才放行**(`_pipeline_busy` 返回拦下的原因)。连接被拒 = 服务没起 = 没有管道
  在跑,是唯一能证明空闲的那种;超时、HTTP 错、回包不是 JSON 都只说明问不到。真正的互斥是维护锁,这里只是**早一道**
  (管道正忙时当场说清楚,而不是让人对着终端等满 `KB_MAINT_LOCK_WAIT`)。
- **续跑不是「接着执行上次批准的那件事」,收藏那道护栏要按此刻的事实再查一遍**(`_apply` 按 `_live_paths` 算出此刻
  真要删的那几篇再 `_favorites`;续跑由 `_run_locked` 调它,整段在维护锁里)。失败之后用户新收藏的那篇不许被续跑
  绕过去删掉;拦下时计划留在盘上,带 `--allow-favorites` 能接着续。
- **收藏那道护栏必须和删除在同一个写事务里**(`_apply` 在 kb.db 上 `BEGIN IMMEDIATE`,最终复查、unlink、
  `remove_missing_documents` 全在这一条连接的这一个事务里)。「查完就关连接」的话,确认、备份、逐个 unlink 那一整段
  里新写进来的收藏会被这次删除静默带走。`BEGIN IMMEDIATE` 之后收藏写入只有两种结局:赶在取锁之前提交(被复查看见、
  把这一轮拦下)或者等 / 报错。`reg.trim_lock()` 管不了这件事(收藏 API 不认它)。开工前那次 `_favorites` 只是早一点
  给提示,不是闸门。
  - **删索引必须用持锁那条连接**(`_drop_index` 收外部 conn),另开一条就是跟自己抢写锁、当场自锁。
  - **默认保留被收藏的原文;`--allow-favorites` 只授权清理原文,不授权删除收藏和备注。** 放行后 favorites 的外键只把
    path 置 NULL,标题 / 链接兜底、引文、备注、状态和行动卡仍保留(收藏的生命周期见 `fav-snippets.md`,不再级联删除),
    另存 `favorites.json` 进备份作为额外备份。
- 回归 `tests/test_feed_trim.py`、`tests/test_feed_trim_pending.py`(摆盘共用 `tests/feed_trim_fixture.py`;**两个文件
  都要带上**,只跑前者会漏掉整条翻译队列口径);那道闸本身在 `tests/test_feed_sources.py`。
