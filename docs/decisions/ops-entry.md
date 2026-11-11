# 操作入口

管 `kb.sh`(`web_start` / `cmd_graph` / `daemonize`)、`collector/setup.sh`,以及主干和 `wechat-oa` 分支
共用的那份 `collector/data` 上的迁移。

## 硬约束

- **`./kb.sh` 是唯一的操作入口**,不带参数打印全部命令。日常两条:`./kb.sh sync`(采集→导出→索引→
  打标,后台跑)、`./kb.sh status`(服务 / 同步进度 / 公众号来源一屏看全)。**没有「同步前的准备」这一步
  了** —— `prep` 连同整条凭证通道搬去了 `wechat-oa` 分支,主干采集只读本机绿泡泡数据库,开面板就能同步。
- **`restart` 只重启进程,不重建任何产物,尤其不重建三张图谱页。** 图谱是 Vault 里的单文件 HTML,kb-web
  只是把文件原样发出去,改了 `catgraph.css/js` 重启看不出任何变化。重建走 `./kb.sh graph`(`--no-llm`,
  零模型调用,约 6 秒);跑同步时 wiki 阶段本来就会带上。**别把重建塞进 restart**:restart 是纯进程操作,
  失败了顶多服务没起来、磁盘一个字节不动;塞进去之后每次重启都在原子替换三张正式页面,而
  `build_catgraph` 那一整套两阶段提交 / 发布 CAS / 质量验收存在的理由就是这个动作有风险。`web_start`
  之后比一次 mtime,旧了打一行提示(`graph_stale`),**提示而不代劳**。
- **`./kb.sh graph` 用仓库内的 `data/` 时只许在主检出跑**(`cmd_graph` 第一件事就用
  `git rev-parse --git-common-dir` 把 worktree 挡掉)。`data/`(库 + 归类缓存)在 .gitignore 里、只有主检出
  有,worktree 里要么没有、要么是跑测试留下的空壳;而 **`build_graph_html.py` 自己不做质量验收**
  (`build_catgraph` 那套闸门只管它自己那两张)—— 从 worktree 跑,它会拿测试库建出一张 0 节点的
  `graph.html`,原子替换掉 Vault 里那张好的。
- **`cmd_graph` 的前置检查按 `KB_DATA_DIR` 解析数据目录**(没设才回退仓库 `data/`),跟 `kb/config.py`
  与 `scripts/wiki/taxonomy.py` 一个口径。只认 `$ROOT/data` 的话,外置数据目录下数据明明是全的,却在进
  构建器之前就误报「缺归类缓存」,三张图谱一张也重建不了。数据目录指到仓库外时那道 worktree 闸门不再
  适用(数据是显式挂的、跟检出无关),空目录由归类缓存那道检查挡住。
- **「是不是仓库内的 `data/`」要 `realpath` 之后再比,不能比原始字符串。** `pathlib.Path` 去得掉 `./`,
  **去不掉 `..`,也不消解符号链接** —— `$ROOT/data/../data`、`data/../data`、一条指回 `data/` 的软链接都是
  同一个目录,却跟 `$ROOT/data` 不相等,worktree 那道闸门换个写法就绕过去了,后果和闸门要挡的事故一模
  一样(0 节点页面被发布,还以退出码 0 报「好了」)。回归 `tests/test_kb_graph_guard.py`。
- **服务一律用 `daemonize()` 起,不用 `nohup ... &`。** 后者起出来的进程跟脚本同一个进程组,非交互 shell
  给它把 SIGINT 设成 SIG_IGN 并被子进程继承 —— stop 时的 `kill -INT` 被忽略,只能降级 SIGTERM,而 kb-web
  进程里跑着管道,SIGTERM 会把正在写 kb.db 的那一步砍在半路。`daemonize` 借 python 做 fork+setsid(macOS
  没有 setsid 命令)并把 SIGINT 恢复默认。
- **凭证通道整条都不在主干上了。** 「每个号一份文章凭证、靠 wxdown 的 mitm 截下来」那一套(四态判定、
  新鲜度、`cli creds`、`cli login` 扫码、Clash 路由切换)连同它依赖的上游代码留在 `wechat-oa` 分支,
  **两个分支始终并行、不打算合并**。主干采集只有一条路:读本机绿泡泡数据库
  (`kb/collectors/wechat_local.py` + `collector/src/crawler/local_wechat.py`),没有逐号授权、没有要盯的
  凭证面板,正文照旧按文章链接抓。碰到提凭证的历史说法(注释、提交信息、`wechat-oa` 分支上的文档),那
  说的是另一条分支。
- **两个分支共用同一份 `collector/data`,所以主干不许在那个库上做破坏性的 schema 变更:主干的迁移只增
  不减,表和列一视同仁。** 分叉的是代码不是库,两边 `setup.sh` 默认链的是同一个目录,而 `wechat-oa` 是
  **冻结**的:它照旧写 `articles.cover_path`、读写 `accounts.display_checked_at`、读写 `article_fts`。
  主干删掉其中任何一样,那条分支当场 `OperationalError`、从此写不进任何文章,而且自己救不回来(它只认到
  v13,`CREATE TABLE IF NOT EXISTS` 对已存在的表是空操作)。
  - **判据是「另一条分支不重启会不会当场坏」,不是「它重启之后能不能自愈」**:`ensure_database_ready`
    的缓存是进程内的,正在同步的旧分支连接不会因为别人删了张表再跑一遍 schema。`ADD COLUMN` 对在途连接
    是安全的(SQLite 会重新编译语句),删东西不是。
  - **要停用一列就停止读写它,别 DROP。** v14 / v15 / v16 已退役成空操作,**v17 把那两列补回来、v18 把
    `article_fts` 建回来**(空表,主干一行 fts 代码都不调;定义照抄冻结分支的 schema.sql,列名和 tokenize
    一字不差 —— 它自己那句 `IF NOT EXISTS` 建错了也改不回来)。这几版别再改回去。
  - **反过来不要去「隔离数据」**:主干那 8850 篇文章就在这个库里,换个默认目录等于主干从一个空库开始。
  - 回归 `collector/tests/test_shared_db_compat.py`:把冻结分支的 SQL 原样跑一遍,并**逐版**比表和列的
    集合只增不减(只比首尾的话「先删掉、后面又建回来」看起来毫无变化)。
- **`setup.sh` 要继续认旧变量名 `GZH_DATA_HOME` / `GZH_VENV_HOME`**(新名字是
  `KB_COLLECTOR_DATA_PATH` / `KB_COLLECTOR_VENV_PATH`)。只读新名字的话,用旧名字**显式隔离过**数据目录的
  人升级后被静默换到别处,脚本照旧返回 0 —— 换掉的是「打开哪个库」,用户看到的订阅和文章变成另一批或
  全没了。口径在 `pick_path`:新名字优先、两个都设了打一行说明、只设旧的就沿用并提一句新名字;**旧变量
  算显式选择**,不该被「原位置还有东西」那条存量兜底顶掉。
