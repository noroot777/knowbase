# -*- coding: utf-8 -*-
"""编码分批的形状收拢(kb/embed_worker.py 的 `_plan` / `_encode`)。

MPS 每见到一种新的 (B, L) 形状就永久缓存一份计算图和缓冲区,所以「形状有多少种」
直接就是「显存涨到多少」。这里钉的是后果那一侧:随便来多少条、什么长度,出来的
形状都落在一个事先算得出的有限集合里;反过来也钉住不许靠「一律补到最长」来凑
有限 —— 每条只补到阶梯上离它最近的那一档。

不加载真模型:`_plan` 是纯函数,`_encode` 用一个假模型记下它收到的每一批。
"""

from __future__ import annotations

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kb import embed_worker as w  # noqa: E402

MAX_LEN = 8192


def _allowed_shapes(max_len: int, batch_size: int) -> set[tuple[int, int]]:
    """按约束直接推出来的全部合法形状 (B, L),不调 _plan。"""
    ladder = [x for x in w._LEN_LADDER if x < max_len] + [max_len]
    shapes = set()
    for pad in ladder:
        cap = max(1, min(batch_size, w._BATCH_BUDGET // (pad * pad),
                         w._BATCH_TOKENS // pad))
        b = 1
        while b <= cap:
            shapes.add((b, pad))
            b *= 2
    return shapes


def _shapes(plan) -> set[tuple[int, int]]:
    return {(len(idx), pad) for pad, idx in plan}


class PlanTests(unittest.TestCase):

    def test_shapes_stay_in_finite_set_however_many_requests(self) -> None:
        """一次积压几千条、长度各不相同,形状也不许超出那个有限集合。"""
        rng = random.Random(7)
        allowed = _allowed_shapes(MAX_LEN, 32)
        seen: set[tuple[int, int]] = set()
        for _ in range(200):
            lengths = [rng.randint(1, 10000) for _ in range(rng.randint(1, 128))]
            seen |= _shapes(w._plan(lengths, 32, MAX_LEN))
        self.assertLessEqual(seen, allowed)
        # 这么多随机请求下来,集合大小是几十而不是几千
        self.assertLess(len(allowed), 80)

    def test_every_text_encoded_exactly_once_and_never_truncated(self) -> None:
        rng = random.Random(11)
        lengths = [rng.randint(1, 9000) for _ in range(500)]
        plan = w._plan(lengths, 32, MAX_LEN)
        got = sorted(i for _, idx in plan for i in idx)
        self.assertEqual(list(range(len(lengths))), got)
        for pad, idx in plan:
            for i in idx:
                self.assertGreaterEqual(pad, min(lengths[i], MAX_LEN))

    def test_pads_to_nearest_step_not_to_the_longest(self) -> None:
        """反过来那一边:有限集合不许靠多补凑出来,每条只补到离它最近的一档。"""
        ladder = list(w._LEN_LADDER)
        lengths = [1, 64, 65, 300, 769, 1600, 8192, 9000]
        want = {0: 64, 1: 64, 2: 128, 3: 320, 4: 1024, 5: 2048, 6: 8192, 7: 8192}
        got = {i: pad for pad, idx in w._plan(lengths, 32, MAX_LEN) for i in idx}
        self.assertEqual(want, got)
        self.assertIn(8192, ladder)

    def test_remainder_split_into_powers_of_two(self) -> None:
        """凑不满一整批的零头按二进制拆,不拿重复文本凑。"""
        # 768 这一档的上限:8×768² 预算与 4096 token 两道里更紧的那道 → 4
        plan = w._plan([700] * 13, 32, MAX_LEN)
        self.assertEqual([4, 4, 4, 1], [len(idx) for _, idx in plan])
        plan = w._plan([10] * 45, 32, MAX_LEN)
        self.assertEqual([32, 8, 4, 1], [len(idx) for _, idx in plan])

    def test_batch_size_caps_width(self) -> None:
        plan = w._plan([10] * 20, 4, MAX_LEN)
        self.assertEqual([4] * 5, [len(idx) for _, idx in plan])

    def test_model_max_len_below_ladder_top(self) -> None:
        """模型上限不在阶梯上时,封顶那一档就是模型上限本身。"""
        plan = w._plan([100, 500, 512, 3000], 32, 512)
        got = {i: pad for pad, idx in plan for i in idx}
        self.assertEqual({0: 128, 1: 512, 2: 512, 3: 512}, got)
        self.assertLessEqual(_shapes(plan), _allowed_shapes(512, 32))


class _FakeTokenizer:
    def __call__(self, texts, truncation, max_length):
        assert truncation
        return {"input_ids": [[0] * min(len(t), max_length) for t in texts]}


class _FakeModel:
    """token 长度 = 字符数;向量第 0 维是文本长度,便于核对顺序。"""

    max_seq_length = MAX_LEN

    def __init__(self) -> None:
        self.tokenizer = _FakeTokenizer()
        self.calls: list[tuple[int, int, int]] = []

    def encode(self, texts, batch_size, normalize_embeddings, processing_kwargs):
        text_kw = processing_kwargs["text"]
        self.calls.append((len(texts), text_kw["max_length"], max(map(len, texts))))
        assert text_kw["padding"] == "max_length"
        assert batch_size == len(texts)
        return [[float(len(t)), 1.0] for t in texts]


class EncodeTests(unittest.TestCase):

    def test_encode_pads_each_batch_to_its_step_and_keeps_order(self) -> None:
        rng = random.Random(3)
        texts = ["x" * rng.randint(1, 2500) for _ in range(150)]
        model = _FakeModel()
        n, dim, blob = w._encode(model, texts, 32)
        self.assertEqual((150, 2), (n, dim))
        import numpy as np
        arr = np.frombuffer(blob, dtype=np.float32).reshape(n, dim)
        self.assertEqual([float(len(t)) for t in texts], arr[:, 0].tolist())
        allowed = _allowed_shapes(MAX_LEN, 32)
        for b, pad, longest in model.calls:
            self.assertIn((b, pad), allowed)
            self.assertGreaterEqual(pad, longest)


if __name__ == "__main__":
    unittest.main()
