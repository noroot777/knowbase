# -*- coding: utf-8 -*-
"""日报:把一段时间里生产出来的内容(公众号、大V观点、RSS、视频…)写成一份综述。

硬约束在 `docs/decisions/daily.md` 第一节 —— 改这块之前先读那一份。

- 素材取自 kb.db 的 documents,不认识任何具体来源。
- 窗口按生产时间(`published`)算,不按入库时间;从上一份日报的截止时刻(记在它
  自己 frontmatter 的 `window_until`)接到这一次的生成时刻,不是自然日。
- 产物是 `<vault>/daily/YYYY-MM-DD.md`,不进 kb.db(重建索引不该弄丢日报);这个目录
  不在 `kb.config.sources()` 的任何一棵树下,日报不会成为下一份的素材。
- 「上报过没有」按账本判(`daily_carried` 表):没带走的留在队列里下一份接着带,
  条数上限是限流不是丢弃线。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import date as Date
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from kb import daily_carry as carry
from kb import daily_refs
from kb import config
from kb.config import PRIMARY_SOURCE_NAMES
from kb.daily_carry import STAMP, commit_lock, mark_carried, parse_ts, release
from kb.daily_gain import material_sig, pending  # noqa: F401  (搬出去的两个口径,
# `daily.pending` / `daily.material_sig` 这类既有写法照旧可用;见 daily_gain 的说明)
from kb.daily_excerpt import excerpt as _excerpt
from kb.daily_materials import material_view
from kb.daily_prompt import PROMPT, late_section
from kb.daily_carry import UNCARRIED as _UNCARRIED
# 自己不用,只为 `daily.SEED_DAY` 这类写法照旧可用。noqa 得在它自己那一行上。
from kb.daily_carry import SEED_DAY  # noqa: F401
from kb.daily_carry import day_key as _day_key
from kb.daily_page import REF_SEP as _REF_SEP
from kb.daily_page import carried_keys as _carried_keys
from kb.daily_page import material_rows as _material_rows
from kb.daily_page import material_text as _material_text
from kb.daily_page import doc_key as _doc_key
from kb.daily_page import md_dest as _md_dest
from kb.daily_page import md_text as _md_text
from kb.daily_page import md_title as _md_title
from kb.daily_page import queue_tail as _queue_tail
from kb.daily_overwrite import (          # 覆盖授权那一套,见那个模块的模块头
    Approval as Approval,
    OverwriteRefused as OverwriteRefused,
    check_overwrite,
    file_version,
    report_version as report_version,
)
from kb.scanner import parse_frontmatter
from kb.source_types import SOURCE_TYPES
from kb.store import promo_exclude_sql

# 一份日报最多带多少条素材进 prompt(超出的取最新那批,日报里写明「另有 N 条未纳入」)。
# 必须大于窗口内候选的日进水量,否则挤出去的条目落进补录桶、积压自己涨;上界由模型
# 吃得下多少定。别拿「要点桶的空席借给补录」代替:补录一节的出稿长度有上限。
MAX_ITEMS = 260
LATE_ITEMS = 60         # 补录那一段最多带多少条
# 补录席位里保底留给发布得最早、快要被 BACKLOG_DAYS 挡掉的那几条,免得它们一直排不上。
LATE_DRAIN = 10
# 补录最多往回捡多久发布的内容。编辑口径,不是限流:超出的不算候选,也不计进 `late_total`。
BACKLOG_DAYS = 30
EXCERPT = 400           # 每条素材的摘要上限(字符)
DIR_NAME = 'daily'
# 只有在一份日报都没有、接不上任何截止时刻时回溯多久(天)。
FIRST_DAYS = 1

# 来源名 → 人话。feed 类来源的标签跟着 SOURCE_TYPES 走,其余几棵树是固定的。
_SOURCE_LABEL = {
    'dr-gzh': '公众号', 'gzh': '公众号', 'dr': 'AI 日报',
    'dr-youtube-dig': 'YouTube 视频',
    **{k: v.label for k, v in SOURCE_TYPES.items()},
}


def report_dir() -> Path:
    return config.vault_root() / DIR_NAME


def _label(source: str) -> str:
    return _SOURCE_LABEL.get(source, source)


@dataclass
class Material:
    """一次取材的结果。`late` 是"发布得更早、这一轮才入库"的那批。"""
    items: list[dict] = field(default_factory=list)
    total: int = 0
    late: list[dict] = field(default_factory=list)
    late_total: int = 0

    def all(self) -> list[dict]:
        return [*self.items, *self.late]

    def __bool__(self) -> bool:
        return bool(self.items or self.late)


def _label_window(since: datetime, until: datetime) -> str:
    same = since.date() == until.date()
    return (f"{since:%Y-%m-%d %H:%M} 至 {until:%H:%M}" if same
            else f"{since:%Y-%m-%d %H:%M} 至 {until:%Y-%m-%d %H:%M}")


# `mine_at` / `mine_sig` = 正在写的那一份自己上一版带走它的时刻和当时的素材指纹。
# 放在同一次读里:`pending` 不必补一次查询(两个读取时刻拼出来的数会自相矛盾)。
_FIELDS = ('SELECT d.path,d.source,d.title,d.account,d.published,d.url,d.summary,'
           'd.indexed_at,'
           ' (SELECT c.carried_at FROM daily_carried c WHERE c.path=d.path) AS mine_at,'
           ' (SELECT c.material_sig FROM daily_carried c WHERE c.path=d.path) AS mine_sig'
           ' FROM documents d WHERE ')


def _scope() -> tuple[str, list]:
    """所有取材共用的口径:只看非衍生来源(条目化产物与原文是同一批内容)+ 挡掉
    hard 软广(跟检索共用 `promo_exclude_sql`)。"""
    names = ','.join('?' * len(PRIMARY_SOURCE_NAMES))
    return f'd.source IN ({names}) AND {promo_exclude_sql("d")}', list(PRIMARY_SOURCE_NAMES)


def _enrich(conn, row, when: datetime | None, late: bool) -> dict:
    doc = dict(row)
    # 这两列只给 `pending` 用,不许留在素材字典里:它要喂给 `material_sig`,多一个键指纹就变。
    doc.pop('mine_at', None)
    doc.pop('mine_sig', None)
    doc['when'] = when
    doc['late'] = late
    doc['entities'] = [e[0] for e in conn.execute(
        'SELECT entity FROM entities WHERE path=? LIMIT 8', (doc['path'],))]
    doc['topics'] = [t[0].split('/', 1)[-1] for t in conn.execute(
        "SELECT tag FROM doc_tags WHERE path=? AND tag LIKE 'topic/%'", (doc['path'],))]
    # 没提取过的文档没有 summary:拿正文开头顶上(见 `daily_excerpt`)。
    doc['excerpt'] = ((doc['summary'] or '').strip()
                      or _excerpt(conn, config.vault_root(), doc['path'], EXCERPT))[:EXCERPT]
    return doc


def _select(conn, since: datetime, until: datetime,
            day: str) -> tuple[list, list]:
    """两个桶各自的候选(已解析时间、未取摘要),返回 (要点候选, 补录候选)。
    `collect` 和 `pending` 的唯一口径;两个桶都只看账本里没有的条目。

    SQL 只按日期前缀粗筛(两头各放一天),精确判断在 Python 里按解析出的时间做 ——
    库里几种时间写法没法用字符串比大小(见 `parse_ts`)。补录候选已经排好序,
    `[:LATE_ITEMS]` 就是该带走的那一批。
    """
    where, args = _scope()
    args = [*args, day]
    lo = (since.date() - timedelta(days=1)).isoformat()
    hi = (until.date() + timedelta(days=1)).isoformat()
    picked = []
    for row in conn.execute(_FIELDS + where + _UNCARRIED
                            + ' AND substr(d.published,1,10) BETWEEN ? AND ?',
                            [*args, lo, hi]):
        when = parse_ts(row['published'])
        if when and since < when <= until:
            picked.append((when, row))
    picked.sort(key=lambda p: p[0], reverse=True)

    # 补录:发布在窗口之前(或没有发布时间)、还没被带走过。判据是账本,不是 `indexed_at`。
    floor = until - timedelta(days=BACKLOG_DAYS)
    pool = []
    for row in conn.execute(_FIELDS + where + _UNCARRIED
                            + " AND (d.published='' OR substr(d.published,1,10) >= ?)",
                            [*args, floor.date().isoformat()]):
        when = parse_ts(row['published'])
        if when is None or (floor < when <= since):
            pool.append((when, row))
    # 新的在前;末尾几个席位留给发布得最早的(见 LATE_DRAIN)。没有发布时间的按最新排。
    pool.sort(key=lambda p: p[0] or until, reverse=True)
    head = pool[:max(0, LATE_ITEMS - LATE_DRAIN)]
    rest = pool[len(head):]
    tail = rest[len(rest) - LATE_DRAIN:] if LATE_DRAIN else []
    return picked, head + tail + rest[:len(rest) - len(tail)]


def collect(conn, since: datetime, until: datetime, limit: int | None = None,
            day: str | None = None) -> Material:
    """取这一份日报该带走的素材。`day` 缺省是 until 那一天。`limit` 缺省在调用时取
    `MAX_ITEMS`,不写成形参默认值。"""
    cap = MAX_ITEMS if limit is None else limit
    picked, late = _select(conn, since, until, _day_key(day, until))
    return Material(
        items=[_enrich(conn, row, when, False) for when, row in picked[:cap]],
        total=len(picked),
        late=[_enrich(conn, row, when, True) for when, row in late[:LATE_ITEMS]],
        late_total=len(late))


# ── 上报账本 ───────────────────────────────────────────────────────────────────


def _report_chain() -> list[carry.PastReport]:
    """已有的日报:每一份的窗口、日期和实际带走的素材,按截止时刻升序。

    读不出窗口的跳过。不设条数上限:砍掉最老的几份会让它们报过的内容重新变成候选。
    """
    chain = []
    root = report_dir()
    for path in sorted(root.glob('*.md')) if root.is_dir() else []:
        try:
            meta, body = parse_frontmatter(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        since = parse_ts(meta.get('window_since'))
        until = parse_ts(meta.get('window_until'))
        if since and until and since < until:
            chain.append(carry.PastReport(
                since, until, str(meta.get('date') or path.stem),
                frozenset(_carried_keys(body)), _material_rows(body),
                _material_text(body),
                _plain_paths(meta.get('carried_plain'))))
    chain.sort(key=lambda c: c.until)
    return chain


def _plain_paths(value) -> tuple:
    """frontmatter 里那份「带走的无链接素材」名单(`_page` 写的,拿来盖章)。只收字符串
    成员;读不出就是空名单。"""
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(v.strip() for v in value if isinstance(v, str) and v.strip())


def _seed_args(first_days: int = FIRST_DAYS, now: datetime | None = None) -> tuple:
    """盖章要的那几样东西。在这边读好再传下去:账本那边不认识 vault,两个模块不互相 import。"""
    return (_report_chain, _doc_key,
            max(1, int(first_days or FIRST_DAYS)),
            (now or datetime.now()).replace(microsecond=0))


def _ensure_ledger(conn, first_days: int = FIRST_DAYS,
                   now: datetime | None = None) -> str:
    """启用账本那一次的一次性盖章(判据和理由都在 `daily_carry.seed_locked`)。"""
    return carry.ensure_ledger(conn, *_seed_args(first_days, now))


def _material(items: list[dict]) -> str:
    lines = []
    for i, d in enumerate(items, 1):
        mark = f"补录·发布于 {d['when']:%m-%d %H:%M}" if d['late'] and d['when'] else \
               '补录·无发布时间' if d['late'] else f"{d['when']:%m-%d %H:%M}"
        head = f"{i}. [{mark}|{_label(d['source'])}·{d['account'] or '未署名'}] {d['title']}"
        tail = []
        if d['entities']:
            tail.append('涉及: ' + '、'.join(d['entities'][:6]))
        if d['topics']:
            tail.append('主题: ' + '、'.join(d['topics'][:4]))
        lines.append(head + '\n   ' + (d['excerpt'] or '(无摘要)')
                     + ('\n   ' + ';'.join(tail) if tail else ''))
    return '\n'.join(lines)


def _link_refs(body: str, shown: list[dict]) -> str:
    r"""把模型写的出处编号变成指向原文的链接,写进文件(日报是拿走就读的产物)。

    链接文字保留方括号并转义(`[\[18\]](url)`,否则 Obsidian 把 `[[18]]` 当 wikilink)。
    编号对不上素材或素材没有 url 时原样留着;哪些方括号算出处由 `kb.daily_refs` 裁决。
    """
    links = {}
    for i, d in enumerate(shown, 1):
        if d.get('url'):
            links[str(i)] = (
                _md_dest(d['url']),
                _md_title(f"{d['title']} — {_label(d['source'])}·{d['account'] or '未署名'}"))
    return daily_refs.link_refs(body, links)


def _page(since: datetime, until: datetime, mat: Material, body: str,
          model: str, sync_issues: list[dict] | None = None,
          taken: datetime | None = None) -> str:
    shown = mat.all()
    counts: dict[str, int] = {}
    for d in shown:
        counts[_label(d['source'])] = counts.get(_label(d['source']), 0) + 1
    # 没同步成功的项必须写进文件本身(面板上的提示留不住)。措辞一律「项」不「来源」:
    # 入库那一段不属于任何来源(`daily_run.DIGEST_LABEL`)。
    issues = [f"{i.get('label') or i.get('channel')}：{i.get('detail') or '未完成'}"
              for i in (sync_issues or [])]
    meta = {
        'type': 'daily-report', 'date': until.date().isoformat(),
        'window_since': since.strftime(STAMP), 'window_until': until.strftime(STAMP),
        'docs': len(mat.items), 'total': mat.total,
        'late': len(mat.late), 'late_total': mat.late_total,
        'sources': counts, 'model': model,
        'generated': datetime.now().strftime('%Y-%m-%d %H:%M'),
        # 取材快照(秒精度):「这一份的输入定下来」的那一刻,不是出稿完成的 `generated`。
        'collected': (taken or datetime.now()).strftime(STAMP),
    }
    if issues:
        meta['sync_failed'] = issues
    # 带走的素材里没有 url 的那几条的路径 —— 它们唯一的身份来源(见
    # `daily_carry.seed_locked`)。有 url 的不记;路径裸取,取不到当场抛,不许用 `.get()`。
    plain = [d['path'] for d in shown if not d['url']]
    if plain:
        meta['carried_plain'] = plain
    refs = '\n'.join(
        f"{i}. [{_md_text(d['title'])}]({_md_dest(d['url'])})"
        f"{_REF_SEP}{_label(d['source'])}·{d['account'] or '未署名'}"
        f"{' · 补录' if d['late'] else ''}"
        if d['url'] else
        f"{i}. {d['title']}{_REF_SEP}{_label(d['source'])}·{d['account'] or '未署名'}"
        f"{' · 补录' if d['late'] else ''}"
        for i, d in enumerate(shown, 1))
    tail = _queue_tail(docs=len(mat.items), total=mat.total,
                       late=len(mat.late), late_total=mat.late_total)
    head = (f'# 日报 · {until:%Y-%m-%d}\n\n'
            f'> 覆盖 {_label_window(since, until)} 发布的内容(按发布时间,不是抓取时间)。\n\n')
    if issues:
        head += (f'> **本轮有 {len(issues)} 项没有完成**,'
                 '以下内容只来自已经入库的素材:\n'
                 + ''.join(f'> - {t}\n' for t in issues) + '\n')
    return ('---\n' + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + '---\n\n'
            + head + f'{_link_refs(body.strip(), shown)}\n\n'
            f'## 素材清单({len(shown)} 条)\n\n{refs}{tail}\n')


def _write(path: Path, text: str) -> None:
    """同目录唯一临时文件 + rename:写到一半失败时,昨天那份日报逐字节不变。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + '.', suffix='.tmp')
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def next_window(first_days: int = FIRST_DAYS,
                now: datetime | None = None) -> tuple[datetime, datetime]:
    """(since, until)。起点是上一份日报的截止时刻,隔多久都照接。

    - 算起点时跳过「今天这一份」:重新生成今天的日报要的是完整一天。
    - 没有「最长回溯几天」的上限:上限挪掉的那段内容再也进不了任何日报(素材太多由
      `collect` 限量)。只有一份日报都没有时才回溯 `first_days` 天。
    """
    until = (now or datetime.now()).replace(microsecond=0)
    today = until.date().isoformat()
    marks = [parse_ts(r.get('window_until')) for r in reports() if r['date'] != today]
    marks = [m for m in marks if m and m < until]
    return (max(marks) if marks else
            until - timedelta(days=max(1, int(first_days or FIRST_DAYS)))), until


def generate(since: datetime | None = None, until: datetime | None = None,
             first_days: int = FIRST_DAYS, model=None, progress=None,
             sync_issues: list[dict] | None = None,
             approval: Approval | None = None) -> dict:
    """生成一份日报并落盘,返回 {date, since, until, docs, total, late, path, model}。

    - 素材为空抛 LookupError(不是失败,是「这段时间没有新内容」),不拿空日报盖旧的。
    - `sync_issues`:这一轮没同步成功的项,原样写进日报。
    - `approval`:用户批准覆盖的那一天那一版(`kb.daily_overwrite`,`None` = 没有人
      可问那一档),对不上抛 `OverwriteRefused`。
    """
    from kb import llm, llm_stages, store

    if since is None or until is None:
        auto_since, auto_until = next_window(first_days)
        since, until = since or auto_since, until or auto_until
    if since >= until:
        raise ValueError('日报的起始时刻必须早于截止时刻')
    day = until.date().isoformat()
    # 早一道,省掉那次模型钱;真正的那一道在落盘那一段里。
    check_overwrite(day, approval)
    conn = store.connect()
    try:
        _ensure_ledger(conn, first_days, until)
        mat = collect(conn, since, until, day=day)
    finally:
        conn.close()
    if not mat:
        raise LookupError(f'{_label_window(since, until)} 没有未上报过的新内容,先同步再生成日报')
    # 取材快照就是这一刻:模型请求期间入库的文章这一份没看见过。
    taken = datetime.now()
    picked = model or llm_stages.stage_model('daily')
    shown = mat.all()
    if progress:
        progress(f'正在让模型综合 {len(shown)} 条内容')
    body = llm.chat(PROMPT.format(range_label=_label_window(since, until),
                                  n=len(shown), items=_material(shown),
                                  late_section=(late_section(len(mat.late))
                                                if mat.late else '')),
                    picked, max_tokens=8192, timeout=600)
    if not body.strip():
        raise RuntimeError('模型返回了空日报,请稍后重试或换一个模型')
    path = report_dir() / f'{day}.md'
    out = {'date': day, 'since': since.strftime(STAMP),
           'until': until.strftime(STAMP), 'path': str(path), 'docs': len(mat.items),
           'total': mat.total, 'late': len(mat.late), 'model': str(picked)}
    # 放回 + 落盘 + 记账是一段,和「放回 + 删文件」互斥(commit_lock)。顺序让失败一律
    # 倒向「多报一遍」:先放回上一版的章(否则落选的素材章还在、文件里却没有,两头
    # 落空),再落盘,最后盖章(落盘失败而章已盖上,这批素材就再也选不到)。
    with commit_lock():
        # 真正那一道闸:和放回、落盘同在 `commit_lock` 里,核对的才是要被替换的那一份。
        check_overwrite(day, approval)
        conn = store.connect()
        try:
            release(conn, day)
            _write(path, _page(since, until, mat, body, str(picked),
                               sync_issues, taken))
            try:
                # 指纹按真送进模型的那一份(`shown`)算。
                out['carried'] = mark_carried(
                    conn, day, [d['path'] for d in shown],
                    {d['path']: material_sig(d) for d in shown})
            except (sqlite3.Error, OSError) as e:  # 日报已经在盘上了,别带崩这一轮
                out['carry_error'] = str(e)
                if progress:
                    progress(f'日报已生成,但上报记录没写进库({e});'
                             '这一天的素材会在下一份日报里重复出现一遍')
        finally:
            conn.close()
    return out


# ── 已生成的日报 ────────────────────────────────────────────────────────────────

def _entry(path: Path, with_body: bool = False) -> dict:
    meta, body = parse_frontmatter(path.read_text(encoding='utf-8'))
    issues = meta.get('sync_failed')
    out = {'date': str(meta.get('date') or path.stem), 'docs': int(meta.get('docs') or 0),
           'total': int(meta.get('total') or 0), 'late': int(meta.get('late') or 0),
           'model': str(meta.get('model') or ''),
           'generated': str(meta.get('generated') or ''),
           # 覆盖确认认这个版本,不认「生成于」(见 `kb.daily_overwrite`);算不出来给空串。
           'version': file_version(path),
           'sources': meta.get('sources') if isinstance(meta.get('sources'), dict) else {},
           'window_since': str(meta.get('window_since') or ''),
           'window_until': str(meta.get('window_until') or ''),
           'sync_failed': [str(t) for t in issues] if isinstance(issues, list) else []}
    if with_body:
        out['body'] = body
        out['late_total'] = meta.get('late_total') if type(meta.get('late_total')) is int else None
        out['material_view'] = material_view(body, meta)
    return out


def _path_for(day: str) -> Path:
    """按日期取文件路径。日期先过 fromisoformat —— 它同时是校验:
    这个值来自 HTTP 参数,不校验就等于把整个 vault 变成可读的。"""
    return report_dir() / f'{Date.fromisoformat(day).isoformat()}.md'


def reports(limit: int = 60) -> list[dict]:
    root = report_dir()
    if not root.is_dir():
        return []
    out = []
    for path in sorted(root.glob('*.md'), reverse=True)[:limit]:
        try:
            out.append(_entry(path))
        except (OSError, ValueError):
            continue            # 手工放进来的文件不该让整个列表打不开
    return out


def report(day: str) -> dict | None:
    path = _path_for(day)
    return _entry(path, with_body=True) if path.is_file() else None


def delete(day: str) -> bool:
    """删一份日报,顺带把它带走的条目放回队列。

    先放回、再删文件(反过来失败时那批内容两头落空)。整段和生成互斥,锁要连
    `is_file()` 一起圈进去。
    """
    from kb import store

    path = _path_for(day)
    with commit_lock():
        if not path.is_file():
            return False
        conn = store.connect()
        try:
            # 先启用账本再放回:这一份带走过什么只写在它自己的文件里,删了再启用会把
            # 那批内容记成 `#seed` 永久写死。已持 `commit_lock`,走不取锁的入口。
            carry.seed_locked(conn, *_seed_args())
            release(conn, Date.fromisoformat(day).isoformat())
        finally:
            conn.close()
        path.unlink()
    return True
