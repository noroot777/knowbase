# YouTube 频道订阅与低成本内容处理

管 `kb/youtube/`:带登录态发现频道更新(`discovery` / `windowed_discovery` / `collector`)、候选与排名
(`ranking` / `admission` / `storage`)、登录态与工具链(`login` / `toolchain`)、yt-dlp 子进程与诊断
(`media` / `diagnosis` / `throttle`)、字幕 / 转录 / 翻译成品,以及订阅管理面板。翻译这一步的现行口径
另见 `youtube-fulltext-translation.md`。

## 硬约束

### 范围

- 本系统直接发现频道更新,不读 `/dr-dig-ytb` 的成品榜单当正文,也不启动搬运任务;不依赖历史
  `dr-youtube-dig` 文档。
- **先轻量排名,后按预算处理**;未入选视频不下载、不转录、不调用内容模型。
- 不下载视频画面、不做视觉理解、配音、渲染、上传;成品必须明确未分析画面,不能声称信息无损。
- 候选先记入 feeds.db 的独立表;**只有完成中文成品后才写 `feed_items`**,沿现有导出和索引链路入库;接
  入已有同步、导出、索引和日报选材,不另出一套 YouTube 日报(已保存日报来源范围的用户要手动勾选
  YouTube,不覆盖原范围)。
- 入库在维护锁与写事务内再次核验订阅身份;被删除、停用或改指的订阅不得被旧回包写入。
- 字幕、转录、翻译分阶段缓存;**失败、预算留待下轮和成功入库分开留账**。内容处理结果与本轮调度状态
  分开保存:预算延后、缺配置或中断不得清除旧错误或上报成功覆盖。

### 登录态与 cookie(`login`)

- **全程使用浏览器登录态,公开订阅已经没有入口**:列频道、元数据、字幕、音频都带
  `--cookies-from-browser`,浏览器由 `youtube.cookies_browser` 指定(`chrome` 或 `chrome:Profile 1`,校验
  只有 `login.validate` 一份)。公开 Atom(`rss()`)、它的重试和 handle 的公开主页解析已删,别加回来 ——
  那条端点间歇 404(与登录无关),而视频那一步的机器人验证是出口 IP 级,不带登录态这个来源一条成品都
  产不出。
- **我们自己不碰加密 cookie**:只把浏览器名交给 yt-dlp;不读 cookie 文件、不解析、不落盘、不记日志,
  错误原文里只取分类用的特征串。**不打开、不接管、不激活浏览器窗口**,不做任何写操作。访问受限必须留
  下可重试错误。
- **交给 yt-dlp 的 cookie 库要钉死在 profile 一级**(`login.cookie_store` / `cookie_view`)。yt-dlp 在
  整个浏览器目录里取 mtime 最新的 `Cookies`,而 Chrome 130+ 的扩展 cookie 分区也叫 `Cookies` —— 哪个扩
  展刚活动过,那一轮就以未登录身份出去,这是「明明登录着却时好时坏」的根因。做法:数据目录下搭一份只
  有两个链接的视图(`<profile>/Cookies` 和视图根的 `Local State`,后者 Windows 解密要用),把视图的
  profile 路径交给 `--cookies-from-browser`;一个字节都不复制、不读内容。
  - **yt-dlp 的本意要留着**(多 profile 时照旧挑最近用过的,不写死 `Default`);**点名了 profile 就只认
    它那一份**;**Firefox / Safari 不钉**。
  - **搭不起来就如实降级**(符号链接 → 硬链接 → 只交浏览器名),并在面板上说清这一轮没钉住。**挑选这
    一步的任何 `OSError` 都不许外溢**(它挂在每一次 yt-dlp 调用前面)。
  - **临时名要逐调用唯一,光有 pid 不够**(`login._link` 走 `diagnosis.serial()`):面板的检查和后台同步
    是同一进程的两个线程,撞名会让准备失败、降级回原问题。
  - 回归 `tests/test_youtube_challenge.py`(判据是「yt-dlp 按它自己的算法会读到哪一份库」)。
- **「这一次用的是哪一份 cookie 库」要跟那一次调用一起走,不许事后重算**(`login.arguments` 在
  `diagnosis.COOKIES` 道上记一笔,`login._noticed` 和 `collector.caution` 从账上读)。事后再调一次
  `cookie_view` 是另一次准备,刚才那次降级了它也不说。**单独一条 `COOKIES` 道**(蹭 `YOUTUBE` 会被判成
  「读不出 cookie」,蹭 `LOCAL` 会变成失败);**并列、不互相顶掉**;**点名了 profile 路径的不算降级**
  (`login._explicit` 一份口径);说法只有一份(`CAUTIONS[login.UNPINNED]`)。
- **「检查登录态」通过只证明工具链和出口通,不证明登录态有效**(`metadata_ok`,`confirmed=False`):
  公开视频也过得去,真正用到登录态的是字幕和音频。面板三档文案,绿色只留给真拿到证据那一天。
  `readiness` 更弱(只看目录和 yt-dlp 在不在),同样不许自称确认。
- **登录态不就绪时整轮不开跑,且不写 `last_error`、不推退避**(缺的是本机配置)。同一类原因在同步说
  明里**归并成一句带频道数的话**,逐条明细照旧留在 `errors` 里。

### 工具链(`toolchain`)

- **yt-dlp 只往数据目录装(`tools/ytdlp`),不碰用户的 brew / pip**(更新也不走 `yt-dlp -U`,它对包管
  理器装的那份直接报错);解析顺序自备优先、PATH 兜底。**版本旧不是「抓不到」的充分原因**,面板只报版
  本。不自动安装工具或下载模型;FFmpeg、`whisper-cli` 和本地模型只在 ASR 后备时需要。
- **更新不动正在用的那一份**:新环境建在 `tools/ytdlp/envs/<时间戳-pid>`(**必须建在最终位置**,venv
  的 shebang 是绝对路径),跑一次 `--version` 自检,过了才原子改指针 `current.txt`(`_publish`;不用符
  号链接)。**自检问刚装好那一份**(`_version_of([新入口])`,不用 `installed_version()`)。指针读不出、
  指向不存在的环境、内容带路径分隔符,一律退回旧布局(venv 直接在 `home()`),**不许返回不存在的路
  径**。发布后留最近两份环境,清不掉不算失败。原地 `pip install --upgrade` 会在采集进行中留下半装环境。
- **`toolchain.upgrade` 的返回键集合必须跟 `status()` 一样**(面板只读 `installed`,键名错一个字装成功
  也红着);文件系统失败包成 `RuntimeError` 带原因,不许漏出 `OSError`(纯文本 500)。
- **JS 挑战的解题脚本(`yt-dlp-ejs`)随 yt-dlp 一起装,不走 `--remote-components`**(`toolchain.SOLVER`
  / `challenge()`):pip 装的 yt-dlp 不带它,缺了下音频时 `Requested format is not available`;远程拉脚
  本等于把每轮联网取、没版本锚的代码放进采集路径。**解题脚本装不上不许连 yt-dlp 一起不装**;**缺脚本
  和缺运行时分开报**,读的是 `yt-dlp -v` 的调试抬头(`Optional libraries:` / `JS runtimes:`),**问
  yt-dlp 自己认不认,不猜它的 site-packages**。
- **要让人装的运行时只有 deno**(`login.RUNTIME`):`--js-runtimes` 默认只启用 deno,`JS runtimes:` 印的
  是「启用且找得到」的,只装 node 的机器上就是 `none`。**也不替他启用别的**(未知开关会让 yt-dlp 当场
  退出,探测缓存错了每条路全断)。
- **播放器脚本没加载成功不归 JS 挑战那一档**(`login._PLAYER`,在 `_MARKS` 里紧挨着排在挑战前面)。
  `base.js` 那个请求失败时,yt-dlp 照样接着报「n challenge solving failed」「Only images are available」,
  还附一句让人检查 JS 运行时 —— 照挑战那档说话就是把人送去装 deno,而它未必缺。判据只认 jsc 自己包的那句
  `Failed to load player for JS challenge`,光有 `Download of … failed` 不算(取签名时间戳那一路非致命地也
  这么报)。**那句后面跟着网络证据(`login._NETWORK`:超时、连接被掐断或拒绝、解析不出域名)才是
  `player_unreachable`,说「网络不稳」;别的原因(404 之类)是 `player_failed`,只说没加载成功、不排除工具
  这一侧**。两档都进 `AUTH_CODES`:拆档只换说法,频道算不算失败、怎么归并不变。回归在
  `test_youtube_challenge.py` 的 `ChallengeVerdict`。
- **能力探测每一项都是三态,判据是「那一行抬头印出来了没有」,不是退出码**(`challenge()` 返回
  `UNASKED` / `''` / 版本号,外加 `challenge_error`;不带 URL 的探测本身就退 2)。没有 yt-dlp、探测报
  错、超时、没有抬头都落未知;只印了一行时另一项照旧未知。**`local()`(不起子进程的快照)答不了也必须
  答出「我答不了」**,而且 `challenge()` 答的每一个键它都要答。面板判缺失一律 `=== ''`(`!info.script`
  会把未知也算成缺)。
- **不下载的那几条路带 `--ignore-no-formats-error`**(`media.ytdlp`:元数据、列频道、字幕不需要格式);
  **下音频那一步不带**(否则退 0 却没有音频,真因丢掉)。
- 回归 `tests/test_youtube_toolchain.py`、`tests/test_youtube_challenge.py`。

### 发现(`discovery` / `windowed_discovery` / `collector`)

- **普通一轮只走增量轻量列表**:带登录态的 `--flat-playlist` + `youtubetab:approximate_date` +
  `--lazy-playlist`,只按需读频道 `/videos` 的最新列表,不逐条展开历史、不列完全部历史 ID;失败不启动
  详细展开退路。条目打 `approximate` 标记,只有 id、标题、时长、粗日期和播放量约数。
  - **列表那一行自带的播放量要收下,排名靠的就是它**(`windowed_discovery.lightweight`;频道页上那句
    「8.5K views」换算的约数,`entry.views` + `entry.views_seen_at`)。丢掉它、改成逐条探测去补,一条约
    12 秒,而候选池有一百多条:绝大多数候选会一直按 0 播放量排名,排不进准入名次就永远轮不到核实,整
    个频道一条都出不来,面板上一切正常。**这一行没给播放量就是「不知道」**(会员专享、个别渲染形态、
    旧版 yt-dlp 整份不给):不写 `views_seen_at`,不许拿 0 冒充,照旧交给元数据阶段去探。「是不是一个播
    放量」的判据只有 `admission.counted` 一份。
  - **已知条目不重复交回,但这一轮看到的播放量每次都写回**(`source['discovery_views']` →
    `storage._observe_views`)。候选在窗口里每天重排一次,发得离采集太近或慢热的视频靠这个数涨上来 ——
    这是留着多天窗口的全部理由,没有这一步「往回多看几天」只是多存几天旧数。**播放量是随时间变的观测
    值,新看到的盖旧的,不分对方是估算还是精确**;只动 `views` / `views_seen_at`,发布时间、简介、
    `approximate`、`metadata_checked_at`、`updated_at` 一个字都不碰。已完成和已移除的不写,不属于本频
    道归属的不写。**「这一轮交回过这一条」不等于「入库那条语句写了它」**:估算条目撞上已有的精确条目时
    entry 原样留着,它带来的播放量只能走这一步(别的频道头一次列到一条已经核实过的视频);跳过的只有这
    一轮自己交回的精确条目,它带的是刚核实的事实值。**entry 在 Python 这边改完整份写回,不用 `json_set`**:`refresh_metadata` 拿 Python 序
    列化的文本比 `entry=?`,格式一变它往后每次都是 0 行。回归 `tests/test_youtube_listed_views.py`。
  - 首批 `--playlist-end 10`;**尾部连续 3 条粗日期均早于发现下界且留足两天余量**即停止翻页,否则扩为
    20、40……直到窗口边界、真正列尽或预算用尽(10 不是上限)。不按第一条旧视频停,已读范围内乱序的
    新条目照旧保留。尾部缺日期时停止扩展并报部分完成,不盲扫历史。数字和判据在 `discovery_pages`
    (`FIRST_BATCH` / `OLD_PAGE` / `DATE_MARGIN`、`inspect`)。
  - **缺日期的条目不算旧页证据**:尾部那 3 条里有一条读不出粗日期,边界就不成立。判的顺序是先认窗口边
    界、再认真实列尽(读到的条数不足这一批且有完成凭据)、最后才因尾部缺日期停下 —— 所以小频道列尽照
    旧算覆盖,满批而尾部缺日期的记部分完成。回归 `tests/test_youtube_discovery_pages.py`、
    `tests/test_youtube_window_coverage.py`。
  - 这条路依赖列表的总体时间顺序,**不承诺找出任意历史位置插入的新视频**。
  - **粗日期只用于调度**:明显早于下界(留两天余量)的不展开;缺日期和边界附近的保留为未核实候选。它
    不续期精确元数据缓存、不作成品日期;取得真实时间后按本视频在各订阅下的发现下界重新准入。
  - **不传 `--download-archive` / `--break-match-filters`**(已知条目被隐藏就判不出连续旧页)。已发现
    ID 与窗口外的历史 ID 本地过滤。`youtube_discovery_history` 不再写入,存量行照旧用于本地去重,表和
    触发器保留,不把估算日期写进去。
  - **完成凭据只有 `Finished downloading playlist` 一种**。确认窗口边界或真实列尽即算覆盖;完成首批不
    代表窗口完整,没有边界 / 列尽 / 完整退出证据时保留部分完成说明。不是 `_type: url` 的 JSON 行不算条
    目;**一条条目都没有时,只有完整结束且没有阻断错误才算合法空集**(`windowed_discovery.parsed`)。
  - **`--no-quiet` 不许去掉**(`windowed_discovery.fetch`):完成凭据那一行靠它印出来,少了它合法空集和列
    举失败分不开。**yt-dlp 退 1 只在「有完成凭据、且每一条 ERROR 都是已证明良性的条目不可用」时认作列
    完**(`media._collect_listing` 的 `completed`,只有轻量列表传);别的退出码、别的列表路上非零退出的
    含义不变。扩到后面几批才失败时,前面已收的条目留下并记部分完成;一条都没有或是本机故障才抛。回归
    `tests/test_youtube_windowed_discovery.py`。
- **显式日期范围那一轮走 `detailed()`**(`media.detailed_videos`,带登录态逐条解析、不带
  `--flat-playlist`,拿回真实 `upload_date` / `view_count`,**不打 `approximate`**,按 `DETAIL_LIMIT` 封
  顶)。**这一轮禁用轻量列表** —— 拿估算值满足用户指定的范围等于编造结论。
- **`sync_window.prepare` 不给 `discovery_after` 只有一种原因**:订阅在开查前被改走、停用或删掉;
  `collector` 按改指向收口、不发请求。
- **发现下界**(`sync_window.prepare`):没有有效成功时间时 = 本轮开始时上海当天零点减 5 天
  (`INITIAL_DAYS`),失败跨日重试也不扩大。首次起点(`youtube_sync_origins.initial_fetch_at`)在第一次实
  际发现尝试前、维护锁与立即事务内持久化(审计用,本轮用到的那份另记进 `feed_runs.summary` 的
  `initial_fetch_at`),**不伪写 `last_success` / `last_attempt`**,后续成功也不改它;换频道地址才重置,
  删订阅级联清掉,改名保留。有成功时间时取「上次成功减一天」和「上海今天零点减 `window_days`」更早者,且不
  早于首次起点。**只有实际调大 `window_days` 才放宽起点**并释放新窗口内的历史 ID(调小不截;升级本身
  不算调大);无起点的存量成功订阅沿用原水位规则。起点只约束新发现,不参与已有候选的排名、校准或重
  试(被旧的错误起点过滤掉的候选一次性恢复,不清它们原有的错误、次数及冷却);原有 7 天窗口与订阅创
  建时的历史下界照原规则生效;普通 force 不扩大窗口;**指定日期补抓不受它限制**。下界按归属持久化,
  新订阅的窗口不限制旧订阅或已有待办。日级下界一律按上海零点比较。回归
  `tests/test_youtube_initial_window.py`。
- **发现阶段逐个频道串行,两个之间歇 `DISCOVERY_SPACING`(1 秒),不许并发**(`collector.collect`)。
  YouTube 限的是出口的瞬时请求速率,并发会撞 429,而 429 的原话落在登录态检查上,从那头追不到并发。不
  自己加 `--sleep-requests`。只有一个频道时不白等;**歇着的那一秒里点的停止也要当场生效**;额度要把歇
  的那几拍算进去(`discovery_budget`)。处理阶段本来就串行逐条,不再加间隔。回归
  `tests/test_youtube_pacing.py`。
- **预算各自独立**:普通列表单频道 180 秒(异常网络兜底上限),整轮 = 待查频道数 ×(180 + 1),最多
  900 秒(`DISCOVERY_CEILING`,只限列表发现阶段);指定日期详细发现单频道 90 秒、整轮最多 1800 秒;元数
  据更新整轮 120 秒。超出预算的频道保留原尝试时间,**按最久未尝试优先**下轮轮到,不算失败;预算不足时
  保留已返回条目、记部分完成、**扣留该频道成功水位**(哪怕已返回的那几条内容都做完了),下轮按同一时间
  窗口重查并本地去重。**第一批无条件放行**(额度正好够时差几微秒会一个都不查)。
- **条目不可用与出口阻断分开**:每条 ERROR 先过唯一的 `login.classify`,带视频 ID 不代表良性跳过。
  - 只有明确的私有、会员、删除、地区不可用或 `Video unavailable` 可附跳过说明;**未知视频错误不当作已
    证明良性**,即使进程退 0 或完整结束也扣留覆盖水位。跳过说明不猜原因,只有本轮实际返回其他条目时
    才说其他条目继续处理。
  - 机器人验证、登录墙、cookie、JS 挑战及限流的 ERROR 即使带视频 ID 也阻止完整覆盖结算;无可用条目时
    保留 walls、失败和退避,不让 `Finished playlist` 变成成功空集;有合法条目照旧保留并记部分覆盖。
    单纯 WARNING 是独立提醒,不冒充失败。未绑定视频的错误、真实超时、无完整结束证据仍记失败或中断。
  - cookie 的通用权限 / 缺文件 / 复制 / 查找错误须同一行有 cookie 语境;机器人分类只认明确的
    `not a bot`(`confirm your age` 不算)。
- **列表路按条目收,不按退出码收**(`media._collect_listing` + `PartialOutput`,列频道的路共用):已整
  行印出来的条目照收。**「没列完」如实说但不算失败**:原话进 `notes`,由 `collector` 转成
  `summary['partial']` 和「N 个频道没列完」(记成 `error` 会进退避)。**单视频那三条路不沾这个契约**
  (`run()` 默认全有全无,半份元数据比没有更坏),且必须带 `--no-playlist`;按停止键也不许拿半截结果固
  化末态。
- **轻量列表之外的列频道路(登录检查 `media.channel_videos`、详细)列不出东西一律抛**,并带上
  `media.diagnostics(output)`:真空频道和列举失败分不开,漏报是这个频道从此「今天没有新内容」。
- **归属不许为补一个 ID 去发公开请求**:`channel_id` 以 yt-dlp 自己报的为准(`media._detailed` /
  `_listed`),补不上退到 `discovery.local_identity`(地址里的 `/channel/UC…` 或库里缓存,一次请求都不
  发)。**不许走 `feeds/videos.xml`**(yt-dlp 的 `generic` 把那份 Atom 当单个视频页,只抠出 1 条)。
  yt-dlp 发现路共用 `media._channel_url`。

### 订阅状态与提醒

- **提醒在写库边界按 `source_id` 归属**:`last_notice` 写本频道的跳过 / 警告 / 内容处理积压;`last_note`
  只写本频道**实际列表覆盖未完成**(已列完后的内容排队不算),并说明下轮按原时间窗口重查、跳过已发现
  条目,**不声称有列表位置游标**。
- **列表请求正常返回后,立即在认领订阅身份的写事务里清除旧连接失败和订阅退避**(零新增也算已返回);
  不以条数、内容处理成败或预算留尾决定连接状态,也不推进成功水位。列表请求实际抛错才写连接错误并累
  计退避;未发请求、改指或停用的订阅不清账,未轮到的不伪写尝试或成功。
- **视频失败保留候选错误、视频退避和重试目标**,并写本频道 `last_notice`,不复写订阅连接错误。
  退避期内没再请求时,内容提醒从同一写事务里本频道仍 `failed` 的视频错误回读(不用通用积压句盖掉登
  录 / 机器人验证原因);已恢复、过滤、排除或不再归属本频道的不带回旧错误;`candidate` / `deferred` /
  `processing` 的 `last_error` 不作为当前失败提醒。
- **YouTube 卡片并列呈现连接错误、覆盖说明与跳过 / 内容说明**,不由 `last_error` 遮挡后两项(其他来源
  口径不动);完整恢复后清空旧提示。没有成功记录时即使有提醒也不显示「已同步」徽标。全局汇总只用于同
  步中心,不复制到所有卡片。
- **不升级为频道失败不等于同步完成**:未解决的视频错误、正在处理、已尝试未完成、本轮取消都扣留成功
  覆盖,不清订阅原有错误、失败次数和退避;只有未尝试的干净候选可因元数据预算未轮到而豁免(不随缓存过
  期改变)。视频的 `last_error` 只在它真正完成中文成品后清除。
- **本机故障不进失败账,判据只有 `faults.local_fault` 一份**:发现落库、元数据写回、内容处理、发布和成
  功提交都过它。按异常类型和结构化错误码认(`LockBusy`、SQLite 的忙 / 锁 / 写盘 / 只读 / 打不开、存储
  类 `errno`),网络超时和业务失败不算。命中时只走 `faults.record_local`:本轮 `local_error` /
  `local_ids` 加一句告警;**不加视频 `attempts`、不写视频或频道的错误与退避、不进 `failed_ids`**(否则
  一次磁盘忙就把好视频和好频道推进退避)。受影响的频道扣留成功、下轮重算,其他频道照常;本轮历史和最终
  进度照旧保存。回归 `tests/test_youtube_incremental_faults.py`。
- **成功水位只在 `collector.commit_successes` 一个事务里集中落**:逐频道的 `commit_notes` 只发布成品、
  写提醒(`record_success=False`),不记成功。元数据、处理、逐频道提交、收尾任一处取消,整笔回滚 —— 一
  个频道都不记成功、不进 `succeeded_ids`(成功 ID 在事务提交之后才追加);已通过证明的成品照常保存。
  **没有待记成功的频道时不取维护锁。** 提交撞上维护锁或数据库异常按本机故障收,不进频道失败和重试名单。
  回归 `tests/test_youtube_incremental_completion.py`。
- **告警、统计、耗时各放各的**:`summary.message` 只装告警与待办,干净的一轮为空;三段耗时和元数据计数
  只进最终进度行与 `feed_runs.summary`(`timings.discovery_seconds` / `metadata_seconds` /
  `processing_seconds`,`metadata.reused` / `refreshed` / `pending` / `failed` / `ttl_seconds`),**不写
  进频道 `last_notice`**。进度分「频道列表」「元数据更新」「视频处理」三段报;候选数、列表条数和耗时上
  限不许说成成品数。
- **最终进度行一件事一行**(`report.progress` / `report.say`):第一行是结论(没抓成的频道数排最前、
  查了几个、入库几条),中间每条告警与待办各占一行,最后一行是统计。**不许再拿分号串成一段** —— 面板
  只给第一行上状态色、折叠时只露第一行(`pipe_view.js` 的 `pipeDetailInto`、`pipe_flow.js` 的
  `pipeDetailHead`),串成一段时「入库 7 条」和「1 个频道没抓成」会淹在几百字的红字里。`summary.message`
  也按行存。
- **失败明细逐条配一句人话原因**(`login.CAUSES` / `cause`,挂在 `collector.caused`,字段 `cause`):面板先
  说它,工具原文收进「原文」;认不出原因的不配,照旧直接露原文。
  - **「是网络断了」只许凭证据说**,证据只有 `login._NETWORK` 一份:yt-dlp 放弃那一句(`Unable to download
    …: <网络错误>`)是 `network_down`,排在 `_MARKS` 最末;只出现过 `Retrying` 的不算,`HTTP Error 503` 这类
    服务端回了话的不算,证书校验失败也不算。**「检查登录态」第一步的兜底 `unreachable` 是另一档**:空频道、
    HTTP 500 都落它,只说没读到、不断言原因。
  - **原因按原始异常归并,不许从展示文本反推**(`collector.videos_failed`):候选处理和元数据那两段把原始
    异常一路带到频道汇总,原文在这一刻才裁,分档走 `login.merge`。先裁成字符串再分类的话,模型配额的 429
    会被判成 YouTube 限流,长诊断中段那句决定性的话也会被裁掉。
  - 回归 `tests/test_youtube_report.py`。

### 元数据与候选(`admission` / `storage`)

- **存量候选按预算补齐元数据**(`candidate_metadata.refresh`):整轮 120 秒(`RUN_SECONDS`)、单条不超过
  30 秒(`VIDEO_SECONDS`)。**这一步是兜底,不是播放量的主要来源**:播放量够不够新只有
  `candidate_metadata.fresh` 一份判据,列表刚报过的(`views_seen_at`)和精确快照(`metadata_checked_at`)
  都算,6 小时(`TTL_SECONDS`)内不探;进队列的只剩列表没给播放量的那几条。列表给的只是播放量,估算条目
  的日期和简介照旧等 `process` 核实。未轮到的保留预排资格,处理前仍须校准;已完成或已排除的不因快照过
  期重探。这一步只探元数据,不下载、不转录、不调内容模型。**未轮到补元
  数据不等于频道失败**:只有出口级错误(登录态 / 限流)或该频道整批合格候选都探测失败才升级到频道
  (`source_failures`);视频自己的失败原因、次数与冷却照常记。
  - **队列先排还没核实的估算候选,再按列表位置跨频道轮转**:预算只有 120 秒,不这样排的话新视频会被旧
    快照刷新和排在前面的大频道挤掉。
  - **单条本地超时或事实字段缺失暂缓 300 秒**(`RETRY_SECONDS`),免得同一条坏候选每轮占掉全部预算。
    **播放量为 0 是有效事实;缺失、布尔、负数、非有限值不是「零观看」**(`calibrated`),按字段缺失处理。
  - **同一轮里元数据阶段拿到的结果直接交给处理阶段**(行上的 `_metadata`,`collector.process` 先认
    它),不再探第二次。
- **元数据阶段交两份互斥的名单**:`not_reached_ids`(纯预算没轮到的干净候选)和 `unfinished_ids`(已尝
  试未完成,或带着 `metadata_pending`、`last_error`、`failed` / `processing`)。**只有前一份里没被本轮
  选中处理的才豁免频道成功**(`collector` 的 `waiting_metadata`);取消或撞上熔断时整份待办都归后一份,
  失败冷却中的也不混作「没轮到」。混了的话一条没解决的视频错误会随快照过期被豁免、频道记成功。
- 实际请求后元数据不完整或中断,存储层记持久 `metadata_pending`(跨轮保留,下一轮被冷却跳过也不退回
  「未尝试」),成功补齐或做成合格内容后才清除。纯待补元数据不改变健康候选的 `candidate` 状态,真实处理
  延后才是 `deferred`。**「这条延后是不是元数据自己的」只有 `storage.metadata_deferral()` 一份 SQL 判
  据**(`state='deferred'`、`gate_code=''`、原因恰为 `METADATA_PENDING` / `METADATA_STALE`),迁移补种、
  挂起(`defer_metadata`)、补齐写回(`refresh_metadata`)都按写入那一刻的行值判,不凭调用前读到的行猜:
  - 补齐只释放元数据专属的延后;直播、首映、时长、处理预算的状态、原因、`gate_code` 和冷却一律不动。
    挂起不许改别人的 `retry_at`(把 15 分钟冷却缩成 5 分钟),不动 `ready` / `excluded` / `failed` /
    `processing`,**不拿元数据说明盖掉已有的真实延后原因、也不把它改回 `candidate`**(次轮原因就丢了)。
  - 存量库补 `metadata_pending` 列时只认上面那份判据:有重试时间的标未完成,没有的恢复 `candidate`;别
    的延后不借共享的 `deferred` 状态推断成元数据待办。
  - **写回的判据待在 `refresh_metadata` 那条 UPDATE 的 WHERE 里**:旧快照没被别人换过、没有永久移除记
    录、仍有启用且地址未变的归属;0 行就是不写。
  - 回归 `tests/test_youtube_incremental.py`、`tests/test_youtube_incremental_review.py`、
    `tests/test_youtube_incremental_completion.py`。
- **估算数据不许覆盖已有的精确数据**,判据待在 `storage.discover` 那条 INSERT 自己的 CASE 里;反过来
  精确照旧覆盖估算。估算盖估算时,不知道播放量的那份不许盖掉知道的那份;`views` 列跟 entry 走同一个
  CASE,两处永远是同一个数。**播放量的逐日写回不在这条的射程里**(见发现一节的 `_observe_views`:它只
  换播放量)。刷新播放量时保留已有简介与精确发布时间,缺失字段不许把已知事实清空或降精度;快照
  时间(`entry.metadata_checked_at`)只由 `storage.snapshot` 记,`discover` / `refresh_metadata` /
  `recalibrate` 三个精确写入口都过它,估算列表不续期(否则重复列一次就把旧快照续成新缓存)。**榜单行要把 `approximate` 和 `views_known` 带到前端**
  (`storage.listing`):前一个标「日期为估算」和播放量前的「约」,后一个分开「不知道」和「0 次观看」。
- **估算日期不许留到成品里。** 第一次拿到真实元数据时 `admission.calibrate` 把估算的发布时间、播放量
  **连同简介**换成事实值、抹掉 `approximate`,随后用**同一个** `ranking.qualify` 重判
  (`ranking.rejection` 一份口径,`admission` 里不另写窗口判断)。`storage.recalibrate` 的判据
  (`json_extract(entry,'$.approximate') IS 1`)待在 UPDATE 的 WHERE 里。
  - **重判逐个归属来一遍,不只重判代表**(否则新订阅该拒时,同一视频在老订阅下也被全局判死)。一个归
    属都不剩时落 `filtered`(`gate_code='window'`、`score_rank=0`),**不落 `excluded`**(那连放宽窗口都
    救不回来)。
  - 读不出事实时间就 `deferred` 留在原处重探(`UNDATED`),**不拿「现在」冒充发布时间**。
- **未知不等于不合格:拿估算值判出来的「不合格」不许当场固化。** `ranking.rejection` 返回
  `(理由, 判得准)`,`qualify` 分三种结局;判不了的照旧进榜,`reason` 写 `ranking.UNKNOWN`,**不写
  `filtered`**(核实只发生在 ranked 的条目上,固化了这一轮就再也救不回来)。反过来:判得准的拒绝不放水
  (用户移除、观察 / 隔离名单、已确认不可处理、连估算日期都解析不出);**「没有简介」和「不知道简介」
  是两件事**(逐条解析带回的空简介就是真的空)。**判得准的拒绝胜过任何一道「还判不了」,不论排在哪一
  道**。核实用的就是 `process` 自己的探测预算。回归 `tests/test_youtube_unverified.py`、
  `tests/test_youtube_fallback.py`。

### 排名与准入(`ranking` / `settings`)

- **只有一个分、一张榜**(`score` / `score_rank`),别拆回热度和价值两个分(准入面会变成两个上限之
  和)。评分是无需 LLM 的确定性启发式(播放量与增速、频道相对表现、`VALUE` 加分、`NOISE` 扣分,乘频道
  权重),不是内容质量判定。`heat` / `value` / `heat_rank` / `value_rank` 四列**停止读写但不 DROP**,补
  列时把旧热度名次搬进新列。旧设置键 `heat_limit` / `value_limit` **仍要认**(`settings.LEGACY_LIMITS`,
  折成取宽的那个);已拆掉的 `max_videos` / `max_minutes` 在 `settings.RETIRED` 里**认了就丢** ——
  `validate` 对不认识的键整个抛,不认的话整块面板连同登录态配置都读不出来。
- **同一视频按 `video_id` 只处理一次**:先逐个有效归属判分组、日期与历史下界,至少一个合格才成一次处
  理计划;取合格归属里最高的排名权重,同权以较小订阅 ID 为代表,其余归属不因此失去提交资格。
- **已排除和已完成的视频不参与排名**:先拿掉再排,已完成的显示「—」;名次在落成 ready 那一刻清零
  (触发器 `youtube_ready_unranked`,打开库时另清一遍存量)。否则前 N 名大半是已完成的,一轮只剩一两
  条可做。频道基线(播放量中位数)照旧把已完成的算进去。回归 `tests/test_youtube_collector.py`。
- **探到过、确实超过当前时长上限的未完成视频也不占名次**(`ranking.rejection`,记 `filtered` 并写明时
  长与上限;时长在 `admission.gate` 拒掉时写进 `duration`);只记 `deferred` 它每轮回原名次再被拒一次。
  判据按当前设置,调高上限后下一轮回榜。回归 `tests/test_youtube_duration_slot.py`。
- **在窗口里、只差时长上限才没做的视频,同步结果和频道卡片要点名说出来**(`ranking.over_length`:拿掉
  上限再过一次 `qualify`;文案 `source_status.over_length`,进本频道 `notices`;在 `process` 之后算)。
  窗口外的、调高上限之后的不说。回归 `tests/test_youtube_over_length_notice.py`。
- **默认准入**:最近 7 天、候选榜前 10(`rank_limit`)、单条不超过 45 分钟。**频道可单独设时长上限**
  (订阅 `config.max_video_minutes`,空着跟全局),判据只有 `settings.video_minutes` 一份:排名逐归属按
  各自频道判,`admission.gate` 取合格归属里最宽的。**估算日期条目的时长准入一律放到事实校准之后**
  (`process` 让过 `gate` 的 `duration_budget`,校准后逐归属重判)—— 事实日期既可能剔掉也可能放进一个
  归属。超长说明里的上限数字跟判它的是同一份频道设置(`limits`)。回归
  `tests/test_youtube_channel_length.py`。
- **一轮做多少只由准入名次和处理时间上限决定**:处理阶段默认 900 秒,到点没做完的落 `deferred`;本地
  ASR 默认 2 线程、逐视频串行;失败的视频靠自己的 `retry_at` 退避(显式重试除外)。API 部分更新单个设
  置时保留其他已设预算(只保证顺序调用,并发局部保存仍可能丢更新)。
- **不自动处理的类型**:已识别的 Shorts、直播、预告、直播回放和不可靠时长。缺时长或首映待发布延后
  120 秒,正在直播延后 900 秒,期满重探时跳过旧元数据。Shorts 和已完成直播回放保留排除状态,显式重试
  仍重新核验;旧版无类型的 `excluded` 升级时重新开放探测。Shorts 按 `media_type=short` 归一判(兼容旧
  缓存的 `shorts`),不依赖地址形状。首次发现的不可处理视频可能占掉本轮名额,不宣称同轮补满。

### 失败分档与诊断(`login.classify` / `diagnosis`)

- **失败分档只有 `login.classify` 一份,分不清就落 `unknown` 并原样交出 yt-dlp 那句话**:
  `cookie_unreadable`(去授权钥匙串 / 退出浏览器 / 换 profile)、`rate_limited`(等、调小量或换出口)、
  `bot_wall`(出口 IP 级,换 yt-dlp 版本无效)、`no_access`(私有、会员、已下架)、`not_logged_in`、
  `js_challenge`。每一档让人做的事完全不同,混成「登录失败」会让人反复登录。
  - **cookie 那一档优先于一切墙**;yt-dlp 把解不开 cookie 只报成 warning
    (`cannot decrypt v10 cookies: no key found`),所以 **`--no-warnings` 不许加回去**。
  - **429 排在 `bot_wall` 前面**(换客户端重试后末尾会报机器人验证);特征**只认 `http error 429` 和
    `too many requests`**,别放进「rate」「limit」。
  - **`bot_wall` 和 `no_access` 都不蕴含未登录。**
  - **`js_challenge` 排在所有墙后面,只认挑战自己那几句话**;光有「格式不可用」照旧落 `unknown`。
- **消费方一律走 `login.coded(error)`,不许各自 `classify(str(error))`**:分类在完整文本上做、失败抛出
  那一刻算完随 `ToolFailure.code` 往上走;异常消息为给人看已两头裁过。`diagnosis.diagnostics()` 一个字
  都不裁(文件已被 `pump_output` 按 8 MiB 封顶)。
- **「有哪几档」只有一份名单**(`VERDICTS`,从 `_MARKS` 派生,`classify` 也走它);**`_STRENGTH` 只排
  顺序**(`strength()`,没列进去的已识别档排最后、照旧穿得过去)—— 拿排序表兼当白名单,新加一档过归
  并就变成判不出来、原文清空。**`AUTH_CODES` 刻意不派生**(新加一档该不该整组归并要人判)。回归
  `tests/test_youtube_verdicts.py`(集合级:每一档都要穿过归并、落库、再读回页面)。
- **归并(`login.merge`)**:合并多条原因的地方(字幕的几种语言等)要带上分档,不能只留文字。
  - **挑哪一条按证据强度、不按到达先后**(`unknown` 不参与排序);同一份输出里 cookie 和 429 都在时对
    外说限流(`login.coded` 优先认限流)。**停止原因、`walls` 分档、给用户的下一步必须是同一件事**;
    cookie 的证据照旧留在原文里。
  - **输入里一条 YouTube 的都没有,输出绝不许默认成 YouTube**;混着 YouTube 的照旧按默认走。
  - **一条都排不上名次时写 `login.UNDECIDED`**(只许 `merge` 写,意思是「别再判了」),和 `classify` 算
    出的 `unknown`(「回去看完整诊断」)分开。
  - **后面那一步失败只许追加原因,不许抹掉前面那几条**(`obtain` 的 `login.merge(…, broken)`,普通异常
    和 `NotAttempted` 同口径)。
  - 同因失败按 `login.AUTH_CODES`(除 `no_access` 外)整组归并成一句,不同档不许并。
- **失败落库或上屏的文本只有一个出口 `diagnosis.shown`**(`login.evidence` 只是它在订阅失败明细处的名
  字),**裁字只发生在那儿,每个数据库出口不许自己再裁一刀**(`storage.failed` 等)。
  - 交的是「摘要在前、权威诊断在后」,**两份各有预算、各自两头都留,不许合起来裁一次**;**预算先给诊
    断**。决定性那一行在头(429)还是尾(格式不可用)预先不知道。拼的是 `ToolFailure.summary` 留的原
    始摘要,不从异常消息上切。短消息一字不动、空消息退回类名、同一句不印两遍。
  - **交给主干共用出口 `_save_failure` 之前必须先过 `collector._Told`**(那边 `str(error)[:FAILURE_CAP]`
    从头裁)。上限是 `sync.FAILURE_CAP`,两侧共读,不许各写一个数。`_Told` 要原样转走 `unavailable` /
    `notice`。主干那一侧本体不动。
  - 判据落在**重新读库、经真实 ranking 接口拿回来的那一份**上,不落在异常对象上。
- **上游要在请求边界标上并一路带到边界**(`diagnosis` 的 `YOUTUBE` / `MODEL` / `LOCAL`;
  `media.run(origin=…)`、`llm_request.failed`),`login.coded` 只认 `YOUTUBE`;**没标的按 `YOUTUBE` 算**
  (漏标一条真限流会接着撞,多标顶多早收手)。`429` 不证明来自 YouTube:模型配额、ffmpeg 的
  `permission denied` 都会被判成 YouTube 的墙或「读不出 cookie」。
  - **本机文件操作一律标 `LOCAL`**(`diagnosis.on_disk`;起不了子进程的 `OSError`、建目录、写盘同理),
    原文不分上游都要读上来。
  - **临时文件清理只走 `media.heed` 一个出口**;**已有异常在飞时它只闭嘴**(`sys.exc_info()`),不拿
    「删不掉日志」顶掉真因。
  - 半截输出要带着底下那条真实失败(`media.PartialOutput.cause`),一条合法条目都没有时按它的上游和分
    档抛;**没有半截输出的那一半照旧按解析错误和 `YOUTUBE` 算**。
  - 模型那一档走自己的熔断和措辞(`throttle.NOTICES[MODEL]`、`throttle.model_limited`,**不复用
    `login._LIMIT`**):撞上配额后这一轮不再调模型,剩下的 `deferred`,不说「换出口有用」。
  - **「这一轮为什么停的」不许被后写的一句话盖掉**,两件事同时成立就并列说。
- **诊断记账在工具调用的共同完成边界,谁开的账谁读**:记在 `media.run` 的 `finally`
  (`diagnosis.record`,一次调用一条、带上游,成功、半截、失败一视同仁);开账是 `collector.heeded`(发
  现一步一本、处理一步一本)和 `login.check`,读账是 `collector.caution` 与 `login._noticed`。**不许回
  到出参**(挂在各生产者的成功交接点上,走不到就整段没人知道)。
  - **一步一本账、出了这一步就交账**;**交账不许押在产物成没成上**;**读账只认 YouTube 上游**
    (`witnessed` 的 `origin` 过滤)。
  - **跑成功了也要把工具的警告交出去,但不许升级成失败**(`diagnosis.heard` / `witnessed`,
    `login.CAUTIONS`):`ready` 仍 `True`、`code` 仍 `metadata_ok`,只多一条**并列**的 `warning`。
    `CAUTIONS` 和 `MESSAGES` 分开写、不复用;**都不许断言内容已经到手**(只说「请求发出去了」)。命中
    缓存没起进程的那次不报警告;认不出的档一个字都不说。
  - **同一频道同一档不在面板上说两遍**(`wall` 说过的从 caution 里减掉;`collector` 里那个局部变量叫
    `unsaid`,**不许叫 `pending`**)。**归并要在落库之前**(`last_notice` 取的是那一刻的 `message`)。
  - 回归 `tests/test_youtube_diagnosis.py`(从真子进程跑起)。
- **元数据那一行先剪再量,剪和选轨是同一份判据**(`diagnosis.redact` / `trim` / `translated`):
  `--dump-single-json` 一行可达十几 MiB,几乎全是带 `tlang` 的 `automatic_captions`;先量 4 MiB 上限再
  解析会把整行换成替身,报成「元数据无效」。JSON 行先 `scrub` 再 `trim`,**按条目剪不按键剪,只剪自动
  字幕、不剪 `subtitles`**,剪完再量;`media.tracks` 排除现场翻译用同一个 `translated()`。解析前另有
  64 MiB 硬天花板(`_PARSE_CAP`);嵌套过深按非 JSON 行处理;泵线程连 `MemoryError` / `RecursionError`
  也兜住。**哪天给 `--dump-json` 那几条命令加 `--write-auto-subs` / `--list-subs`,先回来重看这一条。**
- **「是本机丢的」这一档(`diagnosis.CAPPED`,上游 `LOCAL`)每个出口都要成立**:真超限写 `OVERSIZE`
  (`kb:` 开头,不许长得像 JSON);认替身只过 `diagnosis.lost` / `dropped`(**只认行首**),三个解析口
  (`_single`、`_listed`、`_detailed`)都过它;列到别的几条时照收、丢的那条进 `notes`;总量上限走
  `diagnosis.flooded`,等完成边界读完原文再抛;`login.coded` 只为它破例放过非 YouTube 上游,`merge` 排
  不出 YouTube 档时它优先于「判不出来」;检查结论有自己的一句(`MESSAGES[CAPPED]`),不说成「连不上」。
  **并列提醒按档压、不按结论整条关**(`login.MUTED` / `beside`):结论是它时只压 JS 挑战那一档。回归
  `tests/test_youtube_oversize.py`。

### 限流熔断(`throttle`)

- **撞上「请求过多」就当场收手这一轮,判据是请求级、本轮共享的**:`media.ytdlp` 和
  `llm_request.request` 各一道 `guard`;**记罚只有一处 —— `media.run` 的 `finally`**
  (`throttle.witness`,`trip` 第一笔说了算);生命周期由 `collector.collect` 的 `throttle.opened()` 圈
  定。限的是出口:接着查只会让每个频道再撞一次、一起进退避。**不许只挂在外层的 `except` 上** —— 后路
  进程、「先印一条再 429」的部分成功、发现之后无条件开跑的处理阶段都不经过它。`asr` 在读工具状态**之
  前**先过一道 `guard`(本地已有的 `whisper.json` 照旧可用)。
- **「这一次有没有撞上限流」是独立事实(`login.limited`),不从展示分档反推**(cookie 档排在限流前,
  两条都在时会一笔都记不下)。保留已取得的条目和诊断,但不许连「本轮须停止发请求」一起吞掉。
- **没轮到的一个字都不写**(不记 `last_error`、不推退避,进 `skipped`);撞上的那一个照常记失败和退
  避。处理阶段剩下的候选一律 `deferred`,**不许写 `filtered`**。「还有 N 个频道未轮到」前面加不加「撞
  上 429 后提前收手」**按熔断账判,不按 `walls` 判**。
- **只认限流那一档**:普通失败照旧往下查;**本地中断不是限流**(停止、预算用尽走
  `media.Interrupted`)。
- **「没发出去」和「发出去失败了」是两种结果**(`throttle.NotAttempted`):被拒的视频 / 频道不记失败
  次数、不推退避、不进「重试失败项」、不进 `walls`,候选 `deferred`,频道退回 `pending`;**消费方按类
  型认,不比提示文字**。但同一目标上**已经发生过真实失败时,那条真实失败说了算**(`discovery.fetch`
  的后路分支、`media.captions` / `obtain` 的 `if not broken: raise`)。逐语言的普通失败收集一条都不许
  少(`media.captions` 那个宽 `except`,人工和自动字幕共用)。
- **跨轮不留冷却,轮外没有熔断状态**(「检查登录态」行为不变)。回归
  `tests/test_youtube_throttle.py`(假 yt-dlp 夹具共用 `tests/youtube_tool_stub.py` 一份)。

### 子进程输出与凭证

- **输出文件名一处唯一化**(`media.unique`,在 `media.run` 里,带 pid 和序号,调用方用返回值):原子替
  换保护的是读者,不是同名的另一个写者。
- **元数据不许把凭证写进库和日志**(`media.scrub`):yt-dlp 会把整条 cookie 串塞进
  `info_dict['cookies']` 和 `http_headers`。
- **子进程输出进磁盘只有 `diagnosis.pump_output` 一条边界**:一律 `PIPE`(`stderr=STDOUT`),边读边过
  `redact()` 再写,日志以 `0o600` 建;不许把 stdout / stderr 直接重定向到文件。**脱敏按值的形状判、从
  它遮到行尾,不按「这一行有没有 cookie 这个词」整行丢**(会吃掉区分「读不出 cookie」的那句警告)。
  单行超过 4 MiB 换成 `[...]`,整份超过 8 MiB 停写并标记。

### 字幕与语音后备

- **只有准入视频才探测元数据**,来源顺序:①本系统校验过的转录缓存;②daily-report 里 `video_id` 严格
  匹配的原文 SRT(不复用视频文件);③按语言优先顺序逐条试作者上传字幕(首条损坏不跳过其余);④逐条
  试原语言自动字幕(**排除带 `tlang` 的自动翻译轨**);⑤都没有时只下音频,FFmpeg 转 16 kHz 单声道,调
  `whisper-cli`。
- **缓存、既有 SRT、远端字幕和 ASR 共用同一校验层**(解析 JSON3 / VTT / SRT,清标签和滚动重复):开头
  缺失超过 max(5 秒, min(30 秒, 时长 5%))、中间间隙超过 max(15 秒, min(60 秒, 时长 10%))、时间并集覆
  盖不足 65% 均拒收;超过 3 分钟的视频还要求末尾达到 75%。通过不等于语义无损。
- 元数据有字幕时缓存 900 秒、无字幕 120 秒,强制重试跳过元数据缓存;字幕缺失或获取失败时移除本系统元
  数据(下次能发现补上的字幕),已验证的转录缓存独立复用。
- 音频最多 100 MB,不存在音频流时不回退到视频流。**ASR 结果先留 `whisper.json` 与音频,转录缓存成功
  落盘后才清理**。Whisper 英文专用模型不用于其他或不明语言;缺工具、模型或字幕访问受限时明确报错。模
  型路径优先来源设置,再读 `KB_WHISPER_MODEL`,最后试 daily-report 既有的 `ggml-base.en.bin`。

### 翻译与成品

- **全文直译**(口径在 `youtube-fulltext-translation.md`):取得完整字幕后通常一次翻译全文,超过
  12,000 字符才按自然句段分成少量大块;返回普通中文正文,只做基础异常检查,不声称逐句语义认证。标题
  优先中文译名、失败可保留原题(原题留在正文),标题与正文共用全进程三席限流。**标题回退成原题的那一次
  不写译文缓存**(`notes.build_translation`,下轮还能再译),也不让合格的字幕降级;`media.Interrupted`、
  `media.ToolFailure` 和本机故障不走回退、照旧抛。回归 `tests/test_youtube_title_fallback.py`。中文字幕
  直接保存。
- **翻译失败保留原文和有效缓存,由候选失败 / 退避流程重试,不发布中英混合或纯原文的降级成品**;不重
  翻、不改写既有正式成品。
- **已退役,别加回来**:细段 JSON 对应与 450 字符短段校验 / 补译、语言硬门槛(中文占比、假名谚文、引
  文豁免那一族)、摘要 / 分段要点 / 合稿、阶段三轮计数与「整理待校验」「原文待校验」降级成品;新流程
  不读 `youtube_summary` 模型。
- **模型响应须有正常完成凭据**:Anthropic `end_turn` 加流结束事件、Chat `stop`、Responses
  `completed`;截断、拒答、未知状态、缺结束事件不是成功文本。检查放在 YouTube 的模型边界,不改其他来
  源的通用契约;三种协议默认输出预算统一 16000。服务未交付完整回复(鉴权 / 限流 / 连接失败、Responses
  failed、缺完成标记或流结束事件)归模型服务失败,原样交回采集层,不当作模型给出的内容。
- **所有模型调用共用绝对截止时间**;SDK 关闭自动重试;独立请求子进程由父进程每至多 100 ms 检查停止和
  总预算,取消时回收进程组、关连接和管道,返回后拒绝迟到回复。模型未配置时仍可发现和排名,但不开始下
  载转录。
- 译文保留产品名、代码、URL 和 token 等技术术语,不添加外部事实,作者的声称不得伪装成独立核验结论。
  时间信息只留在原始转录缓存里(用于源字幕完整性校验与溯源),不进翻译提示、不作为译文入库门槛,也不
  生成逐字幕的时间跳转链接。
- 缓存身份包含阶段、模型、提供方、输入内容和版本;命中与新写入都先验后置条件,坏结果只失效对应输出。
- **成品另存完整性策略版本、原文输入快照 / 指纹与成品指纹,发布时重新核验**(`certify` 签凭证,
  `ready` / `publish` 落库前再验),不以 ready 状态代替。**不复核存量旧成品,也不许把存量复核挂回
  `registry.db()` 的连接初始化或任何每请求路径**(曾让开几十次连接的总览卡 10–20 秒)。

### 订阅管理与归属

- `kb/youtube/defaults.json` 是上游频道快照(52 个:38 核心、10 访谈、4 观察;核心与访谈默认启用,观
  察名单默认停用且不排名;访谈逐集判 AI 相关性)。启动时按独立的 `youtube-defaults-rev` 幂等补种,**不
  覆盖用户更改、不恢复已删除频道**。权重保留原值(AI Search、Two Minute Papers 1.25;Nate B Jones、
  Matthew Berman 0.75;其余 1.0)。
- 接受 `/channel/UC…`、`/@handle` 和官方频道 feed 链接,拒绝单视频链接和其他站点。**频道改指重置旧频
  道的规则和历史状态**;改址在同一事务里由触发器清除全部视频归属,**改走再改回相同 URL 也算新生命周
  期**。
- 视频在 `youtube_videos` 按 `video_id` 全局去重,`youtube_video_sources` 单独存每个订阅的归属和提交
  状态;同一频道的编号链接与 handle 链接复用一次处理结果,删除或停用首个订阅不影响其他订阅收取成品。
  条目关联删除时同步撤销归属的 committed;复用与提交还要核对实际关联,不凭旧标记跳过补交。旧
  `youtube_candidates` 只做增量迁移、不删表。
- **永久排除按内容身份作用于发现、排名、媒体 / 模型准入和发布**,不能被 force、资格修复或状态重置撤
  销;不计入频道播放量基线,也不以旧失败阻塞来源成功。媒体和模型阶段开始前重新核验排除记录(已启动
  的那次媒体操作追不回,但后续模型与发布不再继续)。

### 面板

- **三个慢动作(读状态、检查登录态最长 120 秒、更新 yt-dlp 最长 600 秒)回包落地之前先对身份**(通用
  约束在 `frontend-feedback.md`):身份在发请求那一刻取,并跟回包时的现状比 —— 保存的那份换了就整条
  作废;只是下拉上有未保存的新选择就照显示,但写明说的是哪一个。
- **身份的粒度是「这一个资源的这一次请求」,不是「这一块面板」**,分三层:
  - **面板身份** `youtubePanel`:换来源、重填整块面板才推;两道提前返回那里不许推。
  - **各资源自己的代次** `youtubeSeq`:只作废同一资源上一次的请求。
  - **共享显示区的归属**(登录结论行、版本行)两道判据:①在途的里面有档位更高的(更新 > 检查 > 状
    态),低档回包不许抢写,**但照旧要把自己那块收尾**(清 loading、补浏览器清单);②自己发起之后这
    块区已被人写过(`youtubeWrote` 修订号)就丢掉。**档位只比在途的那几个,不许留在显示区上**:成
    功、失败、超时、半路判废一律在 `finally` 里松开(`youtubeRelease`)。
- **状态回包不许改人正在填的那两格**(`youtubeBrowserDraft`):碰过之后回包只补下拉清单,显示值用页
  面上那一份(`youtubeBrowserSpec()`);保存或换来源时清零。**已存的规格要同步填一次、不等 status**,
  否则这期间保存会把空白资料名存回去。
- 设置面板显示工具和内容模型可用性。回归 `tests/youtube_probe.mjs`、`tests/test_youtube_login.py`。

### 回归的共同约定

- 针对性回归都在 `tests/test_youtube_*.py`:远端、ASR 和 LLM 一律用替身,数据落临时库;不使用真实浏览
  器登录态、生产 vault、真实媒体下载或付费模型调用。

### 已知遗留

- 模型请求的取消依赖父进程正常存活:服务被强制结束时没有子进程自有的看门狗或父存活检测,不承诺异
  常退出后的任务回收。
- 候选、字幕、失败音频没有全局保留期限或磁盘总配额。
- 时长与类型判断是保守启发式:不保证仅凭标题识别所有 Shorts 或整段软广(知识库原有的软广判定仍可
  执行);仅标题和简介不明确的 AI 内容可能被保守过滤。
