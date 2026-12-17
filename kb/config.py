# -*- coding: utf-8 -*-
"""全局配置:vault 路径、数据库位置、来源定义。

设计原则:所有"哪里有内容"的知识集中在这一个文件;
新增一种来源(博客/RSS/播客)只需在 `builtin_sources` 加一项。
"""

from __future__ import annotations

import json
import os
import re
import sys
import uuid
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from kb.source_types import feed_types

# ── 路径 ──────────────────────────────────────────────────────────────────────
# 路径一律在用的时候问下面这几个函数(环境变量 `KB_VAULT_ROOT` / `KB_DATA_DIR` /
# `KB_VIDEOS_ROOT`)。不许在模块级存成常量,也不许当参数缺省值;测试换路径只走 `sandbox`。
_sandbox: dict = {}


def _path(name: str, env: str, default) -> Path:
    if name in _sandbox:
        return _sandbox[name]
    return Path(os.environ.get(env) or default()).expanduser()


def vault_root() -> Path:
    """obs vault 根。"""
    return _path("vault_root", "KB_VAULT_ROOT", lambda: Path.home() / "obs" / "new-start")


def data_dir() -> Path:
    """项目数据目录(索引数据库等,不进 git)。"""
    return _path("data_dir", "KB_DATA_DIR",
                 lambda: Path(__file__).resolve().parent.parent / "data")


def db_path() -> Path:
    return data_dir() / "kb.db"


def videos_root() -> Path:
    return _path("videos_root", "KB_VIDEOS_ROOT",
                 lambda: Path.home() / "code/daily-report/videos")


class sandbox:
    """把路径(和来源清单)换到别处,退出时原样换回 —— 测试隔离数据的唯一入口。

    `with sandbox(data_dir=tmp, vault_root=tmp / "vault"):`,或者照 `unittest.mock` 的
    patcher 那样 `start()` / `stop()`(`addCleanup(box.stop)`)。没给的那几样不动;可以嵌套。
    """

    def __init__(self, *, data_dir=None, vault_root=None, videos_root=None, sources=None):
        self._set = {name: Path(value) for name, value in (
            ("data_dir", data_dir), ("vault_root", vault_root), ("videos_root", videos_root))
            if value is not None}
        if sources is not None:
            self._set["sources"] = sources
        self._before: dict | None = None

    def start(self) -> "sandbox":
        self._before = dict(_sandbox)
        _sandbox.update(self._set)
        return self

    def stop(self) -> None:
        if self._before is not None:
            _sandbox.clear()
            _sandbox.update(self._before)
            self._before = None

    __enter__ = start

    def __exit__(self, *exc) -> None:
        self.stop()


# 本地 embedding 模型(bge-m3:中英混合效果好,1024 维 dense)
EMBEDDING_MODEL = "BAAI/bge-m3"
EMBEDDING_DIM = 1024

# 模型跑在子进程里(MPS 显存池只涨不退,见 kb/embed_worker.py)。空闲这么多秒后子进程
# 自杀;设 0 或负数 = 不自动回收。
EMBED_IDLE_SECONDS = int(os.environ.get("KB_EMBED_IDLE_SECONDS", "600"))
# 应急开关:置 1 退回「模型加载在本进程」,代价是这个进程的内存再也降不下来。
EMBED_IN_PROCESS = os.environ.get("KB_EMBED_IN_PROCESS", "") == "1"
# 一批编码的「B × token 数²」预算,管的是注意力张量那一笔(单位是 B×L² 的乘积)。
# 8×768² 是内存/速度曲线的拐点;只在长 chunk 上收紧批次。形状收拢见 kb/embed_worker.py。
EMBED_BATCH_BUDGET = int(os.environ.get("KB_EMBED_BATCH_BUDGET",
                                        str(8 * 768 * 768)))
# 单次编码请求最多等多久。防的是 worker 卡死:父进程会攥着锁,搜索和索引一起冻住。
EMBED_REQUEST_TIMEOUT = float(os.environ.get("KB_EMBED_REQUEST_TIMEOUT", "600"))


@dataclass
class Source:
    """一种内容来源(obs 里的一棵树)。"""
    name: str                 # 来源标识,与 frontmatter source 字段对应
    root: Path                # 扫描根目录
    # 该来源是否自带 entity/topic 标签(没有的走 Claude 提取)
    pre_tagged: bool = False
    # 跳过的子目录名(相对 root 的一级目录)
    skip_dirs: frozenset[str] = field(default_factory=frozenset)
    # 由其它来源条目化/转写出来的衍生树,内容与原文重叠:文章级枚举未指定来源时
    # 只看非衍生来源,实体级枚举不受影响
    derived: bool = False
    # 置 False = 停止收新内容,库里已有的一个都不动。要 `scanner.scan_all` 不再遍历它、
    # `store.remove_missing_documents` 豁免它的存量两处配合,否则存量会被当成已删整批清掉。
    enabled: bool = True


def builtin_sources(tree: Path) -> list[Source]:
    """内置那几棵树,根挂在 `tree`(vault 下的 `source/`)底下。"""
    return [
        *(Source(name=kind, root=tree / kind) for kind in feed_types()),
        Source(
            # claude-dr 生成的 AI 日报;deep-dives / _preview 不入库。
            # 已停用:只停「收新的」,存量照旧查得到,组名和别名一个都不动。
            name="dr",
            root=tree / "dr",
            skip_dirs=frozenset({"deep-dives", "_preview"}),
            enabled=False,
        ),
        Source(
            name="dr-gzh",
            root=tree / "dr-gzh",
        ),
        Source(
            name="dr-youtube-dig",
            root=tree / "dr-youtube-dig",
            pre_tagged=True,
            skip_dirs=frozenset({"_graph"}),  # 聚合页不是文档本体
        ),
        Source(
            # daily-report 视频原字幕的项目条目转写
            # (scripts/video_projects_export.py 产物,一个项目一个 md,自带标签)
            name="dr-video-projects",
            root=tree / "dr-video-projects",
            pre_tagged=True,
            derived=True,
        ),
        Source(
            # 公众号文章的工具/项目条目化
            # (scripts/gzh_projects_export.py 产物,一个工具一个 md,自带标签)
            name="dr-gzh-projects",
            root=tree / "dr-gzh-projects",
            pre_tagged=True,
            derived=True,
        ),
        Source(
            name="gzh",  # 实时 saver 的树(gzh_saver.py 产物,无 tags)
            root=tree / "gzh",
        ),
    ]


def sources() -> list[Source]:
    """全部来源,根按此刻的 vault 根算。"""
    if "sources" in _sandbox:
        return _sandbox["sources"]
    return builtin_sources(vault_root() / "source")


# 原始来源名(非衍生),文章级枚举未指定 source 时的默认扫描范围
PRIMARY_SOURCE_NAMES: list[str] = [s.name for s in builtin_sources(Path()) if not s.derived]

# ── 来源组 ────────────────────────────────────────────────────────────────────
# 同一内容域的原始来源 + 条目化衍生树打包成组:查"视频里的工具"必须同时覆盖
# dr-youtube-dig(概览摘要)和 dr-video-projects(逐工具条目),单选其一都会漏。
SOURCE_GROUPS: dict[str, list[str]] = {
    "gzh": ["dr-gzh", "dr-gzh-projects", "gzh"],
    "video": ["youtube", "dr-youtube-dig", "dr-video-projects"],
    "dr": ["dr"],
    **{kind: [kind] for kind in feed_types()},
}

# 组的自然语言别名(问答规划/工具参数里用户或模型可能给的写法)
SOURCE_ALIASES: dict[str, str] = {
    # 「微信」留着:界面上改叫绿泡泡了,用户问答里两种写法都可能给
    "公众号": "gzh", "微信": "gzh", "绿泡泡": "gzh", "wechat": "gzh", "公众号系": "gzh",
    "视频": "video", "视频系": "video", "youtube": "video", "yt": "video",
    "日报": "dr", "daily": "dr", "ai日报": "dr",
    "大v观点": "social", "大v": "social", "推特": "social", "x": "social",
    "rss订阅": "rss",
    # 「邮件简报」留着:界面上改叫「简报」了,而下面那一行是从 label 派生的,改名
    # 等于把老键删掉 —— 老写法会被当成具体来源名传进 SQL、静默得到空集。
    "邮件简报": "digest", "newsletter": "digest",
    **{spec.label.lower(): kind for kind, spec in feed_types().items()},
}

def expand_sources(value) -> list[str] | None:
    """把 source 参数归一成来源名列表:None=不过滤;组名/别名展开;
    具体来源名原样保留;列表逐项展开去重(保序)。未知名字原样传下去
    (SQL 过滤自然得到空集,比吞掉错误直观)。"""
    if value is None or value == "":
        return None
    items = value if isinstance(value, (list, tuple)) else [value]
    out: list[str] = []
    for it in items:
        key = str(it).strip()
        if not key:
            continue
        g = SOURCE_ALIASES.get(key.lower(), key.lower())
        if g in SOURCE_GROUPS:
            # 组名优先:"gzh"/"dr" 同时是来源名,但按组展开永远是超集,语义更符合意图
            out.extend(SOURCE_GROUPS[g])
        else:
            out.append(key)
    seen: set[str] = set()
    return [x for x in out if not (x in seen or seen.add(x))] or None


# ── 配置文件怎么读:没有 ≠ 读不出来 ─────────────────────────────────────────────

class ScheduleUnreadable(RuntimeError):
    """盘上那份定时配置读不出来(权限、介质、内容坏了)。不许当成「没开」:正确答案
    是「不知道」(见 `schedules.js`)。"""


def read_config_file(path, what: str) -> dict:
    """读一份 JSON 配置,并区分「没有」和「读不出来」。

    - 文件不在 = 还没设置过:返回 `{}`。
    - 空文件、权限/介质错、不是 UTF-8、不是合法 JSON、顶层不是对象 = 抛
      `ScheduleUnreadable`(0 字节只可能是写坏的残骸;`UnicodeDecodeError` 是
      `ValueError`,也要归进来,否则会穿到调度线程把另一条定时一起停掉)。
    """
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise ScheduleUnreadable(f'{what}读不出来({e})') from e
    except ValueError as e:                 # UnicodeDecodeError 走这条
        raise ScheduleUnreadable(f'{what}不是 UTF-8 文本({e})') from e
    if not text.strip():
        raise ScheduleUnreadable(f'{what}是个空文件(多半是上次保存写坏了)')
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ScheduleUnreadable(f'{what}内容坏了({e})') from e
    if not isinstance(data, dict):
        raise ScheduleUnreadable(f'{what}的内容不是一个配置对象')
    return data


def derive_config(what: str, build):
    """把「原样内容 → 带缺省值的设置」这一步的字段错误也归到 `ScheduleUnreadable`,
    否则它会穿到调度线程那层 `except Exception: pass`,把另一条健康的定时一起停掉。"""
    try:
        return build()
    except ScheduleUnreadable:
        raise
    except (TypeError, ValueError, AttributeError) as e:
        raise ScheduleUnreadable(f'{what}里有读不懂的字段({e})') from e


# 定时配置字段的口径,两条定时共用。缺字段 = 用缺省值;有字段但不合格 = 一律抛
# (由 `derive_config` 归一),不许放过去让界面说一套、实际跑另一套。
_CLOCK = re.compile(r'([01]\d|2[0-3]):[0-5]\d')
_DAY = re.compile(r'\d{4}-\d{2}-\d{2}')


def config_flag(d: dict, key: str, default: bool = False) -> bool:
    """开关:只认真正的 true / false。"""
    v = d.get(key, default)
    if isinstance(v, bool):
        return v
    raise ValueError(f'{key} 要的是 true 或 false,拿到 {v!r}')


def config_text(d: dict, key: str, default: str = '') -> str:
    """取一个字符串字段:缺键或空串才用缺省值,别的类型一律算读不懂(所以不写成
    `d.get(key) or default`)。"""
    if key not in d or d[key] == '' or d[key] is None:
        return default
    v = d[key]
    if isinstance(v, str):
        return v
    raise ValueError(f'{key} 要的是字符串,拿到 {v!r}')


def config_clock(d: dict, key: str, default: str) -> str:
    """每天几点:HH:MM。缺键/空串 = 缺省值。"""
    v = config_text(d, key, default)
    if _CLOCK.fullmatch(v):
        return v
    raise ValueError(f'{key} 要的是 HH:MM 时刻,拿到 {v!r}')


def _calendar_day(text: str) -> bool:
    """这一天日历上真的存在吗(`2026-99-99` 过得了 regex,而且比任何真实日期都大)。"""
    try:
        datetime.strptime(text, '%Y-%m-%d')
        return True
    except ValueError:
        return False


def config_day(d: dict, key: str) -> str:
    """哪一天:YYYY-MM-DD(日历上真的存在)。空 = 没有(还没跑过/没失败过)。"""
    v = config_text(d, key, '')
    if not v or (_DAY.fullmatch(v) and _calendar_day(v)):
        return v
    raise ValueError(f'{key} 要的是 YYYY-MM-DD 日期,拿到 {v!r}')


def config_stamp(d: dict, key: str) -> str:
    """到分的时刻:YYYY-MM-DDTHH:MM。空 = 没安排。要跟
    `datetime.now().isoformat(timespec='minutes')` 逐字可比(到期判据是字符串比大小)。"""
    v = config_text(d, key, '')
    if not v or (len(v) == 16 and v[10:11] == 'T' and _DAY.fullmatch(v[:10])
                 and _calendar_day(v[:10]) and _CLOCK.fullmatch(v[11:])):
        return v
    raise ValueError(f'{key} 要的是 YYYY-MM-DDTHH:MM 时刻,拿到 {v!r}')


def config_names(d: dict, key: str) -> list[str]:
    """一串名字(来源通道):必须是数组,元素必须是字符串。缺键/空 = 空数组。"""
    if key not in d or d[key] is None:
        return []
    v = d[key]
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return list(v)
    raise ValueError(f'{key} 要的是一串字符串,拿到 {v!r}')


#: 临时名撞上了重试几次。撞名只会来自残骸;不许无限重试。
_TMP_TRIES = 4


def write_config_file(path, data: dict) -> None:
    """原子替换着写一份 JSON 配置:保存失败时上一份原样留着。"""
    # 先序列化再碰磁盘:序列化失败时不留半截临时文件。
    blob = json.dumps(data, ensure_ascii=False, indent=1)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 临时名每次都是新的(并发保存不共用一个临时文件);用 O_EXCL 自己建而不用 mkstemp,
    # 权限才照常过 umask。撞名说明那个文件不是自己的:换名重来,不许删它。
    # 别的 `OSError`(满盘、没权限、目录没了)照旧往上抛。
    for _ in range(_TMP_TRIES):
        tmp = path.with_name(f'{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError(f'连着 {_TMP_TRIES} 个临时名都被占着:{tmp}')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(blob)
        os.replace(tmp, path)
    except OSError:
        # 失败就把残骸带走,然后抛原来那个异常:清理自己再失败也不许顶掉病因。
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


_announced: dict[str, str] = {}


def announce_config_issue(what: str, reason: str) -> None:
    """定时线程读不出配置时留一句话;`reason` 空串 = 又读得出来了。只在状态变化时说。"""
    if _announced.get(what, '') == reason:
        return
    _announced[what] = reason
    from datetime import datetime
    print(f'[{datetime.now().strftime("%m-%d %H:%M:%S")}] '
          + (reason or f'{what}又读得出来了,定时照常'), file=sys.stderr, flush=True)
