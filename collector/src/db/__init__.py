# -*- coding: utf-8 -*-
"""库连接(`connection`)、迁移(`migrations`)与仓储(`repository`)。

这里故意不 re-export 任何名字,调用方按子模块取:否则 `import src.db` 就把
repository 整个拉进来。
"""
