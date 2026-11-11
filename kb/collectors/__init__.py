# -*- coding: utf-8 -*-
"""来源采集器契约:知识库怎么从外部世界拿到文章。

主干只认这一层抽象,不认识任何具体来源。一个采集器负责两步(都允许是空操作):

    fetch()        远端 → 采集器本地。慢,受对方反爬与限流约束。
    materialize()  采集器本地 → obs md。落进 vault 之后就是知识库自己的事。

两步都直接调 kb.pipeline_state._stage 汇报进度;失败用 _stage(..., "error", ...) 表达而不是
抛异常(这一阶段红了,后面接着跑)。

materialize 的返回值是这一轮的成果回执(见 `Fetched`),交给 kb.fetch_rounds 记账:
- 只能由采集器自己交出来,上层不许拿 vault 前后快照的差集去猜(分不出是谁写的)。
  说不出来或半途炸掉就返回 None(账本报「不可确认」),不许拿半份冒充完整。
- 判据是「文件已经落进 vault」,不是「后续记账也成了」:随后的确认失败只意味着下一轮再导
  一次,这一篇不许从回执里消失,否则永远补不回账。口径见 docs/decisions/daily.md。

新增来源 = 写一个实现 + 在 _REGISTRY 里注册;可选能力见下面各 Protocol
(ItemDropping 见 docs/decisions/failure-drop.md)。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import NamedTuple, Protocol, runtime_checkable
from kb.source_types import feed_types


class Fetched(NamedTuple):
    """回执里的一条成果:谁、哪一次抓到的、这一次落在 vault 哪儿。

    - `content_id`:稳定内容身份 `"<采集器>:<它自己的主键>"`,跨轮次、跨改名、跨重导出都不变
      (账本靠它去重)。路径当不了这个身份:标题一改文件名就变。
    - `fetch_id`:发现它的那一次业务抓取(`fetch_rounds.round_key()`)。等于当前轮次 = 这次新
      抓到的;不等且非空 = 之前抓到、这次才补导的;空串 = 说不清,不许当成「不是本次」。
    - `path`:这次写下去的 vault 相对路径,只给账本做取材范围过滤(`fetch_rounds.in_scope`)。
    """

    content_id: str
    fetch_id: str
    path: str


@dataclass(frozen=True)
class SourceStatus:
    """采集器健康状况,给管道面板显示。

    online 与 ready 分开:采集器进程在(online)但授权过期(not ready)是常态,
    面板要区别对待——前者抓取阶段直接跳过,后者要提示用户去续期。
    """

    online: bool
    ready: bool = False
    message: str = ""                       # 面板上的一句话,已经是成品文案
    hint: str = ""                          # 不 ready 时怎么处置
    console_url: str = ""                   # 采集器自己的管理页(扫码续期等),没有则不显示
    targets: tuple[str, ...] = ()           # 可筛选的子集(公众号名 / RSS 源名…)

    def as_dict(self) -> dict:
        """给 HTTP 层用。字段刻意扁平:前端只显示不解析,换采集器不用改前端。"""
        return {
            "online": self.online,
            "ready": self.ready,
            "message": self.message,
            "hint": self.hint,
            "console_url": self.console_url,
        }


@dataclass(frozen=True)
class FetchScope:
    """一次采集的范围。全空 = 增量拉最新。"""

    targets: tuple[str, ...] = field(default=())    # 空 = 全部
    since: str = ""                                 # YYYY-MM-DD
    until: str = ""
    force: bool = False                         # 手动重试可跳过来源退避
    #: 人确认那一刻这几个目标各是什么样:`((目标身份, 描述指纹), ...)`。空 = 没有确认描述,按现态跑。
    #: 主干只原样搬运,算和比都在采集器那一侧(订阅源见 `kb.intake_diag.warrant.source_sig`)。
    #: 带了描述的目标,执行器要用同一份口径重算再比:对不上就作废这一条,不许按编号认领当前版本。
    expect: tuple[tuple[str, str], ...] = ()

    @property
    def ranged(self) -> bool:
        """是否为指定区间的补抓(而非日常增量)。"""
        return bool(self.since and self.until)


@dataclass(frozen=True)
class Coverage:
    """一次采集真跑成了哪几个目标 —— 结清旧失败的唯一依据。

    请求的范围不是执行的范围(退避、缺配置、预算用尽、被改指的都没真跑),拿它当覆盖范围
    会把没重试过的旧失败结清。返回 `None` = 报不出来,退回按请求范围记账。
    - `targets`:真跑过而且成了的目标(失败的、没轮到的不算)。必须已经是稳定身份(订阅源报
      订阅 id、公众号报账号名),消费方直接当账本的键、不再归一(`pipeline_results.cover`)。
    - `whole`:整条来源跑了一遍、一个目标都没剩。只有这一档才能清空该来源这一步的旧账。
    - 两样都空/假 = 零覆盖,旧账一格都不许动。
    """

    targets: tuple[str, ...] = ()
    whole: bool = False


@runtime_checkable
class SourceCollector(Protocol):
    """采集器契约。实现见 kb.collectors.wechat_local。"""

    name: str                               # 稳定标识,配置里用
    label: str                              # 面板上的人话名字
    range_hint: str                         # 区间补抓的注意事项(留空则面板用通用文案)

    def status(self, targets: tuple[str, ...] = ()) -> SourceStatus:
        """现在抓不抓得动。给了 targets(订阅的 id 或名字,口径同 `FetchScope.targets`)就只对
        这几个作答:就绪在有些来源是逐个订阅的,拿整条通道的就绪放行会白跑一轮(见
        `pipeline_retry` 的 `_BLOCKED_PREFIX`)。逐个目标没有就绪概念的来源原样忽略它。

        `targets` 里带着这次范围内启用着的那几个,好让调用方分得清「这几个抓不动」和
        「这几个压根不在订阅里」(后者答不了,照旧放行)。
        """
        ...

    def fetch(self, scope: FetchScope) -> Coverage | None:
        """把远端内容拉到本地。返回这一轮真跑成了哪几个目标(`Coverage`),说不出来返回 `None`。"""
        ...

    def materialize(self) -> frozenset[Fetched] | None:
        """落 md。返回这一轮新写的那几篇(见 `Fetched`),说不出来返回 None;判据见模块开头。"""
        ...

    def pending(self) -> int | None:
        """还有多少条没落进 vault。算不出返回 None(面板显示空白而非 0)。"""
        ...


# ── 目标管理(可选能力)────────────────────────────────────────────────────────


class CollectorError(RuntimeError):
    """采集器操作失败。message 已经是给用户看的成品文案(带处置建议),HTTP 层和前端原样
    透传,知识库不解读来源的失败原因。"""


class DropIncomplete(CollectorError):
    """永久排除已提交，但已导出内容还需要重试清理。"""


class CollectorTimeout(CollectorError):
    """采集器调用超时，不能据此断言操作没有生效。"""


@dataclass(frozen=True)
class Target:
    """来源里的一个采集目标:一个公众号、一个 RSS 源、一个频道…"""

    id: str                                 # 采集器内部标识(fakeid / feed url…)
    name: str                               # 档案键:各处引用它,不随对方改名而变
    # 目标在来源那边的当前名字。跟 name 分开:对方会改名,而 name 被文章、导出目录引用后
    # 动不了。空 = 没核对过或就等于 name。
    display_name: str = ""
    enabled: bool = True                    # 是否参与采集
    detail: str = ""                        # 副标题(最近采集时间 / 简介),成品文案
    # 现在能不能采到它。None = 这种来源没有「逐个目标就绪」的概念,面板不显示就绪那一列。
    ready: bool | None = None
    state: str = ""                         # 就绪状态的成品文案("凭证有效"/"缺凭证")
    # 就绪状态的色调(ok 绿 / warn 黄 / bad 红)。跟 ready 分开:ready 参与「多少个可采」的计数,
    # 只能是是非题;中间状态既不计入可采、也不跟「压根没有」同色。
    tone: str = ""

    def as_dict(self) -> dict:
        return {"id": self.id, "name": self.name,
                "display_name": self.display_name, "enabled": self.enabled,
                "detail": self.detail, "ready": self.ready,
                "state": self.state, "tone": self.tone}


@runtime_checkable
class TargetManager(Protocol):
    """可选能力:把「订阅了哪些号」变成面板上可维护的东西(没实现就不显示管理入口)。
    失败一律抛 CollectorError,不返回错误码:这是点一下等结果的同步操作。"""

    def list_targets(self) -> list[Target]: ...

    def search_targets(self, query: str) -> list[Target]:
        """按关键词找还没订阅的候选。不支持搜索的来源返回空列表。"""
        ...

    def add_target(self, name: str, target_id: str = "") -> str:
        """加入订阅,返回一句成品结果文案。target_id 来自 search_targets。"""
        ...

    def remove_target(self, name: str) -> str: ...

    def set_target_enabled(self, name: str, enabled: bool) -> str: ...


def target_manager(collector: SourceCollector | None = None) -> TargetManager | None:
    c = collector or active_collector()
    return c if isinstance(c, TargetManager) else None


# ── 「重试失败项」的范围收窄(可选能力)──────────────────────────────────────


@runtime_checkable
class RetryNarrowing(Protocol):
    """能回答「上一轮失败的那几个目标,现在还要重抓哪些」的采集器。

    名单是采集器在失败那一刻留下的(`pipeline_segments.note_retry_targets`)。没有这个能力的
    来源一律按原范围重跑:公众号的失败是文章级的,`targets` 是账号级的,收窄反而不安全。
    """

    def retry_targets(self, note: dict) -> list[str]:
        """note 形如 {"targets": [稳定身份...], "at": 记名单的时刻}。"""
        ...


def retry_narrower(collector: SourceCollector) -> RetryNarrowing | None:
    return collector if isinstance(collector, RetryNarrowing) else None


# ── 目标的稳定身份(可选能力)────────────────────────────────────────────────


@runtime_checkable
class TargetIdentity(Protocol):
    """能把一次请求里的目标归一到稳定身份的采集器。

    请求里的目标可以写名字也可以写编号,而记账只能有一种键(记成两格,成功只清掉一格)。
    没有这个方法的来源(公众号:账号名本身就是稳定身份)原样记下来。
    """

    def stable_targets(self, targets) -> list[str]:
        """返回 `targets`(名字或编号)的稳定身份。匹配不上的要原样留着:丢掉等于把那一格
        欠账从账上摘掉。"""
        ...


def target_identity(collector: SourceCollector) -> TargetIdentity | None:
    return collector if isinstance(collector, TargetIdentity) else None


# ── 新请求里那几个目标是什么身份(可选能力)──────────────────────────────────


@runtime_checkable
class TargetTyping(Protocol):
    """能把一次新请求里的目标写成带类型的身份的采集器。

    同一个 `"63"` 既可能是某条订阅的编号、也可能是另一条的名字,无类型地发出去两条都会被抓;
    请求入口说清每个目标是哪一种,匹配那一侧(`kb.feeds.targets.in_scope`)只按那一种比。
    没有这个能力的来源原样传下去(公众号的目标就是账号名,打前缀会一个号都不抓)。

    和 `TargetIdentity` 方向相反,别合成一个:这一组管选源,那一组管记账。安全侧相反 ——
    选源宽一点是多抓一次,记账宽一点是拿没发生的成功清掉别人的真失败(`pipeline_results.cover`)。
    """

    def id_targets(self, ids) -> list[str]:
        """`ids` 是入口点名的那几个订阅编号,写成明确的编号目标。"""
        ...

    def name_targets(self, names) -> list[str]:
        """`names` 是面板名单上勾的那几个显示名,写成明确的名称目标。名单按名字去重过,
        所以一个名字可能展开成多条订阅 —— 这是契约。"""
        ...


def target_typing(collector: SourceCollector) -> TargetTyping | None:
    """这个采集器认不认目标的类型;不认返回 None(目标原样传下去)。"""
    return collector if isinstance(collector, TargetTyping) else None


# ── 单条内容的「别再抓了」(可选能力)─────────────────────────────────────────


@runtime_checkable
class ItemDropping(Protocol):
    """能把某一条内容从采集范围里永久去掉的采集器。

    语义是「永久不再采集」,不是「这一轮跳过」:实现必须把身份记成黑名单,再次被发现时照样
    拦住;做不到就别实现这个协议(面板按有没有它决定显不显示按钮)。
    幂等:同一条删两次照样返回成功。失败一律抛 `CollectorError`。
    """

    def drop_item(self, ref: dict) -> str:
        """`ref` 是失败明细里那条的 `drop` 字段,返回一句成品结果文案。"""
        ...


def item_dropper(collector: SourceCollector) -> ItemDropping | None:
    return collector if isinstance(collector, ItemDropping) else None


@runtime_checkable
class ItemAliases(Protocol):
    """同一篇内容的其他可靠身份；不能依赖仍存在的暂存行。"""

    def item_aliases(self, ref: dict) -> tuple[str, ...]: ...


def item_aliases(collector: SourceCollector, ref: dict) -> tuple[str, ...]:
    identities = [str(ref.get('id') or '')]
    if isinstance(collector, ItemAliases):
        identities.extend(collector.item_aliases(ref))
    return tuple(dict.fromkeys(value for value in identities if value))


@runtime_checkable
class DocumentFailures(Protocol):
    """从已入库文档核实失败条目的采集身份；不属于自己的文档返回 None。"""

    def document_failure(self, document: dict, reason: str) -> dict | None:
        ...


def document_failure(document, reason: str) -> dict:
    """提取阶段保留原文；采集器核实身份后才附上永久排除入口。

    身份查询失败不能盖掉原始故障，也不能据标题或路径猜出可删除的身份。
    """
    document = dict(document)
    result = {"title": document.get("title") or "未命名内容", "reason": reason}
    if document.get("url"):
        result["url"] = document["url"]
    for channel in _REGISTRY:
        try:
            collector = get_collector(channel)
            if isinstance(collector, DocumentFailures):
                if detail := collector.document_failure(document, reason):
                    return detail
        except Exception:
            continue
    return result


# ── 注册表 ──────────────────────────────────────────────────────────────────────

_DEFAULT_CHANNEL = "wechat_local"

_REGISTRY: dict[str, str] = {
    # name -> "模块路径:属性名",延迟导入:不碰管道的入口(kb.cli / kb.mcp_server)不该为
    # 采集器的依赖付启动成本
    "wechat_local": "kb.collectors.wechat_local:collector",
    **{kind: "kb.collectors.feeds:create_collector" for kind in feed_types()},
}

# ── 退役通道名的别名 ──────────────────────────────────────────────────────────
# 别名表不许删:盘上「抓哪几个来源」的配置(定时范围、日报范围)按通道名存,老配置里写的是
# wechat_oa(那条通道在 wechat-oa 分支)。当成不认识的通道丢掉的话,公众号会静默地不再定时
# 同步、不再进日报。
_RETIRED_CHANNELS: dict[str, str] = {"wechat_oa": "wechat_local"}


def resolve_channel(name: str) -> str:
    """把存下来的通道名换成现在认得的那个(认得的原样返回)。"""
    return _RETIRED_CHANNELS.get(name, name)


def retired_channels() -> dict[str, str]:
    """退役通道名 → 接替它的那条。给浏览器用:localStorage 里的选择 `resolve_channel` 管不到,
    前端从这里取,不许自己写一份字面量。"""
    return dict(_RETIRED_CHANNELS)


def known_channels(names) -> list[str]:
    """盘上存的来源名 → 当前认得出的那些(先 resolve,再去重保序)。只给读存量配置用;
    写配置那一侧要的是「认不出就报错」。"""
    out: list[str] = []
    seen: set[str] = set()
    for name in names or []:
        resolved = resolve_channel(str(name))
        if resolved in _REGISTRY and resolved not in seen:
            seen.add(resolved)
            out.append(resolved)
    return out


def get_collector(name: str | None = None) -> SourceCollector:
    """按名字取采集器。name 为空时取 KB_COLLECTOR 环境变量,再回落到公众号那条。"""
    key = resolve_channel(name or os.getenv("KB_COLLECTOR", "").strip()
                          or _DEFAULT_CHANNEL)
    try:
        target = _REGISTRY[key]
    except KeyError:
        raise ValueError(
            f"未知采集器 {key!r},已注册: {', '.join(sorted(_REGISTRY))}"
        ) from None
    module_path, _, attr = target.partition(":")
    from importlib import import_module

    resolved = getattr(import_module(module_path), attr)
    return resolved(key) if attr == "create_collector" else resolved


def active_collector(channel: str | None = None) -> SourceCollector:
    """当前生效的采集器。管道各阶段的唯一入口。"""
    return get_collector(channel)


def _channel_info(key: str) -> dict:
    c = get_collector(key)
    return {"id": key, "label": getattr(c, "channel_label", c.label),
            "hint": getattr(c, "channel_hint", ""), "range_hint": c.range_hint}


def collection_channels() -> list[dict]:
    return [_channel_info(key) for key in _REGISTRY]


def channel_labels() -> dict[str, str]:
    """通道 id → 人话名字,含已经退役的那些(历史运行记录里可能写着退役通道,要能显示成人话)。"""
    labels = {key: _channel_info(key)["label"] for key in _REGISTRY}
    return {**{old: labels[new] for old, new in _RETIRED_CHANNELS.items()
               if new in labels}, **labels}
