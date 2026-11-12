"""OpenAI 文本调用:原生 Responses 或转换为 Chat Completions。"""

from __future__ import annotations

from collections.abc import Iterator


def _create(client, model_id: str, prompt: str, max_tokens: int,
            conversion_enabled: bool, stream: bool = False):
    output_limit = max(max_tokens, 16000)
    if conversion_enabled:
        return client.chat.completions.create(
            model=model_id, messages=[{"role": "user", "content": prompt}],
            max_completion_tokens=output_limit, stream=stream,
        )
    return client.responses.create(
        model=model_id, input=prompt, max_output_tokens=output_limit,
        stream=stream, store=False,
    )


class ResponseFailed(RuntimeError):
    """HTTP 回的是 200、失败写在回包里:Responses 的 `failed`、流里的 `error` 事件、中转站
    那种没有 choices 的回包。回包自报的代码、类型和它指名的请求字段原样带着(和 SDK 给
    HTTP 报错摊出来的是同一组名字)—— 这次失败算不算在内容头上,由 `llm._failure` 按它们
    判,这里不另判一遍,也不挑着带。
    """

    def __init__(self, message: str, code=None, type=None, param=None):
        super().__init__(message)
        self.code, self.type, self.param = code, type, param


def _failed(error, fallback: str) -> ResponseFailed:
    get = error.get if isinstance(error, dict) else lambda name: getattr(error, name, None)
    return ResponseFailed(str(get("message") or fallback), get("code"), get("type"), get("param"))


def _check_response(response) -> None:
    if getattr(response, "status", None) == "failed":
        raise _failed(getattr(response, "error", None), "Responses 请求失败")


def complete(client, model_id: str, prompt: str, max_tokens: int,
             conversion_enabled: bool, whole: bool = False) -> str:
    """`whole`:回复撞上长度上限时按失败抛(见 `llm.chat`)。"""
    from kb.llm import CallFailed

    response = _create(client, model_id, prompt, max_tokens, conversion_enabled)
    if conversion_enabled:
        # 中转站出毛病时会回一个 200、里面却没有 choices(多半带一个 error 字段)。
        choices = getattr(response, "choices", None)
        if not choices:
            raise _failed(getattr(response, "error", None), "回包里没有内容")
        cut = choices[0].finish_reason == "length"
        text = choices[0].message.content
    else:
        _check_response(response)
        cut = getattr(response, "status", None) == "incomplete"
        text = response.output_text
    if whole and cut:
        raise CallFailed("回复在长度上限处被截断")
    return (text or "").strip()


def text_stream(client, model_id: str, prompt: str, max_tokens: int,
                conversion_enabled: bool) -> Iterator[str]:
    with _create(client, model_id, prompt, max_tokens,
                 conversion_enabled, stream=True) as stream:
        for event in stream:
            if conversion_enabled:
                choices = getattr(event, "choices", None)
                delta = choices[0].delta.content if choices else None
            else:
                if event.type == "error":
                    # 事件自己的 type 恒为 "error",不是错误类型,不带过去
                    raise ResponseFailed(getattr(event, "message", None) or "Responses 流式请求失败",
                                         getattr(event, "code", None),
                                         param=getattr(event, "param", None))
                if event.type == "response.failed":
                    _check_response(event.response)
                delta = event.delta if event.type == "response.output_text.delta" else None
            if delta:
                yield delta
