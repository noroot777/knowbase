# -*- coding: utf-8 -*-
"""一轮归类的结果对象:纯值对象 + 三个收尾动作,不碰文件。`taxonomy` 原样再导出这个名字。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Verdicts:
    """一轮归类的结果。

    `complete=False` 只在全量重判没做完时出现,意思是「这份 codes 是半成品,别拿它覆盖
    页面」。日常增量判定永远是 complete:没判到的几条显示成「待归类」是既定行为。

    判完 ≠ 已提交:新结论一直攥在半成品文件里,要等调用方把新图验收通过、页面也落盘了才
    `commit()` 换上正式缓存 —— 先换缓存、页面校验才拦下的话,旧缓存已经没了,之后每轮
    都命中新缓存、不再问模型。
    """
    codes: dict[str, str]
    complete: bool = True
    migrating: bool = False
    pending: int = 0               # 还差多少条没判(仅重判期间有意义)
    commit_fn: object = None       # 待提交的正式缓存;None = 没什么可提交的
    discard_fn: object = None      # 扔掉半成品;None = 没有半成品要扔
    keep_fn: object = None         # 这一轮不发布时:把自己判的并回暂存
    reason: str = ""               # complete=False 时:为什么不能用(给人看的)

    def commit(self) -> None:
        """新图验收通过、页面已落盘之后调:把半成品原子换成正式缓存。"""
        if self.commit_fn is not None:
            self.commit_fn()

    def discard(self) -> None:
        """新图验收没通过时调:连半成品一起扔掉,下一轮重新问模型。

        判定完整、只是结果不作数时,半成品留着下一轮会全命中、不再问模型,坏结果一直卡着。
        判到一半那种不要扔(那是进度,下次接着判)。
        """
        if self.discard_fn is not None:
            self.discard_fn()

    def keep(self) -> None:
        """这一轮不发布(基线被别人换过)时调:把自己判出来的并回暂存。

        「分类阶段写过一次」不保证它还在盘上(别的 writer 可能改写或清过暂存),所以这里
        读-改-写地并回去,而且跑在发布锁里。
        """
        if self.keep_fn is not None:
            self.keep_fn()
