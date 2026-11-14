# -*- coding: utf-8 -*-
"""wiki 脚本的 vault 路径在用的时候问 `kb.config`,并且不引用 wikilib 上不存在的名字。

`wikilib` 不再导出 `VAULT` 之后,`wiki_daily` / `wiki_digest` / `wiki_entity_synthesis` /
`build_graph_html` 还在用 `W.VAULT`:import 不报错,要等走到那一行才
`AttributeError`,管道的 wiki 阶段整段挂掉。单测里给 `W` 打的桩恰好带着 `VAULT`,
所以全绿。

钉两条:
1. 集合级:这几个脚本里出现的每个 `W.<名字>`,真 wikilib 上都得有 —— 比的是缺的
   那一组名字,红的时候直接点名。
2. 后果:`step_pages` 写出的页面落在 `config.sandbox` 给的 vault 里。

跑:  python -m unittest tests.test_wiki_vault_path -v
"""

from __future__ import annotations

import ast
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WIKI = REPO / "scripts" / "wiki"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(WIKI))

import wiki_daily as WD                                 # noqa: E402
import wikilib as W                                     # noqa: E402
from kb import config                                   # noqa: E402


def _wikilib_refs(path: Path) -> set[str]:
    """`import wikilib as <别名>` 之后,`<别名>.<名字>` 里的全部名字。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    aliases = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.Import)
               for a in n.names if a.name == "wikilib"}
    return {n.attr for n in ast.walk(tree)
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
            and n.value.id in aliases}


class WikilibRefs(unittest.TestCase):
    def test_脚本只引用wikilib上有的名字(self):
        scripts = [p for p in sorted(WIKI.glob("*.py")) if p.name != "wikilib.py"]
        refs = {p.name: _wikilib_refs(p) for p in scripts}
        # 扫描本身得扫到东西,否则下面的「没有缺的」恒真
        self.assertTrue(refs["wiki_daily.py"])
        missing = {name: sorted(r - set(dir(W))) for name, r in refs.items()}
        self.assertEqual({k: v for k, v in missing.items() if v}, {})


def _universe() -> W.Universe:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE documents (path TEXT PRIMARY KEY, source TEXT, title TEXT,
            account TEXT, published TEXT, url TEXT, summary TEXT, extracted_at TEXT);
        CREATE TABLE entities (path TEXT, entity TEXT, kind TEXT);
        CREATE TABLE doc_tags (path TEXT, tag TEXT);
    """)
    con.execute("INSERT INTO documents VALUES (?,?,?,?,?,?,?,?)",
                ("source/dr-gzh/a.md", W.SOURCE, "标题", "某号", "2026-07-16 12:44",
                 "", "", "2026-07-16"))
    con.execute("INSERT INTO doc_tags VALUES (?,?)", ("source/dr-gzh/a.md", "topic/开源项目"))
    con.commit()
    return W.Universe(con)


class StepPagesVault(unittest.TestCase):
    def test_页面写进沙箱vault(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        u = _universe()
        with config.sandbox(vault_root=tmp):
            n_e, n_t = WD.step_pages(u)
        self.assertEqual(n_t, 1)
        page = tmp / "wiki" / "topics" / f"{u.topic_file['开源项目']}.md"
        self.assertIn("开源项目", page.read_text(encoding="utf-8"))
        # 反过来:没变的页面第二次不重写
        with config.sandbox(vault_root=tmp):
            self.assertEqual(WD.step_pages(u), (n_e, 0))


if __name__ == "__main__":
    unittest.main()
