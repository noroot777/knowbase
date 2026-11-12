"""一次模型调用失败了,上层要分得出「这份内容自己不行」和「别的一切」。

被测的是 `llm.chat` / `llm.chat_stream` 抛出来的**类型**:服务指名按内容拒了它、或者回复
写到长度上限还没写完的,正好是 `CallFailed`;其余一律是它的子类 `Unavailable`。翻译那一头
按这个类型决定这次失败耗不耗内容的重试额度(`tests/test_translate_outage.py`)。

**一次请求里装的不只是内容**:模型名、协议参数、长度预算都是我们这一侧拼上去的。所以
「请求不被接受」不等于「内容不合格」—— 这里钉的是两张表的**乘积**:每一种报错(说的是
参数、模型、长度、服务,还是内容)× 每一种把报错送回来的途径(HTTP 状态码、200 的回包体、
Responses 的 `failed`、两种流事件),哪一格都得落在该落的那一边。只挑几格测,漏掉的那格
就是一批正常内容替一个配置错误赔掉额度。再加一条**没见过的失败形态默认落在哪一边**。

走真实 SDK + `httpx.MockTransport`(`tests/llm_wire.py`),不访问网络。
"""
from __future__ import annotations

import unittest
from unittest import mock

import httpx

from kb import llm
from tests import llm_wire as wire


def refuse(request):
    raise httpx.ConnectError("connection refused", request=request)


def stall(request):
    raise httpx.ReadTimeout("timed out", request=request)


def http(code):
    return lambda error: lambda request: httpx.Response(code, json={"error": error})


def no_choices(error):
    return lambda request: httpx.Response(200, json={
        "id": "x", "object": "chat.completion", "model": "test-model", "created": 0,
        "choices": None, "error": error})


def chat_stream_error(error):
    return lambda request: wire.sse((None, {"error": error}))


def failed(error):
    return lambda request: httpx.Response(200, json=wire.responses_reply(
        status="failed", error=error))


def responses_stream_error(error):
    return lambda request: wire.sse(("error", {
        "message": "流到一半", "param": None, **error, "type": "error", "sequence_number": 1}))


def responses_stream_failed(error):
    return lambda request: wire.sse(("response.failed", {
        "type": "response.failed", "sequence_number": 1,
        "response": wire.responses_reply(status="failed", error=error)}))


def claude_status(code, kind):
    return lambda request: httpx.Response(code, json={
        "type": "error", "error": {"type": kind, "message": "网关说的话"}})


# 把一份报错送回来的途径:(说明, OpenAI 走不走转换, 是不是流式, 报错 → 应答)。同一份报错走
# 不同的途径,在 SDK 里是不同的代码、落在异常上不同的位置。
CARRIERS = [
    ("HTTP 400", True, False, http(400)),
    ("HTTP 422", True, False, http(422)),
    ("流式请求的 HTTP 400", True, True, http(400)),
    ("200 没有 choices", True, False, no_choices),
    ("Chat 流到一半", True, True, chat_stream_error),
    ("Responses 的 HTTP 400", False, False, http(400)),
    ("Responses failed", False, False, failed),
    ("Responses 流里的 error 事件", False, True, responses_stream_error),
    ("Responses 流里的 response.failed", False, True, responses_stream_failed),
]

# 说的不是内容的报错。前四行是服务真会回的:模型不认我们拼上去的参数、模型名不对、长度预算
# 超了(预算里算着我们定死的输出上限)、只有一句笼统的「请求不对」。
UNSUPPORTED = {"message": "Unsupported parameter: 'max_completion_tokens' is not supported "
                          "with this model.", "type": "invalid_request_error",
               "param": "max_completion_tokens", "code": "unsupported_parameter"}
NOT_THE_CONTENT = [
    ("模型不认的参数", UNSUPPORTED),
    ("模型不存在", {"message": "The model does not exist", "type": "invalid_request_error",
                "param": "model", "code": "model_not_found"}),
    ("上下文超长", {"message": "maximum context length is 16000 tokens, you requested 16500 "
                          "(500 in the messages, 16000 in the completion)",
               "type": "invalid_request_error", "param": "messages",
               "code": "context_length_exceeded"}),
    ("笼统的请求不对", {"message": "bad request", "type": "invalid_request_error",
                 "param": None, "code": None}),
    ("服务自己的错", {"message": "upstream", "type": "server_error", "code": "server_error"}),
    ("限流", {"message": "slow down", "type": "rate_limit_error", "code": "rate_limit_exceeded"}),
    ("没见过的代码", {"message": "?", "code": "upstream_hiccup"}),
    ("什么都没带", {"message": "no available account"}),
    # 代码写的是内容审核,指名的字段却不是装内容的那一个:算参数的事。
    ("内容代码指着别的字段", {"message": "?", "code": "content_filter",
                    "param": "max_completion_tokens"}),
    # 名字只是开头几个字母跟装内容的字段一样:它们是参数。
    *((f"内容代码指着 {param}", {"message": "?", "code": "invalid_prompt", "param": param})
      for param in ("prompt_cache_key", "input_format", "messages_limit", "inputs")),
    # 字段形状不对的回包:读不懂,不算指名内容,更不许让归类自己抛错。
    ("代码是个对象", {"message": "?", "code": {"nested": "content_filter"}}),
    ("代码是个列表", {"message": "?", "code": ["content_filter"]}),
    ("代码是个数", {"message": "?", "code": 451}),
    ("字段是个对象", {"message": "?", "code": "content_filter", "param": {"name": "messages"}}),
]

THE_CONTENT = [
    ("内容策略", {"message": "Your request was rejected by the safety system.",
              "type": "invalid_request_error", "param": None,
              "code": "content_policy_violation"}),
    ("内容过滤,指着 prompt", {"message": "The response was filtered.", "type": None,
                      "param": "prompt", "code": "content_filter"}),
    ("内容过滤,指着 messages 里的一条", {"message": "filtered", "code": "content_filter",
                            "param": "messages[0].content"}),
    ("提示被标记", {"message": "Invalid prompt: flagged as potentially violating our usage "
                          "policy", "code": "invalid_prompt"}),
    ("内容过滤,指着 input 里的一项", {"message": "The input was filtered.", "code": "content_filter",
                           "param": "input[0].content"}),
    ("内容过滤,指着 prompt 下面的字段", {"message": "The prompt was filtered.", "code": "content_filter",
                              "param": "prompt.text"}),
]

# 压根没有回包体可读、或者 HTTP 自己已经表了态的失败。
NO_VERDICT = [
    *[(f"HTTP {code}", wire.OPENAI, True, False,
       lambda request, code=code: httpx.Response(code, json={"error": {"message": "网关说的话"}}))
      for code in (400, 401, 402, 403, 404, 408, 409, 413, 418, 422, 425, 429,
                   500, 502, 503, 504, 524, 529)],
    ("连不上", wire.OPENAI, True, False, refuse),
    ("超时", wire.OPENAI, True, False, stall),
    ("流式:连不上", wire.OPENAI, True, True, refuse),
    ("流式:超时", wire.OPENAI, True, True, stall),
    ("200 没有 choices,什么都没带", wire.OPENAI, True, False, no_choices(None)),
    ("200 回的不是 JSON", wire.OPENAI, True, False,
     lambda request: httpx.Response(200, content=b"<html>gateway</html>")),
    ("Responses 回的不是 JSON", wire.OPENAI, False, False,
     lambda request: httpx.Response(200, content=b"<html>gateway</html>")),
    ("Responses 连不上", wire.OPENAI, False, False, refuse),
    *[(f"Claude HTTP {code}:{kind}", wire.CLAUDE, True, False, claude_status(code, kind))
      for code, kind in ((400, "invalid_request_error"), (413, "request_too_large"),
                         (401, "authentication_error"), (404, "not_found_error"),
                         (429, "rate_limit_error"), (504, "timeout_error"),
                         (529, "overloaded_error"))],
    ("Claude 连不上", wire.CLAUDE, True, False, refuse),
    ("Claude 超时", wire.CLAUDE, True, False, stall),
    *[(f"Claude 流到一半 {kind}", wire.CLAUDE, True, stream,
       lambda request, kind=kind: wire.claude_broken(kind))
      for kind in ("overloaded_error", "api_error", "invalid_request_error")
      for stream in (False, True)],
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

    def kinds(self, errors):
        """每一种报错走每一种途径,抛出来的是哪一类。"""
        for carrier, conversion, stream, carry in CARRIERS:
            for name, error in errors:
                with self.subTest(carrier=carrier, error=name):
                    yield self.fail_with(wire.OPENAI, conversion, stream, carry(error))

    def test_a_rejected_request_is_not_a_rejected_content(self):
        for raised in self.kinds(NOT_THE_CONTENT):
            self.assertIsInstance(raised, llm.Unavailable)

    def test_content_the_service_names_is_the_contents(self):
        # 反过来钉一边:服务指名按内容拒了的,等多久原样再发都一样,得算在内容头上。
        for raised in self.kinds(THE_CONTENT):
            self.assertNotIsInstance(raised, llm.Unavailable)

    def test_a_failure_with_nothing_to_read_is_not_the_contents(self):
        for name, *shape in NO_VERDICT:
            with self.subTest(name):
                self.assertIsInstance(self.fail_with(*shape), llm.Unavailable)

    def test_an_http_verdict_is_not_overruled_by_the_body(self):
        # 状态码已经表了态(限流、鉴权、服务端错)时,回包体里顺手带的代码不许把它翻成
        # 「内容不行」。
        for code in (401, 403, 404, 413, 429, 500, 503):
            for name, error in THE_CONTENT:
                with self.subTest(code=code, error=name):
                    self.assertIsInstance(
                        self.fail_with(wire.OPENAI, True, False, http(code)(error)),
                        llm.Unavailable)

    def test_the_error_is_read_wherever_the_sdk_left_it(self):
        # 报错的类型在两家 SDK 里放的位置不一样,同一家的新旧版本也不一样:摊在异常自己身上、
        # 留在 `body` 里、留在 `body['error']` 里。三处都要读,读到的结论要一样。
        class Left(Exception):
            status_code = 200

        def left(where, kind):
            error = Left(kind)
            if where == "异常自己":
                error.type = kind
            elif where == "body":
                error.body = {"type": kind, "message": "x"}
            else:
                error.body = {"type": "error", "error": {"type": kind, "message": "x"}}
            return error

        for where in ("异常自己", "body", "body 里的 error"):
            with self.subTest(where):
                self.assertNotIsInstance(
                    llm._failure("Claude", left(where, "content_policy_violation")), llm.Unavailable)
                self.assertIsInstance(
                    llm._failure("Claude", left(where, "invalid_request_error")), llm.Unavailable)
        # 真实 SDK 走一遍同一条路:Anthropic 协议的中转站把上游的内容审核原样转回来。
        self.assertNotIsInstance(self.fail_with(
            wire.CLAUDE, True, False, claude_status(400, "content_policy_violation")), llm.Unavailable)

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

    def test_sorting_that_breaks_is_not_the_contents_either(self):
        # 归类自己出了错 = 读不懂这次失败。那也只能落在不计额度的那一边,不许变成一个没人
        # 认得的异常漏出去(上层会把它当成别的东西记账)。
        with mock.patch.object(llm, "_said", side_effect=TypeError("unhashable")):
            raised = self.fail_with(wire.OPENAI, True, False, http(400)(THE_CONTENT[0][1]))
        self.assertIsInstance(raised, llm.Unavailable)

    def test_the_message_says_who_and_what(self):
        error = self.fail_with(wire.OPENAI, True, False,
                               no_choices({"message": "no available account"}))
        self.assertIn("no available account", str(error))
        self.assertNotIn("NoneType", str(error))
        self.assertTrue(str(error).startswith("GPT 调用失败"))
        self.assertIn("回包里没有内容", str(self.fail_with(
            wire.OPENAI, True, False, no_choices(None))))
        self.assertIn("upstream", str(self.fail_with(
            wire.OPENAI, False, False, failed({"code": "server_error", "message": "upstream"}))))
        self.assertIn("max_completion_tokens", str(self.fail_with(
            wire.OPENAI, True, False, http(400)(UNSUPPORTED))))
        self.assertTrue(str(self.fail_with(
            wire.CLAUDE, True, False, claude_status(529, "overloaded_error"))
        ).startswith("Claude 调用失败"))

    def test_every_kind_is_still_the_runtime_error_callers_catch(self):
        for error in (UNSUPPORTED, THE_CONTENT[0][1]):
            self.line.reply = http(400)(error)
            with self.assertRaisesRegex(RuntimeError, "GPT 调用失败"):
                llm.chat("提示", wire.OPENAI)

    def test_a_missing_key_is_not_the_contents_either(self):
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
                # 服务照常处理了、回复却写不完:这是对这份内容下的结论,不是服务停了。
                self.assertNotIsInstance(caught.exception, llm.Unavailable)
                self.assertEqual("半截", llm.chat("提示", wire.OPENAI))
        self.line.reply = lambda request: wire.claude_stream("半截", stop="max_tokens")
        with self.assertRaisesRegex(llm.CallFailed, "截断") as caught:
            llm.chat("提示", wire.CLAUDE, whole=True)
        self.assertNotIsInstance(caught.exception, llm.Unavailable)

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
