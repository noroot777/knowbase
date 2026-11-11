"""扫描安全回归的独立 vault、索引、收藏 API 与维护锁。"""

from __future__ import annotations

import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kb import cli, config, embedder, scanner, store
from kb.chunker import split_chunks
from kb.config import EMBEDDING_DIM, Source
from tests.fav_snippet_fixture import REAL_CONNECT, snip_client


TEXT = '---\ntitle: 原文\nurl: https://example.org/original\ntags: [测试]\n---\n原文中的一句。\n'
NOW = '2026-10-19 12:00:00'


class ScanFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='kb-scan-safety-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.vault = self.root / 'vault'
        self.db = self.root / 'kb.db'
        self.sources = [Source(name, self.vault / 'source' / name)
                        for name in ('rss', 'dr-gzh')]
        for source in self.sources:
            source.root.mkdir(parents=True)
        for patcher in (config.sandbox(data_dir=self.root, vault_root=self.vault,
                                       sources=self.sources),
                        mock.patch.object(embedder, 'embed_pending_chunks', return_value=0),
                        mock.patch.object(cli, 'scan_all', scanner.scan_all)):
            patcher.start()
            self.addCleanup(patcher.stop)
        # 沙箱里生效的是它自己那份清单对象;`self.sources` 指到同一个上,用例往里
        # append 的来源下一次扫描才看得见。
        self.sources = config.sources()
        self.conn = REAL_CONNECT(self.db)
        self.addCleanup(self.conn.close)
        self.client = snip_client(self, self.db)
        self.addCleanup(self.client.close)

    def write(self, name='a.md', text=TEXT, source='rss') -> str:
        relative = f'source/{source}/{name}'
        full = self.vault / relative
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding='utf-8')
        return relative

    def scan(self):
        report = scanner.ScanReport()
        documents = list(scanner.scan_all(report=report))
        return report, documents

    def index(self, *, scan_sources=None):
        """扫一轮、落库、清理。`scan_sources` 给了就**只有扫描**按那份来源清单走,
        清理那一步照旧按夹具自己的清单判停用 —— 用来单独钉「扫描凭据自己就不授权
        删除」,不让清理那头的停用豁免替它兜住。"""
        report = scanner.ScanReport()
        scanning = (config.sandbox(sources=scan_sources) if scan_sources is not None
                    else contextlib.nullcontext())
        with scanning:
            for doc in scanner.scan_all(report=report):
                if not store.observed_document_is_current(self.conn, doc):
                    store.upsert_document(self.conn, doc, split_chunks(doc.body), NOW)
        removed = store.remove_missing_documents(self.conn, report)
        self.conn.commit()
        return report, removed

    def favorite(self, path, *, snippet=False):
        if snippet:
            response = self.client.post('/api/favorites', json={
                'path': path, 'origin': 'doc', 'quote': '原文中的一句',
                'prefix': '', 'suffix': '。', 'note': '不能丢的备注',
                'doc_version': scanner.body_version((self.vault / path).read_text()),
                'quote_unique': 1, 'anchor_exact': 1})
        else:
            response = self.client.post('/api/favorites/toggle', json={'path': path})
        self.assertEqual(200, response.status_code, response.text)
        return response.json()['id'] if snippet else self.listed()['favorites'][0]['id']

    def listed(self):
        response = self.client.get('/api/favorites?status=all')
        self.assertEqual(200, response.status_code, response.text)
        return response.json()

    def rows(self, table):
        return [dict(row) for row in self.conn.execute(f'SELECT * FROM {table}')]

    def snapshot(self):
        return {table: self.rows(table) for table in (
            'documents', 'chunks', 'chunks_fts', 'chunk_vec', 'doc_tags',
            'entities', 'favorites', 'favorite_document_recovery', 'index_scan_roots',
            'index_scan_directories', 'document_scan_evidence')}

    def seed(self, name='a.md', *, snippet=False):
        path = self.write(name)
        self.index()
        self.favorite(path, snippet=snippet)
        chunk_id = self.conn.execute('SELECT id FROM chunks WHERE path=?', (path,)).fetchone()[0]
        store.insert_vectors(self.conn, [chunk_id], [[0.0] * EMBEDDING_DIM])
        self.conn.execute("INSERT INTO entities(path,entity,kind) VALUES(?,'实体','project')",
                          (path,))
        self.conn.commit()
        return path
