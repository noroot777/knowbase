#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图谱归类:给条目化出来的开源项目 / skill 分门别类。
硬约束在 `docs/decisions/catgraph.md` 第一节 —— 改这块之前先读那一份。

两张图谱(开源项目、skill)各有一套固定分类表,类别是写死的、模型只选 code:自由标签
每轮都会漂,图谱的分区就不稳定。改类目后 `Taxonomy.sig()` 变了会自动触发全量重判。

判定结果落 `data/taxonomy_{key}.json`,按 norm 长期复用:一个项目判一次,新条目进来才判
新增的那几个(build 脚本默认带 `--max-new` 上限)。

用哪个模型由设置面板的「管道 · 图谱归类」阶段决定(kb.llm_stages 的 "taxonomy")。
"""
from __future__ import annotations

import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import blake2b
from pathlib import Path
from threading import RLock

REPO = Path(__file__).resolve().parents[2]

# 文件锁走 kb.filelock(口径只有一份;Windows 上没有 fcntl)。这个包是按脚本跑的,
# repo 根不一定在路径上。
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from kb import config, filelock  # noqa: E402


# 分类表在 taxo_tables.py,这里原样再导出(`taxonomy.PROJECTS` 这些名字要可用)。
from taxo_tables import (  # noqa: E402,F401
    Cat, Taxonomy, PROJECTS, SKILLS, TAXONOMIES,
)
import taxo_llm as L  # noqa: E402


# ── 缓存 ───────────────────────────────────────────────────────────────────────

# 可重入:publish_lock 持着它再走 save_cache(那里面也要这把锁)
_io_lock = RLock()


def cache_path(taxo: Taxonomy) -> Path:
    return config.data_dir() / f"taxonomy_{taxo.key}.json"


def staging_path(taxo: Taxonomy) -> Path:
    """本轮判出来、还没被验收的判定。判定一律先攒在这儿,等调用方把新图验收通过、页面也
    落盘了才换上正式缓存(`Verdicts.commit()`)。

    不许直接写正式缓存:全量重判被 `--max-new` 截断时会盖掉完整的旧判定;页面验收不过时
    写进去的也撤不回来,下一轮全命中坏缓存、不再问模型。
    """
    return config.data_dir() / f"taxonomy_{taxo.key}.staging.json"


@contextmanager
def _flock(name: str):
    """数据目录下一把跨进程独占锁。锁的是单独的 lockfile,不是缓存或页面本身(那两个是
    rename 换文件,锁着的 inode 会被换走);lockfile 只创建不删除,unlink 会出现两个持锁者。"""
    config.data_dir().mkdir(parents=True, exist_ok=True)
    p = config.data_dir() / name

    with _io_lock:                       # 同进程内的并发先在这儿排队
        fh = p.open("a+")
        try:
            filelock.flock(fh.fileno(), filelock.LOCK_EX)
            yield
        finally:
            fh.close()                   # 关闭即释放 flock


@contextmanager
def publish_lock(taxo: Taxonomy):
    """发布这一张图的跨进程独占锁(验收基线 → 落页面 → 提交缓存 → 推进序号整段)。

    页面和缓存是两个文件、两次 rename,各自原子挡不住两个 writer 交错(页面来自 B、缓存
    来自 A);发布方都是独立进程,所以锁在文件上。

    取锁顺序永远是 publish → stage(`_edit_stage` 在发布锁里被调),**不许反**。
    """
    with _flock(f"taxonomy_{taxo.key}.publish.lock"):
        yield


@contextmanager
def stage_lock(taxo: Taxonomy):
    """共享暂存的跨进程独占锁:读、合并、写回、删除整段都得在它里面(暂存是所有 writer 共用的)。"""
    with _flock(f"taxonomy_{taxo.key}.staging.lock"):
        yield


def gen_path(taxo: Taxonomy) -> Path:
    return config.data_dir() / f"taxonomy_{taxo.key}.gen"


class GenUnreadable(OSError):
    """发布序号读不出来或内容是坏的。故意继承 `OSError`:调用方对「序号不可用」一律 fail-closed。"""


_GEN_RE = re.compile(r"\A\d+-[0-9a-f]{12}\Z")


def read_gen(taxo: Taxonomy) -> str:
    """当前发布序号(还没发布过是空串)。见 `bump_gen`。

    只有「文件不存在」才是空串,别的读失败和内容不合法(空文件、半截 token)一律抛
    `GenUnreadable`:折叠成空串等于把一枚已落盘的序号扔掉,CAS 退化回纯内容比较(认不出
    ABA),`bump_gen` 还会从 1 重新计数、把原文件盖掉。
    """
    p = gen_path(taxo)
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""                                    # 还没发布过
    except OSError as e:
        raise GenUnreadable(f"{p} 读不出来({e})") from e
    if not _GEN_RE.fullmatch(raw):
        raise GenUnreadable(f"{p} 里不是合法发布序号({raw[:40]!r})")
    return raw


def bump_gen(taxo: Taxonomy) -> str:
    """推进发布序号。在动任何正式产物之前调(见 `build_catgraph._publish`)。

    内容签名挡不住 ABA(产物经历 A→B→A 之后内容与开工时相同,陈旧任务会认定没人发布过),
    「发布序列有没有往前走」只能靠一个每次都换值的序号。

    序号 = 自增计数 + 随机后缀(文件丢了、计数从头开始也不会撞回旧值)。写盘是唯一临时
    文件 + rename,并且 fsync 文件和目录:只在页缓存里的序号宿主机一重启就没了。失败(含
    读不出已有序号)就抛,调用方据此放弃这一轮、一个字节都不改 —— 不许拿新序号去盖
    读不出来的那份。
    """
    head = read_gen(taxo).split("-", 1)[0]
    n = int(head) + 1 if head.isdigit() else 1
    p = gen_path(taxo)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    token = f"{n}-{os.urandom(6).hex()}"
    with _io_lock:
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write(token)
                fh.flush()
                os.fsync(fh.fileno())
            tmp.replace(p)
            dfd = os.open(p.parent, os.O_RDONLY)      # rename 本身也要落实
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
    return token


def load_raw(taxo: Taxonomy, path: Path | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """({norm: code}, {norm: 名字})。分类表指纹对不上(类目改过)就当空缓存,
    触发全量重判。名字只是给人翻这份 JSON 时对得上号,判定不读它。"""
    p = path or cache_path(taxo)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, {}
    if raw.get("sig") != taxo.sig():
        return {}, {}
    items = raw.get("items")
    if not isinstance(items, dict):
        return {}, {}
    codes, names = {}, {}
    for k, v in items.items():
        if isinstance(v, dict) and isinstance(v.get("c"), str):
            codes[k] = v["c"]
            names[k] = str(v.get("n") or "")
    return codes, names


def load_cache(taxo: Taxonomy) -> dict[str, str]:
    return load_raw(taxo)[0]


def cache_fingerprint(taxo: Taxonomy, codes: dict[str, str] | None = None) -> str:
    """正式缓存的内容指纹 —— 发布基线的一半(另一半是正式页面,见
    `build_catgraph.publish_sig`)。

    发布锁只保证两次发布不交错,认不出后拿到锁的那个是基于陈旧基线跑出来的,所以要比基线。
    指纹算的是内容(分类表指纹 + 排好序的 norm→code),不是文件字节:别的 writer 只改了
    昵称时判定没变,不该让整轮白跑。
    """
    codes = load_cache(taxo) if codes is None else codes
    h = blake2b(taxo.sig().encode("utf-8"), digest_size=12)
    for k in sorted(codes):
        h.update(f"\x00{k}\x01{codes[k]}".encode("utf-8"))
    return h.hexdigest()


def _cleanup(path: Path, why: str) -> None:
    """清暂存:失败只告警,不往上抛(盘上这份下一轮照样会被重新识别、重新丢掉)。"""
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        print(f"[{path.name}] {why}没清掉({e}),不影响这一轮的结果", file=sys.stderr)


def _edit_stage(taxo: Taxonomy, *, put: dict[str, str] | None = None,
                put_id: str = "", names: dict[str, str] | None = None,
                drop_ids: tuple[str, ...] = ()) -> None:
    """共享暂存的唯一写入口:读 → 改 → 写回,整段在 `stage_lock` 里。

    每次都做三件事:①正式缓存已经有的 key 一律摘掉(以正式缓存为准);②`drop_ids` 里的
    批次删掉;③`put` 这一批以 `put_id` 为身份写进去(已被别的批次占着的 key 不重复写)。
    一条不剩就把文件删掉。

    **不许整份覆盖 / 整份删除**:暂存是所有 writer 共用的,那会抹掉别人的进度。「提交完清
    暂存」= 摘掉自己刚提交的那些 key,「这一趟不作数」= 摘掉自己那一批,都不是 unlink。

    整段失败只告警:暂存里的东西下一轮照样会被重新识别。
    """
    stage = staging_path(taxo)
    try:
        with stage_lock(taxo):
            official = load_cache(taxo)
            disk, dnames = load_raw(taxo, stage)
            part = {n: c for n, c in disk.items() if n not in official}
            runs = load_run_map(stage, part)
            for rid in (*drop_ids, put_id):
                runs.pop(rid, None)
            owned = {n for g in runs.values() for n in g}
            mine = {n: c for n, c in (put or {}).items()
                    if n not in official and n not in owned}
            if mine:
                runs[put_id] = sorted(mine)
            keys = {n for g in runs.values() for n in g}
            if not keys:
                _cleanup(stage, "空了的暂存")
                return
            codes = {n: (part[n] if n in part else mine[n]) for n in keys}
            save_cache(taxo, codes,
                       {**dnames, **{n: (names or {}).get(n, "") for n in mine}},
                       stage, runs=runs)
    except OSError as e:
        print(f"[{taxo.key}] 暂存没能改写({e}),不影响这一轮的结果", file=sys.stderr)


def _restash(taxo: Taxonomy, mine: dict[str, str], names: dict[str, str],
             run_id: str = "") -> None:
    """把「这一轮判出来、还没进正式缓存」的判定并回共享暂存。

    分类阶段写过一次不代表它还在盘上(别的 writer 可能已经改写或清过暂存),所以不发布
    之前要在发布锁里重新读一次暂存、把自己的并进去(见 `_edit_stage`)。
    """
    if mine:
        _edit_stage(taxo, put=mine, put_id=run_id or f"keep{os.getpid()}",
                    names=names)


def stale_cache_size(taxo: Taxonomy) -> int:
    """正式缓存里「指纹已经对不上」的那份有多少条(0 = 没有/指纹是对的)。
    这就是「需要全量重判」的判据;那份东西重判期间必须原样保住。"""
    try:
        raw = json.loads(cache_path(taxo).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    items = raw.get("items")
    if raw.get("sig") == taxo.sig() or not isinstance(items, dict):
        return 0
    return len(items)


def save_cache(taxo: Taxonomy, codes: dict[str, str], names: dict[str, str],
               path: Path | None = None,
               runs: dict[str, list[str]] | None = None) -> None:
    """写盘用「唯一临时文件 + rename」:截断重写会让并发读者读到半截 JSON,被 load_cache
    吞成空缓存之后下一次 build 会全量重判。

    `runs` 只有暂存文件用:`{批次身份: [norm, ...]}`,见 `load_run_map`。
    """
    p = path or cache_path(taxo)
    p.parent.mkdir(parents=True, exist_ok=True)
    body: dict = {"sig": taxo.sig(),
                  "items": {k: {"c": v, "n": names.get(k, "")}
                            for k, v in sorted(codes.items())}}
    if runs is not None:
        body["runs"] = {rid: sorted(g) for rid, g in runs.items() if g}
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    with _io_lock:
        tmp.write_text(json.dumps(body, ensure_ascii=False, indent=0), encoding="utf-8")
        tmp.replace(p)


def load_run_map(path: Path, part: dict[str, str]) -> dict[str, list[str]]:
    """暂存里记的批次:`{批次身份: [norm, ...]}`,一批 = 同一趟 classify 判出来的。

    质量判定跑在批次上:暂存里可能留着没走完质量判定的批次,恢复时要按原批次各验各的,
    合在一起算占比会被正常结果稀释过关。身份还决定多个 writer 怎么共用这一个文件:
    各人只改自己那一批(见 `_edit_stage`)。

    老格式(`runs` 是列表,或者没有)和没被任何一批记到的零头都编一个身份:它们同样没
    验过,不能因为读不到分批就当它验过了。
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        got = raw.get("runs")
    except (OSError, json.JSONDecodeError):
        got = None
    if isinstance(got, list):                 # 老格式:一批一个编号
        got = {f"old{i}": g for i, g in enumerate(got)}
    out: dict[str, list[str]] = {}
    seen: set[str] = set()
    for rid, g in (got if isinstance(got, dict) else {}).items():
        keep = [n for n in g if isinstance(n, str) and n in part and n not in seen]
        seen.update(keep)
        if keep:
            out[str(rid)] = keep
    rest = [n for n in part if n not in seen]
    if rest:
        out["rest"] = rest
    return out


# ── LLM 批量判定 ───────────────────────────────────────────────────────────────

# 提示词 / 调模型 / 解析回包在 taxo_llm.py。名字绑在本模块全局上:classify 按这里的
# 全局找它们(要替换 `_llm` 就换这里的绑定)。
_PROMPT = L.PROMPT
_llm = L.llm
_parse = L.parse
default_model = L.default_model

# 归类结果对象在 taxo_verdicts.py,这里再导出。
from taxo_verdicts import Verdicts  # noqa: E402,F401


# 重判时漏项的补判轮数:补判只问缺的那些,批次更小更容易回全。
# 补不齐也不放宽 promote 的判据。
_RESIGN_RETRIES = 2

# 「这一趟等于没判」的判据:这一趟新拿到的判定里,落在 void(待归类 / 不是 skill)上的
# 占到 VOID_SHARE 就不作数。分母只算新判定(拿整份缓存当分母会把整批失败稀释过关)。
# 不要求 100%:少量正常 + 大量待归类发出去也是一张废页,还会固化进正式缓存。
# 少于 VOID_MIN_N 条时连 100% 也不算坏:skill 候选里本来就有相当一部分判「不是 skill」。
VOID_SHARE = 0.9
VOID_MIN_N = 20


def _void_bad(codes: list[str], void: frozenset[str]) -> int:
    """这一批判定算不算「等于没判」?算就返回落在 void 上的条数(>0),不算返回 0。
    判据只有这一份:这一轮自己判的那批、和从暂存里续上的每一批,都拿它各验各的。"""
    n_void = sum(1 for c in codes if c in void)
    return n_void if len(codes) >= VOID_MIN_N and n_void >= len(codes) * VOID_SHARE else 0


def classify(taxo: Taxonomy, items: list[tuple[str, str, str]], *,
             model=None, workers: int = 6, batch: int = 40,
             max_new: int | None = None, void_codes: frozenset[str] = frozenset(),
             allow_degenerate: bool = False, log=print) -> Verdicts:
    """items = [(norm, name, summary)],按重要性排好序(热度高的在前)。

    `void_codes`:判成这些 code 等于「什么也没判出来」(fallback 自动算一个;skill 图谱
    还要把 X = 不是 skill 算进去)。压倒性地落在这里面时按「这一趟不作数」处理,见
    `finish()`;确认就是预期结果时用 `allow_degenerate` 放行(命令行 --allow-shrink)。

    两种模式,区别在于「旧缓存还算不算数」:
    - 增量(指纹没变):只判缓存里没有的那几条,`--max-new` 是上限,没判到的落 fallback。
    - 全量重判(指纹变了):旧结论整份作废,`--max-new` 不适用 —— 截断后提交会把完整的
      旧判定盖掉、大批节点变「待归类」,不可逆。判不完就保住旧缓存、下一轮接着判。

    两种模式都只写暂存文件(`staging_path`),正式缓存一律等调用方验收完新图再 `commit()`。
    """
    codes, names = load_raw(taxo)
    official = dict(codes)     # 进来时的正式缓存,判「这一轮有没有新东西可提交」
    base = set(codes)          # 正式缓存里已经有的那些(重判时这里是空的)
    stale = 0 if codes else stale_cache_size(taxo)
    migrating = bool(stale)
    stage = staging_path(taxo)
    void = void_codes | {taxo.fallback}
    # 这一趟在共享暂存里的身份:各人只改自己这一批,别人的进度原样留着。
    run_id = os.urandom(6).hex()
    # 续上上一轮判出来、还没提交的那些(指纹对不上的暂存会被 load_raw 当空的,顺手清掉)。
    # 续之前先按原批次各验各的:暂存里都是没走完质量判定的半成品(见 load_run_map)。
    part, pnames = load_raw(taxo, stage)
    kept_runs: list[list[str]] = []
    if part:
        # 正式缓存里已经有的 key 一律以正式缓存为准:暂存不记它基于哪一版正式缓存,
        # 拿它盖回去会让页面和缓存对不上。老格式暂存(整份落盘,含正式基线)也靠这一步
        # 把基线摘掉,否则基线会混进「这一批」的分母。
        clash = {n for n in part if n in base}
        stale_part = {n for n in clash if part[n] != official[n]}
        part = {n: c for n, c in part.items() if n not in clash}
        bad_ids: list[str] = []
        dropped = len(clash)
        if clash:
            log(f"  [{taxo.key}] 暂存里有 {len(clash)} 条正式缓存已经有了"
                f"({len(stale_part)} 条结论还不一样),以正式缓存为准,丢掉")
        for rid, g in load_run_map(stage, part).items():
            n_void = _void_bad([part[n] for n in g], void)
            if n_void and not allow_degenerate:
                bad_ids.append(rid)
                dropped += len(g)
                log(f"  [{taxo.key}] 暂存里有一批 {len(g)} 条、{n_void} 条落在 "
                    f"{sorted(void)} 上(上一趟没走完质量判定就被打断),不作数,"
                    f"这一轮重判")
                continue
            kept_runs.append(g)
            codes.update({n: part[n] for n in g})
            names.update({n: pnames.get(n, "") for n in g})
        if dropped:                       # 丢掉的当场从盘上抹掉,别留到下一轮
            _edit_stage(taxo, drop_ids=tuple(bad_ids))
    elif stage.exists():
        _edit_stage(taxo)                 # 指纹作废的那份自己就空了,顺手收掉
    resumed = {n for g in kept_runs for n in g}
    if migrating:
        log(f"  [{taxo.key}] 分类表改过,{stale} 条旧判定整份作废,本轮全量重判"
            f"(--max-new 不适用){f';续上暂存 {len(resumed)} 条' if resumed else ''}")

    names.update({n: nm for n, nm, _ in items})

    def finish() -> Verdicts:
        """收尾:判完了没?判出来的东西作不作数?作数也只是待提交。"""
        left = sum(1 for it in items if it[0] not in codes)
        if migrating and (left or not codes):
            why = (f"分类规则改过,全量重判还没做完(已判 {len(codes)} 条,"
                   f"还差 {left} 条:批次失败或模型漏项),进度已存盘,下次跑接着判")
            log(f"  [{taxo.key}] {why};正式缓存与旧图原样保留")
            return Verdicts(codes, False, migrating, left, reason=why)
        # 分母是这一趟自己判的那些:不含整份缓存,也不含从暂存续上的批次(那些已各验过),
        # 混在一起算会把整批失败稀释过关。
        mine = {n: c for n, c in codes.items() if n not in base and n not in resumed}
        n_void = _void_bad(list(mine.values()), void)
        if n_void and not allow_degenerate:
            # 不是判定结果,是这一趟坏了(提示词/模型/中转站)。只把自己这一批从暂存里抹掉:
            # 留着的话下一轮全命中、不再问模型;别的批次是别的趟的进度。
            _edit_stage(taxo, drop_ids=(run_id,))
            share = "全" if n_void == len(mine) else f"{n_void}/{len(mine)} 条"
            why = (f"{'重判' if migrating else '本轮新判'}结果 {share}落在 "
                   f"{sorted(void)} 上(等于什么也没判出来),这一趟不作数,下次重判")
            log(f"  [{taxo.key}] {why};正式缓存与旧图原样保留")
            return Verdicts(codes, False, migrating, n_void, reason=why)
        # 这一轮不发布(基线被别人换过)时把自己判的并回暂存(见 _restash)。
        unpublished = {n: c for n, c in codes.items() if n not in base}
        keep = (lambda snap=dict(unpublished), nm=dict(names):
                _restash(taxo, snap, nm, run_id))
        if not migrating and codes == official:
            # 「有没有新东西可提交」按内容比,不比条数:「盖掉一条又补进一条」条数一样。
            return Verdicts(codes, True, False, left, keep_fn=keep)
        log(f"  [{taxo.key}] {len(codes)} 条待提交(新图验收通过后才换上正式缓存)")
        ready, kept = dict(codes), dict(names)
        return Verdicts(codes, True, migrating, left,
                        lambda: _promote(taxo, ready, kept),
                        # 「这一趟不作数」= 摘掉自己那一批,不是 unlink 整份暂存。
                        lambda: _edit_stage(taxo, drop_ids=(run_id,)),
                        keep_fn=keep)

    pending = [it for it in items if it[0] not in codes]
    if max_new is not None and len(pending) > max_new and not migrating:
        log(f"  [{taxo.key}] 待判 {len(pending)} 条,本轮只判前 {max_new} 条(按热度)")
        pending = pending[:max_new]
    if not pending:
        log(f"  [{taxo.key}] 全部命中缓存({len(codes)} 条)")
        return finish()

    model = model or default_model()
    valid = {c.code for c in taxo.cats}
    log(f"  [{taxo.key}] 新判 {len(pending)} 条,模型 {model},{workers} 并发")

    def run(chunk: list[tuple[str, str, str]]) -> dict[str, str] | None:
        lines = "\n".join(
            f"{i}. {nm} :: {(sm or '(无简介)')[:140]}"
            for i, (_n, nm, sm) in enumerate(chunk))
        prompt = _PROMPT.format(
            item_zh=taxo.item_zh, table=taxo.prompt_table(), fallback=taxo.fallback,
            extra=(taxo.extra_rules + "\n") if taxo.extra_rules else "", items=lines)
        try:
            got = _parse(_llm(prompt, model))
        except Exception as e:                      # 单批失败不该带崩整轮
            log(f"  [{taxo.key}] 一批失败({type(e).__name__}: {e}),留到下次")
            return None
        return {chunk[i][0]: c for i, c in got.items()
                if 0 <= i < len(chunk) and c in valid}

    def stash() -> None:
        """把这一趟自己新判的那些并进共享暂存(不整份覆盖;续上来的批次在盘上有自己的身份)。"""
        _edit_stage(taxo, put={n: codes[n] for n in codes if n not in base},
                    put_id=run_id, names=names)

    def do_round(todo: list[tuple[str, str, str]]) -> None:
        """判一轮 todo,结果并进 codes 并落到暂存文件。

        一批「没抛异常」不等于「这批判完了」(模型漏项、输出截断、id 重复、code 在表外):
        漏项要和抛异常一样记下来,不许当成功批次。
        """
        batches = [todo[i:i + batch] for i in range(0, len(todo), batch)]
        done, saved = 0, len(codes)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for chunk, got in zip(batches, ex.map(run, batches)):
                if got is not None:
                    codes.update(got)
                    short = sum(1 for it in chunk if it[0] not in got)
                    if short:
                        log(f"  [{taxo.key}] 一批只回了 {len(chunk) - short}/"
                            f"{len(chunk)} 条(模型漏项/被截断),缺的留到下一轮")
                done += 1
                # 只在真判出新东西时落盘;落的始终是暂存文件。
                if len(codes) > saved and (done % 5 == 0 or done == len(batches)):
                    stash()                      # 中途落盘:被打断也不白跑
                    saved = len(codes)
                    log(f"  [{taxo.key}] {done}/{len(batches)} 批,已判 {len(codes)} 条")
        if len(codes) > saved:
            stash()

    do_round(pending)
    if migrating:
        # 漏的那些再问一轮(只问缺的)。补不齐也绝不放宽 finish() 的完成判据。
        for _ in range(_RESIGN_RETRIES):
            todo = [it for it in items if it[0] not in codes]
            if not todo:
                break
            log(f"  [{taxo.key}] 还差 {len(todo)} 条没拿到判定,补判一轮")
            do_round(todo)

    # 完成 = 每一条都拿到了有效 code,不是「没有批次抛异常」。
    return finish()


def _promote(taxo: Taxonomy, codes: dict[str, str], names: dict[str, str]) -> None:
    """把这一轮的判定换成正式缓存(rename 是原子的),再把它们从共享暂存里摘掉。

    只由 `Verdicts.commit()` 调 —— 判完并且新图验收通过、页面落盘之后。

    清暂存 ≠ 删暂存文件(那会带走别的 writer 还没提交的进度):`_edit_stage` 每次都会摘掉
    「正式缓存已经有的 key」,这里传空就等于只摘自己刚提交的那些。

    `save_cache` 一成功就算提交完成,清暂存失败不许抛出去:调用方把 `commit()` 的任何异常
    都理解成「缓存没提交」并回滚页面,那会制造「缓存新、页面旧」的半提交。
    """
    save_cache(taxo, codes, names)
    _edit_stage(taxo)
