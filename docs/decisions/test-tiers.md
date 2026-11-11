# 本地回归的分层门禁

管 `./kb.sh test`、`tests/tiers.py`(分层与覆盖账)、`tests/tier_split.py`(full 的两路并行)、
`tests/tier_selftest.py`(设施自测的跳过)和 `tests/headless.py` 的浏览器闸门。

## 硬约束

### 三层的分工

| 层 | 跑什么 | 什么时候跑 |
|---|---|---|
| `fast`(缺省) | discover 全部,浏览器回归在共享闸门处显式拦下(同文件纯逻辑用例照常跑);有标记用例真跑了按失败算 | 每次提交前 |
| `probes` | 只跑引用 `tests.headless` 的文件;浏览器用例没验全按失败算,纯逻辑邻居的通过不作数 | 改了前端产物(`kb/static/`、`kb/web/pages.py` 这类)之后 |
| `full` | 等同 README 那条 discover,一条不拦(缺工具自然 skip,覆盖数如实打印);按 `kb_browser` 切成逻辑/浏览器两路并行,设施自测指纹没变就跳 | 验收时 ash 闸门自动跑;动了测试基建/共享夹具的那一轮当轮手动跑 |

- **不砍测试,只把「每次提交都要等的」和「异步兜底的」分开** —— 规模不是问题,重尾才是(最慢 30 条占总耗时
  71%,真实浏览器用例占了大头)。fast 约 175 秒,probes 约 10 分钟,full 约 12 分钟。

### 全量与两路并行

- **全量不能删,只能挪。** 测试同进程共用 `KB_DATA_DIR`,打桩范围没盖住后台线程/子进程时会带红**别的文件**的
  用例,而且**只在同跑时红、单跑那个文件永远绿**;分层、选测,任何只跑子集的方案都看不见它。所以 `full` 层必须
  留着,**进 main 之前必须跑过一次,由 ash 的验收闸门自动执行**(点验收时在任务工作区跑 `./kb.sh test full`,
  红了不合并;main 先动过时验收会先要求把 main 合进任务分支,闸门跑的就是合并后的树 —— 钉在验收这条边界上,
  就不用猜哪一轮审查是最后一轮)。中间审查轮次跑 fast(改了前端加 probes)即可。
- **例外:动了测试基建或共享夹具(`tests/__init__`、`tests/tiers.py`、`tests/tier_split.py`、`tests/headless.py`、
  `kb_sh_fixture` 这类)的那一轮,当轮就手动跑 full** —— 同跑污染只有全量看得见,别留给验收那一下才发现。
- **探针只有本机这一道防线。** CI 在 push/PR 上也全量跑,但 runner 上没有 chrome-headless-shell,浏览器回归在
  那边自然 skip:`probes` / `full` 不跑,它们就没人跑。
- **full 是两路并行,切法只有一种:按 `kb_browser` 标记**(`tests/tier_split.py`,切分在 `tiers.build_suite`)。
  逻辑那一路吃 CPU、浏览器那一路大半时间在等真浏览器,串着跑是把两段时间白白相加。**两路不重不漏,合起来
  就是整套**;同一路之内的同跑污染照旧看得见,**两路之间的看不见了 —— 这是仓库主人拍板的取舍**。
- **不许再往下切成更多路、也不许按文件随手分片**:多一路就多一道看不见的边界,而且机器一忙浏览器探针的时间
  预算就开始随机红。
- **两路各用自己的数据目录**(`$KB_DATA_DIR/<路名>`),输出各落一份、跑完整段打出;任一路红、或者没交回账本
  (被信号打断),整轮按红。导入失败落逻辑那一路。
- **收尾归父进程**(SIGTERM/SIGINT 先收两路再退);父进程被 SIGKILL 时每一路靠 `watch_parent` 自己退 —— 盯的是
  一根只有父进程握着写端的管道(EOF 即父进程没了)。**不许改回定时轮询**:轮询线程睡的是全局 `time.sleep`,
  打桩它记节拍的用例(`test_youtube_pacing`)会被灌进上百万拍、当场红。
- **测试设施自测那一组可以跳,判据只有「设施指纹 + 保质期」**(`tests/tier_selftest.py`)。名单里的文件**不许
  import `kb`**(结构守卫)—— 产品改动能改变结论的文件留在名单里,「指纹没变就不跑」当场失效。指纹现算:名单
  文件 + 它们按名字引用到的 `tests/` 下支撑文件(传递闭包,不顺着别的 `test_*.py` 走)+ python / node / 无头壳
  身份。对得上且在 **7 天保质期**内才跳;没证、证坏、指纹变、过期、未来时间戳一律照跑。
- **只有 full 落证**(两路合起来恰好覆盖整套,自测一条没绿或这轮跳过都不落),fast / probes 只读证。保质期兜的
  是指纹圈不到的两样:产品代码里的服务生命周期(信号处理之类)和机器环境。`KB_SELFTEST=always` 强制照跑。

### 浏览器闸门与覆盖账

- **会起真实浏览器的测试类,一律挂 `tests/headless.py` 的共享闸门**(`browser_gate`,或它的两个包装:.mjs 探针
  用 `requires_headless`、Python 直驱 CDP 只要壳的用 `requires_shell`),**不许在测试文件里自己写 `skipUnless`
  按工具可用性做门** —— 自己写的那份不认快速层开关,fast 层照样起浏览器;也不带 `kb_browser` 标记,probes 层
  统计不到它。工具要求按组自定(node+壳 / 只要壳 / 原生 Chrome),闸门不强加统一依赖;缺工具时也要带
  `kb_browser` 标记。结构守卫走 AST 的 skipUnless/skipIf 条件源码(docstring 和注释不进射程)。
- **所选层对快速层开关的态度必须显式**:fast 设 `KB_SKIP_BROWSER_TESTS`,probes / full **清掉继承值**
  (`_apply_tier_env`),都在 discover 之前(闸门是类装饰器,import 那一刻就定了)。不清的话,外头 export 过一次的
  壳里,工具齐备、显式全量照样把浏览器回归整层拦掉,而且一切显示正常。空白串算没设。
- **纯逻辑邻居的通过不许充当浏览器覆盖。** 覆盖账按 `kb_browser` 标记记(账要在 run 之前收 —— unittest 跑完会
  释放 suite 条目):probes 层浏览器用例**没验全就按失败退出**(否则缺壳时浏览器用例全 skip、几百条邻居通过,
  命令照样报成功);fast 层有标记用例真跑了同样失败(闸门失效的运行时信号);full 沿用 README/CI 那条 discover
  的「缺工具自然 skip」政策,但覆盖数要如实打印。
- **覆盖账只认 `TierResult` 的正向执行事件,不许「计划减 skip」反推**(`browser_coverage`)。unittest 的跳过不总
  按方法 id 记账:`setUpClass` / `setUpModule` 抛 `SkipTest` 记的是 `setUpClass (模块.类)` 这种 holder、`subTest`
  里的 skip 记的是带参数的子例 id —— 反推会把一条都没开始的整组算成「全跑了」。「真跑」= 方法真的开始、整条
  没被 skip、子例一个都没 skip;汇总的执行条数同一口径,不许再用 `testsRun` 减 skipped 条数(会打出负数)。
- **probes 层浏览器集合为空(一条都没发现、或只有逻辑邻居)同样按失败** —— 名单或标记的口径坏了时恰好表现为
  0 条,不许借「0 < 0 为假」混成成功。
- **skip 理由要在默认输出里看得到**(按原因去重打印):安装提示写在装饰器里不算数,verbosity=1 只显示 `s`,缺了
  工具的人看不到装哪个、怎么装。
- **probes 的文件名单是现算的(「源码引用 `tests.headless`」,`_PROBE_RE`),不许改成手工维护的列表** —— 手工
  列表会静默过期:新探针文件没人登记,就落进 fast 层,快速层又慢回去。现算口径宁可多圈(docstring 里提一句也会
  被圈进来,多跑几条毫秒级用例无害),不可少圈;能圈全靠的是起浏览器的类必须挂共享闸门、必然 import
  `tests.headless`。

### 运行环境

- **`./kb.sh test` 一律把 `KB_DATA_DIR` 换成全新的临时目录,所有权在它自己的子 shell 里,正常结束、失败、被取消
  (INT/TERM)都要收掉**(先收测试进程再删目录,反过来删的是正在被写的目录)。不隔离的话,一条 `mock.patch`
  作用域没盖住后台线程的用例会连到**真实**的 `$KB_DATA_DIR/kb.db`、把夹具文档写进去。这层隔离只护真实库,
  **不**消除同轮内测试之间的互相污染 —— 后者正是「全量不能删」的理由。
- **TZ 与离线口径跟 CI 一致**(`TZ=Asia/Shanghai`、`HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`),理由同
  `.github/workflows/ci.yml` 里那两段注释。

### 耗时账

- **每一层跑完都打「最慢的 15 个文件 / 15 条用例」及其占比**(`tests/tiers.py` 的 `timing_lines`),验收闸门的
  日志里就有,不用为了找重尾另跑一轮;空跑不打。
- **文件那一栏含类级/模块级夹具**(起沙箱服务、起浏览器多半在 setUpClass 里,只按单条用例记恰好看不见最贵的
  那一截);接力记账,各文件合起来就是整轮。代价是上一个文件的类级收尾落在下一个文件头上,通常不到一秒。

回归 `tests/test_tiers.py`、`tests/test_tier_split.py`、`tests/test_tier_selftest.py`、`tests/test_tier_timing.py`。

### 已删的浏览器回归

浏览器那一路是验收墙钟的瓶颈。下面这几份真页面探针由仓库主人判定没有继续存在的必要而删掉(验收少跑约 230
秒),**别加回来**。删的只是页面那一侧,同一块的纯逻辑回归一条没动。

- `test_chat_height` + `chat_height_probe.mjs`(问答面板各档视口 × 首次配置横幅在/不在,输入区都在首屏内):
  没有留存。
- `test_stage_presets_probe` + `stage_*_probe.mjs`、`serve_stage_presets.py`、`stage_race_gates.py`(模型组切换/
  改名/保存恢复,旧读取与迟到的保存不覆盖新面板):没有留存。
- `test_daily_material_browser` + 六份 `daily_material_*` / `snip_scroll` 探针(日报素材清单的快照计数、长收藏
  回跳的几何、旧锚点兼容、歧义素材):留下 `test_daily_material*.py` 的纯逻辑那几份;`serve_daily_materials.py`
  仍被别的探针用。
- `test_x_channels.BrowserTests` + `x_channel_{probe,kit,mock,race}.mjs`(X 取法面板:三条通道互斥显示、保存发三个
  字段、两颗按钮各打各的端点、异步回包归属):留下 `test_x_channels.py` 其余用例(`ChannelBase` 被四十来份测试
  共用)。
- `test_cdp_attach` 里的 `test_probe_goes_through_the_same_path`(真去开 x.com,等满 `ACCOUNT_SECONDS` 才判「没
  登录」,一条 53 秒,还依赖外网):留下同类另两条真浏览器用例和其余纯逻辑用例。
