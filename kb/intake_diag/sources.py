# -*- coding: utf-8 -*-
"""来源级的问题:连不上,或者「这一轮没读完」。

硬约束在 `docs/decisions/intake-diagnostics.md` 第一节,改这块之前先读。

来源连接问题不是一篇文章:它走自己的四步(`SOURCE_STEPS`);不提供「不再收录」(那颗按钮的
射程是一条内容,不许放大成停用整条订阅),批量勾选里也要禁掉。来源复查恢复不计为新文章入库。

两列答的是两件事,不许混:
- `subscriptions.last_error` —— 这一轮失败了:一条内容都没取到,退避已经打上。
- `subscriptions.last_note` —— 这一轮成功但没读完:抓到的照旧入库,水位不前移,下一轮按原
  下界重叠重抓、按 URL 去重。不许记成失败(会显示「连接失败」并触发退避)。

X 那两类不许说成「掉登录」:
- 启动限流(`x_page_state.XSessionThrottled`):页面应用没能启动,本轮没读到这个账号的时间线;
  不是登录过期、也不是安全验证。`x_browser` 已经会等冷却(`x_cooldown`)并在预算允许时排到
  队尾重试一次 —— 文案不许写成「完全没有自动重试」,也不许承诺「冷却结束就会成功」。
- 旧路径覆盖未完成(`last_note`):重试是重新导航账号页、不是续滚,所以按钮叫「重试此范围」,
  不许承诺断点续传。

分类的字样从产生那句话的工厂现取(`_NEEDLES`),不手抄关键词;认不出来一律落进通用档
(「来源连接失败」+ 原话照搬),通用档一个字都不提重新登录。

自动 X 只消费采集器的结构化事实,不从 `last_note` 推断覆盖或阻断。正文待补、候选
待确认、五天历史缺口和最近24小时超窗分档；启动/内容限流、安全验证、账号/登录/会话不可用
各有持久阻断档，原话不丢失，也不复制给未访问来源。超窗不承诺普通同步可追回，未知说明不发问题。
其他路径的 `last_note` 不过限流那道关键词(它那句话里会原样嵌着限流文案),按列分流。
"""
from __future__ import annotations

from datetime import datetime, timezone

from kb.feeds import registry as reg, x_page_state as xstate
from kb.intake_diag import warrant
from kb.feeds.x_intake_diagnostics import PROBLEMS as X_PROBLEMS

#: 「这一轮没读完」那句话里,时间线覆盖那一档会出现的字样(产生处在 `kb/feeds/x_browser.py`)。
#: 认不出来不影响分组(都在覆盖未完成那一档),只影响标题念哪一句。
_COVERAGE_WORDS = ('没有读到上次的位置', '不在时间线底部')

#: 失败原话 → 问题类型。字样由工厂现算,不手抄。
_NEEDLES = (
    ('x_boot', str(xstate.session_throttled())),
    ('x_blocked', str(xstate.access_blocked())),
)

#: 每一档的屏幕文案。`state` 进列表行的状态位,`label` 是详情里那句结论。
PROBLEMS = {
    'x_boot': {
        'state': '来源受限',
        'label': '页面应用没能启动（限流，等冷却）',
        'explanation': '启动请求被限流，页面应用没能启动，本轮没有读到这个账号的时间线。'
                       '不是登录过期，也不是安全验证——不要反复登录。原同步下界保留，'
                       '已取得的内容照旧在库里。',
        'advice': '等后端那份会话冷却过去再重试这一个账号。冷却从 45 秒起，反复撞上会翻倍'
                  '到最多 180 秒；同步本来就会在同一轮里等它，并在预算允许时把受影响的'
                  '账号排到队尾重试一次。冷却结束也不保证这一次就能读到。',
        'step': 0,
    },
    'x_blocked': {
        'state': '需人工确认',
        'label': '对方要求安全验证',
        'explanation': '这一轮被一道安全验证挡住并已停止，不是限流、也不是账号没有新内容。'
                       '原同步下界保留。',
        'advice': '在这条通道对应的浏览器里完成那道验证，再回来重试这一个账号。'
                  '反复同步不会让验证自己过去。',
        'step': 0,
    },
    'connect': {
        'state': '来源受限',
        'label': '来源连接失败',
        'explanation': '这一轮一条内容都没取到，退避已经打上：下一轮自动同步会按退避时间'
                       '自己再试一次。原同步下界保留，已入库的内容不受影响。',
        'advice': '原话在下面的证据里。确认来源地址和网络之后可以单独重试这一个来源，'
                  '那一下会跳过退避。',
        'step': 0,
    },
    'coverage': {
        'state': '覆盖未完成',
        'label': '没有读到上次位置（覆盖未完成）',
        'explanation': '这一轮同步成功了，抓到的内容照旧入库，但没有证据覆盖到原同步下界，'
                       '所以水位不前移。下一轮按原下界重叠重抓、按原文链接去重，'
                       '不会重复入库。',
        'advice': '可以现在就按原同步下界重试这一个账号。它会重新打开账号页从头读，'
                  '不是从上次停下的位置接着滚——所以同样的预算或加载障碍下，'
                  '这一次仍然可能读不完。',
        'step': 2,
    },
    'partial': {
        'state': '覆盖未完成',
        'label': '本轮没有全部读完（覆盖未完成）',
        'explanation': '这一轮同步成功了，抓到的内容照旧入库，但有一部分没有取齐，'
                       '所以水位不前移，下一轮按原下界重叠重抓。',
        'advice': '可以现在就按原同步下界重试这一个来源。原话在下面的证据里。',
        'step': 2,
    },
}
PROBLEMS.update(X_PROBLEMS)

#: 来源级问题自己那四步(不套文章那四步)。
SOURCE_STEPS = ('访问来源', '读取时间线', '检查覆盖', '结束检查')


def _kind_of_failure(reason: str) -> str:
    for name, needle in _NEEDLES:
        if needle and needle in reason:
            return name
    return 'connect'


def _kind_of_note(note: str) -> str:
    return 'coverage' if any(word in note for word in _COVERAGE_WORDS) else 'partial'




def problems(kind: str) -> list[dict]:
    """Current source failures plus owner-supplied automatic-X queue facts, never inferred from prose.

    停用的订阅照旧列出来,但不给重试出口(`actionable: False`,按钮由前端禁掉并说清原因):
    抹掉它等于让人再也看不到那笔红,而单独同步停用的订阅会被 `/{kind}/sync` 以 400 拒掉。
    通道没配好(`blocked`)同理。
    """
    out: list[dict] = []
    with reg.read_db() as c:
        settings = reg.get_settings(reg.check_kind(kind), c)
        sources = reg.subscriptions(kind, c)
    if kind == 'social':
        from kb.feeds import x_channels, x_intake_store
        x_intake_store.statuses(sources, x_channels.channel_of(settings))
    for source in sources:
        # 「待配置」先问出来:出口 `/{kind}/sync` 在通道没配好时以 400 拒掉
        # (`reg.configuration_error`,判据只有那一份),不许让确认框承诺一次必定被拒的重试。
        blocked = reg.configuration_error(source, settings)
        shared = {
            'kind': kind, 'source_id': source['id'], 'name': source['name'],
            'url': source['url'], 'enabled': bool(source['enabled']),
            'actionable': bool(source['enabled']) and not blocked,
            'blocked': blocked,
            'failures': source['failures'], 'retry_at': source['retry_at'],
            'last_attempt': source['last_attempt'], 'last_success': source['last_success'],
            # 下界按这一轮真正会用的那条通道取(`warrant.source_floor`),不按固定顺序取
            # 第一个非空值:两条通道都留过水位时会取到另一条的下界。
            'since': warrant.source_floor(source, kind, settings),
            'channel': warrant.source_channel(kind, settings),
            # 这条订阅的定义改到第几版(只增、不复用,见 `kb/feeds/schema.py` 的 `rev`)。
            # 它是执行凭证的身份:订阅被改指到另一个账号时编号和问题类型都不变,票却必须换
            # (口径在 `kb.intake_diag.actions._source_scope`)。
            'rev': int(source['rev'] or 0),
            # 这一条的整份执行描述。票按它签,起跑时把同一份交给 `intake_api.start_sync`,
            # 再由执行器重算一次;口径只有 `warrant.source_sig` 一份。
            'sig': warrant.source_sig(source, kind, settings),
        }
        if (reason := (source['last_error'] or '')) and reason != source.get('x_intake', {}).get('block', {}).get('reason'):
            name = _kind_of_failure(reason)
            out.append({**shared, 'id': f"source:{source['id']}:{name}",
                        'problem': name, 'evidence': reason, **PROBLEMS[name],
                        'at': _stamp(source.get('error_at', ''))})
        automatic_x = kind == 'social' and x_channels._handle(source) and not source.get('feed_url') and \
            x_channels.channel_of(settings) in x_channels.CHANNELS
        if automatic_x:
            for issue in source.get('x_intake', {}).get('issues', []):
                name = issue['kind']
                metadata = PROBLEMS.get(name) or dict(state='需检查', label=name, explanation='', advice='', step=0)
                actionable = shared['actionable'] and issue['retryable']
                suffix = f":{issue['phase']}" if issue.get('phase') else ''
                out.append({**shared, 'id': f"source:{source['id']}:{name}{suffix}", 'problem': name,
                            'evidence': issue['evidence'], **metadata, 'actionable': actionable,
                            'step': issue.get('step', metadata['step']), 'at': issue.get('at'),
                            'blocked': shared['blocked'] or ('' if issue['retryable'] else metadata['advice'])})
        elif note := (source['last_note'] or ''):
            name = _kind_of_note(note)
            out.append({**shared, 'id': f"source:{source['id']}:{name}",
                        'problem': name, 'evidence': note, **PROBLEMS[name],
                        'at': _stamp(source.get('note_at', ''))})
    return out


def _stamp(value: str):
    """订阅表上那两列(`error_at` / `note_at`)是 ISO 串;空串 = 没有时间证据。"""
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


def recent(rows: list[dict], since: str) -> list[dict]:
    """面板回看窗口里的那几条(`since` 是 `lanes.window_cutoff()`)。只给屏幕那一份用;
    `problems` 那份事实层不过它,窗口外的订阅照旧能被点名同步。新旧按每条事实自己的 `at` 判
    (口径同 `latest`);记不出时间的照旧列着,说不出旧的就不当旧的扔掉。"""
    floor = datetime.fromisoformat(since).timestamp()
    return [row for row in rows if row.get('at') is None or row['at'] >= floor]


def latest(rows: list[dict]) -> list[dict]:
    """列表上一个账号只占一行,列的是最后发生的那一条。`problems` 是事实层,同一条订阅的
    几条各自留着(重试凭证按 `id` 现查),只有屏幕上那几行收成一条。

    新旧只按每条事实自己的 `at` 比(`error_at` / `note_at`,由 `reg.moment()` 记到微秒;X 那
    几条见 `x_intake_diagnostics.issues`),不按步骤、不按拼装顺序,也不用订阅共用的
    `last_attempt`(只写提示的那几处会改它)。真的相等才按 `problems` 的顺序取第一条。
    记不出时间的不拿来比:有带时间的就列其中最新的,一条都没有才列第一条;被挤下去的那几条
    挂在留下那一行的 `undated` 上。
    """
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        groups.setdefault((row['kind'], row['source_id']), []).append(row)
    out = []
    for group in groups.values():
        timed = [row for row in group if row.get('at') is not None]
        pick = group[0]
        for row in timed:
            if pick.get('at') is None or row['at'] > pick['at']:
                pick = row
        undated = [{'label': row['label'], 'evidence': row['evidence']}
                   for row in group if row is not pick and row.get('at') is None]
        out.append({**pick, 'undated': undated})
    return out


def counts(kinds=None) -> dict[str, int]:
    """每个来源有几条来源级问题。读不出来的来源记 0 并把原因交给调用方。"""
    return {kind: len(problems(kind)) for kind in (kinds or reg.KINDS)}
