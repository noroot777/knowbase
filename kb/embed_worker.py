# -*- coding: utf-8 -*-
"""编码子进程的本体:加载 bge-m3,按帧收请求、回向量,stdin 读到 EOF 就退出。

把模型放进子进程的唯一理由是内存:MPS 的显存池随 batch 形状只涨不退,进程内
(`empty_cache`、`del model`、fp16)都收不回来,进程边界是唯一可靠的回收手段。
协议与生命周期见 kb/embed_pool.py。
"""

from __future__ import annotations

import json
import os
import struct
import sys

from kb.config import EMBED_BATCH_BUDGET, EMBEDDING_MODEL

_LEN = struct.Struct("<I")

# 一批的注意力张量约 B × heads × L² × 4 字节,而 MPS 对单个 buffer 有上限,长文本混进
# 满批会直接 RuntimeError: Invalid buffer size。所以按 B × L² 控预算动态缩批。
# 取值见 kb/config.py 的 EMBED_BATCH_BUDGET。
_BATCH_BUDGET = EMBED_BATCH_BUDGET

# MPS 后端每见到一种新的 (B, L) 输入形状,就缓存一份计算图连同它的缓冲区,永不释放
# (`empty_cache` 收不回,再遇到同一形状不再涨)。按实际长度补齐的话,一次积压几千个
# chunk 就是上千种形状,显存一路涨到撑爆。所以形状只许取自一个有限集合:
# L 向上取到这条阶梯上的某一档再补齐,B 只取 2 的幂。
_LEN_LADDER = (64, 128, 192, 256, 320, 384, 512, 640, 768,
               1024, 1280, 1536, 2048, 3072, 4096, 6144, 8192)
# 每批最多这么多 token(B × L)。单个形状缓存的大小跟它成正比,这一道把全部形状都
# 碰一遍的上限从 ~14 GB 压到 ~10 GB,速度只慢一成多。
_BATCH_TOKENS = 4096


def _plan(lengths: list[int], batch_size: int,
          max_len: int) -> list[tuple[int, list[int]]]:
    """把各条的 token 长度排成若干批,返回 [(补齐到的长度, 下标列表), ...]。

    每批的形状都落在有限集合里:长度是阶梯上的一档(封顶 max_len),条数是 2 的幂。
    同一档里凑不满一整批的零头按二进制拆(13 → 8+4+1),不拿重复文本凑数。
    """
    ladder = [x for x in _LEN_LADDER if x < max_len] + [max_len]
    buckets: dict[int, list[int]] = {}
    for i, n in enumerate(lengths):
        pad = next((x for x in ladder if x >= n), max_len)
        buckets.setdefault(pad, []).append(i)
    out = []
    # 长的先编:一批里最占内存的先碰,出问题早暴露
    for pad in sorted(buckets, reverse=True):
        idx = buckets[pad]
        cap = max(1, min(batch_size, _BATCH_BUDGET // (pad * pad),
                         _BATCH_TOKENS // pad))
        cap = 1 << (cap.bit_length() - 1)
        k = 0
        while k < len(idx):
            n = cap
            while n > len(idx) - k:
                n //= 2
            out.append((pad, idx[k:k + n]))
            k += n
    return out


def _read_exactly(f, n: int) -> bytes | None:
    """读满 n 字节;中途 EOF 返回 None(父进程没了,该收摊了)。"""
    buf = bytearray()
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def _read_frame(f) -> bytes | None:
    head = _read_exactly(f, _LEN.size)
    if head is None:
        return None
    return _read_exactly(f, _LEN.unpack(head)[0])


def _write_frame(f, payload: bytes) -> None:
    f.write(_LEN.pack(len(payload)))
    f.write(payload)
    f.flush()


def _load_model():
    from sentence_transformers import SentenceTransformer
    # 模型已缓存时离线加载:跳过 HuggingFace 的一堆 HEAD 校验请求,
    # 启动快好几秒且断网可用;没缓存(首次)再走在线下载
    try:
        return SentenceTransformer(EMBEDDING_MODEL, local_files_only=True)
    except Exception:
        return SentenceTransformer(EMBEDDING_MODEL)


def _encode(model, texts: list[str], batch_size: int):
    """返回 (n, dim, float32 裸字节)。"""
    import numpy as np
    max_len = model.max_seq_length
    # 用模型自己的分词器量真实长度(含首尾特殊 token、按同一上限截断),和 encode 里
    # 那一遍分词同口径 —— 量短了的话,下面按档补齐时会把超出的部分静默截掉。
    lengths = [len(ids) for ids in model.tokenizer(
        texts, truncation=True, max_length=max_len)["input_ids"]]
    out: list = [None] * len(texts)
    for pad, idx in _plan(lengths, batch_size, max_len):
        # padding 有 attention mask 遮着,补到哪一档向量都不变(实测余弦 ≥ 0.9999997)
        vecs = model.encode([texts[j] for j in idx], batch_size=len(idx),
                            normalize_embeddings=True,
                            processing_kwargs={"text": {"padding": "max_length",
                                                        "max_length": pad}})
        for j, v in zip(idx, vecs):
            out[j] = v
    arr = np.asarray(out, dtype=np.float32)
    return arr.shape[0], arr.shape[1], arr.tobytes()


def main() -> int:
    # stdout 是协议通道,不能被任何库的 print / 进度条污染。先把真 stdout 抢到
    # 一个独立 fd 上,再把 1 号 fd 指向 stderr:之后谁往 stdout 写都只是写日志,
    # 冲不散帧边界。(sentence-transformers 的下载进度条就往那儿写。)
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    inp = sys.stdin.buffer

    model = None
    while True:
        raw = _read_frame(inp)
        if raw is None:
            return 0            # 父进程退了或主动关了 stdin
        try:
            req = json.loads(raw)
            op = req.get("op")
            if op == "shutdown":
                return 0
            if op == "ping":
                _write_frame(out, b'{"ok": true}')
                continue
            if op != "encode":
                raise ValueError(f"未知请求: {op!r}")
            if model is None:
                model = _load_model()
            n, dim, blob = _encode(model, req["texts"],
                                   int(req.get("batch_size", 32)))
        except Exception as e:
            # 编码失败不该拖垮 worker:回一个错误头,继续等下一个请求。
            # 真正致命的(模型加载不了)父进程那边会连着失败,自然会放弃。
            err = json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"})
            _write_frame(out, err.encode())
            continue
        _write_frame(out, json.dumps({"ok": True, "n": n, "dim": dim}).encode())
        _write_frame(out, blob)


if __name__ == "__main__":
    sys.exit(main())
