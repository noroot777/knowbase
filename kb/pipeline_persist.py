# -*- coding: utf-8 -*-
"""两份落盘(状态、历史)的读写原语,和「哪一轮更新」那套判据。

这里的函数一律不碰 `_state`,要比哪一份传哪一份进来。
判据写错的后果是恢复时挑错一轮:面板显示上一轮的结论、重试去抓上一轮的来源。
硬约束见 `docs/decisions/pipeline-history.md` 的第一节。
"""

from __future__ import annotations

import json
import os
import uuid
from copy import deepcopy
from pathlib import Path

from kb.pipeline_payload import own_flow as _own_flow
from kb.pipeline_payload import own_revision as _own_revision


def _loads_json(raw):
    """解析一段 JSON 文本,读不出来一律 `None`。展示用记录的反序列化只有这一个口径。

    兜住所有 `Exception`(深嵌套抛的是 `RecursionError`,不在常见那几类里):纯展示层
    不许阻断生产者。不用 `BaseException`,否则 Ctrl-C 失灵。
    """
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001 - 任何解析坏法都只是「这一份读不出来」
        return None


def _load_json(path: Path):
    """读一份落盘 JSON,读不出来一律 `None`(宽口径,给展示用)。

    兜住所有异常:落盘文件是外部状态,异常逃出去会冲到 `_end_run()`,把一轮已经做完
    的同步变成「永远进行中」。先按字节读、再 `errors='replace'` 解码:坏字节变成
    U+FFFD,而不是整份丢掉。
    """
    try:
        raw = path.read_bytes()
    except Exception:  # noqa: BLE001 - 读不出来和解析不出来是同一档:说不清
        return None
    return _loads_json(raw.decode("utf-8", "replace"))


def _load_json_strict(path: Path):
    """读一份落盘 JSON。文件不存在返回 `None`,其余读不出来一律抛。

    三份落盘(状态、历史、开工标记)的严格读都过它。恢复要分得开「这个库从没跑过」
    和「这一次没读到」:后者当成 `None` 会被固化成空库(拿不准就别固化终态)。
    判「不存在」只认 `FileNotFoundError`,不许用 `Path.exists()` —— 它吞掉 `OSError`
    返回 False,「看不见」就成了「没有」。
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    got = json.loads(raw.decode("utf-8", "replace"))
    if got is None:
        # 内容是 `null` 不算「文件不存在」:否则一份坏文件会被当成空库。
        raise ValueError(f'{path.name} 存在,但内容是 null')
    return got


def _dump_bytes(obj) -> bytes:
    """序列化成要落盘的字节。不可编码的字符(孤立代理字符)就地替换,这一步不许抛。"""
    return json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8", "replace")


def _write_atomic(path: Path, data: bytes) -> None:
    """同目录临时文件 + rename,替换没成功一律把临时文件收掉。

    不截断重写:面板的读请求随时在跑,会读到半截 JSON。
    临时文件名每次都是新的,不能按 pid 固定 —— 同进程两条线程写同一个 path 时会
    互相截断。只保证单次写入完整,不保证并发更新不丢:「读 → 改 → 整份写回」要调用方
    自己拿互斥(见 `pipeline_failures.remember`)。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)



def _history_runs(raw) -> list[dict]:
    """把历史文件解析成记录列表,形状解析只有这一份口径。宽口径,给只读展示用:
    形状不对就少显示几行、不出声。"""
    runs = raw.get("runs") if isinstance(raw, dict) else None
    if not isinstance(runs, list):
        return []
    return [r for r in runs if isinstance(r, dict)]


def _state_shape_ok(raw) -> bool:
    """状态文件的根形状:不存在(`None`)或字典。发号、恢复都过它,两处必须同一个答案。"""
    return raw is None or isinstance(raw, dict)


def _history_shape_ok(raw) -> bool:
    """历史文件的形状:要么文件不存在(`None`),要么是 `{"runs": [...]}`。

    「可解析但形状不对」和「读不出来」是同一档,都不能当成「这份副本没有」:否则恢复
    会静默认可另一份旧结果,追加会拿空集合整份替换掉存量。
    `runs` 里个别元素不是字典不算形状坏(过滤掉那一条就是了)。
    """
    return raw is None or (isinstance(raw, dict) and isinstance(raw.get("runs"), list))



def result_version(run: dict) -> str:
    """一份终态的「完成版本」:任何一份快照都有值,包括从没跑过和旧格式记录。

    没有 `run_id` 就退到收尾时间,再没有就是「从没跑过」—— 那也是一个确定的版本,
    不是「未知」。它是展示版本,不是事件身份:保证非空,不保证一轮唯一。要证明同一轮
    用 `same_round`。
    """
    rev = _own_revision(run).get("revision")
    # 同一轮的结论更新了,版本也要跟着变(见 `own_revision`),否则前端那份缓存追不上。
    return f'{_identity_version(run)}#r{rev["n"]}' if rev else _identity_version(run)


def _identity_version(run: dict) -> str:
    """`result_version` 去掉修订号那一截:只随「是哪一轮」变,不随结论更新变。"""
    return str(run.get("run_id") or run.get("finished_at") or "") or "none"



# 发号世代。只有同一个世代的号才比得:换一套发号逻辑就换一个世代,跨世代一律不比。
# 老记录没有这个字段,它们的号一个都不信。
_SEQ_GEN = 2


def _seq_of(run) -> int:
    """这一轮可信的完成序号;不可信或者没有就是 0。

    可信的判据是它出自当前这一代发号逻辑(`seq_gen`),不是「是个正整数」:老代码发过
    回退号,拿它当顺序凭据会把旧那一轮判成最新。
    """
    if not isinstance(run, dict) or run.get("seq_gen") != _SEQ_GEN:
        return 0
    got = run.get("run_seq")
    return got if isinstance(got, int) and got > 0 else 0


def event_id(run) -> str:
    """这一轮的事件身份:要么能证明唯一,要么就是空串。

    和 `result_version`(展示版本)不是一个契约:那边保证非空,这边保证唯一。
    只认当前世代(`seq_gen`)写的 `run_id`:旧格式那些 `run-N` 只有进程内自增,重启
    之后会重复。
    """
    if not isinstance(run, dict) or run.get("seq_gen") != _SEQ_GEN:
        return ''
    return str(run.get("run_id") or '')


# 同一轮写出来的两份副本在这些字段上逐字相同。不含身份/序号/世代(旧格式缺这些),
# 也不含 `export_filter` / `crawl_retry`(历史那一份没有)和 `scopes`(只有历史那一份有)。
_ROUND_FIELDS = ("started_at", "finished_at", "run_kind", "stopped",
                 "planned_stages", "stages", "crawl_filter", "log")


def same_round(a, b) -> bool:
    """这两份记录看起来是不是同一轮 —— 用来认副本,不用来授权(授权过 `same_event`)。

    消费者是锁内起跑核对(`pipeline_retry`):它问的是「这期间状态变没变」,两边同源时
    必须为真。两级证明互斥,都不依赖会碰撞的展示版本:
    1. 任一边拿得出可信身份(`event_id`),就只看身份相等不相等。
    2. 两边都拿不出身份(旧格式)时才比 `_ROUND_FIELDS` 逐字相同。
    """
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    ia, ib = event_id(a), event_id(b)
    if ia or ib:
        # 内容兜底在这里一步都不许走:`_ROUND_FIELDS` 里没有重试范围和失败名单。
        # 一边有身份一边没有也是 False:同一轮的两份副本出自同一次 `_end_run`。
        return ia == ib
    return all(a.get(k) == b.get(k) for k in _ROUND_FIELDS)


def _event_round(run) -> bool:
    """这条记录算不算一次发生过的运行。

    和「渲染得了没有」(`_valid_round`)是两个契约,不许合成一个:正文坏掉只说明这一份
    读不出来,不说明那一轮没发生。合成一个的话最新那一轮会连同顺序凭据一起被丢掉,
    旧那一份就成了「最新而且完整」。
    """
    if not isinstance(run, dict):
        return False
    # 事件元数据优先:可信身份或同代完成序号在手就算发生过,时间字段坏不坏都不改变这一点
    # (时间是显示字段,不许让一处渲染问题否决事件证据)。
    if event_id(run) or _seq_of(run):
        return True
    # 旧格式没有事件元数据,只剩「有收尾时间」这一个迹象:没收尾的不算一轮完成的运行。
    got = run.get("finished_at")
    return isinstance(got, str) and bool(got)


def _filter_ok(filt) -> bool:
    """抓取/导出范围那个字典的消费契约,两处范围过同一份口径。

    验到叶子,不只验容器:`accounts` 落成字符串会被逐字符迭代成一串不存在的订阅名
    (静默一条都不抓);`channel` 要当字典键用,落成字典会抛 `TypeError`。
    验不过就是 `broken`:那一轮照旧算发生过,只是渲染不了、不许据它派生范围。
    """
    if filt is None:
        return True
    if not isinstance(filt, dict):
        return False
    scopes = filt.get("channels")
    if not (scopes is None or isinstance(scopes, list)):
        return False
    for one in scopes or []:
        if not isinstance(one, dict):
            return False
        if not _names_ok(one.get("accounts")) or not _channel_ok(one.get("channel")):
            return False
    return _names_ok(filt.get("accounts")) and _channel_ok(filt.get("channel"))


def _channel_ok(name) -> bool:
    """来源名:缺省或字符串。它是要当字典键用的(见 `_filter_ok`)。"""
    return name is None or isinstance(name, str)


def _names_ok(names) -> bool:
    """一份订阅名单:缺省,或者一个元素全是字符串的列表。"""
    if names is None:
        return True
    return isinstance(names, list) and all(isinstance(x, str) for x in names)


def _valid_round(run) -> bool:
    """这是不是一份渲染得了、而且说的是实话的记录。

    它只决定呈现,不决定「这一轮发生过没有」(那是 `_event_round`)。最新那一轮渲染
    不了时:承认它最新、如实说留档坏了、拦住按旧范围重试,而不是把它当不存在。
    判据是前端和重试两侧的整份消费契约,少验一个就是一处整屏抛;它必须待在读取边界
    这一处(恢复挑最新、端点标 `invalid` 都过这里)。
    """
    if not _event_round(run):
        return False
    # 时间字段的类型:页面上按字符串切,落成数字当场抛。
    for key in ("finished_at", "started_at"):
        got = run.get(key)
        if not (got is None or isinstance(got, str)):
            return False
    if not run.get("finished_at"):
        return False
    # `stages` 非空字典、每个值是字典:一个阶段都没有的记录会被汇总成「已完成」,那是假话。
    stages = run.get("stages")
    if not isinstance(stages, dict) or not stages:
        return False
    for stage in stages.values():
        if not isinstance(stage, dict):
            return False
        # 失败名单:列表,元素是字典(前端逐条读 `f.pending` / `f.title` / `f.reason`)。
        got = stage.get("failures")
        if not (got is None or isinstance(got, list)):
            return False
        if any(not isinstance(one, dict) for one in got or []):
            return False
    if not isinstance(run.get("log"), list):
        return False
    planned = run.get("planned_stages")
    if not (planned is None or isinstance(planned, list)):
        return False
    # 抓取范围和导出范围同一份口径:重试从 `export_filter` 派生导出范围。
    for key in ("crawl_filter", "export_filter"):
        if not _filter_ok(run.get(key)):
            return False
    # 来源清单验到元素(前端逐条读 `s.channel`)。老记录没有这一格,照旧有效。
    told = run.get("scopes")
    if told is not None:
        if not isinstance(told, list):
            return False
        for one in told:
            if not isinstance(one, dict):
                return False
            # 逐字段验,和来源范围过同两道:消费方把 `accounts` 当可迭代的摊开
            # (`pipeline_stages.run_scopes`)。
            if not (_names_ok(one.get("accounts")) and _channel_ok(one.get("channel"))
                    and _channel_ok(one.get("retry"))):
                return False
    notes = run.get("crawl_retry")
    if not (notes is None or isinstance(notes, dict)):
        return False
    if notes is None:
        return True
    # 失败名单那本账的形状是 `{"run": 身份, "channels": {来源: {...}}}`:按字典取用的是
    # 里面那层 `channels`,不是外层 —— 拿「每个值都得是字典」去验外层会把每一份真实的
    # 重试终态都判成渲染不了。
    chans = notes.get("channels")
    if not (chans is None or isinstance(chans, dict)):
        return False
    for one in (chans or {}).values():
        # 每本账是 `{"targets": [...], "at": 时刻}`。
        if not isinstance(one, dict):
            return False
        # 名单验到元素:它被直接当 `--targets` 的值传给采集器子进程,混进字典会被
        # 字符串化成订阅名,静默把该重抓的那几条摘空。
        if not _names_ok(one.get("targets")):
            return False
        if not (one.get("at") is None or isinstance(one.get("at"), str)):
            return False
    return True


# 公开名:历史端点标「这一行有效吗」过的是同一个判据。
valid_round = _valid_round


def same_event(a, b) -> bool:
    """能证明是同一次运行事件吗 —— 只认可信身份,一个字的内容都不比。

    凡是要据此放行重试的地方过这一个。旧格式下内容相等证明不了事件唯一:
    `_ROUND_FIELDS` 里没有 `export_filter` / `crawl_retry`(重试范围和失败名单),
    两次不同的重试可以内容逐字相同。
    """
    ia = event_id(a) if isinstance(a, dict) else ''
    return bool(ia) and ia == (event_id(b) if isinstance(b, dict) else '')


def retry_notes(run: dict) -> dict:
    """那一轮各来源留下的失败名单:{channel: {"targets": [...], "at": ts}}。

    `run` 是 `load_last_run()` 或 `get_state()` 给的那份快照。身份对不上一律
    当成"这一轮没有名单"(宁可按原范围重跑,也不拿上一轮的失败去收窄)。
    """
    note = run.get("crawl_retry") or {}
    if note.get("run") != (run.get("run_id") or ""):
        return {}
    return note.get("channels") or {}

def run_record(state: dict) -> dict:
    """这一轮的终态,给人翻的那一份。

    字段取面板渲染一轮运行要的那一套;不含 `export_filter` / `crawl_retry`(重试
    派生用的,只有最新那一轮的才有意义)。
    """
    # 延迟 import:`pipeline_stages` 经 `pipeline_state` 回指本模块
    from kb.pipeline_stages import run_scopes as _run_scopes
    return {
        "run_id": state.get("run_id", ""),
        "run_seq": state.get("run_seq", 0),
        # 发号世代:凭据自己带出处(`_seq_of`)
        "seq_gen": _SEQ_GEN,
        "started_at": state["started_at"],
        "finished_at": state["finished_at"],
        "stopped": bool(state.get("stopped", False)),
        "run_kind": state.get("run_kind", ""),
        "planned_stages": state.get("planned_stages"),
        "stages": deepcopy(state["stages"]),
        "crawl_filter": deepcopy(state["crawl_filter"]),
        # 这一轮作用在哪几个来源上,存的是结论(`run_scopes` 的口径)而不是输入。
        # 不许改为把 `export_filter` 存进来:「这一份没有重试派生字段」正是 `scope` 那档
        # 欠账的判据,存进来等于让重试从一份只够展示的记录里派生范围。
        # 空通道那一格(整库同步)不存:它不挂在任何具名来源上,存了会显示成空名字。
        # 恢复不把这一格搬进 `_state`(那边从两份 filter 自己派生)。
        "scopes": [s for s in _run_scopes(state) if s["channel"]],
        # 结果账要带上:历史是恢复的另一个入口,漏掉的话从历史恢复回来的那一轮里
        # 已经成功的来源会被算成欠着。它是事实,不是只对最新一轮有意义的派生范围。
        "results": deepcopy(state.get("results") or {}),
        # 这一轮按类型排的那条线(`pipeline_flow`),翻历史时面板靠它画节点。
        # 只认身份对得上的那一份(`own_flow`)。
        **_own_flow(state),
        # 结果的修订号(`own_revision`):历史这一行的版本要和状态那份一起变
        **_own_revision(state),
        "log": list(state["log"]),
    }


def _newest_round(runs: list[dict], saved: dict | None) -> tuple[dict | None, str]:
    """两份落盘里挑出最新那一轮,并说明这一份可信到什么程度。

    返回 `(那一轮, 欠账)`:

    - `''`       两份对得上、或者顺序凭据证明了谁更新,而且挑中的那份是完整的
    - `'scope'`  挑中的是历史那一份 —— 它没有重试派生字段
    - `'order'`  谁更新证明不了
    - `'broken'` 最新那一轮的留档渲染不了,展示的是读得出来的另一份

    顺序凭据只认两样:同一份历史里的位置、同一代发出来的完成序号。墙上时间不是顺序
    凭据(时钟回拨后会指向旧那一轮,还报「完整」),不许拿它凑先后。
    位置排在序号前面:它只依赖这一份文件读出来了,不依赖发号那一步做对。
    """
    # 先按「发生过没有」过滤,不按「渲染得了没有」(理由在 `_event_round`)。
    saved = saved if _event_round(saved) else None
    runs = [r for r in runs if _event_round(r)]
    pick, gap = _pick_newest(runs, saved)
    if pick is None or _valid_round(pick):
        return pick, gap
    # 挑中的那一轮确实最新,可留档渲染不了:不能拿它渲染,也不能退回更早那一份说
    # 「最新而且完整」。展示退回到读得出来的那一份(历史倒序,越靠前越新),欠账记 `broken`。
    shown = next((r for r in runs if _valid_round(r)), None)
    if shown is None and _valid_round(saved):
        shown = saved
    # 退回到的那一份若是最新这同一次事件的另一个副本,那就不是「更早一轮」,而是
    # `scope` 的处境:展示是对的,只是少了重试派生字段。
    if same_event(shown, pick):
        return shown, 'scope'
    return shown, 'broken'


def _pick_newest(runs: list[dict], saved: dict | None) -> tuple[dict | None, str]:
    """挑最新那一轮:只看顺序凭据,不问正文读不读得出来(那是调用方的事)。"""
    newest = runs[0] if runs else None
    if not newest:
        return saved, ''
    if not saved:
        return newest, 'scope'
    # 「同一轮」要强到可以据此放行重试,所以过 `same_event` 而不是 `same_round`。
    # 代价是旧格式的同一轮落到 `order`(误报,顶多多跑一轮);反过来是漏报,静默按旧范围抓。
    if same_event(newest, saved):
        return saved, ''                      # 同一轮 —— 用完整那一份
    # ① 位置:历史是倒序的,状态文件那一轮出现在首条后面,就证明首条更新。
    #    成员关系也只认可信身份(`same_event`):拿内容去找可能「找到」更早的另一轮。
    if any(same_event(r, saved) for r in runs[1:]):
        return newest, 'scope'
    # ② 同一代发出来的完成序号。不等就是先后,不拿收尾时间去反驳它。
    seq_new, seq_old = _seq_of(newest), _seq_of(saved)
    if seq_new and seq_old and seq_new != seq_old:
        return (newest, 'scope') if seq_new > seq_old else (saved, '')
    # ③ 两样都没有就是证明不了,不许拿墙上时间凑一个。
    return saved, 'order'


def row_key(run: dict, taken: set) -> str:
    """这一行的选择键:逐行唯一。面板拿它认「点的是哪一行」、再次定位、高亮。

    新记录用完成序号;没有序号的退回完成版本的身份那一截,撞上就加一截序数(否则点
    较早那行打开的是较新那行)。它跟新鲜度那个 `version` 不是一个契约,不许共用字段。
    """
    seq = _seq_of(run)
    # 退回的是身份那一截(不带修订号):同一行结论更新之后,选中它的那个键不许变
    base = f'seq-{seq}' if seq else _identity_version(run)
    key, n = base, 1
    while key in taken:
        n += 1
        key = f'{base}#{n}'
    taken.add(key)
    return key
