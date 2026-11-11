# 数据路径与测试沙箱

管 `kb/config.py` 的 `vault_root()` / `data_dir()` / `db_path()` / `videos_root()` / `sources()` 和 `sandbox`。

## 硬约束

- **路径一律在用的时候问 `kb.config` 的函数,不许在模块级存成常量,也不许当参数缺省值**(缺省值在函数定义时就
  求值了,等于另一种冻结)。从它派生的路径(`registry.db_path()`、`pipeline_state._state_file()`、`llm._secrets_path()`
  这一类)同样写成函数。每个模块各冻一份的话,测试要逐模块打桩才隔离得开,漏打一处就是往共用的那个库里写,
  而那种红**只在同跑时出现、单跑永远绿**。
- **测试换路径只走 `config.sandbox(data_dir=…, vault_root=…, videos_root=…, sources=…)`**,不给路径函数打桩、
  不逐模块改属性。它是进程级的:被测代码里任何模块、任何后台线程看到的都是同一份;用法同 `unittest.mock` 的
  patcher(`with`,或 `start()` + `addCleanup(stop)`),嵌套按后进先出还原。
- **子进程不继承沙箱**:起子进程的测试传环境变量 `KB_DATA_DIR` / `KB_VAULT_ROOT` / `KB_VIDEOS_ROOT`,或在子进程
  代码开头自己 `config.sandbox(...).start()`。
- **内置来源的 root 按调用时的 vault 根现算**(`config.sources()`),所以只换 `vault_root` 不用再单独换来源清单;
  `PRIMARY_SOURCE_NAMES` 这类只要名字的常量不受影响。
- **`scripts/wiki/taxonomy.py` 的缓存目录就是 `config.data_dir()`**;`kb.sh` 的前置检查按同一个环境变量解析
  (见 `ops-entry.md`)。`collector/` 是独立的包,有自己的 `connection.DATA_DIR`,不在这条约束里。
