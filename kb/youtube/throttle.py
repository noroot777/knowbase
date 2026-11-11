# -*- coding: utf-8 -*-
"""本轮的限流熔断:哪个上游说了「请求过多」,这一轮就不再往它发下一个请求。

硬约束在 `docs/decisions/youtube-intake.md` 第一节,改这块之前先读。

- 判据不在任何一个 `except` 里:它在请求入口(`media.ytdlp`、`llm_request.request` 各有一道
  `guard`)和读诊断那一处(`witness`,成功那一次也过它)。一轮里任何一次读取确认了限流,
  后面每个入口都拒绝起跑;已经取到的条目照旧收下,没处理的留到下轮。
- 生命周期就是一轮同步(`opened`),跨轮不留冷却。轮外(面板上的单次检查)`guard` 和 `trip`
  都是空操作;同步正跑着时点检查会共用这一轮的账。
- 本地中断不算限流(`media.Interrupted` 不是 `ToolFailure`,不进这本账)。
- 「没发出去」和「发出去失败了」是两种结果(`NotAttempted`):被拒的那条视频、那个频道没有
  毛病,不许记失败、推退避。消费方按类型认,不比对提示文字。
"""

import threading
from contextlib import contextmanager

from kb.youtube import login
from kb.youtube.diagnosis import LOCAL, MODEL, YOUTUBE, ToolFailure, excerpt

#: 每个上游各自的说法,按真实上游说话:YouTube 那一档可以说「换出口有用」,对模型配额
#: 不能说。这里只说「这一轮为什么不往下做了」,YouTube 侧详细的下一步在 `login.MESSAGES`。
NOTICES = {
    YOUTUBE: '出口被 YouTube 限流（429，请求过于频繁），这一轮不再发起新的读取，未处理的视频留待下轮',
    MODEL: '内容模型服务返回了限流（429，请求过于频繁），这一轮不再继续调用模型，'
           '未处理的视频留待下轮；这不是 YouTube 的限流，换出口没有用',
}

#: 模型服务说「请求过多」的特征。和 YouTube 那一套(`login._LIMIT`)分开写,不许复用:
#: 混成一份就分不出是谁限的。单独一个 `429` 不收:别处的数字(token 数、时长)也会撞上,
#: 而误报的代价是整轮不再调模型。
_MODEL_LIMIT = ('error code: 429', 'status 429', '429 too many requests',
                'too many requests', 'rate limit', 'rate_limit')


class Breaker:
    """一轮的熔断账,只记不猜:哪个上游说过限流、原话是什么。第一笔说了算(`setdefault`)。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.hits = {}

    def trip(self, origin, evidence=''):
        with self._lock:
            self.hits.setdefault(origin, excerpt(evidence, 400))


#: 当前这一轮。`None` = 轮外(面板上的单次检查走这一档)。
_ROUND = None


@contextmanager
def opened():
    """开一轮。嵌套时按栈还原,不把外面那一轮的账清掉。"""
    global _ROUND
    previous, _ROUND = _ROUND, Breaker()
    try:
        yield _ROUND
    finally:
        _ROUND = previous


def trip(origin, evidence=''):
    """记一笔。轮外是空操作。"""
    if _ROUND is not None:
        _ROUND.trip(origin, evidence)


def tripped(origin=None) -> bool:
    """本轮撞上限流了没有。`origin=None` 表示任何上游都算。"""
    if _ROUND is None:
        return False
    return bool(_ROUND.hits) if origin is None else origin in _ROUND.hits


def notice(origin=None) -> str:
    """面板上那句话,没撞上就是空字符串。撞上哪个上游说哪个。"""
    for hit in ([origin] if origin else list(_ROUND.hits if _ROUND else ())):
        if tripped(hit):
            return NOTICES.get(hit, '')
    return ''


class NotAttempted(ToolFailure):
    """这一次请求压根没发出去:本轮先前撞过限流,入口直接拒绝起跑。

    没发出去的那一次不记失败、不推退避、不进「重试失败项」;照旧是 `ToolFailure`(分档、诊断、
    上游都带着)。消费方一律按类型认(`except NotAttempted`),不许比对提示文字。
    只在这条目标上「一次都没发出去」时它才是结论:已经发生过真实失败的,真实失败说了算
    (原文留住、失败和退避照记),不许拿这个类型顶替。
    """


def guard(origin=YOUTUBE):
    """这一轮还能不能往这个上游发请求。撞过就当场抛 `NotAttempted`(带 `code`/`origin`),
    一个进程都不起。原话写明是「这一轮已经撞上」,不是这一次又撞了。"""
    if tripped(origin):
        raise NotAttempted(f'这一轮已经撞上限流，没有再发起新的请求：{NOTICES.get(origin, "")}',
                           _ROUND.hits.get(origin, ''),
                           'rate_limited' if origin == YOUTUBE else '', origin)


def witness(noise, origin=YOUTUBE) -> str:
    """读完一次工具诊断,顺手把限流记进本轮,并把分档返回给调用方当 `code` 用。

    正路是 `media.run` 的 `finally`(所有 yt-dlp 子进程共用的完成边界);各调用点也还调它要分档,
    `trip` 第一笔说了算,不会算两笔。成功那一次也要过这一道:429 常常只是一条警告(进程退 0)。
    本机工具那一档(`origin=LOCAL`)不分类:ffmpeg 的 `permission denied` 会被误判成读不出 cookie。
    限流的事实走 `login.limited`,不走分档的返回值:分档只给一种结论,cookie 那一档排在限流
    前面,两条同时出现时会漏记。
    """
    if origin == YOUTUBE and login.limited(noise):
        trip(origin, noise)
    return login.classify(noise) if origin == YOUTUBE and noise else ''


def model_limited(text) -> bool:
    """模型服务这条错误是不是「请求过多」。口径只有这一份,消费方都过它。"""
    lowered = str(text or '').lower()
    return any(mark in lowered for mark in _MODEL_LIMIT)


def caught(error):
    """把刚接住的这条异常过一遍熔断账,按它自己报的上游分流。

    正路是请求入口那两道,这里是冗余带(某条路绕开 `witness` 时「撞上就收手」不该跟着丢)。
    YouTube 那一档认两样:异常自己带的分档(`login.coded`),以及原文里有没有 429
    (`login.limited`)—— 后者是独立事实,带 `code` 的异常诊断可能是空的。
    """
    origin = getattr(error, 'origin', YOUTUBE)
    evidence = getattr(error, 'diagnostic', '') or str(error)
    if origin == MODEL:
        if model_limited(str(error)):
            trip(MODEL, str(error))
    elif origin != LOCAL and (login.coded(error) == 'rate_limited' or login.limited(evidence)):
        trip(YOUTUBE, evidence)
