# 起跑弹窗:一次同步跑哪几段、跑完出不出日报

管「新建同步」那个弹窗和所有同步入口:`kb/static/js/pipe_stages.js`、`pipe_setup.js`、`pipe_channels.js`、
`sources.js`,后端 `kb/web/pipeline_api.py`、`kb/run_trigger.py`、`kb/feeds/targets.py`。

## 硬约束

### 勾选和实际跑的必须是同一份

- **页面上勾得动的东西,后端必须真的按它跑;后端不收的东西,页面上就不许让人勾。** 这一块所有约束都是
  它的分支;违反之后是**勾选被静默忽略**,用户按自己勾的理解结果,而实际跑的是另一套。
- **「跑完出日报」不是第七个步骤,它换的是另一条起跑通道**(`/api/daily/run`):那一轮的步骤由 `daily_run`
  自己排(`FETCH_STAGES` + `DIGEST_STAGES`),出完报还接着 `daily_library.library_round`。所以勾上它之后:
  - **步骤那一组固定成 `PIPE_DAILY_STAGES` 并禁掉**(留着能改 = 用户取消了提取、后端照旧提取)。
  - **时间范围和订阅那两块禁掉**(`#pipe-scope-fields`):`daily_api.RunRequest` 收的是
    `since/until/sync/channels` 加一份覆盖批准,`since/until` 说的是哪些素材进日报、不是抓哪几天,订阅
    名单它压根不收。**汇总那一句里不许念订阅数和日期段。**
  - **起跑之前要问会不会盖掉当天那份日报,并把那份批准跟着请求发下去**(`confirmDailyOverwrite` →
    `overwrite_day` / `overwrite_version`;确认框和日报页那颗按钮共用,这条路不带区间,目标就是今天)。
    后端落盘之前还会按这份批准核对一次(`kb/daily_overwrite.py`,见 `daily.md`):那一道管「问的是不是
    真正要写的那一份」,这一道管「问没问过」,漏掉就是点一次静悄悄盖掉。
  - **出完报那两段也要念出来,顺序是「出报插在中间」**(`PIPE_DAILY_TAIL`,真顺序在 `daily_run` 收尾
    那个 finally 里)。少念了用户会被几十分钟的慢活偷袭;按步骤表一路念又把「先整理、后出报」念成事实。
  - **它跟着定时设置里那个勾走,不许一律承诺**(`pipeDailyLibrary()`):关着时
    `daily_library.library_round` 压根不跑。**三档各说各的,「读不到」不许当成开着或关着**;所以弹窗
    一打开就读一次定时事实,回包落地时就地重画那几句。
- **取消「跑完出日报」要把用户自己那一份步骤还回去**(`pipeStageKept`),不是重置成全选(那等于悄悄把
  两段慢活又勾上)。
- **「哪几步认来源」只有一份口径,抓取和导出都认**(前端 `PIPE_SOURCE_STAGES`、后端
  `pipeline_stages.run_scopes` 与 `pipeline_api._SOURCE_STAGES`,判据都是 `{crawl, export} ∩ 这一轮的
  步骤`)。分三档,**不许按「有没有勾抓取」一刀切**:
  - 抓取**或**导出有一个在跑 ⇒ 来源那块照旧能点,**请求里必须带 `channels`**。导出也按来源跑
    (`_run_export` 走 `_per_channel`);不带的话 `active_collector('')` 回落到默认采集器,用户选的是
    订阅源、实际导出的是公众号。
  - **订阅名单和日期段只有抓取收**(`FetchScope` 收,`materialize()` 不收):不抓取时只禁
    `#pipe-scope-fields`,请求里那个来源的 `accounts` 留空(= 整条来源导出一遍)。这一档**不许拿
    「一个订阅都没勾」拦住起跑**(否则没有办法只补导出)。
  - 只剩全库那几步(索引/提取/整理/Wiki)⇒ 来源、时间范围、订阅三块一起禁掉,**请求里一个来源字段都
    不带**(带了留档上那一轮看着像按来源跑过)。
- **后端不许把「点名了来源敏感步骤、却没给来源」的请求默默解释成另一个来源**(`pipeline_api._SOURCE_STAGES`
  那道:拒成 400)。什么都没点名的老契约照旧(整库同步走默认来源)。判不准一律拒:静默跑错来源救不回来。
- **「这一次起不起得了跑」只判一处**(`pipeStartBlocked()`),按钮的 `disabled` 和脚下那句汇总都读它,
  否则「汇总说可以跑、按钮按不下去」。
- **步骤顺序按 `PIPE_STAGE_DEFS` 定死,不按勾选先后**;后端 `start_pipeline` 也按 `STAGES` 过滤,两边
  念出来的顺序得是同一个。
- **起不了跑也要说一声**(`openPipeModal` 开头那句 toast):「我的订阅」那几颗按钮要等下一次轮询才知道
  「正在同步」,静默 return 看着就像坏了。

回归 `tests/pipe_stages_probe.mjs`、`tests/test_sync_channels.py`。

### 所有同步都走这个弹窗

- **「我的订阅」里那几颗同步按钮打开的是同一个弹窗,不是直接起跑**(`sources.js` 的 `syncSource` /
  `syncWechatSubs` → `openPipeModal({channel, accounts, stages})`)。各走各的路时公众号那一侧
  `POST /api/pipeline/run` 不带步骤清单,被兜底成 `STAGES` 全跑,点一下「同步全部」就顺手跑几十分钟的
  全库条目化和 Wiki。
- **入口定默认步骤,但默认不许漏进同步中心**(`pipeStageOwn`):从「我的订阅」进来默认跑入库那四段
  (不带整理工具和更新 Wiki);同步中心那一份被入口顶掉时先存起来、关窗时原样还回去。默认归默认,弹窗里
  照旧改得动。
- **手动收录不进这个弹窗**(`pollable === false`):它没有可轮询的源,照旧直接
  `POST /api/intake/inbox/sync`。
- **锁定要在通道目录落地之后才落**(`applyPipeLock()` 排在 `await loadPipeChannels()` 之后):
  `applyChannelData` 头一回会按 localStorage 的草稿重建 `pipeRunSel`,先上锁会被盖掉,提交的成了
  「公众号 + RSS」两个来源。
- **锁定那一次用它自己的一份配置:开窗整份存下来、关窗整份还回去**(`stashPipeOwn` /
  `releasePipeLock`),**不许逐字段挑着存**。漏掉 `pipeSel` 时残留的选择会被下一次普通弹窗存进
  `pipeDrafts`;漏掉日报开关时那个勾和 `pipeStageKept` 一起没了。判据落在「再打开一次之后那一份是
  什么」「点开始真正发出去的是什么」。
- **缓存和选择成对存、成对还**(`pipeSel` 连同 `pipeAccounts` 的 ready 缓存)。`savePipeDraft()` 用
  「ready 却一条都没选」表示「用户明确清空过」,只还选择会存下一份空草稿,下次「已选 0 / 3」、开始同步
  按不动。**三种状态必须始终分得出来**:未初始化 / 明确选空 / 已选名单。**`loading` 那一格不还**(它
  等的那次读取关窗时已中止,还回去永远结束不了)。
- **锁定一个字都不许往草稿里写**(`kb-sync-channels` 是同步中心那份多来源选择),否则从「我的订阅」点
  一次,下次新建同步就少了几个来源。同理**整组 `input` 都 disabled**,连锁定的那一个也不许取消(取消
  会走 `saveRunChannels()` 把草稿清掉)。
- **锁定「整条来源」那一档(accounts 空)也不许看草稿**:它说的就是全部,读草稿会让「同步全部」只跑上次
  收窄过的那几个。
- **锁着的时候要说清为什么、也要给出路**(`#pipe-channel-hint`:「这一次只同步「X」,因为你是从它那
  一页点进来的。要同时跑别的来源,去同步中心新建一次。」)。

回归 `tests/pipe_entry_probe.mjs`(由 `tests/test_pipe_entry_probe.py` 起)、
`tests/retired_channel_probe.mjs`。

### 点名目标:名字和编号分两个字段

- **请求里名字和编号分两个字段发**(`channels[].names` / `channels[].ids`;产出方 `pipeTargetFields`,
  `sources.js` 传 `{id, name}`)。**身份由字段位置决定,不由字符串长相决定**:混在无类型名单里后端只能
  猜,猜「也可能是编号」会多抓编号 63 的另一条,猜「名字优先」会把两条同名 RSS 都抓了(名字不唯一,
  唯一约束是 `(kind,url)`)。**「选源宽一点顶多多抓一次」只在判不准那一档成立,不能盖掉用户的精确选择。**
  - **哪个字段由入口决定**:名单那份按名字去重过(`/api/pipeline/accounts` 只给名字),勾一行 = 所有叫
    这个名字的 ⇒ 发 `names`;每行那颗「同步」点名的是那一条 ⇒ 发 `ids`。显示仍用名字。
  - **前缀只有后端一份**:`kb/feeds/targets.py`(`id_target()` / `name_target()` 拼,
    `target_source_id()` / `target_source_name()` 解,`bare_target()` 摘)。**前端一个前缀字面量都不许
    出现**;打类型由采集器做(`kb.collectors.TargetTyping`)。公众号那条路的目标原样就是账号名,没有
    这个能力,**按编号点名它一律拒**(`_targets`),不许静默当成名字。
  - **带类型的两档各自只认那一种**:`id:12` 只认编号(真有订阅叫 `id:12` 要点名它得是 `name:id:12`),
    `name:某博客` 只认名字。
  - **三个同源消费方和真正的抓取走同一道**(就绪检查、稳定身份归一、重试收窄,加 `sync.collect` 的
    选源),不许在某颗按钮或某个来源上额外加条件。
  - **无类型那一档照旧认 id 和名字两种**(存量历史轮次、日账名单、缓存着的老页面发的 `accounts`),
    判成不匹配就是静默漏抓;新页面一个字都不发那个字段。
  - **账本那一侧只留无类型的那一份**(`stable_targets` 是边界:进去带前缀、出来用 `bare_target` 摘掉)。
    `still_failing` 按 `str(source['id'])` 比,带前缀存进去那一格欠账永远清不掉。
  - 反过来钉一边:按名字点名照旧是「所有叫这个名字的」(面板筛选和公众号那条路在用)。

回归 `tests/test_feed_targets.py`、`tests/test_target_selection.py`、`tests/test_sync_channels.py`、
`tests/test_channel_attribution.py`、`tests/pipe_entry_probe.mjs`。

### 人按的那一轮跳过来源退避

- **「是不是人按的」判据只有一份**(`kb/run_trigger.py`:`hand_pressed` / `apply_force`)。失败的订阅会
  记 `retry_at`(最短 1800 秒),那道闸是给自动轮次用的;手动不跳过的话退避中的那几条只记一笔
  `deferred`、静默跳过,而页面说「同步已开始」。
  - **入口只声明、不判**:四个入口(「重试失败项」、「我的订阅」那颗同步、弹窗走管道那条、弹窗勾了
    「跑完出日报」那条)都把触发方式交给那一处盖,整个 `kb/` 下只有一处盖 force。各自写死时同一颗按钮
    勾不勾「跑完出日报」是两种行为。
  - **判据写成「不是定时就算手动」**:误判成手动顶多多抓一次,误判成定时是静默不同步。定时
    (`kb.daily_run.tick`)不走 HTTP,所以 HTTP 侧什么都不声明也算人按的。
  - **页面发的是 `trigger: 'manual'`,不是 `force: true`**(后者没人读了;老页面照旧发它,得到的是同
    一种轮次)。再往下 `pipeline_stages._fetch` → `FetchScope.force` 另有自己的回归。

回归 `tests/test_run_trigger.py`、`tests/test_sync_channels.py`、`tests/test_daily_two_stage.py`、
`tests/test_retry_scope.py`、`tests/test_feed_sources.py`。

### 弹窗布局

- **弹窗正文的滚动盒必须是一个真能裁剪的 `div`**(`.pipe-setup-body` 包着 `#pipe-fields`),不许让
  `fieldset` 兼任:Chrome 上 `<fieldset>` 的 `overflow-y: auto` 不生效、`scrollTop` 也设不上,超出
  `max-height: 90dvh` 的那几行绘到操作条底下点不动。fieldset 只留一个职责:**起跑中整组禁用**。
- **弹窗是两栏(880 宽):左边「这次抓什么」,右边「跑哪几步」。** 一栏排下来正文 1240px,而 900/800/720
  三种窗口高下可视区只有 566/476/404,「跑哪些步骤」那一组永远在屏幕外。
- **来源那一组是紧凑行,不带整段说明**(`pipe_channels.js`:`c.hint` 退到 `title`);那段话是
  `source_types.py` 的 `note`,六张带说明的卡片 450px,比可视区还高。
- **步骤那一组在右栏里排两列**(`#pipe-stage-list`):竖着一列六张卡 558px,两栏也救不回来。
- **订阅名单默认折起来,但收窄过的选择不许折**(`pipeAcctFoldable()`),否则「这次只跑其中几个」被藏了。
  **有来源读失败时也必须摊开**(「重新读取订阅」那颗按钮在列表里面)。
- **操作条只念这一次的事实,不复述跑哪几段**(`pipeEstText`)。两处例外:日报那一档照旧整句念(右栏
  表达不了「出报插在中间」);**「含 N 段全库的慢活」那句一档都不许省**。
- **方位词不许写死**(写「来源」不写「上面的来源」):两栏时它在左边,窄屏回落成一列时又在上面。

### 探针的摆法

- 判据落在**「后端收到的是什么」**,不落在页面上的勾选快照。
- mock 后端必须把定时设置也摆上(`/api/daily/settings`,GET 外面套一层 `{settings, ...}`),不摆就只
  验了「读不到」那一档。
- 遮挡那一局的判据是「真按一次鼠标这一行有没有反应」外加「这一行在不在正文那个滚动盒里」;程序化
  `click()` 无视遮挡,也不许自己先 `scrollIntoView`(恰好把问题滚开)。
- 冷态那一局必须真刷新(`Page.reload`):`Page.navigate` 到同一个地址只改 hash、文档不重载,内存表原样
  留着。先埋换页标记(`window.__coldMark`)等它消失,刷新后的 `until` 表达式都用 `typeof` 兜一道。
