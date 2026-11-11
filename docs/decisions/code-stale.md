# kb-web 的代码新旧混跑(code_stale)

管 `kb.sh` 里那句 `code_stale` 提示(挂在 `web_start` / `web_status`),以及从 worktree 跑测试时到底加载
哪一份 `kb` 代码。

## 硬约束

- **服务跑着的时候换代码(一次 `git checkout` 就够),坏的那一半不是「改了不生效」,而是同一个进程里
  新旧两个版本的模块混跑。** kb 有一批模块是**延迟 import** 的(`kb.feeds.sync` 要等管道真跑一轮 crawl
  才进来),而 Python 不热加载:晚进来的模块从磁盘读到新版,去调早就躺在 `sys.modules` 里的旧版。
  **报出来的话指不到任何跟订阅、跟网络有关的东西**(形如
  `module 'kb.feeds.x_channels' has no attribute '…'`,面板上显示「连接失败」),受影响的订阅还各自被
  `sync._save_failure` 推进最长 24 小时的退避,人只会去查源站。**定位的铁证是 `__pycache__` 各文件的
  时间戳**:新编译的 pyc 和停在启动之前的 pyc 并排着。
- **出路只有重启**(进程边界)。**重启之后退避还挂着**,得手动点一次同步,或
  `POST /api/intake/{kind}/sync` 带 `source_ids`(它自带 `force`)。
- **服务已经起着时 `./kb.sh` 要提示一句「代码比跑着的进程新」**(`code_stale`),**挂在两处,少一处都算
  漏**:`web_start` 的「已在」分支(覆盖 `sync`/`collect`/`export`/`index`/`extract` 全部命令,也就是混跑
  真正发作的那条路)和 `web_status`(让 `./kb.sh status` 那一屏看得见)。提示里要写出可执行的下一步。
- **判据是 pidfile 比 `$ROOT/kb` 下任何一个 `.py` 旧**:`daemonize` 写 pidfile 的那一刻就是进程启动那
  一刻,别处只删它、不写它。**只看 `.py`** —— `kb/static/` 下的 js/css 每次请求从磁盘读,算进来就是每改
  一行样式催一次重启,那种提示两天就没人看了;`scripts/` 和 `collector/` 每次都是新起的子进程,同理不算。
- **提示而不代劳,也不拦**(口径同 `graph_stale`):重启会把正在跑的同步断在半路,什么时候重启由人定;
  新旧混跑也未必每次都撞上。
- **「没有 pidfile 就安静」那道守卫是冗余带,别删。** `find -newer <不存在的文件>` 在系统 find 和 bfs
  上都是报错 + 输出空,后面那句判断自己也会安静;留它是因为「服务没跑」该由我们自己回答,不该押在某个
  find 实现对缺失参照物的处理上。
- 回归 `tests/test_kb_code_stale.py`。判据一律落在后果上(那句提示出没出现、里面有没有下一步),挂载点
  那两条真跑 `web_start` / `web_status` 的代码、只把 `service_pids` 这个外部事实替掉 —— 只验函数定义的
  话,定义对了却没人调的实现照样全绿。
- **从 worktree 跑测试要显式带上 `PYTHONPATH=<worktree 根>`,不要依赖字母序。** venv 在主检出,里面有
  **两份** editable `.pth`(旧项目名 `knowbase` 和新的 `knowledge_base`)都指向主检出,解释器一启动主检出
  就已经在 `sys.path` 里;worktree 那份只靠各测试文件开头那句 `sys.path.insert(0, …)` 顶上去,**谁先
  import `kb` 就按谁的 path 定版本**,而那取决于模块名的字母序和各文件里 import 的先后(指名单跑和
  `discover` 能得出两个结果)。**坏的那一半是静默的**:worktree 里改完、测试全绿,跑的却是主检出那份
  代码,改动一行都没被执行过。`PYTHONPATH` 的条目排在 site-packages 之前,`.pth` 再怎么追加也盖不住它。
- **别去删那两份 `.pth` 里的任何一个** —— 两份 dist-info 的 RECORD 记着同一组 `bin/kb`、`bin/kb-web`、
  `bin/kb-mcp`(同 CLAUDE.md「操作入口」里「不许改用 `uv sync`」那条)。
