# -*- coding: utf-8 -*-
"""逐条取数之前先跑一遍的整批预取:X 的登录态通道、简报通道各一份。

`sync` 把这两个函数和各自的预算常量原地再导出。为什么要预取、预算为什么另算,见
`docs/decisions/x-channels.md` 与 `digest.md`。
"""
from __future__ import annotations

import os

from kb.feeds import digest, registry as reg, x_channels
from kb.pipeline_flow import halted
from kb.pipeline_state import _stage

# 简报预取另算一份预算:它是串行的,每期一次 HTTP(RSS 一次 + 最多 `MAX_ISSUES`
# 期),跟 HTTP 那一侧 90 秒的并发预算不是一回事 —— 口径同 `X_LOCAL_SECONDS`。
DIGEST_SECONDS = 240
# X 的登录态通道另算预算:它们是串行的(同一个浏览器 profile 只能被一个实例打开),单个账号
# 要滚时间线、等懒加载,HTTP 那一侧的 90 秒不够。这条通道按天同步,所以给得宽;用完的账号
# 记成「留待下次」,靠 last_attempt 轮转补齐。
X_LOCAL_SECONDS = float(os.environ.get('KB_X_LOCAL_SECONDS', '480'))


def _prefetch_x(kind, sources, settings, scope):
    """X 登录态通道的整批预取。跑在起线程池之前,所以读侧不必加锁。

    一个账号都抓不到也不抛:每个账号的失败已经落在它自己那一项上,随后
    `fetch_source` 会把它翻成这条订阅的失败 —— 一个改了名的号不该把整轮带掉。
    这一类来源没有通道概念时 `targets()` 返回空,直接空转。
    """
    x_channels.reset()
    if not x_channels.supports_channels(kind):
        return
    picked = x_channels.targets(sources, settings)
    if not picked:
        return
    name = x_channels.label(x_channels.channel_of(settings))
    _stage('crawl', 'running', f'{reg.KINDS[kind]} · {name}:准备读取 {len(picked)} 个账号')

    def progress(done, count='', handle=''):
        # 两种形状都要接:逐账号那条是 `(第几个, 共几个, handle)`,整批里另有几处只报一句话
        # (关登录窗口、等限流冷却)。只接三参的话那几处单参调用会 TypeError 带掉整条采集。
        if not count:
            _stage('crawl', 'running', f'{reg.KINDS[kind]} · {name}:{done}')
            return
        _stage('crawl', 'running', f'{reg.KINDS[kind]} · {name} {done}/{count} · @{handle}')

    # 区间补抓把它那段日期的起点交给采集器当下界:日常水位可能已经停在那段
    # 日期之后,按水位读的话用户点名的那几天一条都翻不到(见 `prefetch`)。
    x_channels.prefetch(sources, settings, budget=X_LOCAL_SECONDS,
                        since=scope.since if scope.ranged else '',
                        on_progress=progress,
                        should_stop=halted)


def _prefetch_digest(kind, sources, settings, scope):
    """简报通道的整批预取。跑在起线程池之前,所以读侧不必加锁。

    一期都抓不到也不抛(口径同 `_prefetch_x`)。区间补抓那段日期要在这儿交下去:预取时按
    日常水位筛掉的期号,后面没有任何一步救得回来。
    """
    digest.reset()
    picked = digest.targets(sources) if digest.supports(kind) else []
    if not picked:
        return
    _stage('crawl', 'running', f'{reg.KINDS[kind]}:准备读取 {len(picked)} 份简报')

    def progress(url):
        _stage('crawl', 'running', f'{reg.KINDS[kind]} · {url}')

    digest.prefetch(sources, settings, budget=DIGEST_SECONDS,
                    since=scope.since if scope.ranged else '',
                    until=scope.until if scope.ranged else '',
                    on_progress=progress,
                    should_stop=halted)
