"""一次模型调用失败了,上层要分得出「服务那一侧的毛病」和「这一份请求的毛病」。

走真实 OpenAI SDK + `httpx.MockTransport`,不访问网络。被测的是 `llm.chat` 抛出来
的**类型**:`Unavailable`(限流、5xx、连不上、回包里没有内容)和它的父类
`CallFailed`(其余)。翻译那一头按这个类型决定这次失败算不算在内容头上。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import httpx
from openai import OpenAI

from kb import config, llm


def chat_reply(text="译文", finish="stop"):
    return {"id": "chatcmpl-test", "object": "chat.completion", "model": "test-model",
            "created": 0, "choices": [{"index": 0, "finish_reason": finish,
                                       "message": {"role": "assistant", "content": text}}]}


def responses_reply(text="译文", status="completed"):
    return {"id": "resp_test", "object": "response", "model": "test-model",
            "created_at": 0, "status": status, "error": None,
            "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
            "output": [{"id": "msg_test", "type": "message", "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": text, "annotations": []}]}]}


class FailureKindTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        box = config.sandbox(data_dir=Path(temporary.name))
        box.start()
        self.addCleanup(box.stop)
        self.conversion = True
        llm._secrets_path().write_text(json.dumps({"openai": {
            "key": "sk-test-not-real", "models": ["test-model"]}}), encoding="utf-8")
        environment = {name: value for name, value in os.environ.items()
                       if name not in (*llm._ENV_KEY.values(), *llm._ENV_URL.values())}
        self.reply = lambda request: httpx.Response(200, json=chat_reply())
        sdk = OpenAI(api_key="sk-test-not-real", base_url="http://provider.test/v1",
                     max_retries=0,
                     http_client=httpx.Client(transport=httpx.MockTransport(
                         lambda request: self.reply(request))))
        self.addCleanup(sdk.close)
        for p in (mock.patch.dict(os.environ, environment, clear=True),
                  mock.patch.object(llm, "_clients", {}),
                  mock.patch.object(llm, "_openai", return_value=sdk),
                  mock.patch.object(llm, "openai_conversion_enabled",
                                    lambda: self.conversion)):
            p.start()
            self.addCleanup(p.stop)

    def ask(self, **kwargs):
        return llm.chat("提示", "openai:test-model", **kwargs)

    def test_a_reply_without_choices_is_the_service_not_a_crash(self):
        # 中转站出毛病时的实测形态:HTTP 200,choices 是 null,带一个 error 字段。
        self.reply = lambda request: httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "model": "test-model", "created": 0,
            "choices": None, "error": {"message": "no available account"}})
        with self.assertRaises(llm.Unavailable) as caught:
            self.ask()
        self.assertIn("no available account", str(caught.exception))
        self.assertNotIn("NoneType", str(caught.exception))
        self.assertTrue(str(caught.exception).startswith("GPT 调用失败"))

    def test_an_empty_choices_list_says_so(self):
        self.reply = lambda request: httpx.Response(200, json={**chat_reply(), "choices": []})
        with self.assertRaisesRegex(llm.NoReply, "回包里没有内容"):
            self.ask()

    def test_overload_and_rate_limit_are_the_service(self):
        for status in (429, 500, 502, 503, 529):
            with self.subTest(status=status):
                self.reply = lambda request, status=status: httpx.Response(
                    status, json={"error": {"message": "网关故障"}})
                with self.assertRaisesRegex(llm.Unavailable, "网关故障") as caught:
                    self.ask()
                # 服务明说是它的事:不落进「没等到回复」那一档(那一档可能算在内容头上)。
                self.assertNotIsInstance(caught.exception, llm.NoReply)

    def test_a_dropped_connection_and_a_timeout_are_the_service(self):
        def refuse(request):
            raise httpx.ConnectError("connection refused", request=request)

        def stall(request):
            raise httpx.ReadTimeout("timed out", request=request)

        for reply, silent in ((refuse, False), (stall, True)):
            with self.subTest(reply=reply.__name__):
                self.reply = reply
                with self.assertRaises(llm.Unavailable) as caught:
                    self.ask()
                # 连不上是明说的;超时是没等到回复(太长的内容也是这个样子)。
                self.assertIs(silent, isinstance(caught.exception, llm.NoReply))

    def test_a_gateway_that_gave_up_waiting_is_a_timeout(self):
        for status in (408, 504, 524):
            with self.subTest(status=status):
                self.reply = lambda request, status=status: httpx.Response(
                    status, json={"error": {"message": "等太久了"}})
                with self.assertRaisesRegex(llm.NoReply, "等太久了"):
                    self.ask()

    def test_a_rejected_request_is_not_the_service(self):
        # 反过来钉一边:请求本身被拒(参数不对、没权限、模型不存在)不是「等它恢复
        # 就好」的事,不许算成服务不可用。
        for status in (400, 401, 403, 404, 422):
            with self.subTest(status=status):
                self.reply = lambda request, status=status: httpx.Response(
                    status, json={"error": {"message": "请求被拒"}})
                with self.assertRaisesRegex(llm.CallFailed, "请求被拒") as caught:
                    self.ask()
                self.assertNotIsInstance(caught.exception, llm.Unavailable)

    def test_both_kinds_are_still_the_runtime_error_callers_catch(self):
        self.reply = lambda request: httpx.Response(503, json={"error": {"message": "x"}})
        with self.assertRaisesRegex(RuntimeError, "GPT 调用失败"):
            self.ask()

    def test_a_reply_cut_at_the_length_limit_fails_only_when_asked_whole(self):
        for conversion, cut in ((True, chat_reply("半截", finish="length")),
                                (False, responses_reply("半截", status="incomplete"))):
            with self.subTest(conversion=conversion):
                self.conversion = conversion
                self.reply = lambda request, cut=cut: httpx.Response(200, json=cut)
                with self.assertRaisesRegex(llm.CallFailed, "截断") as caught:
                    self.ask(whole=True)
                # 截断是这份请求太长,不是服务停了:它得算在这一条内容头上。
                self.assertNotIsInstance(caught.exception, llm.Unavailable)
                self.assertEqual("半截", self.ask())

    def test_a_complete_reply_passes_when_asked_whole(self):
        for conversion, whole in ((True, chat_reply()), (False, responses_reply())):
            with self.subTest(conversion=conversion):
                self.conversion = conversion
                self.reply = lambda request, whole=whole: httpx.Response(200, json=whole)
                self.assertEqual("译文", self.ask(whole=True))


if __name__ == "__main__":
    unittest.main()
