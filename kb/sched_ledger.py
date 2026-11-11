"""调度账本:一条定时这一轮的事实(起过没有、下一次最早什么时候、补了几次、今天到此
为止没有)记在进程里。

盘上那份配置(`last_fired` / `next_run` / `fail_count`)只是持久化副本:不许拿「回写
没成功」去证明「今天还没跑过」「没到次数上限」「已经可以再试了」。账本先推进,再去
写盘;写盘失败只丢持久化,不许放宽预算。重启之后才回头问盘上那份和已落盘的产物。

两条定时共用这一份实现:日报用全部四格,页头那条只用 `done`。
硬约束见 `docs/decisions/sync-schedule.md`。
"""

from __future__ import annotations

from typing import Any, Callable


class Ledger:
    """一条定时的账本,按设置文件 + 运行日期归属:设置文件指向别处(切数据目录)时
    整本作废,换天清零。"""

    def __init__(self, settings_file: Callable[[], Any]):
        self._settings_file = settings_file
        self._file: Any = None
        self.day = ''           # 这几格属于哪一天
        self.next_due = ''      # 下一次最早什么时候(iso 到分),空=按配置里那个时刻
        self.fails = 0          # 今天补了几次
        self.done = False       # 今天到此为止(出报了 / 补满次数了 / 用户按了停止)

    def book(self, day: str = '') -> 'Ledger':
        """对齐归属之后返回自己。给了 `day` 就把账本挪到那一天,只往后挪(跨零点的
        那一轮第二天才收尾,挪回去会清掉今天的退避)。"""
        current = self._settings_file()
        if self._file != current:
            self._file, self.day = current, ''
            self.next_due, self.fails, self.done = '', 0, False
        if day and day > self.day:
            self.day, self.next_due, self.fails, self.done = day, '', 0, False
        return self

    def attempt(self, next_due: str) -> None:
        """起了一轮:把下一次最早时刻推到退避之后。不记「今天到此为止」(起过 ≠ 出报)。
        只许往后推:这一轮可能已经收尾,它写的退避才是最新的。"""
        self.next_due = max(self.next_due, next_due)

    def finish(self, fails: int, done: bool, next_due: str) -> None:
        """这一轮收尾:补到第几次、今天到此为止没有、下一次最早什么时候。`done` 只进不退。"""
        self.fails, self.done, self.next_due = fails, self.done or done, next_due

    def retries(self, persisted: int) -> int:
        """今天已经补了几次:盘上那个和账本里这个取大的那一个。"""
        return max(persisted, self.fails)

    def due_at(self, persisted: str) -> str:
        """到期时刻:盘上那个和账本里这个取更晚的那一个(退避不许因为写失败而丢)。"""
        return max(persisted or '', self.next_due)
