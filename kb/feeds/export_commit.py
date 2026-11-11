# -*- coding: utf-8 -*-
"""一篇 md 的「可退回交付」—— `sync._export` 那一步的文件侧动作。

硬约束在 `docs/decisions/intake-diagnostics.md` 第一节(交付那一道)。这里只管文件,
不认识 `feed_items`:谁有权交付由调用方那条带判据的 UPDATE 说。

顺序是先落盘再确认(反过来的话,确认落了而进程死在落盘之前,这一篇永久从导出队列里
摘掉、不可恢复),所以落盘这一下必须可以退回去:覆盖之前把旧那一份硬链到旁边,没获准
时换回来;头一回落盘的没获准时删掉。`os.replace` 照旧原子,读者看到的永远是完整的一份。

备份做不出来就不交付:硬链和拷贝都失败时直接抛,旧文件一个字节都没动。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

#: 旧那一份暂存的后缀。不以 `.md` 结尾:索引、日报取材、清理脚本都按 `*.md` 枚举 vault。
SUFFIX = '.prev'


class Delivery:
    """`path` 这一篇的一次交付。先 `replace(temp)`,再 `settle()` 或 `refuse()`。"""

    def __init__(self, path: Path):
        self.path = path
        self.backup = path.with_name(path.name + SUFFIX)
        self.kept = False

    def replace(self, temp: Path) -> None:
        """旧那一份留一个硬链,再把新这一份原子替换上去。"""
        self.kept = False
        # 上一轮崩在中途留下的那一份:直接让位(那次的回执没占上,内容不作数)。
        self.backup.unlink(missing_ok=True)
        if self.path.exists():
            try:
                os.link(self.path, self.backup)
            except OSError:
                # 跨设备、不支持硬链接的卷:退一步做一份真拷贝。再失败就抛出去 ——
                # 调用方把这一篇记成这一轮的失败,而旧文件没动过。
                shutil.copy2(self.path, self.backup)
            self.kept = True
        os.replace(temp, self.path)

    def settle(self) -> None:
        """获准了:备份不要了。"""
        self.backup.unlink(missing_ok=True)

    def refuse(self) -> None:
        """没获准:退回到这次交付之前的样子(覆盖过的原子换回旧那一份,头一回落盘的删掉)。"""
        if self.kept:
            os.replace(self.backup, self.path)
        else:
            self.path.unlink(missing_ok=True)
        self.backup.unlink(missing_ok=True)
