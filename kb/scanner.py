# -*- coding: utf-8 -*-
"""扫描 obs vault,解析每篇 md 的 frontmatter 与正文。

产出 Doc 对象流,供索引层消费。增量逻辑靠 content_hash:
文件内容没变的文档,索引层直接跳过。
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import yaml

from kb import config
from kb.config import Source
from kb.scan_evidence import DocumentEvidence, capture
from kb.scan_status import ScanReport, stat_signature


@dataclass
class Doc:
    path: str                # 相对 vault 根的路径(索引主键)
    source: str              # 来源标识
    title: str
    account: str             # 公众号名/频道名
    published: str
    url: str
    tags: list[str] = field(default_factory=list)
    body: str = ""           # 去 frontmatter 后的正文
    content_hash: str = ""
    meta: dict = field(default_factory=dict)  # 完整 frontmatter(project/kind/summary 等)
    body_version: str = ""
    scan_evidence: DocumentEvidence | None = None


_FM_RE = re.compile(r"\A---\n(.*?)\n---\n?", re.S)

# frontmatter 的 YAML 只有这一种读法(`parse_frontmatter` 和 `_doc_from_file` 的校验都
# 过它)。用 libyaml:纯 Python 的 SafeLoader 扫全库慢一个数量级,待处理数查询会超时;
# 两版结果一致,已知差别只有 `键:<Tab>值` libyaml 读得出、纯 Python 版报错。没装 libyaml
# 就退回纯 Python 版,同一台机器上仍只有一种读法。
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_frontmatter_yaml(block: str):
    """读 frontmatter 那一段 YAML。出错照常抛 `yaml.YAMLError`,吞不吞由调用方定。"""
    return yaml.load(block, Loader=_YAML_LOADER)

# wiki 双链与图谱尾区只是阅读层装饰(linkify 后处理产物),索引/向量必须
# 看到与 linkify 前完全一致的正文:[[页|原文]]→原文,[[页]]→页,
# <!-- kb-graph --> 之后整段丢弃。这保证 linkify 不改变 chunk 与 embedding。
_GRAPH_FOOTER_RE = re.compile(r"\n<!-- kb-graph -->.*\Z", re.S)
_WIKILINK_RE = re.compile(r"\[\[([^\[\]|]+)\|([^\[\]]+)\]\]|\[\[([^\[\]|]+)\]\]")


def normalize_body(body: str) -> str:
    """索引视角的正文:剥掉双链语法与图谱尾区。"""
    body = _GRAPH_FOOTER_RE.sub("", body)
    return _WIKILINK_RE.sub(lambda m: m.group(2) or m.group(3), body)


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """拆 frontmatter 和正文。没有 frontmatter 时返回 ({}, 全文)。"""
    m = _FM_RE.match(text)
    if not m:
        return {}, text
    try:
        fm = load_frontmatter_yaml(m.group(1)) or {}
        if not isinstance(fm, dict):
            fm = {}
    except yaml.YAMLError:
        fm = {}
    return fm, text[m.end():]


def file_hash(text: str) -> str:
    """一份 md 文件的指纹,`documents.content_hash` 存的就是它。口径只有这一份:索引判
    「要不要重建」(`store.doc_needs_reindex`)、回写后刷新、提取结果落库前确认「索引已经
    扫过当前这份 md」(`extract._require_current_input`)都按它。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def read_md_text(full: Path) -> str:
    """读一份 md 的文本,解码一律 `errors="replace"`。`body_version` 按读到的文本算,报
    版本和落库前再算的两处必须同一种解码,否则一个坏字节就让好收藏被误拒成「原文已更新」。"""
    return full.read_text(encoding="utf-8", errors="replace")


def body_version(text: str) -> str:
    """一份 md 的正文版本号(frontmatter 改了不算数)。见 `docs/decisions/fav-snippets.md`。

    口径只有这一份:`/api/doc`、图鉴条目详情、独立阅读页按它告诉前端「你看到的是哪一版
    正文」,片段收藏落库前按盘上此刻那一份再算一次,相等才落 `origin=doc`。
    不用 `file_hash`:提取回写只动 frontmatter,按整份文件算会把回写那一刻的收藏误拒。
    和 `kb.extract_version.body_fingerprint` 是同一个数却各写一份:两个判据各自演进。
    """
    return body_version_of(parse_frontmatter(text)[1])


def body_version_of(body: str) -> str:
    """同一个数,但输入是已经拆出来的正文(frontmatter 之外那一截)。

    给「文件还没写下去、却要说出它的正文版本号」那一头用:要证明订阅面板上这一份就是
    盘上这一份,只能按同一行内容算出那篇 md 的正文版本号(`kb.feeds.exported.item_body_md`
    是那一截的唯一定义)再跟盘上比。不许拿「响应这一刻读盘算出来的版本号」冒充。
    """
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def frontmatter_tags(fm: dict) -> list[str]:
    """索引会从一份 frontmatter 里读到的 tags 列表。摘掉 `flag/软广` 之后的那道确认
    (`kb.extract_promo.promo_tag_in_md`)也过它:必须和索引同一份口径。"""
    tags = fm.get("tags") or []
    if not isinstance(tags, list):
        tags = [str(tags)]
    return [str(t).strip() for t in tags if str(t).strip()]


def frontmatter_input(fm: dict, md_path: Path) -> tuple[str, str]:
    """索引会从一份 frontmatter 里读到的 title / account —— 也是模型输入那两样。软广补判
    落库前的确认(`kb.extract_promo.disk_input_indexed`)也过它,必须和索引同一份读法。
    `title` 的兜底是文件名(frontmatter 里没有 title 的 md 在索引里就叫这个)。"""
    account = str(fm.get("account") or fm.get("channel") or "").strip()
    title = str(fm.get("title") or "").strip() or md_path.stem
    return title, account


def doc_from_text(text: str, md_path: Path, src: Source,
                  rel_path: str | None = None, *,
                  parsed: tuple[dict, str] | None = None) -> Doc:
    """一份 md 文本在索引眼里的那篇 Doc —— upsert 进库的每一样都出自这里。口径只有这一份:
    索引和 `kb.doc_rewrite.index_projection_matches` 都过它。

    `rel_path` 给了就直接用。`parsed` 是调用方已经拆好的 `parse_frontmatter(text)`,
    给了就不再解析(每篇只解析一次)。
    """
    fm, body = parsed if parsed is not None else parse_frontmatter(text)

    tags = frontmatter_tags(fm)

    # channel(youtube) 和 account(gzh) 语义相同,归一到 account。这两样的读法
    # 还有第二个消费点,所以在 frontmatter_input 里(别在这儿内联回来)。
    title, account = frontmatter_input(fm, md_path)
    url = str(fm.get("url") or fm.get("youtube") or "").strip()
    published = str(fm.get("published") or fm.get("publish_time") or "").strip()

    return Doc(
        path=rel_path if rel_path is not None
        else str(Path(os.path.abspath(md_path)).relative_to(Path(os.path.abspath(config.vault_root())))),
        source=str(fm.get("source") or src.name),
        title=title,
        account=account,
        published=published,
        url=url,
        tags=tags,
        body=normalize_body(body),
        content_hash=file_hash(text),
        meta=fm,
        # 就是 `body_version(text)`:那个函数拆出来的正文正是这里的 `body`
        body_version=body_version_of(body),
    )


# `_doc_from_file` 读不成一篇 Doc 时会抛的那几类。`scan_all` 把它们记成读失败,
# `vault_census` 把那一篇当作不在 —— 两边对「哪一篇读得出来」只有这一份口径。
READ_ERRORS = (OSError, UnicodeError, ValueError, yaml.YAMLError)


def _doc_from_file(md_path: Path, src: Source) -> Doc:
    lineage = capture(md_path, src.root, config.vault_root())
    before = stat_signature(md_path.stat())
    text = md_path.read_text(encoding="utf-8")
    if before != stat_signature(md_path.stat()):
        raise ValueError("扫描期间文件发生变化")
    if not text.strip():
        raise ValueError("文件为空,可能尚未写完")
    # 严格版的 `parse_frontmatter`:读坏了抛(由 `scan_all` 记成读失败),读好了就是
    # 它会给出的那一对,交给 `doc_from_text` 不再解析第二遍。
    parsed = ({}, text)
    if text.startswith('---\n'):
        match = _FM_RE.match(text)
        if match is None:
            raise ValueError("frontmatter 尚未写完")
        metadata = load_frontmatter_yaml(match.group(1))
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("frontmatter 不是映射")
        parsed = (metadata or {}, text[match.end():])
    if lineage != capture(md_path, src.root, config.vault_root()):
        raise ValueError('读取原文期间目录身份发生变化')
    doc = doc_from_text(text, md_path, src, parsed=parsed)
    doc.scan_evidence = DocumentEvidence(
        doc.path, doc.source, doc.content_hash, *lineage)
    return doc


def iter_md(sources: list[Source] | None = None, *,
            report: ScanReport | None = None) -> Iterator[tuple[Source, Path]]:
    """遍历该扫的那些 md 文件,只给路径,不读正文。「哪些树要扫、树里跳过哪些子目录」
    只有这一份实现,`scan_all` 和 `vault_census` 都过它。"""
    report = report if report is not None else ScanReport()
    report.start(sources if sources is not None else config.sources(), config.vault_root())
    yield from report.iter_md()


def scan_all(*, report: ScanReport | None = None) -> Iterator[Doc]:
    """流式读文档,在 report 中如实记录完成状态、覆盖范围及读失败。

    文件读坏、来源不可达和目录变化都不是删除证明。清理只消费完整的凭据,
    且只授权无异常、未停用、未排除范围中经再次核验确实不存在的路径。
    """
    report = report if report is not None else ScanReport()
    for src, md_path in iter_md(report=report):
        try:
            doc = _doc_from_file(md_path, src)
        except READ_ERRORS as error:
            report.fail(src, md_path, error)
        else:
            yield doc
    report.complete = True
