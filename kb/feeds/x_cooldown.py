# -*- coding: utf-8 -*-
"""启动接口被限流之后,同一个浏览器会话里下一次导航要等的那一段。

- 冷却必须显式:这一档一个账号不到一秒就失败,不等的话整批会向同一个受限接口连发几十次。
- 记在会话这一层:时间线、详情页正文补全、「检查连接」共用一个会话,而只有时间线那条会把
  这一档抛成异常。由得出结论的那个消费者调 `of(session).throttled()`,调度层
  (`x_browser.harvest`)只读一处。
- 不中止整批(那是 `XRateLimited` 的口径):这一档几分钟就自己过去,所以是慢下来、并把
  没读到的排到队尾重试一次。
"""

from __future__ import annotations

import time

#: 第一次撞上之后等多久,再撞翻一倍,封顶 `MAX_WAIT`。45 秒:限流要靠这个量级的等待才会
#: 自己过去。封顶是为了别把整轮预算全睡掉(余下的账号由预算闸判成「留待下次同步」,水位不动)。
FIRST_WAIT = 45.0
MAX_WAIT = 180.0
#: 切片长度:等待中途要能响应停止请求,不能一口气 sleep 45 秒。
SLICE = 0.5


class SessionCooldown:
    """一个浏览器会话的「下一次导航不许早于」闸门。"""

    def __init__(self, first: float = FIRST_WAIT, maximum: float = MAX_WAIT):
        self.first = first
        self.maximum = maximum
        self.next_wait = first
        self.until = 0.0
        self.hits = 0

    def throttled(self) -> None:
        """记一次启动限流,把下一次可导航的时刻往后推。

        只在判据得出 `session_limited` 这个结论时调,不在看见裸的 429 时调:启动请求被限了
        一次、页面照旧渲染出推文的不算卡住(见 `x_page_state.booted`)。
        """
        self.hits += 1
        self.until = max(self.until, time.monotonic() + self.next_wait)
        self.next_wait = min(self.next_wait * 2, self.maximum)

    def cleared(self) -> None:
        """一个账号整条读下来了、期间没再撞上:退避回到起点。

        不回退的话,早先那一次会把后面无关的一次限流直接罚成封顶那么久。
        """
        self.next_wait = self.first

    def remaining(self) -> float:
        """还要多久才许再导航(0 = 现在就可以)。"""
        return max(0.0, self.until - time.monotonic())

    def wait(self, *, deadline=None, should_stop=None, announce=None) -> str:
        """等到 `until` 为止,返回给人看的一句话(不用等就是空串)。

        切片等:中途按下停止就立刻返回,整轮预算到点也不再往后等。
        先说再等(`announce` 在第一次 sleep 之前调):等完才说的话,面板这段时间停在上一个
        账号的进度上,看起来像卡住了。
        """
        target = self.until if deadline is None else min(self.until, deadline)
        left = target - time.monotonic()
        if left <= 0:
            return ''
        note = (f'X 限制了访问频率(本轮第 {self.hits} 次),'
                f'等 {left:.0f} 秒再试下一个账号')
        if announce:
            announce(note)
        while (remaining := target - time.monotonic()) > 0:
            if should_stop and should_stop():
                break
            time.sleep(min(SLICE, remaining))
        return note


def of(session) -> SessionCooldown:
    """这个会话的冷却闸,没有就现建一个。登记那一侧用(`throttled`/`wait`)。

    挂在会话对象上而不是模块全局变量上:两条通道各起各的会话,不该共享退避。
    """
    existing = getattr(session, '_x_cooldown', None)
    if existing is None:
        existing = SessionCooldown()
        session._x_cooldown = existing
    return existing


def cooling(session) -> str:
    """这个会话还在冷却里吗。返回拦下的原因,空串 = 可以新开页面。

    冷却是会话级的,不是账号级的:一个账号内部还会导航很多次(详情页、长文页),凡是要新开
    一个 X 页面的地方都要先问这一句。问到了就扣留,不要在这里睡(睡掉的是整轮预取的预算)。
    第三方长文接口不归它管。

    只读,不建 —— 不许走 `of()`:这一步会被各种会话对象调到(包括裸 `object()`),
    往人家身上挂属性会当场 `AttributeError`。
    """
    gate = getattr(session, '_x_cooldown', None) if session is not None else None
    left = gate.remaining() if gate is not None else 0.0
    return f'X 刚限制了访问频率,这一轮不再新开页面(还要等 {left:.0f} 秒)' if left > 0 else ''
