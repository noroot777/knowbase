# -*- coding: utf-8 -*-
"""人确认过的那份描述,怎么一路跟到真正执行、真正写入的那一下。

硬约束在 `docs/decisions/intake-diagnostics.md` 第一节,改这块之前先读。

「立即执行」是先给一段承诺、再由人点下去,两件事之间订阅可能被改指、通道被切、内容被删掉
重收。只在入口比一次不够(执行器会按编号重读一份新配置当成旧授权来跑),所以交下去的都是
描述而不是编号:
- `source_sig()` —— 来源那一侧的执行描述指纹。入口签它,执行器自己重算一次再比,对不上就
  作废这一条、不许认领当前版本。
- `life_sql()` —— 条目那一侧的那一世,AND 进每条写语句,内容被删掉重收后写不进新一世。

空值 = 没有旧描述,照旧放行(「我的订阅」那颗同步、CLI、存量调用方);带了描述就必须比。
"""
from __future__ import annotations

import json


def source_channel(kind: str, settings: dict) -> str:
    """这一类来源此刻真正会用的那条通道。没有通道可选的来源是空串。"""
    from kb.feeds import x_channels

    return x_channels.channel_of(settings) if x_channels.supports_channels(kind) else ''


def source_floor(source: dict, kind: str, settings: dict) -> str:
    """这条订阅在当前通道上保留着的同步下界。读不出来是空串。

    不许按固定顺序试几条通道、取第一个非空值:真跑那一轮按 `channel_of(settings)` 取水位
    (`x_channels.prefetch`),而 `timeline` 没有水位键、`attach` 和 `browser` 共用一个,
    按顺序试会取到另一条通道的下界。
    """
    from kb.feeds import x_channels

    channel = source_channel(kind, settings)
    return x_channels.watermark(source, channel) if channel else ''


def source_sig(source: dict, kind: str, settings: dict) -> str:
    """这条订阅的执行描述指纹:确认框承诺的那一轮,跑的是哪一条订阅。

    不能只按 `source_id` 和问题类型签(`problem_id` 就是这两样):订阅在确认期间被改指后
    两样都不变。签五样:
    - `source_id` —— 这份描述说的是哪一条。
    - `rev` —— 订阅定义改到第几版(改名、改链接、停用都算)。不签 `url` 本身:A→B→A 之后
      字符串逐字复原,而代次只往前走。
    - 实际通道 —— 切通道时 `actionable` 和 `rev` 都不变,而有效范围和执行路径整个换了。
    - 当前通道的下界(`source_floor`)—— 它由采集进度改(`merge_config`),不动 `rev`;
      承诺的下界变了,人该重看一眼。
    - `actionable` —— 还取决于整条来源的设置(`reg.configuration_error`),那一份也不在
      `rev` 里。
    刻意不签失败原话(`evidence`):每一轮失败都会重写它(口径同 `actions._ticket` 的
    「不绑展示数字」)。问题类型变了由 `problem_id` 认。
    形状是 JSON 数组,不是冒号拼串:水位那一项本身带冒号,而这份值跨进程传(入口签、
    执行器重算),边界理解岔开就是静默放行。
    """
    from kb.feeds import registry as reg

    return json.dumps([
        str(source['id']),
        int(source['rev'] or 0),
        source_channel(kind, settings),
        source_floor(source, kind, settings),
        bool(source['enabled']) and not reg.configuration_error(source, settings),
    ], ensure_ascii=False)


def life_sql(life, alias: str = 'feed_items') -> tuple[str, list]:
    """「人看着的那一世」那一道,直接 AND 进写语句。空值 = 不加这一道。

    空值返回 `('1=1', [])` 而不是空串:调用方一律写成 `AND ({cond})`,不留「忘了拼 AND」
    的分支。`life<>''` 那一半不能省:老库里那一列可能还没种上值,两边都是空串时
    「对上了」是假的。
    """
    want = str(life or '')
    if not want:
        return '1=1', []
    return f"{alias}.life<>'' AND {alias}.life=?", [want]


def life_of(lives, key: str) -> str:
    """请求里带来的、这个 key 那一世。没带就是空串(照旧放行)。"""
    try:
        return str(dict(lives or {}).get(key) or '')
    except (TypeError, ValueError):
        return ''
