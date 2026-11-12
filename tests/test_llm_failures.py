"""一次模型调用失败了,上层要分得出「这一份输入自己不行」和「别的一切」。

被测的是 `llm.chat` / `llm.chat_stream` 抛出来的**类型**:服务指名拒了这一份输入、或者
回复撞上长度上限的,正好是 `CallFailed`;其余一律是它的子类 `Unavailable`。翻译那一头
按这个类型决定这次失败耗不耗内容的重试额度(`tests/test_translate_outage.py`)。

**归类是反着列的**:认「指名输入」的那几种,剩下的全算不是内容的事。所以这里钉的是两张
表 —— 一张是各种传输形态下「没有指名输入」的失败(两家 SDK、整段与流式、状态码与回包体),
每一行都得是 `Unavailable`;另一张是指名输入的,每一行都得不是。再加一条**没见过的失败
形态默认落在哪一边**:那一条红了,说明有人把归类又改回「列举服务故障」了。

走真实 SDK + `httpx.MockTransport`(`tests/llm_wire.py`),不访问网络。
"""
from __future__ import annotations

import unittest

import httpx

from kb import llm
from tests import llm_wire as wire


def status(code, body=None):
    return lambda request: httpx.Response(code, json=body or {"error": {"message": "网关说的话"}})


def refuse(request):
    raise httpx.ConnectError("connection refused", request=request)


def stall(request):
    raise httpx.ReadTimeout("timed out", request=request)


def failed(code):
    return lambda request: httpx.Response(200, json=wire.responses_reply(
        status="failed", error={"code": code, "message": "回包里写着失败"}))


def no_choices(error):
    return lambda request: httpx.Response(200, json={
        "id": "x", "object": "chat.completion", "model": "test-model", "created": 0,
        "choices": None, "error": error})


def chat_stream_error(kind):
    return lambda request: wire.sse((None, {"error": {"message": "流到一半", "type": kind}}))


def responses_stream_error(code):
    return lambda request: wire.sse(("error", {
        "type": "error", "code": code, "message": "流到一半", "param": None,
        "sequence_number": 1}))


def responses_stream_failed(code):
    return lambda request: wire.sse(("response.failed", {
        "type": "response.failed", "sequence_number": 1,
        "response": wire.responses_reply(
            status="failed", error={"code": code, "message": "流到一半"})}))


def claude_status(code, kind):
    return status(code, {"type": "error", "error": {"type": kind, "message": "网关说的话"}})


# (说明, 模型, OpenAI 走不走转换, 是不是流式, 应答)。每一行都是一种真实出现过或文档里写着的
# 失败形态;同一种毛病在不同传输形态下各占一行,因为它们在 SDK 里走的是不同的代码。
NOT_THE_INPUT = [
    *[(f"HTTP {code}", wire.OPENAI, True, False, status(code))
      for code in (401, 402, 403, 404, 408, 409, 425, 429, 500, 502, 503, 504, 524, 529)],
    ("没见过的状态码", wire.OPENAI, True, False, status(418)),
    ("连不上", wire.OPENAI, True, False, refuse),
    ("超时", wire.OPENAI, True, False, stall),
    ("流式:连不上", wire.OPENAI, True, True, refuse),
    ("流式:超时", wire.OPENAI, True, True, stall),
    ("200 没有 choices,带报错", wire.OPENAI, True, False,
     no_choices({"message": "no available account"})),
    ("200 没有 choices,什么都没带", wire.OPENAI, True, False, no_choices(None)),
    ("200 回的不是 JSON", wire.OPENAI, True, False,
     lambda request: httpx.Response(200, content=b"<html>gateway</html>")),
    ("Chat 流到一半报错", wire.OPENAI, True, True, chat_stream_error("server_error")),
    ("Responses failed:server_error", wire.OPENAI, False, False, failed("server_error")),
    ("Responses failed:rate_limit_exceeded", wire.OPENAI, False, False,
     failed("rate_limit_exceeded")),
    ("Responses failed:没见过的代码", wire.OPENAI, False, False, failed("upstream_hiccup")),
    ("Responses 回的不是 JSON", wire.OPENAI, False, False,
     lambda request: httpx.Response(200, content=b"<html>gateway</html>")),
    ("Responses 流里的 error 事件", wire.OPENAI, False, True,
     responses_stream_error("server_error")),
    ("Responses 流里的 response.failed", wire.OPENAI, False, True,
     responses_stream_failed("server_error")),
    ("Claude HTTP 529", wire.CLAUDE, True, False, claude_status(529, "overloaded_error")),
    ("Claude HTTP 504", wire.CLAUDE, True, False, claude_status(504, "timeout_error")),
    ("Claude HTTP 401", wire.CLAUDE, True, False, claude_status(401, "authentication_error")),
    ("Claude 连不上", wire.CLAUDE, True, False, refuse),
    ("Claude 超时", wire.CLAUDE, True, False, stall),
    ("Claude 流到一半 overloaded", wire.CLAUDE, True, False,
     lambda request: wire.claude_broken("overloaded_error")),
    ("Claude 流到一半 api_error", wire.CLAUDE, True, False,
     lambda request: wire.claude_broken("api_error")),
    ("Claude 流式:流到一半 overloaded", wire.CLAUDE, True, True,
     lambda request: wire.claude_broken("overloaded_error")),
]

THE_INPUT = [
    *[(f"HTTP {code}", wire.OPENAI, True, False, status(code)) for code in (400, 413, 422)],
    ("200 没有 choices,报错指名请求", wire.OPENAI, True, False,
     no_choices({"message": "bad request", "type": "invalid_request_error"})),
    ("Chat 流到一半指名请求", wire.OPENAI, True, True,
     chat_stream_error("invalid_request_error")),
    ("Responses failed:invalid_prompt", wire.OPENAI, False, False, failed("invalid_prompt")),
    ("Responses 流里的 error 事件指名请求", wire.OPENAI, False, True,
     responses_stream_error("invalid_prompt")),
    ("Responses 流里的 response.failed 指名请求", wire.OPENAI, False, True,
     responses_stream_failed("invalid_prompt")),
    ("Claude HTTP 400", wire.CLAUDE, True, False, claude_status(400, "invalid_request_error")),
    ("Claude HTTP 413", wire.CLAUDE, True, False, claude_status(413, "request_too_large")),
    ("Claude 流到一半指名请求", wire.CLAUDE, True, False,
     lambda request: wire.claude_broken("invalid_request_error")),
]


class FailureKindTests(unittest.TestCase):
    def setUp(self):
        self.line = wire.wire(self)

    def fail_with(self, model, conversion, stream, reply) -> Exception:
        self.line.conversion, self.line.reply = conversion, reply
        with self.assertRaises(llm.CallFailed) as caught:
            if stream:
                "".join(llm.chat_stream("提示", model))
            else:
                llm.chat("提示", model)
        return caught.exception

    def test_whatever_does_not_name_the_input_is_not_the_inputs(self):
        for name, *shape in NOT_THE_INPUT:
            with self.subTest(name):
                self.assertIsInstance(self.fail_with(*shape), llm.Unavailable)

    def test_what_names_the_input_is_the_inputs(self):
        # 反过来钉一边:服务指名「这一份请求不行」的,等多久原样再发都一样,得算在内容头上。
        for name, *shape in THE_INPUT:
            with self.subTest(name):
                self.assertNotIsInstance(self.fail_with(*shape), llm.Unavailable)

    def test_a_shape_nobody_has_seen_lands_on_the_safe_side(self):
        # 默认朝哪一边:一种谁都没列过的失败(SDK 里冒出来的新异常)不许耗内容的额度。
        class Novel(Exception):
            pass

        def explode(request):
            raise Novel("something new")

        for model in (wire.OPENAI, wire.CLAUDE):
            with self.subTest(model):
                self.assertIsInstance(self.fail_with(model, True, False, explode),
                                      llm.Unavailable)
        self.assertIsInstance(llm._failure("GPT", Novel("x")), llm.Unavailable)

    def test_the_error_type_is_found_wherever_the_sdk_left_it(self):
        # Anthropic 流到一半的报错:新版 SDK 把类型摊在异常的 `type` 上,旧版只留在
        # `body['error']` 里(那时状态码是 200,别处无从得知这是哪一种)。两种放法都要认。
        class Old(Exception):
            status_code = 200

            def __init__(self, kind):
                super().__init__(kind)
                self.body = {"type": "error", "error": {"type": kind, "message": "x"}}

        self.assertNotIsInstance(llm._failure("Claude", Old("invalid_request_error")), llm.Unavailable)
        self.assertIsInstance(llm._failure("Claude", Old("overloaded_error")), llm.Unavailable)

    def test_an_http_verdict_is_not_overruled_by_the_body(self):
        # 状态码已经表了态(限流)时,回包体里顺手带的类型名不许把它翻成「输入不行」。
        error = self.fail_with(wire.OPENAI, True, False, status(429, {
            "error": {"message": "slow down", "type": "invalid_request_error"}}))
        self.assertIsInstance(error, llm.Unavailable)

    def test_the_message_says_who_and_what(self):
        error = self.fail_with(wire.OPENAI, True, False,
                               no_choices({"message": "no available account"}))
        self.assertIn("no available account", str(error))
        self.assertNotIn("NoneType", str(error))
        self.assertTrue(str(error).startswith("GPT 调用失败"))
        self.assertIn("回包里没有内容", str(self.fail_with(
            wire.OPENAI, True, False, no_choices(None))))
        self.assertIn("回包里写着失败", str(self.fail_with(
            wire.OPENAI, False, False, failed("server_error"))))
        self.assertTrue(str(self.fail_with(
            wire.CLAUDE, True, False, claude_status(529, "overloaded_error"))
        ).startswith("Claude 调用失败"))

    def test_every_kind_is_still_the_runtime_error_callers_catch(self):
        for reply in (status(503), status(400)):
            self.line.reply = reply
            with self.assertRaisesRegex(RuntimeError, "GPT 调用失败"):
                llm.chat("提示", wire.OPENAI)

    def test_a_missing_key_is_not_the_inputs_either(self):
        llm._secrets_path().write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(llm.Unavailable, "未配置 API key"):
            llm.chat("提示", wire.OPENAI)

    def test_a_reply_cut_at_the_length_limit_fails_only_when_asked_whole(self):
        for conversion, cut in ((True, wire.chat_reply("半截", finish="length")),
                                (False, wire.responses_reply("半截", status="incomplete"))):
            with self.subTest(conversion=conversion):
                self.line.conversion = conversion
                self.line.reply = lambda request, cut=cut: httpx.Response(200, json=cut)
                with self.assertRaisesRegex(llm.CallFailed, "截断") as caught:
                    llm.chat("提示", wire.OPENAI, whole=True)
                # 截断是这份请求太长,不是服务停了:它得算在这一条内容头上。
                self.assertNotIsInstance(caught.exception, llm.Unavailable)
                self.assertEqual("半截", llm.chat("提示", wire.OPENAI))

    def test_a_complete_reply_passes_when_asked_whole(self):
        for conversion, whole in ((True, wire.chat_reply()), (False, wire.responses_reply())):
            with self.subTest(conversion=conversion):
                self.line.conversion = conversion
                self.line.reply = lambda request, whole=whole: httpx.Response(200, json=whole)
                self.assertEqual("译文", llm.chat("提示", wire.OPENAI, whole=True))
        self.line.reply = lambda request: wire.claude_stream()
        self.assertEqual("译文", llm.chat("提示", wire.CLAUDE, whole=True))


if __name__ == "__main__":
    unittest.main()
