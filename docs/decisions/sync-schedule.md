# 同步的定时:一天一次,一处设置

管定时怎么触发、日报那一轮怎么编排、几轮运行怎么归成一批发布:`kb/daily_run.py`(`tick`)、
`kb/daily_sync.py`、`kb/daily_library.py`、`kb/sched_ledger.py`、`kb/pipeline._scheduler_tick`,结果
存储层 `kb/pipeline_batch.py` / `pipeline_merge.py` / `pipeline_segments.py`,配置读写 `kb/config.py`,
前端 `kb/static/js/schedules.js`、`daily_sched.js`。

## 硬约束

### 只有一条定时

- **定时只剩日报那一条**(`daily_run.tick`,设置存 `data/daily_report.json`)。订阅页头的「定时同步」
  (`/api/pipeline/schedule`、`data/pipeline_schedule.json` 的读写)和每类订阅按间隔那一条都已退役,
  别加回来;订阅内容进库走日报那一轮的「生成前先同步 + 同步范围」。**再加一份「到点自己跑」的东西之前
  先想清楚**:管道是单例,两份定时撞在一起,先到的把后到的挤成「跳过」(等 `WAIT_BUSY` = 15 分钟等不到
  就记 `skipped`),而面板上两边都显示正常。
- **删一条定时时,把它在页面加载时顺手读的目录找个新家,并把 `schedules.js` 里读它那一条一起删。**
  来源名目录(`/api/pipeline/channels`)现在由 `pipe.js` 的 `refreshPipe` 跟状态请求并排起跑(一个进程
  只读一次),**而且不等它**:`Promise.all` 会把状态压在目录后面,目录慢(默认等 15 秒)时整片不画,而
  状态正是用来发现「后台已经在跑」的。不删 `schedules.js` 那一条的话接口 404 和断网长得一样,那行字
  永远卡在「不知道」。回归 `tests/retired_channel_probe.mjs`。
- **`_scheduler_tick` 里那道 `daily_run.is_running()` 守卫留着**:`tick` 自己也判,它是有意的冗余带。
- **每条定时自己的故障只影响自己**(`pipeline._isolated`),**只剩一条也不许摘掉**:外层
  `_scheduler_loop` 只有一个 `except Exception: pass`,异常穿出去一句话都不留,定时从此不再触发而面板
  一切正常。「线程没死」不等于「这条任务还在跑」。
- **手动起的那一轮跳过来源退避,定时那一轮照旧遵守它。**「是不是人按的」不在本模块判:`_run` 把自己的
  `trigger` 交给 `kb.run_trigger.apply_force`(四个入口共用,见 `sync-entry.md`)。定时那一侧绕开退避
  等于每 30 秒重试一次失败源。回归 `tests/test_daily_two_stage.py`。

### 日报那一轮的编排

- **阶段列表分段,不按来源配**:
  - 抓取段 `FETCH_STAGES = ['crawl','export']`:**只有这两个阶段认 `crawl_filter`**,各通道在同一轮
    管道里同时跑(`daily_sync._sync_sources` 一次交给 `start_pipeline`;并行与那道门在
    `pipeline_sources`,见 `sync-flow.md`)。
  - 入库段 `DIGEST_STAGES = ['index','extract']`:`_run_index` / `_run_extract` 都是全库的、**不收通道
    参数**,全部通道抓完之后跑**一次**(同一轮管道,排在那道门后面)。挨个通道各跑一遍是把同一件活重做
    N 遍。
  - 库整理段 `LIBRARY_STAGES = ['projects','wiki']`:全库的,出报之后单跑一段(`kb/daily_library.py`)。
- **「哪些内容要买提取」的口径只有一份:订阅级开关**(`kb.extract.pending_docs`,feeds 那几类默认
  不提取)。不许再按来源类型配一套阶段列表:某条订阅单独开了 `extract=1` 而 kind 级列表里没有 extract,
  就是开了不生效、面板看不出来。
- **入库处理一走完就交卷去出报**(计划里 `ingest` 进了 `done`)。门打开时没跑完、这一轮没等的那几路在
  后台照常跑完、照常记账;成绩单上那一项念「没等它跑完」(`daily_sync.LATE`;已经红了的照说)。
- **超出时间预算 = 别再等没跑完的来源**:还在抓的那几路提前结束,那道门由 `flow.release` 代开(还没
  走到门口也作数),入库处理接着走;**已经在导出的那一路照常导完**(提前结束等于丢掉抓回来的东西),
  但照样算「没等它」。
- **入库段在抓取超预算时照样跑**,另有保底预算(`DIGEST_BUDGET`,默认 30 分钟,从它开跑算起),超了才
  停这一轮。跟着跳过的话新导出的文件进不了索引,而 `daily.generate` 取材自 kb.db 的 `documents`,
  抓回来的东西整个落到日报外面。**用户按停止才跳过**(那一档本来就不出报)。
- **成绩单上每个来源读它自己那一格结果账**(`_source_entry`),不读几路合在一起的卡片。进过这一轮却
  没留下自己那一格的、那一格还没落定(running / pending)的,都念「结果未知」—— 不借别的来源的绿,
  非终态不许评成「同步完成」。
- **入库段和库整理段的红不许记到任何一个来源头上。** 它们在成绩单里各占一项(`daily_run.DIGEST_LABEL` /
  `LIBRARY_LABEL`),`channel` 是空串、只有 `label`;所以一律写「N 项」,不写「N 个来源」(把「磁盘满」
  写成「公众号没同步成功」是在日报文件里留一句假话)。**这个措辞有四处,要一起改**:`daily.js` 的
  `renderDailySyncNote`(横幅与每项的兜底说明)、完成提示那句 toast、列表行上的 `sync_failed` 计数、
  日报文件里的 `sync_failed`(`kb/daily.py` 的 issues)。
- **库整理段的位置三条判据缺一不可**(`kb/daily_library.py`):挂在日报尾巴上,不新开第二条定时;排在
  出报**之后**(它一轮几十分钟,日报又不读它的产物);待在 `finally` 里,出报失败照样跑(它消费的是
  已经入库的内容)。不天天跑的后果是**永久空白**:公众号条目化带 `--since 今天-3天`、`wiki_daily
  --recent-days 2`,窗口滑过去之后再点「新建同步」也补不回来;而「重试失败项」只在它们上一轮真跑过且
  失败时才重排。
- **库整理段必须进日报那一轮的业务批次,所以 `close_batch()` 推迟到调用它之后。** 批次外的一轮收尾
  会把自己写成「最近一次运行」,这一批的抓取失败和失败名单从主视图消失,重试去抓一个空计划。代价是
  「发布成没成」比收尾文案晚一步知道:那一句由 `daily_library.amend_done` **补**上,而且只在 phase 还是
  `done` 时补。
- **超预算不跳过库整理段**(只有用户按停止才跳):它压根不抓,跟着跳过等于让「今天抓得慢」决定「图鉴
  更不更新」。被停止跳过的那一档**也要在成绩单上留一项**(静默跳过和「跑了但什么都没干」长得一样)。
- **库整理的开关缺省必须是开**(`library`,面板在「改定时」那一扇里;API 的 `SettingsRequest.library`
  同样缺省 True,否则一次升级把它静默关掉)。**读不出定时设置时不跑**:这一段烧额度,读不出来证明不了
  用户开着它。回归 `tests/test_daily_library.py`。
- **往 `daily_run.py` 加东西之前先看行数**(它顶着 700 上限)。**要拆就拆新增的那块职责,别把旧代码
  搬走**:大批回归 `patch.object(daily_run, ...)` 打桩模块属性(`SETTINGS_FILE`、`_channel_labels`、
  `datetime`…),`from ... import` 带过去的是名字不是绑定,搬走之后打桩静默穿不过去;模块级赋值(如
  `_book`)也要逐个对过,不只对 `def`。

回归 `tests/test_daily_two_stage.py`、`tests/test_daily_parallel.py`。

### 业务批次与结果发布(`pipeline_batch`)

- **一轮日报的几次管道运行归成一个「业务批次」,账本待在结果存储层**(`open_batch()` /
  `close_batch()`,身份随 `start_pipeline(batch=...)` 进 `_state['batch']`)。**每个子轮一收尾就把整批
  合并着落盘**(`_publish_in_batch`),不是先写自己、再由日报稍后补回:先写自己的那一刻盘上只有刚收尾
  的那一轮,进程在中间退出,重启后只看到「同步已完成」,前几轮的抓取失败和「重试失败项」都没了 ——
  窗口多窄都不算修好。账本由 `_end_run` 喂,所以日报没亲眼看到收尾的那一轮也照样进账。
- **批次身份在 `start_pipeline` 里跟 `run_id` 一起设进 `_state`,不许事后标**(一轮完全可能比调用方的
  下一句还快)。**每条启动路径(含重试)都要显式写这一格**:`_state` 常驻进程,不写会把上一轮日报的
  批次身份漏给下一轮独立运行。
- **批次要关**:正常那一句之外 `finally` 里还有一次,半路抛出来时靠它。
- **不要再开「事后聚合」的公开出口。** 合并函数是 `kb/pipeline_merge.py` 的 `_merge_runs`(私有、那
  一层没有可变状态,唯一调用方 `pipeline_batch._publish_in_batch`);公开的 `publish_batch` 已收掉,别
  加回来。合并要么发生在子轮收尾的同一步里,要么不发生。
- **「最近一次运行」的权威在内存里,磁盘只是重启后的后路。** 写成不成功答不了「活进程里最新是哪一轮」;
  拿磁盘回答「有没有更新的一轮收尾」会让一批更早的结果被判成有资格当最新,把人家刚失败的 index 改写成
  成功、「重试失败项」跟着消失。
  - `last_result()` 是权威(内存优先;面板 `status` 的 `last_run` 和 `retry_failed_plan` 都走它);
    `load_last_run()` 是磁盘原样,只在重启恢复那条路上直接用。口径在 `pipeline_state.last_result` /
    `_latest_locked`,整套判据见 `pipeline-history.md`。
  - 批次那一档的权威是**整批的汇总**(`_aggregate`),`_latest_locked()` 优先取它;它是某一个状态文件
    的汇总(`_aggregate_file`),状态文件换了位置(`_state_file()`)时一律作废。
  - **每一次收尾都要重设这份内存权威,一条分支都不许跳过**(口径收在 `_save_own`)。否则新一批头一轮
    收尾之后权威位上还挂着上一批的汇总,面板显示上一批的结论、重试去抓上一批的来源,而磁盘是对的。
  - **整批那份是权威,与写成不成功无关**:`_remember_aggregate` 在写失败那条路上照样调(记的是带
    `persist_issue` 的那份汇总)。
- **资格冲突和 I/O 故障分开判,不许混成一种异常。**
  - `_publish_right` 只回答「我有没有资格当最新」,不合并、不写磁盘。刚重启的进程手里没有权威身份,
    只能读磁盘判资格,**读不出来就失败关闭**(`PublishRefused`);**反过来:文件压根不存在是合法的
    头一轮,照旧发布**。
  - **没资格**(期间有更新的独立运行收尾)那一档退回只写自己那一份,不许把前几轮合进去盖掉人家;原因
    记在批次上由 `close_batch()` 交给日报如实说。被拒那句文案**只说已经发生的事**(`_taken_over`),
    不许承诺「同步中心显示的是那一轮」。
  - **写不进去时不许退回去写当前子轮那一份。** 入库那一轮的 crawl 是「未选择」,写它等于把前面的抓取
    失败在内存和磁盘上一起抹掉;盘上那份是这一批上一轮的汇总,**原样留着就是最好的后路**。
  - **发布成功就解除之前那句警告**(`_batch_issue` 清空):原因留在运行日志里,「当前仍未保存」不能
    挂着不放。
- **保存那一层不吞异常**:两份落盘由 `_end_run` 统一诊断(`persist_error()`,任一份失败就留着开工
  标记)。批次这一侧先把原因记进批次账本、整批那份照旧当权威,然后原样抛出去。落盘失败**不许一声
  不吭**:写进这一轮自己的日志(「没能写进磁盘」)。
- **保存事件(写失败 / 恢复)记在同一本批次账上**(`_remember_batch_note`,普通保存和汇总保存两个写
  出口都调它)。后面几轮的合并是从子轮账本重新拼日志的,只进当轮 payload 的话首轮那次保存失败在后一轮
  写成功之后就没了。
- **两份可恢复副本必须是同一个业务结果的两个投影。** 状态文件写整批汇总的那几轮,历史里也必须是整批
  那一份(`_run_record` 取 `_batch_aggregate()`),并且**顶掉这一批前几轮各自留下的行**(一个业务结果
  只占一条历史)。待删的身份由发布那一刻交代(`_remember_aggregate` 的 `covers`,取
  `_batch_round_ids()`),历史那边只认它(理由见 `pipeline-history.md`)。汇总继承最后那个子轮的身份
  (`run_id` / `run_seq` / `seq_gen`);两份不同源的话重启后会在同一身份下挑中只含 index/extract 成功
  的子轮记录,那一批的抓取失败和重试计划从主视图消失。**反过来钉一边**:退回只写自己那一份的那几档
  (没资格发布、批次外那一轮落盘失败)一行都不顶,前几轮各自那条历史是它们唯一的副本。
- **日报交卷之后这一批还有一轮在跑时,批次不当场关。** `close_batch` 只记下「关了」(`_batch_closing`),
  由那一轮收尾时把整批连同日报的结论合并着发布一次、再关(走整批合并那一份,不走 `_save_own`、不问
  发布资格);类型计划也归它收(`pipeline.batch_live`)。当场关的话那一轮收尾时找不到自己的批次,按
  普通同步落盘,日报的结论、「日报」这个身份和类型计划一起丢。
- **推迟关的那一刻先把交卷时的样子写进历史**(`_archive_provisional`),否则中间重启同步历史里连这
  一次日报都没有。它和最终那一份同一个身份(沿用最后那一轮的 run id),收尾时原位顶掉。**只写历史、
  不写状态文件**(没跑完的记录不许当「最近一次运行」);没落定的步骤记 `stopped`、结果账里没落定的
  格子不带、不带完成序号。
- **还在等收尾的那一批不许被下一批占位。** 批次账本只有一个位子;开新批时把它按身份挪到 `_parked`,
  那一轮收尾时取出来、用它自己那本账发布,当前那一批原样换回来。
- **落盘降级要有结构化的一格**(`persist_issue`,见 `_with_persist_issue`;面板 `pipe_view.js` 的
  `pipe-persist-issue`)。只写日志的话面板上仍是一句干净的「已完成」。**写成功的那一轮不许带这一格。**
- **失败明细截断了就把真实总数留下**(`_cap_failures` 的 `failures_total`,三处上限共用:`_stage`、
  `_merge_segments`、`_merge_stage`),面板念真实总数并说明「仅列前 N 条」。上限是刻意的(状态体不能
  膨胀);重试名单另存(`crawl_retry`),不从这个展示用的数组反推。
- **合并几轮的结果时一条都不许并掉**(`_merge_stage`)。标题不是身份(两条订阅可以同名),按
  (标题, 原因) 去重会少一行;detail 同理,所以**按来源挂名**(`_scope_name`)、不去重。**全库那一轮
  不挂来源名。**
- **既没抓取也没导出的那一轮,面板不许照着 `crawl_filter` 念来源名**:`start_pipeline` 一律往 filter
  里盖一个来源名(`active_collector` 的兜底)。判据是 `planned_stages` 里有没有 crawl / export
  (`pipe_view.js` 的 `libraryOnly`)。

回归 `tests/test_batch_results.py`、`tests/test_history_rows.py`、`tests/pipe_pending_probe.mjs`。

### 日报那一轮要在同步中心看得见

- **这一批要署自己的名**(`open_batch('daily')` → `_merge_runs` 的 `kind` → `run_kind`,面板据此写
  「日报」)。`run_kind` 写死成 `"sync"` 时调度器起的日报轮和手点的同步在历史清单里一模一样,而那张
  清单是排查「今天到底发生了什么」的唯一入口。
- **身份只在 `open_batch` 里设、`close_batch` 里清,两道都要**,否则下一批继承上一批的身份,清单上
  出现一行用户从没起过的「日报」。两道互为冗余,各要一条定点用例。
- **出报成没成要进批次账本**(`pipeline_batch.batch_note`),**成功和失败都记**,不是只进某一轮的日志
  (合并会从子轮账本重新拼日志,下一轮发布之后那行字就没了)。
- **`batch_note` 永不抛,没有批次时返回 False。** 它在 `_run` 的 `finally` 里,抛出去会把库整理段和
  `_release_round` 一起打断,日报从此起不来。「这一轮属不属于当前这一批」的判据只有
  `_remember_batch_note` 那一份,不在 `batch_note` 里再判一遍。
- **记完这行字要把两份副本刷到同一版**(`_publish_merged(archive=True)` → `_archive_merged`),只重写
  状态文件的话那行字重启之后才看得见。**顺序只有一个方向:先 `_remember_aggregate`、后刷历史**(历史
  取的是权威位上的汇总)。**「没资格发布」那一档不走这里**(历史是倒序的,补写等于插到最前面顶掉真正
  最新那一轮)。刷历史失败不许抛,记一笔 `persist_issue` 带给面板。

回归 `tests/test_daily_visible.py`。

### 结果存储层的拆分与落盘

- **结果存储层的依赖一路单向**:`kb/pipeline_state.py`(一轮运行的状态与收尾)、`pipeline_batch.py`
  (批次账本与发布)、`pipeline_segments.py`(分段汇报与各来源的失败名单)、`pipeline_merge.py`(纯
  合并);方向是 `pipeline_batch` → `pipeline_merge` → `pipeline_state`、`pipeline_segments` →
  `pipeline_state`,**反过来用的几处一律在函数里延迟 import**(`_end_run`、`_run_record`、
  `_save_history`、`_latest_locked`、`_stage`)。
  - **这几个模块的公开名字从定义它的模块取,不在 `pipeline_state` 再导出**(再导出把模块级互相 import
    引回来,炸不炸取决于谁先被 import)。`kb/pipeline.py` 照旧是门面(`open_batch` / `close_batch` /
    `PublishRefused`)。
  - **拆法不许动临界区**:收尾、批次发布、权威指针更新仍在 `_end_run` 那一把 `pipeline_state._lock` 里。
  - 测试里那几格进程全局**按模块分别还原**(`tests/pipeline_round_fixture.py` 的 `_PROCESS_GLOBALS`):
    `setattr` 落到另一个模块只会挂一个没人读的同名属性。
- **落盘一律原子替换,两个写出口走同一个函数**(`_write_state` → `pipeline_persist._write_atomic`,
  最终收在 `kb.config.write_config_file` 上)。写出口有两个(普通收尾 `_save_last_run`、批次汇总
  `_publish_in_batch`),只改一个等于没改;就地改写写到一半断掉,半截 JSON 和被截掉的旧结果一起丢。
  回归的注入点钉在 `Path.write_bytes`(原子替换写的是临时文件)。

### 定时配置的读与写(`kb.config`)

- **「没有这个文件」和「读不出来」是两件事**(`kb.config.read_config_file`;定时的加载函数
  `daily_run._raw_settings` 过它)。吃成空 dict 再派生 `enabled=False` 的话,界面断言「不会自动同步」
  而定时其实开着。读不出来包括:权限、介质、JSON 坏了、顶层不是对象、**空文件**(0 字节只可能是写坏的
  残骸)、**解码错**(`UnicodeDecodeError` 是 `ValueError` 不是 `OSError`);派生字段里的乱值统一走
  `derive_config`。**反过来:文件压根不在照旧是干净的「未启用」。**
  - **API 读不出来就 503 + 原因**(`daily_api._unreadable`),不许回 200 带缺省值;回包里不带 `enabled`。
  - **定时线程读不出来就跳过这一跳并留原因**(`daily_run.tick` → `announce_config_issue`,只在状态变化
    时说一句)。按「没开」处理是把故障说成用户关了开关,跳过不留原因同样是静默故障。
  - **读不出来就一个字都不写**(`daily_run._write_settings` 直接返回,保存接口回 503)。拿缺省值当底
    合并写回去是把用户的开关、时刻、范围静默换掉,不可恢复;代价只是这一跳的 `last_fired` / `next_run`
    没记上。
- **合法 JSON 不等于一份可执行的定时。** 字段口径在 `kb.config` 的 `config_flag` / `config_clock` /
  `config_day` / `config_stamp` / `config_names` / `config_text`:**缺键或空串 = 用缺省值**(老配置少
  一格照旧能用),**有字段但不合格 = 读不懂**,抛 `ScheduleUnreadable` 走「不知道」那条路。否则是界面
  说一套、实际跑另一套(字符串 `"false"` 为真、`"time": 7` 比大小当场抛)。三条细则:**日期要日历上
  真的存在**(`2026-99-99` 让「下一次」永远不到期);**不许用 `d.get(k) or default`**(把 `0` / `[]` /
  `false` 当成没填);**名单先验类型**(`"channels": "rss"` 会被逐字符当通道名,范围静默回落到默认)。
- **一次保存失败不得改变上一份有效快照**(`kb.config.write_config_file`:同目录临时文件 +
  `os.replace`,失败把临时文件带走)。写口都走它:`daily_run.save_settings`、`daily_run._write_settings`、
  `pipeline_state._write_state`。
  - **用户点的保存照旧要失败得出来**(POST 503 + 原因,界面靠它显示「未保存」并保留草稿);**定时自己
    的回写失败不往上抛**,只留原因(抛出去会把这一跳算成「出错没起跑」)。
  - **临时名每次都要新的**:写死 `<name>.tmp` 时定时线程回写和用户保存会写同一个临时文件,盘上落两段
    JSON 的拼接。
  - **权限只许跟着 umask 走**:用 `os.open(..., 0o666)` 让 umask 去削,**不许 `mkstemp` 之后补
    `chmod`**(绕过 umask,umask 077 的机器上文件变成任何账号可读)。判据是各档 umask 下各自算出来的
    值,不是一个写死的数字。
  - **撞上的临时文件不是我们的,一个字都不许动**(`O_EXCL` 的 `FileExistsError` 不许走进清理那一手,
    否则删掉另一个进程正在写的文件)。撞名换个名字重来,**重试有尽头**(`_TMP_TRIES` 次)。清理自己再
    失败也不许顶掉原来那个异常。
  - **先 `json.dumps` 成字符串,再碰磁盘**:`json.dump` 遇到转不动的值(`TypeError` / `ValueError`)
    时文件已经建好还写了半截,清理接不住。

回归 `tests/test_schedule_unreadable.py`。

### 调度账本:同日不重复跑、退避与次数

- **不许用「回写没成功」去证明一件没发生的事。** 定时是先起跑、再回写;只认盘上那几格的话,回写失败
  之后同一个失败被反复当成「第一次」:同一天再自动跑一整轮、`MAX_RETRIES` 永远到不了、退避
  (`RETRY_AFTER`)整个丢掉 —— 失败的日报每 30 秒重起一轮,每轮各花一次模型钱。
- **四格记在调度账本里**(`kb.sched_ledger.Ledger`):起过没有(attempt / 下一次最早时刻)、补了几次、
  今天到此为止没有;盘上那份配置只是它的持久化副本。**账本先推进,再去写盘;起跑受理和账本推进在同
  一把锁里**,写盘失败只丢持久化,不许放宽预算。到期时刻和补跑次数取「盘上和账本里更晚/更大的那一个」。
  这套实现别内联回 `daily_run`(它的判据跟调用方无关)。
- **只记「到此为止」,不记「今天起过」**:起过 ≠ 出报,一次模型 502 之后同一天还要补几次;补满
  `MAX_RETRIES + 1` 轮之后今天才到此为止,第二天照常跑。
- **账本跟着配置文件走,也跟着日期走。** `SETTINGS_FILE` 指向别处时整本作废(口径同
  `pipeline_state._aggregate_file`),否则另一个库的「今天跑完了」把这个库今天那一轮吃掉;换天清零,
  否则昨天补满的次数把今天永久按住。跨零点收尾的那一轮**只许往后挪账本**。
- **重启之后账本空了,这时产物比标记硬**:再问一句「今天这份日报在不在」(`_report_done`;查不出来就
  说不知道、照常跑并留一句)。到期判据这时只有盘上那份,过了点才起来的那一轮照旧补上、只补一次。
- **改定时状态的那几格:判断、推账本、算参数、写盘必须是同一个临界区**(`tick` 的受理与记账、
  `_mark_attempt` 自己各是一个临界区;`daily_run._write_settings` 另有一道持锁守卫,不在锁里就拒)。只在
  写那一下上锁的话,起跑那一步拿更旧的参数盖掉收尾写下的「明天 07:30」,第二天 00:05 那一跳就判到期。
  原子替换保证不了两次更新的先后。
- **一轮的终态没提交之前,不许对调度器发布「可以受理下一轮」**(`daily_run._release_round`,**唯一
  一处**把 `running` 放回 False 的地方,排在 `_finish_schedule` 之后)。先发布空闲再收尾的话,调度线程
  挤进中间:没有新内容那一支当天又自动跑一轮,临时失败那一支拿旧退避提前重试。给消费方加锁救不了它。
- **退避是「受理过一轮」的记账,不是「试过一下」的。** 起跑前那次读设置可能一时读不出、`start` 自己
  也会拒;**受理了才记 attempt**,否则一次瞬时失败把今天的日报推迟半小时。反过来记 attempt 要让已经
  「到此为止」的那一轮说话(`done` 守卫),不然「明天那一格」被盖成今天 + 30 分钟。账本里 attempt
  「只许往后推」那一道是产品路径到不了的冗余,理由记在 `kb/sched_ledger.py` 的 docstring 里。

回归 `tests/test_schedule_ledger.py`、`tests/test_schedule_unreadable.py`。

### 前端:共享定时配置与日报表单

- **订阅页那行「什么时候自动同步」要问遍所有还在生效的定时。** `sourceScheduleHits()` 照旧返回一个
  **列表**、`schedules.js` 照旧**按条记**,再加一条定时只在这里多加一问。
- **三态,不是两态:读不到 = 不知道,不知道不等于「没开」。** 只有每一条都读到、都没带上它,才念那几句
  确定的原因(未启用 / 没开「生成前先同步」/ 不在同步范围里);已知有一条带上它就照常说出来。
- **配置只有一份,待在 `kb/static/js/schedules.js`;派生展示不许自己缓存。** 自己缓存的那一版在别处
  保存之后不失效,同一页上一处写「每天 07:30」一处写「目前不会自动同步」,只有整页刷新才对得上。
  - **解包只在这一层做一次**:`/api/daily/settings` 的 GET 外面套一层 `{settings, channels,
    default_channels}`(外层 `channels` 是可选来源目录,不是待同步名单),POST 回的是扁的。
  - **谁保存成功都把新配置交到这一层**(`schedulesSaved(which, settings)`),由它通知全部派生展示
    (`watchSchedules`);今天的保存出口只有 `daily_sched.js` 的 `saveDailySettings`。**一个派生展示
    抛了不许带走别的。**
  - **代次按条算**(`schedSeq = {daily}`),每条只有一个代次、保存和读取都推它(不另数保存次数):在途
    的旧回包不许把刚保存的配置倒退回去,一条的保存也不许连带作废另一条的在途回包。
  - **读取走另一道门 `schedulesRead(...keys)`,代次占在发请求之前**;两条读取路径(`loadSchedules`、
    `loadDailySettings`)都过它。拿读到的那一份直接调 `schedulesSaved` 等于让旧回包冒充「比任何在途
    读取都新」。
  - **资格要在动任何一格之前问,而且画的是这一层确认的那一份**:`accept` 回的是**当前已确认的事实**,
    调用方一律照它画,不照自己那趟回包画(中间可以有一次别处的成功保存)。回 null = 当前不知道,
    调用方走自己的读取失败那条路(保留上次的值 + 重读按钮),不许拿旧值冒充。
  - **读失败也过同一道门**(`accept({pipe: null})`):被顶掉的那趟失败不许把别处的好值盖成「不知道」。
    **一趟读取只结账一次**(`settled`)。
  - **用户正在编辑的草稿不进代次**,各消费方的 dirty/saving 标志要跟 `accept` 一起判
    (`loadDailySettings` 的 `|| dailyDirty || dailySaving`)。
  - **共享层是页内的**,另一份页面保存了这边收不到通知:来源页那句说明挂一条「回到这一页就重读」
    (`source_forms.js` 的 `visibilitychange`);常规来源轮询(15 秒一次)不带这一读。
- **一张表单的「就绪」要把全部依赖算进去**(`schedules.js` 的 `scheduleSettle`):定时表单还要一份可
  勾选的来源目录。终态只有四个:`saving`、`draft`(草稿优先)、`ready`(配置和依赖都齐才允许进
  「已加载」)、`unknown`(`missing` 非空时是「定时读到了、某份依赖没读到」,说清缺哪一份)。**「一个
  都没勾」和「一个都没有可勾的」是两件事**,后者该说重读。
- **目录和配置是两趟请求,各自的失败各自说**:目录失败只当「依赖没齐」,不许拿它给配置结账、把一份
  好的定时事实抹成「不知道」。
- **一次读取必须有终态**(`daily_sched.js` 的 `settleDaily`)。读取一开始就进了加载态,所以成功、失败、
  被更晚的读取顶掉哪条分支都得收尾,终态三种:采用当前已确认的事实、说读不到并放出重读、保留草稿
  (dirty/saving 一个字都不许覆盖)。页头那句话和抽屉里那颗退出按钮挂在这个函数的 `finally` 上(口径见
  `daily.md` 的「两扇抽屉」一节)。「共享事实没有倒退」证明不了「界面已经消费完」。
  - **干净表单要跟着晚到的共享事实完成**(`watchSchedules` 订阅者),只认**非 null**(null 分不出
    「从没读过」和「读了没读到」)。
  - **保存期间把整片字段一起禁掉**:只禁保存按钮时,这期间的修改既没保存也存不了,面板却写「已保存」。
  - **在途计数不是一道闸**:面板重开就该再读一次,在途那趟由代次作废。

回归 `tests/test_source_schedule_note.py`、`tests/daily_schedule_checks.mjs`、
`tests/daily_drawer_checks.mjs`、`tests/daily_probe.mjs`。

### 退役的数据留在原处

- `feed_settings` 里的 `enabled` / `interval_minutes` / `next_run` **三个键不删**:`get_settings` 照旧补
  默认值,`PUT /{kind}/settings` 照旧接受并原样存(老页面和脚本还会发,拒掉是保存失败,照收不存是静默丢
  字段),只是没有任何地方读它们。
- `registry._SETTINGS_FIXUPS` 那条 `interval_minutes` 迁移留着(`_upgrade_settings` 这套框架别的键可能
  要用)。
- `data/pipeline_schedule.json` 留在盘上,纯存量、无人读写。**别顺手删文件**:里面记着用户当初设的
  时刻和范围,删配置不可恢复。

### 测试

- **批次发布的回归一律穿过真的 `_end_run`**,不许直接调私有合并函数(那样没资格、写不进去两条退路
  压根走不到);判据落在当前读取、重试计划、装成另一个进程只读磁盘三处。摆盘打桩只打到
  `start_pipeline` 这一层,收尾和落盘都是真的。
- **走真收尾的用例必须把整组落盘出口圈进自己的临时根目录**
  (`pipeline_round_fixture.isolate_pipeline_state`),只 mock 当时唯一那个写函数等于押「以后不会再加写
  出口」。回归 `tests/test_pipeline_isolation.py`。
- **共享层的节点测试把 `schedules.js` 整份原样注进去、喂接口的真实返回包**(解包必须由产品代码做);
  面板「先问资格再画 / 照确认的那一份画」的接线只有浏览器那组红得出来,摆局要让两趟读到的值真的不一样。
- 发布边界那组(真实 `start` → 工作线程 → `tick`)收尾那边**不等它跑完**,只给有界窗口,否则修好之后
  验证脚本自己死锁。
- `tests/test_subs_layout.py` 的沙箱服务走 `tests.headless.fixture_server`:临时库由起它的这一侧拥有
  (见 `probe-shell.md`)。
