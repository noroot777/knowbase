"""让 `llm.chat` / `llm.chat_stream` 一路走到两家真实 SDK 的解析和异常,不访问网络。

被换掉的只有传输层(`httpx.MockTransport`):状态码怎么变成异常、流到一半的报错怎么
抛出来、回包怎么解析,全是 SDK 自己的代码 —— 失败归类认的就是这些真实形态,拿手写的
替身异常去测等于自己出题自己答。

这里只有摆盘,没有用例。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import mock

from anthropic import Anthropic
import httpx
from openai import OpenAI

from kb import config, llm

OPENAI = "openai:test-model"
CLAUDE = "anthropic:test-claude"


def chat_reply(text="译文", finish="stop"):
    return {"id": "chatcmpl-test", "object": "chat.completion", "model": "test-model",
            "created": 0, "choices": [{"index": 0, "finish_reason": finish,
                                       "message": {"role": "assistant", "content": text}}]}


def responses_reply(text="译文", status="completed", error=None):
    return {"id": "resp_test", "object": "response", "model": "test-model",
            "created_at": 0, "status": status, "error": error,
            "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
            "output": [] if status == "failed" else [{
                "id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}]}]}


def sse(*events) -> httpx.Response:
    """一段事件流。每个事件是 `(事件名或 None, 数据)`。"""
    lines = []
    for name, data in events:
        if name:
            lines.append(f"event: {name}")
        lines.append("data: " + (data if isinstance(data, str) else json.dumps(data)))
        lines.append("")
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=("\n".join(lines) + "\n").encode())


def claude_stream(text="译文", stop="end_turn") -> httpx.Response:
    message = {"id": "msg_test", "type": "message", "role": "assistant", "model": "test-claude",
               "content": [], "stop_reason": None, "stop_sequence": None,
               "usage": {"input_tokens": 1, "output_tokens": 1}}
    return sse(
        ("message_start", {"type": "message_start", "message": message}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 1},
                           "delta": {"stop_reason": stop, "stop_sequence": None}}),
        ("message_stop", {"type": "message_stop"}))


def claude_broken(kind: str, message="上游报错") -> httpx.Response:
    """流到一半报错:HTTP 早就回了 200,错误类型只写在事件里。"""
    return sse(("error", {"type": "error", "error": {"type": kind, "message": message}}))


def wire(case, data_dir: Path | None = None) -> SimpleNamespace:
    """接好两家 SDK。返回的对象上 `reply` 是当前的应答函数(收 `httpx.Request`),
    `conversion` 是 OpenAI 走不走 Chat Completions 转换;用例随时改这两个属性。

    `data_dir=None` 时自己开一个隔离的数据目录;调用方已经有沙箱的就把它的目录传进来。
    """
    if data_dir is None:
        temporary = tempfile.TemporaryDirectory()
        case.addCleanup(temporary.cleanup)
        data_dir = Path(temporary.name)
        box = config.sandbox(data_dir=data_dir)
        box.start()
        case.addCleanup(box.stop)
    line = SimpleNamespace(conversion=True,
                           reply=lambda request: httpx.Response(200, json=chat_reply()))
    llm._secrets_path().write_text(json.dumps({
        "openai": {"key": "sk-test-not-real", "models": ["test-model"]},
        "anthropic": {"key": "sk-ant-test-not-real", "models": ["test-claude"]},
    }), encoding="utf-8")
    environment = {name: value for name, value in os.environ.items()
                   if name not in (*llm._ENV_KEY.values(), *llm._ENV_URL.values())}

    def transport():
        return httpx.Client(transport=httpx.MockTransport(lambda request: line.reply(request)))

    gpt = OpenAI(api_key="sk-test-not-real", base_url="http://provider.test/v1",
                 max_retries=0, http_client=transport())
    claude = Anthropic(api_key="sk-ant-test-not-real", base_url="http://provider.test",
                       max_retries=0, http_client=transport())
    case.addCleanup(gpt.close)
    case.addCleanup(claude.close)
    for patch in (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(llm, "_clients", {}),
                  mock.patch.object(llm, "_openai", return_value=gpt),
                  mock.patch.object(llm, "_anthropic", return_value=claude),
                  mock.patch.object(llm, "openai_conversion_enabled", lambda: line.conversion)):
        patch.start()
        case.addCleanup(patch.stop)
    return line
