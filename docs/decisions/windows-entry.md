# Windows 操作入口

管 `kb.ps1` / `kb.cmd`、`scripts/win_*.ps1`(`win_uv` / `win_py` / `win_args` / `win_proc` / `win_web` /
`win_env` / `win_stale`)、`win_daemon.py`、`collector/setup.ps1`,以及让 `kb-web` 在 Windows 上 import
得起来的 `kb/filelock.py`。

## 硬约束

### 定位与文件本身

- **`kb.ps1` 是 `kb.sh` 的对等物:同一组命令、同一套安全语义**,不是简化版,也不是容器驱动壳。`kb.sh`
  里那些判据(端口写进 pidfile 名字、严格核验实例归属、不跨端口杀、不碰别人占着的端口、三态管道闸门、
  起服务一律 `--offline`、副作用前先校验参数、worktree 闸门、提示而不代劳)在这边逐条对应,两边命令面
  一一对应。
- **每一份 `.ps1` 必须带 UTF-8 BOM。** PowerShell 5.1 读没有 BOM 的文件按系统 ANSI 代码页解码,中文提示
  全成乱码,**而脚本照常执行**;编辑器重存一次就可能丢,`git diff` 里看不见。
- **反过来:`kb.cmd` 不许有 BOM、不许有非 ASCII。** cmd.exe 按活动代码页逐行解析,BOM 会被当成命令。它
  只负责把参数转给 `kb.ps1`。
- **双引号串(含 here-string)里不许出现 markdown 那种反引号。** 反引号是转义符:`` `a `` 被读成 BEL,打
  出来少一个字母外加一声响,解析期没有警告。here-string 里只许 `` `$ `` 和 `` `` ``;单行串里 `` `n `` /
  `` `t `` 放行,`` `a `` / `` `b `` / `` `v `` / `` `f `` 一律算误生效。
- **700 行上限照旧。** `kb.ps1` 拆出七份 dot-source 的文件;分界线:`win_proc.ps1` 管「进程和端口通用
  怎么问、怎么停」(一条业务都不认识),`win_web.ps1` 管「我们这个服务什么时候不许起、停之前先问谁」。
  **新拆一份要同时登记进 `tests/test_win_entry.py` 的 `PS_FILES`**,漏了它的 BOM 和转义没人看着。

### PowerShell 的坑

- **`Set-StrictMode -Version Latest` 和 `$ErrorActionPreference = 'Stop'` 两条都要。** 默认 `Continue`
  下 cmdlet 报错打一行红然后接着走,读不出来的状态被当成「确定没有」(实测:端口没问出来,照常输出
  「kb-web 未运行」)。预期之内的失败就地显式放行(`-ErrorAction SilentlyContinue` 或 try/catch)。**原
  生命令的非零退出不触发它**,`$LASTEXITCODE` 的判断照旧必须写。
- **变量名大小写不敏感:局部名不许只靠大小写跟参数区分**(`$port` 就是参数 `[int]$Port`),自动变量
  (`$pid`、`$args`、`$error`)同理。有类型时当场抛而退出码还是 0(`stop` 没停成,外面看着像成功);
  类型碰巧一样时悄悄把参数覆盖掉。判据是**大小写不同**而不是重名。
- **跑原生程序一律走 `Invoke-Native` / `Invoke-NativeLive`,脚本里不许出现 `& $exe … 2>&1` 或
  `2>$null`**(`Invoke-Native` 自己的函数体是唯一豁免)。`Stop` 下原生程序**往 stderr 写字**(不论怎么
  重定向)会被包成终止性的 `NativeCommandError`,而 uv 的进度、unittest 的全部输出都在 stderr 上;完全不
  重定向又会把它们漏到终端。
  - 要攥着输出判断的用 `Invoke-Native`(返回 `@{Code;Text}`),人要看过程的用 `Invoke-NativeLive`
    (`.\kb.ps1 test` 靠它)。**两者只在自己函数作用域内把 `$ErrorActionPreference` 降回 `Continue`**,
    不许外泄。
  - **找不到可执行文件照旧抛**(`CommandNotFoundException`),那是真配置错,不翻译成「退出码非 0」。
  - **从 stdout 解析一个值的调用方必须加 `-StdoutOnly`**(curl 的 `%{http_code}`、git 路径、采集器那行
    JSON),否则一句 stderr 混进来静默污染判据;探测「它说了什么」的(Store 占位 python 把话写在 stderr)
    **不许**加。
- **装依赖那一步失败时必须把 uv 的原话打出来。** 只说「依赖装不上」的话,没网 / 代理没设 / `.venv` 是
  空壳都看不到;代理变量叫什么不由入口去猜。**`.venv` 好不好的判据是 `.venv\Scripts\python.exe` 在不
  在**(`Invoke-ProjectPython`),不是目录在不在 —— 中途被砍会留下空壳目录,让之后每次重试因一个派生
  的理由继续失败;清理办法写在 Die 的提示里。
- **函数返回数组要 `@()` 包一层再取 `.Count`**(空数组被拆成 `$null`,StrictMode 下当场报错)。
- **JSON 的字段一律走 `Get-Prop`**,不许直接 `$d.stages` / `$x.detail`:字段缺席是正常的,StrictMode 下
  却抛 `PropertyNotFoundStrict`,把整条 `status` 带掉。
- **`-Command <脚本> <参数…>` 不传参数**,它把后面的 token 拼成一条命令求值(第一个路径会被当命令真的
  执行)。要传参就落成临时 `.ps1` 用 `-File` 跑。
- **不许给原生程序传空串参数**(`''` 被整个丢掉)。探测环境写 `python -c pass`,不写 `-c ""` —— 否则那
  一步永远失败,每次起服务都当成「环境要补」去联网装一次。
- **传给原生程序的参数里双引号会被吞掉**:内联 python 片段一律不许出现双引号(字符串用单引号,换行用
  `chr(10)`),否则那一步一声不响地没做成。
- **`$LASTEXITCODE` 在还没成功跑过原生程序、或解释器压根起不来时是未定义的**,StrictMode 下读它会抛。
  要判退出码的地方**先摆成 `$null`**,再按「有没有被设上」判。(`Invoke-Native` 里那一处也在这条路上,
  尚未收进同一个助手。)
- **参数模式下 `f @(a,b) + $c` 不是一次调用**,必须写 `f (@(a,b) + $c)`:否则数组绑给第一个参数,`+`
  和 `$c` 成了另外两个位置参数(`grab` 曾因此一条链接都没传进去)。静态检查在 `tests/test_win_proc.py`。
- **原生程序的输出要先收下、再判退出码、最后才解析那一行**;先 `.Trim()` 的话真因已被「值是空的」顶掉。

### 编码

判据一句话:**不写 encoding 就跟着系统代码页走,而这个项目的事实来源全是 UTF-8。**

- **`PYTHONUTF8=1` 必须强制打开,覆盖而不是「没设才设」**(`win_env.ps1` 的 `ForcedEnv`;`Set-ForcedEnv`
  管当前进程及子进程、`Build-WebEnv` 管服务进程,两个消费方从同一份名单取)。不开的话 `open()` 用
  cp936 读写 UTF-8 的 markdown / `defaults.json` / 提取结果,**写回去把原文替换成乱码**,一路零报错。
- **要解析的原生程序输出不许直接接 stdout**(PowerShell 按 `[Console]::OutputEncoding`、默认 OEM 代码
  页解码,UTF-8 中文被拆错并连 JSON 的引号一起吃掉)。`Invoke-Api` 让 curl 落文件(`-o`)再
  `[IO.File]::ReadAllText($p, UTF8)`;发出去的 JSON 走 `--data-binary @file`(命令行参数用的是 ANSI 代码
  页)。解析失败的真后果:`Get-PipelineState` 落在「问不出来」,`stop` / `restart` 一律拒绝停。
- **机器输出要有明确的 UTF-8 边界**:`Invoke-Native` 捕获期间临时设 `Console.OutputEncoding=UTF-8` 并
  在 `finally` 恢复;解析 realpath、git common-dir、`uv python find`、采集器 JSON 的调用都走这一层,不直
  接捕获流式助手的 stdout;Python 机器输出显式 `-X utf8`。回归要在 CP936 下验中文根、外置数据、
  junction 目标和 JSON / git 路径,并确认用例结束后控制台编码仍是 936(不许靠悄悄改全局编码变绿)。
- **Python 捕获 PowerShell 输出时,解码失败不抛异常,而是把那一股变成 `None`**(读管子的线程里抛的
  `UnicodeDecodeError` 被吞),调用方拿到 `rc=0` + `stdout=None`。三道一起上:被跑脚本**第一行**把
  `[Console]::OutputEncoding` 摆成 UTF-8;捕获侧显式 `encoding='utf-8', errors='replace'`;收口处断言
  两股都不是 `None`(`tests/test_win_proc.py` 的 `_PRELUDE` / `ps_run` / `ps_lines`)。

### 问系统:三态,不许塌成两态

- **确定没有 / 成功有结果 / 无法确定必须分开。** 只有完整错误标识
  `CmdletizationQuery_NotFound,Get-NetTCPConnection` **且**类别为 `ObjectNotFound` 才能转成端口空闲;命
  令不存在、别的 provider 的对象不存在、权限或 CIM 故障一律 unknown(只比宽泛类别或标识前缀都不够)。
- **start / status / stop 及管道闸门共同消费这一个三态适配层。** 未知时不起、不认作未运行、不停,实例
  记录也不删;`--force` 也绕不过端口查询失败和实例身份检查。
- **`curl` 一律带 `--noproxy *`**:这边多半挂着全局代理,本机回环被吃掉后 `Get-PipelineState` 永远
  「问不出来」—— stop 不敢停、sync 发不出去。

### 实例身份:Job Object,不是 PID、命令名或时间窗口

- **服务在第一次执行前就加入独占的命名 Job Object。** 隐藏的管理进程持有 Job 句柄;实例记录原子写入
  version、根 PID、`GetProcessTimes` 原始 100ns 创建标识、随机 Job 名和管理器 PID。**记录里的 PID 只用
  于诊断和向已核验的根发控制台事件,不是终止权限。**
- **认领只认该 Job 的成员**,监听端口的属主也必须属于登记的 Job。不按命令名向父 PID 追溯、不从文件
  mtime 推断创建身份、没有「端口残留裸 PID 强杀」的后路;别的实例或手动起的同名进程不接管。缺记录不认
  领;损坏记录明确拒绝并保留。
- **发 CTRL_BREAK 前用同一个稳定进程句柄核验精确创建标识和 Job 成员资格**:不设秒级容差、不混用精度
  不同的 CIM 时间,核验期间一直持有句柄,不在核验后重新凭 PID 打开目标。
- **旧版纯数字 PID 记录只用于诊断,不是实例身份,也不是损坏**;不能据此发事件或终止进程,不能靠改
  pidfile 时间或 `--force` 自动接管。
  - 读旧记录时用只有 SYNCHRONIZE 权限的句柄确认 PID 是否已退出,权限 / 查询失败不解释为退出。
  - start / stop / restart 通过专用 `migrate` 操作归档:读取时带原始字节的 SHA-256,在实例锁内只接受
    那份预期旧记录、再次确认旧 PID 已退出、重命名前重新查询端口三态;**仅端口明确空闲时**把原文件改名
    为同目录的 `.legacy-<随机标识>.bak`,不删除原始证据。旧 PID 存活、端口在监听或未知时保留记录并说
    明原因。
  - `migrate` 永远不进入 Job 停机分支;记录已变成新版、别的内容或消失时只返回 changed —— start 重新查
    询并复用已起的新版实例,stop 拒绝继续(旧快照不能升级成新实例的停机授权)。底层 helper 的 stop 只
    接受新版实例。**status 只读、不归档。**
  - 实例锁锁不住外部程序占端口:start 在迁移后再查一次当前实例、端口归属和就绪状态,有冲突不启动。
    迁移 / 归档失败转成简洁的非零错误,带具体原因、不打 PowerShell 堆栈。
  - UTF-8 BOM 和末尾换行不算损坏;非正 DWORD 整数及不合法 JSON 按损坏拒绝。
  - 给人的出路:先核对并关掉那个旧服务(原窗口正常关、任务管理器关进程树或重启系统),再
    `.\kb.cmd restart`,旧记录自动备份,无需手动删 `.run/web-<端口>.pid`;PID 已被复用给别的进程时仍
    保守拒绝。

### 就绪与停机

- **成员存活、端口归属、HTTP 可用是三件事。** `Get-ServiceState` 保留完整的 Job 成员集合、根是否还在
  及监听者归属;没有监听不能丢掉残留成员,成员非空也不等于 Web 可用。
- **只有端口全部监听者属于登记实例,且 `/api/health` 返回 200 和 `status=ok`,才报告启动成功或运行
  中**;健康检查后再确认一次端口归属,查询失败保留 unknown。首次启动、重复启动、等待结束和 status **全
  部消费同一个 `Get-WebState`**,不另设捷径。
- 根还活着但未就绪时等待,默认最多约 20 秒(单次 HTTP 另有超时);超时后再次 start **继续等原实例**,
  不重新初始化环境、不另起一份。根退出而只剩不提供服务的后代时明确报残留。两种失败都**保留实例记录
  和成员**,交给安全停止入口,不自动强杀。根已退出但后代仍提供归属正确、健康的服务时允许报告可用。
- **停机的终态是受管理的工作全部结束。** 宽限期间新生的后代也归同一个 Job(不开放 breakaway),不靠
  一次父子快照去追。顺序:向核过身份的根控制台送 CTRL_BREAK → 等整个 Job 空闲 → 超时用
  `TerminateJobObject` 终止全部成员并查询到成员数为零 → 最后才在同一实例锁内删记录。查询、终止或确认
  失败一律非零返回并保留线索,不许 `SilentlyContinue` 后宣称成功。
- **优雅停止只有两档**(`kb.sh` 是 SIGINT → SIGTERM → SIGKILL):CTRL_BREAK 之后就是不可捕获的强制终
  止,中间那档没有对等物。
- **服务要有控制台才收得到事件:起服务用 `CREATE_NEW_CONSOLE` + 隐藏窗口,不用 `DETACHED_PROCESS`**
  (后者只剩强制终止一条路,会把正在写 kb.db 的那一步砍在半路,同 `kb.sh` 不许 `nohup … &`)。
- **发事件要先共享对方的控制台**(`win_daemon.py ctrlbreak`:`FreeConsole()` → `AttachConsole(pid)`),
  **必须在用完就扔的子进程里做**,而且**要安装真正的控制台处理函数** ——
  `SetConsoleCtrlHandler(NULL, TRUE)` 只忽略 CTRL_C、不忽略 CTRL_BREAK,只靠它助手会被自己发的事件杀掉。
- Job 设 `KILL_ON_JOB_CLOSE`(管理器异常退出不留后台工作)。命令以 suspended 创建,登记 / 分配失败清理
  尚未运行的进程,登记成功才恢复执行。管理器隐藏运行、不弹控制台、不激活窗口,**由基础解释器直接启
  动**(不把 venv 重定向壳的 PID 当管理器),启动器持有真正管理器的 Popen 句柄。握手文件**关闭后才原子
  发布**,临时握手文件清理失败只留诊断。实例锁串行化登记与停止,不许删掉新实例刚写的记录。

### 参数、路径与找工具

- **`--键 值` 这一族由 `Read-OptionMap` 一处校验,拦在 `Start-Web`(副作用)之前**:不认识的键、键在
  末尾没取值、取值是空串或全空白、取值其实是下一个参数。不拦的话 `sync --targets`(缺值)会静默变成全
  量同步。`--targets` 的名字逐个 `Trim` 再筛空,一个都没剩直接拒。这一侧比 bash 严是知情的(只拦得更
  早、说得更准,没有哪条放得更宽)。
- **比两条路径是不是同一个目录要先 realpath,这一侧只能转交 python 的 `os.path.realpath`**
  (`win_args.ps1` 的 `Resolve-RealPath`)。PS 5.1 的 `Resolve-Path` 对 junction 原样返回链接自己,
  `[IO.Directory]::ResolveLinkTarget` 在 .NET Framework 4.x 上不存在;不这么做 `graph` 的 worktree 闸门
  被 junction 绕过,0 节点页面替换掉好的。**算不出来(返回空串)就拒绝往下判**(`Invoke-Graph` Die)。
- **目录链接用 junction,不用符号链接**(后者要管理员或开发人员模式,报的是「没有所需的特权」)。
- **`Find-UvPath`(`win_uv.ps1`)是唯一的 uv 搜索口径**,`kb.ps1` 和 `collector/setup.ps1` 共用(后者要
  能在没有任何 venv 的新工作树上单跑,所以不 source kb.ps1 那一族)。**它不许 Die / Fail、也不许打
  字**。候选要带 `%APPDATA%\Python\Python3XX\Scripts`(`pip install --user uv` 的落点,只能 glob)。别
  拿 `Get-BootPython` 去推 Scripts 目录(它返回 `@{Exe;Pre}`,找不到 python 时自己 Die)。
- **`Get-BootPython` 的候选一条都不能少**:采集器 venv → 项目自己的 `$ROOT\.venv` → PATH 上的
  `py -3` / `python3` / `python` → `uv python find`(`uv python install` 装的不进 PATH)。**PATH 上的
  必须真跑一次 `--version` 并认退出码**(Store 占位程序 `Get-Command` 找得到,一跑退非 0 并弹商店)。
  **这一处不许走 `Get-Uv`**(它找不到 uv 时自己 Die),用不说话的 `Find-UvPath`。
- **「干净环境」是一份白名单,不是 `env -i`**(`win_env.ps1` 的 `CleanEnvKeep`):子进程要
  `SystemRoot`、`TEMP`、`LOCALAPPDATA` 才起得来;登录态变量(`ANTHROPIC_*`、`CLAUDE_*`)照样进不来。
  **不要往名单里加 `KB_*`**(出口那一族由 `EgressVars` 单独透传,空值不透传,`KB_DATA_DIR` 不进)。

### Python 侧(`kb/filelock.py`)

- **锁只有一个入口 `kb/filelock.py`,谁都不许直接 `import fcntl`**(POSIX-only;import 链顶层有它,整个
  面板在 Windows 上连 import 都过不去,而 macOS 上广域回归全绿)。**这条管到 `tests/`,连探针串一起
  管**:测试文件顶层那一句让整份文件在 Windows 上一条用例都收不上来;`textwrap.dedent('''…''')` 里的
  子进程源码 AST 的 import 扫描看不见。**探针必须和被测那一侧用同一份后端**,否则绿着骗人。
- **唯一的例外是 `kb/feeds/x_cdp.py`**(那条通道只能在 POSIX 上跑):`import fcntl` 包在 try 里,
  `Chrome.__enter__` 第一句显式报「这条通道 Windows 上没有,请用 RSS / 导入登录态」。**两半缺一不可**。
- **语义对等到哪为止**:真 `LOCK_SH` / `LOCK_EX`、关句柄与进程退出自动释放都对;**同一句柄上的锁转换
  没有对等物**,重入必须留在上层(`maintenance._held`、`llm._lock_depth`)。Windows 的 byte-range 锁是
  **强制锁**,安全只因为锁都加在专门的 lockfile 上 —— **不许把锁加到 kb.db 或任何真数据文件上**。
- **撞锁抛 `BlockingIOError`,别的失败抛别的 `OSError`,两档不许混。** `wechat_setup._lock` 只接
  `BlockingIOError`,`feeds/x_login_import` 按两档说两句不同的话;而 `ctypes.WinError` 把
  `ERROR_LOCK_VIOLATION`(33)映成 `EACCES`。所以 Windows 那支**仅在非阻塞取锁时**把 33 翻成
  `BlockingIOError(EAGAIN, …)`,权限、解锁等失败报原始 `OSError`。**反过来:不是撞锁的错不许也翻成
  `BlockingIOError`**(让人去等一个不存在的任务);接入状态只把锁竞争当「正在运行」,目录保护失败等不
  报成忙碌。
- **`llm.py` 的降级判据问 `filelock.HAVE_FLOCK`,不许写 `try: import fcntl`**:后者在 Windows 上等于
  「没有文件锁」,`secrets.json` 的跨进程互斥静默退化成进程内,两个进程同时存,后写的整份盖掉前一份。
- **`tzdata` 依赖带着 `sys_platform == 'win32'` 标记,标记和依赖都不许删**:`ZoneInfo('Asia/Shanghai')`
  在二十来个模块顶层求值,Windows 没有系统 tz 库,少了它 import 期就炸;macOS / Linux 上读系统那份才对。
- **测试里攥着锁句柄要用 `try/finally` 关,不能靠 `addCleanup`**(它排在 `tearDown` 之后,Windows 删不
  掉还开着的文件,清理的 PermissionError 会盖掉真断言)。

### 回归

- `tests/test_win_entry.py`(BOM、转义、命令面、`Build-WebEnv`、`Invoke-Native`、裸重定向扫描)、
  `tests/test_win_proc.py`(三态、参数、编码、解释器选择)、`tests/test_win_daemon.py`(Job Object)、
  `tests/test_win_web.py`(就绪)、`tests/test_win_legacy_races.py`(旧记录迁移的交错)、
  `tests/test_win_status_encoding.py`、`tests/test_filelock.py`。
- 纯字节 / 纯文本检查在 macOS 上也跑;要真跑 PowerShell 的挂在共享闸门 `_NeedsPowerShell` 上,没有
  powershell 时显式 skip。`tests/test_filelock.py` 里「撞锁是它自己那一种错」在 macOS 上是冗余带、在
  Windows 上承重,别因为开发机上没红过就删。

### 已知遗留

- **公众号采集**(要读 Mac 绿泡泡客户端的库)和 **X 浏览器通道**在 Windows 上做不到,两条都是**显式报
  错,不是静默降级**。`sync` 整轮、主检出上的 `graph` 没在 Windows 上验过。
- **DB 路径分隔符是产品代码的静默丢数据,尚未修。** `documents.path` / `feed_items.path` 用
  `str(path.relative_to(config.vault_root()))`,Windows 上是反斜杠,而 `extract_optin.FEED_DOC_PATH` 写死正斜
  杠 —— JOIN 到 0 行,开着提取的订阅一篇都排不进队列,面板显示「待提取 0 篇」。**不许只修
  `feeds/sync.py` 一处**(还有 `kb/scanner.py`、`kb/collectors/wechat_documents.py`、`kb/projects.py`、
  `kb/web/chat_api.py`、`kb/scan_evidence.py`、`kb/scan_status.py`):只修一处会让同一份 md 在库里多出
  一行。要做就一次统一到 `as_posix()`,并想清楚已存进去的反斜杠路径怎么办。
- **`kb/` 下还有 16 处 `open()` / `read_text()` / `write_text()` 不带 `encoding=`**(要紧的是
  `config.py`、`daily_carry.py`、`feeds/registry.py`、`feeds/cdp_attach.py`、`feeds/x_login_import.py`)。
  `PYTHONUTF8=1` 把它们盖住了,**绕开入口直接跑**(`uv run kb index` 之类)还会踩。
- **读不到服务进程自己那份环境**,`status` 的出口状态按**设置文件 + 当前 shell** 算(同 bash 读不到时
  的降级口径);缺口只剩「起服务时临时设环境变量 + 换终端看」这一种。
- **node / CDP 无头探针没有移植**(`tests/headless.py` 靠 `os.killpg`)。其余测试在 Windows 上的红多
  出自测试自己的平台假设(`SIGKILL`、`os.geteuid`、`os.killpg`、`resource`、目录 fsync、
  `chmod 0o600`、`#!/bin/sh` 桩),只修了锁这一族。
