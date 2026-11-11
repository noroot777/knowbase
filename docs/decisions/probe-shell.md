# 浏览器探针起的无头壳

管 `tests/probe_shell.mjs`(`launchShell`)、`tests/headless.py` 的 `run_probe` / `fixture_server` / 浏览器闸门,
以及 `tests/fixture_root.py`。这一份管**探针起的 chrome**;夹具那个 Python 服务进程自己什么时候退在
`fixture-life.md`,两份的凭据和判据**都不一样**(探针读 `KB_PROBE_PARENT` 这个 pid、没拿到就现读 ppid;夹具读
`KB_FIXTURE_OWNER` 那根继承来的管道、没拿到就不装这道防线),动其中一边先把另一边读了。

## 硬约束

### 三层回收防线

- **探针起的 chrome-headless-shell,在任何一条退出路径上都必须被收掉。** 收尾那句 `proc.kill()` 写在正常路径
  末尾时,中间任何一步抛异常都让 node 以 unhandled rejection 退出,那一句**永远到不了**;而 node 死掉不会带走
  spawn 出来的子进程,chrome 被 init 收养、永久活着(一个约 80 MB,端口面板上只显示工作目录名,看不出是浏览器)。
- **三条泄漏路径、三层防线,谁也兜不住另外两档,各有自己的用例**:
  - ①**探针自己抛异常** → `probe_shell.mjs` 的 `process.on('exit')` 里**同步** SIGKILL('exit' 覆盖正常退出、
    抛异常退出、`process.exit()` 三条路)。
  - ②**Python 侧 timeout** → `run_probe()` 按**进程组**收。`subprocess.run(timeout=)` 调的是 SIGKILL,node 连
    'exit' 都来不及触发,①在这一档是瞎的。
  - ③**调用方被取消** → `watchParent()` 由**子进程自己**盯 `process.ppid`。这一档是②自己开出来的:node 不在
    调用方进程组里了,而 Python 对没有 handler 的 SIGTERM 直接结束,`run_probe` 的 `finally` 一行不跑。
    ③只负责把 node 推向退出,真正收浏览器的仍然是①。
- **`run_probe` 要 `start_new_session=True`**:让 node 成为新会话首进程,chrome 自动在同一个组里,`killpg` 一起
  带走;同时保证这个组里**只有** node 和它的后代,不然 killpg 会把跑测试的进程自己带走。收尾在 `finally` 里
  **无条件**做一次(对已退出的组成员再发信号是空操作)。
- **信号要单独挂一遍** —— node 对没有 handler 的 SIGINT/SIGTERM 直接终止、**不触发 'exit'**;挂了 handler 就得
  自己 `process.exit()`。
- **杀用 SIGKILL,理由是构造上的,不是「SIGTERM 不够」**(SIGTERM 实测是够的)。这是最后一道防线,而 SIGTERM
  要对端配合:chrome 卡住时它不退,'exit' 回调又只跑得了同步代码、**没法等**。代价是 chrome 自建的临时 profile
  目录留在系统临时目录下(几十 KB 的空目录,系统会清)。
- **`launchShell` 等端口那个 `setTimeout` 非清不可**(它是 ref 的 handle,否则探针跑完 node 还要白挂到它到期,
  每个探针多 20 秒)。**拿到端口后要 `unref()`** 子进程 handle 和它的 stdio 管道 —— 不摘的话一个忘了收尾的探针
  会直接挂死;unref 不影响 'exit' 钩子。

### 调用方是谁、什么时候问

- **③的判据是 `process.ppid`,而且必须待在子进程里** —— 它是实时 getter,调用方一死内核立刻把我们过继给 init,
  是**唯一不依赖调用方跑任何代码**的信号,连调用方被 SIGKILL 那一档也盖得住。**不许改成在 `run_probe` 里装
  SIGTERM handler**:那要在库函数里换掉测试进程自己的信号行为,而且照样盖不住 SIGKILL。轮询间隔
  `PARENT_POLL_MS`(400ms)就是「调用方死了到浏览器被收掉」的上界。
- **那个 interval 必须 `unref()`** —— ref 的话每个探针跑完都挂着不退。知情的后果:把探针脱离终端跑(起完就关掉
  那个 shell)它会自己结束,这正是这条防线要的行为。
- **「原调用方是谁」只能由调用方自己说(`KB_PROBE_PARENT`),不能让探针现读 `process.ppid`。** 探针在起浏览器
  **之前**本来就有一段异步(等沙箱后端、摆局、读 fixture),调用方死在那一段里时读到的 ppid 已经是 1,而「1」
  和「我本来就是从终端直接起的」长得**一模一样** —— 检查永久不装,随后照旧起一个浏览器留在后台。
- **这个 env 只有一个写入方**:`run_probe` 无条件覆盖(`os.getpid()`),`probe_env()` 把继承来的旧值摘掉 ——
  留着的话那个 pid 说的是别人的调用方,探针一启动就判成没有调用方、当场退出。`KB_PROBE_PARENT` 指向一个已经
  退出的 pid 时 `launchShell` 当场拒绝。
- **口径两半:检查在模块一加载就装上,外加起任何长寿东西之前同步再问一次**(`launchShell` 里 `spawn` 之前的
  `bailIfOrphan()`)。装在 spawn 之后的话那段异步整个在射程之外;而 **node 是单线程的**,探针在起浏览器之前做
  一件**同步**的事时那个 400ms 轮询一次都跑不起来。**两道里只有顶层安装有独占射程**;起之前那道闸单拆造不出
  稳定的红,留它的理由是构造上的(哪天 `launchShell` 在 spawn 之后多做一段同步工作,它就是唯一的拦阻)。
- **调用方一死,探针往 stdout/stderr 写一个字节就会被 EPIPE 掐死 —— 这是一条巧合的自愈路径,不可依赖**(探针
  等后端、跑长 eval 的那几十秒里一个字节都不写),而且它会遮掉用例的射程:放行屏障之后**不能立刻**去查「起过
  浏览器没有」,要**先 `_wait_gone(node)` 等 node 收场,再问 `profile.exists()`** —— 查得比坏实现做得快,任何
  实现都答「还没起」。

### 验证资源的所有权

验证资源的所有权在「起它的那一侧」,不在被信号收掉的那一侧。

- **沙箱服务那份临时库由 `tests.headless.fixture_server` 建和删**(它还顺手挑端口,免得两个测试同跑撞端口)。
  服务进程是被 SIGTERM 收掉的,Python 对没有 handler 的 SIGTERM 直接结束,它那边 `TemporaryDirectory` 的清理一行
  都不跑,一份完整的沙箱库留在盘上。**调用点不要再各自 `Popen` + `terminate`。**
- **子进程那一侧的口径只有一份:`tests/fixture_root.py` 的 `fixture_root(stack, '前缀-')`** —— 有
  `KB_FIXTURE_ROOT` 就用父进程那份**而且不许删它**,没给才自己建一个挂在 `stack` 上(手动跑时靠 Ctrl-C 的
  `KeyboardInterrupt` 收尾)。**空白串算「没给」**(`Path('')` 是当前目录)。四个自带沙箱根的服务
  (`serve_sources`、`serve_reading`、`serve_reader_membership`、`serve_openai_protocol`)全部过它;压根不建根的
  `serve_workspace` 不在射程内,直接 `Popen` 它是合法的。
- **临时 profile 目录交给 `launchShell(args, {profile: '前缀-'})`** —— 它建、它在同一个 `process.on('exit')` 钩子
  里删(注册在回收之后 = 先 SIGKILL 浏览器再删目录;`force` 必须给:被 SIGKILL 的 chrome 会留下半写的文件和锁)。
  探针自己 `mkdtempSync` + `finally` 里 `rmSync` 漏一条路:建目录、起浏览器、连 CDP 都在 try 之前。
- **那个钩子挡不住 SIGKILL,所以 profile 的根归调用方**(`run_probe` 用 `KB_PROBE_PROFILE_ROOT` 把一个自己拥有
  的根传下去,在自己的 `finally` 里 `rmtree`;探针那边「给了根就建在里面、没给才落到系统临时目录」)—— 这一层
  timeout 发的正是 SIGKILL,壳被组杀收掉了而 profile 留在盘上。根**不要用 `TemporaryDirectory`**:它的 GC
  finalizer 会把目录兜掉,「这一层到底有没有收」就验不出来;用 `mkdtemp` + 自己 `rmtree`。
- **类级 fixture 建完就登记 `addClassCleanup`,不许只写 `tearDownClass`** —— `setUpClass` 抛异常之后 unittest
  **不调** `tearDownClass`(只跑 `doClassCleanups`),而建完资源之后往往还有一长段会抛的活(摆盘、起服务、等端口、
  跑探针、解析回包)。收子进程的口径收成 `tests/headless.py` 的 `reap(proc)`,起完**立刻**
  `cls.addClassCleanup(reap, proc)`,**一个资源只有一个回收点**,各失败路径上不许再手写 `kill()`。
- **`setUpClass` 里起沙箱要把「起完到摆完」整段包进清理**:`ExitStack` 存到类上、`fixture_server` 和 `run_probe`
  放在同一个 `try` 里,任何一条异常路径上 `stack.close()`(`tests/test_reading_literal.py` 是这个形状)。
- **已知缺口**:`setUp` 里 `mkdtemp` 与进 `try` 之间夹着会抛的东西这一档没有结构守卫 —— 它在源码结构上跟正确
  写法(`mkdtemp` + `tearDown` / `addCleanup` 删)分不开,机械判据会把正确的一起判红。

### 结构守卫与测试写法

- **起探针的测试类必须挂 `@requires_headless`,一个都不许漏。** CI 刻意不装无头壳,而 `probe_env()` 一进去就
  断言失败 —— 漏掉的那个报的是**红**,而红的原因和被测的那件事毫无关系。**这一条只能靠结构守卫**(有壳的机器上
  漏没漏看不出来;走 AST,判据是「这份文件从 `tests.headless` 导进来的名字 + 以裸名字调用」)。**不许用「给 CI
  装个浏览器」或者「把 `probe_env()` 的断言改成静默放行」代替** —— 前者把能力门换成成本,后者让没壳的机器悄悄
  跑出一堆假绿。
- **结构契约不挂 `@requires_headless`**(没装无头壳的机器上靠它们守结构,在 `tests/test_probe_contract.py`):
  探针不许自己 `spawn` 浏览器、不许自己管 profile 目录;测试不许裸 `subprocess.run` 跑探针、不许自己 `Popen`
  自带沙箱根的服务;沙箱服务不许自己拥有临时根;`setUpClass` 里建了资源的类必须在里面登记 `addClassCleanup`、
  `tearDownClass` 里不许再出现回收动作;profile 根的交接两侧认同一个变量名。
- **`test_probe_leak.py` 自己是「裸跑探针」那条唯一的例外,而且必须是** —— 它验的正是探针自己退出时收不收得
  干净,走 `run_probe` 的话那道 killpg 会把结论盖掉。
- **结构守卫的判据要落在真正读写的那一句上、走 AST**:判「提到那个服务名」而不是「这一行上有 `Popen`」(按行
  开窗口会漏掉常量写在两行之前的形态),字符串常量摘掉 docstring 和注释,只放行 `fixture_server(script=...)`
  那个调用范围;变量名那条落在 `process.env.<名字>`、`PROFILE_ROOT_ENV = "..."` 这类语句上,不按「文件里出现过
  这个词」判(注释里到处都是)。
- **行为回归的判据一律是后果**(「那个 pid 还在不在」「起过浏览器没有」),在 `tests/test_probe_leak.py`。只验
  「注册了钩子没有」的话,一个注册完却杀不掉的实现照样全绿。
- **「调用方被取消」那条要起一个真的第二个 Python 进程、`start_new_session` 之后取消它的整个进程组**,并断言
  它的 `returncode` 真的是 `-SIGTERM`(只对 node 发信号走的是①那条路);pid 走盘上的 pid 文件
  (`PROBE_PID_FILE`),不走 stdout(调用方一死就读不到了)。按时机分开钉:浏览器已起来之后取消、起之前取消随后
  放行、起之前取消永不放行、起之前那段是同步的。
- **测「挂住」的用例必须拿一个 ref 的 handle 挂住**(`HANG` 常量),`await new Promise(() => {})` 挂不住 —— 它
  不是 event loop handle,循环一空 node 就以 exit 13 正常退出,于是本该验第二层的用例测的是第一层。
- **把探针改到共用这个模块之后,必须真跑那几组页面回归 —— `node --check` 只过语法**(删掉了顶上的常量、留下
  引用它的那句,语法检查全过,真跑是顶层 `ReferenceError`,整组页面检查一条都起不来)。
- **探针里「等页面就绪」要等那个元素自己,不是等定义它的 JS 全局**(`typeof subsCatalog !== 'undefined'` 在脚本
  一加载就成立,回答的根本不是「来源目录取回来了吗」;机器一忙就随机红在一句和页面毫不相干的报错上)。
- **「有没有漏」按工作目录归属数,不按进程名**(`lsof -p <pid> -a -d cwd` 落在本 worktree 下且 `ppid=1`,前后
  各取一次差集)—— 本机常常同时开着好几条 worktree 在跑各自的探针。别去动不归自己的那些。

### 浏览器回归的开关

- **「这一轮不跑浏览器回归」只有一个开关,而且所有起浏览器的组都得过同一道闸**:`KB_SKIP_BROWSER_TESTS=1`,
  判据在 `tests/headless.py` 的 `browser_tests_off`,闸在 `browser_gate`(同时给类打分层统计用的 `kb_browser`
  标记),两个现成入口 `requires_headless`(要 node + 壳)和 `requires_shell`(只要壳)。`./kb.sh test` 的 fast 层
  就是靠它把浏览器回归整层拦下的(见 `test-tiers.md`)。**带浏览器的那一遍跑不掉**:验收闸门跑
  `./kb.sh test full`,probes / full 入口会把继承的开关清掉。
- **不给 `HEADLESS_SHELL` 并不等于不跑** —— 口径会自己去 playwright 缓存里找一份,所以才要有显式开关。
- **跳过的理由必须说清是人关的**:`OK (skipped=30)` 在「人关了」和「这台机器缺无头壳」两种情形下长得一模一样,
  而前者意味着**这一轮没有验过界面**。`browser_gate` 把「人显式关了」排在缺件之前。
- **闸只能有这两个,不许自己写 `skipUnless(SHELL is not None, ...)`** —— 自写的闸起的也是真浏览器,而开关关不住
  它们。两条结构红判的不是同一件事,缺一不可:①按**导入**判 —— 从 `tests.headless` 导入了 `run_probe` /
  `fixture_server` / `SHELL` 的 test 文件必须同时导入其中一道闸;②按**属性取用**判 —— 不许隔着别的测试模块借
  (`<别的模块>.SHELL` / `.NODE` / `.INSTALL_HINT`,自己人 `headless.SHELL` 放行),那种写法在被借的模块改了导入
  之后是**导入期** AttributeError,整个模块 load 不起来,还连带塌掉 import 它的第三个模块。
- **开关打开之后,剩下的那些必须照旧全绿。** 断言缺件提示的那一组(`tests/test_headless_shell.py`,它一个浏览器
  都不起)要**把开关从自己的「干净环境」里清掉**,不是把那几条也跳过去。类守卫:凡是真去读跳过理由(属性
  `INSTALL_HINT`、或 `getattr` 那个 `__unittest_skip_why__`)的 test 文件都得显式处理这个开关,**走 AST 不按文本**。
- **开关认哪些写法要反过来钉一边**:没写或写了别的一律照旧跑(误判成关掉 = 一轮界面都没验而收尾写着 OK);开关
  没开时两道闸都不许自己加 skip。回归 `tests/test_browser_switch.py`,**两道闸各用一个新类**(`unittest.skip` 是
  就地往类上写标记的,共用一个类时第一道留下的痕迹会被第二道认成自己的)。
- **`skipUnless(shutil.which('node'), ...)` 那几处不在这个开关的射程里**(`test_catgraph_window`、
  `test_daily_refs`、`test_fav_snippet_anchor`、`test_favorites`、`test_wechat_setup`):它们用 node 跑页面脚本、
  一个浏览器都不起。这个开关管的是**起真浏览器**那一类。
