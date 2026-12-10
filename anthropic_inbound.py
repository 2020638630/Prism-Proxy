"""Translate the supported Anthropic Messages subset through Prism's chat path."""

import json
import re
from uuid import uuid4

from fastapi.responses import JSONResponse, Response, StreamingResponse

from proxy_access import anthropic_error

_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,199}")


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        for block in value
    ):
        return "".join(block["text"] for block in value)
    raise ValueError


def _name(value):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError
    return value


def chat_payload(body):
    if set(body) - {
        "model",
        "max_tokens",
        "messages",
        "system",
        "stream",
        "temperature",
        "top_p",
        "stop_sequences",
        "tools",
        "tool_choice",
        "metadata",
        "thinking",
        "cache_control",
    }:
        raise ValueError
    model = body.get("model")
    maximum = body.get("max_tokens")
    if not isinstance(model, str) or not _MODEL.fullmatch(model):
        raise ValueError
    if type(maximum) is not int or not 0 < maximum <= 2**31 - 1:
        raise ValueError
    streaming = body.get("stream", False)
    if type(streaming) is not bool:
        raise ValueError
    thinking = body.get("thinking")
    if thinking is not None and thinking != {"type": "disabled"}:
        raise ValueError("当前协议转译不支持 Anthropic 签名思考，请关闭 thinking。")
    payload = {
        "model": model,
        "max_tokens": maximum,
        "stream": streaming,
        "messages": [],
    }
    if streaming:
        payload["stream_options"] = {"include_usage": True}
    messages = payload["messages"]
    if "system" in body:
        system = body["system"]
        messages.append({"role": "system", "content": _text(system)})
    history = body.get("messages")
    if not isinstance(history, list) or not history:
        raise ValueError
    for item in history:
        if not isinstance(item, dict) or item.get("role") not in ("assistant", "user"):
            raise ValueError
        role, content = item["role"], item.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list) or not content:
            raise ValueError
        pending = []
        assistant = None
        for block in content:
            if not isinstance(block, dict):
                raise ValueError
            kind = block.get("type")
            if kind == "text" and isinstance(block.get("text"), str):
                pending.append(block["text"])
            elif role == "assistant" and kind == "tool_use":
                arguments = block.get("input")
                if not isinstance(arguments, dict):
                    raise ValueError
                call = {
                    "id": _name(block.get("id")),
                    "type": "function",
                    "function": {
                        "name": _name(block.get("name")),
                        "arguments": json.dumps(
                            arguments, ensure_ascii=False, allow_nan=False
                        ),
                    },
                }
                if (
                    messages
                    and messages[-1].get("tool_calls")
                    and not pending
                    and messages[-1] is assistant
                ):
                    assistant["tool_calls"].append(call)
                else:
                    assistant = {
                        "role": "assistant",
                        "content": "".join(pending) or None,
                        "tool_calls": [call],
                    }
                    messages.append(assistant)
                    pending.clear()
            elif role == "user" and kind == "tool_result":
                # Anthropic requires results before optional user text.
                if pending or type(block.get("is_error", False)) is not bool:
                    raise ValueError
                result = _text(block.get("content", ""))
                if block.get("is_error"):
                    result = "[Tool error]\n" + result
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": _name(block.get("tool_use_id")),
                        "content": result,
                    }
                )
            else:
                raise ValueError
        if pending:
            messages.append({"role": role, "content": "".join(pending)})
    tools = body.get("tools", [])
    if not isinstance(tools, list) or len(tools) > 128:
        raise ValueError
    declarations = []
    tool_names = set()
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type", "custom") != "custom":
            raise ValueError("当前协议仅支持由客户端执行的自定义工具。")
        name = _name(tool.get("name"))
        schema = tool.get("input_schema")
        if name in tool_names or not isinstance(schema, dict):
            raise ValueError
        function = {"name": name, "parameters": schema}
        if "description" in tool:
            if not isinstance(tool["description"], str):
                raise ValueError
            function["description"] = tool["description"]
        declarations.append({"type": "function", "function": function})
        tool_names.add(name)
    if declarations:
        payload["tools"] = declarations
    if "tool_choice" in body:
        choice = body["tool_choice"]
        if not isinstance(choice, dict):
            raise ValueError
        mode = choice.get("type")
        if mode == "tool" and _name(choice.get("name")) in tool_names:
            payload["tool_choice"] = {
                "type": "function",
                "function": {"name": choice["name"]},
            }
        elif mode in ("auto", "any", "none") and (mode != "any" or tool_names):
            payload["tool_choice"] = "required" if mode == "any" else mode
        else:
            raise ValueError
        if "disable_parallel_tool_use" in choice:
            if type(choice["disable_parallel_tool_use"]) is not bool:
                raise ValueError
            payload["parallel_tool_calls"] = not choice["disable_parallel_tool_use"]
    if "stop_sequences" in body:
        stop = body["stop_sequences"]
        if (
            not isinstance(stop, list)
            or len(stop) > 32
            or not all(isinstance(s, str) and s for s in stop)
        ):
            raise ValueError
        payload["stop"] = stop
    for field in ("temperature", "top_p"):
        if field in body:
            value = body[field]
            if type(value) not in (int, float) or not 0 <= value <= 1:
                raise ValueError
            payload[field] = value
    return payload


def scrub_tools(tools, sanitizer):
    def scrub(value):
        if isinstance(value, str):
            return sanitizer.scrub(value)
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, dict):
            return {key: scrub(item) for key, item in value.items()}
        return value

    for tool in tools:
        function = tool["function"]
        if "description" in function:
            function["description"] = sanitizer.scrub(function["description"])
        function["parameters"] = scrub(function["parameters"])


def _usage(value):
    if not isinstance(value, dict):
        return {}
    usage = {}
    for source, target in (
        ("prompt_tokens", "input_tokens"),
        ("completion_tokens", "output_tokens"),
    ):
        count = value.get(source)
        if type(count) is int and count >= 0:
            usage[target] = count
    details = value.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if type(cached) is int and 0 <= cached <= usage.get("input_tokens", -1):
        usage["input_tokens"] -= cached
        usage["cache_read_input_tokens"] = cached
    return usage


def _stop(reason, sequence=None):
    if reason in ("stop", "end_turn"):
        return (
            ("stop_sequence", sequence)
            if isinstance(sequence, str) and sequence
            else ("end_turn", None)
        )
    if reason in ("tool_calls", "function_call", "tool_use"):
        return "tool_use", None
    if reason in ("length", "max_tokens"):
        return "max_tokens", None
    if reason in ("content_filter", "refusal"):
        return "refusal", None
    if reason == "stop_sequence" and isinstance(sequence, str) and sequence:
        return reason, sequence
    raise ValueError


def _message(model, usage):
    return {
        "id": "msg_" + uuid4().hex,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0, **usage},
    }


def _tool(identifier, name, fragments):
    arguments = json.loads("".join(fragments) or "{}")
    if not isinstance(arguments, dict):
        raise ValueError
    return {
        "type": "tool_use",
        "id": _name(identifier),
        "name": _name(name),
        "input": arguments,
    }


def _serialized(event, **fields):
    return (
        f"event: {event}\ndata: "
        + json.dumps({"type": event, **fields}, ensure_ascii=False)
        + "\n\n"
    )


class MessagesEvents:
    """Preserve text incrementality; serialize interleaved tool blocks at completion."""

    def __init__(self, model):
        self.model = model
        self.usage = {}
        self.tools = {}
        self.tool_bytes = 0
        self.index = 0
        self.in_text = False
        self.started = False
        self.ended = False
        self.reason = None
        self.sequence = None

    def _start(self):
        if not self.started:
            self.started = True
            yield _serialized("message_start", message=_message(self.model, self.usage))

    def _close_text(self):
        if self.in_text:
            yield _serialized("content_block_stop", index=self.index)
            self.index += 1
            self.in_text = False

    def _finish(self):
        reason, sequence = _stop(self.reason, self.sequence)
        # A terminal truncation can leave incomplete inputs. Never present them as executable.
        tools = []
        if reason == "tool_use":
            if not self.tools:
                raise ValueError
            for identifier, name, fragments in self.tools.values():
                tools.append((_tool(identifier, name, fragments), fragments))
        yield from self._start()
        yield from self._close_text()
        for block, fragments in tools:
            yield _serialized(
                "content_block_start",
                index=self.index,
                content_block={**block, "input": {}},
            )
            for piece in fragments:
                yield _serialized(
                    "content_block_delta",
                    index=self.index,
                    delta={"type": "input_json_delta", "partial_json": piece},
                )
            yield _serialized("content_block_stop", index=self.index)
            self.index += 1
        yield _serialized(
            "message_delta",
            delta={"stop_reason": reason, "stop_sequence": sequence},
            usage={"output_tokens": 0, **self.usage},
        )
        yield _serialized("message_stop")
        self.ended = True

    def feed(self, line):
        if self.ended or not line.startswith(b"data:"):
            return
        payload = line[5:].strip()
        if payload == b"[DONE]":
            yield from self._finish()
            return
        frame = json.loads(payload)
        if "error" in frame:
            raise ValueError
        self.usage.update(_usage(frame.get("usage")))
        for choice in frame.get("choices") or ():
            if choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") or {}
            if piece := delta.get("content"):
                yield from self._start()
                if not self.in_text:
                    self.in_text = True
                    yield _serialized(
                        "content_block_start",
                        index=self.index,
                        content_block={"type": "text", "text": ""},
                    )
                yield _serialized(
                    "content_block_delta",
                    index=self.index,
                    delta={"type": "text_delta", "text": piece},
                )
            for tool in delta.get("tool_calls") or ():
                index = tool.get("index", 0)
                if type(index) is not int or not 0 <= index < 128:
                    raise ValueError
                call = self.tools.setdefault(index, ["", "", []])
                function = tool.get("function") or {}
                name, arguments = (
                    function.get("name") or "",
                    function.get("arguments") or "",
                )
                identifier = tool.get("id") or ""
                self.tool_bytes += len(name) + len(arguments) + len(identifier)
                if self.tool_bytes > 2 * 1024 * 1024:
                    raise ValueError
                if identifier and call[0] not in ("", identifier):
                    raise ValueError
                call[0] = identifier or call[0]
                call[1] += name
                if arguments:
                    call[2].append(arguments)
            if choice.get("finish_reason"):
                self.reason, self.sequence = choice["finish_reason"], choice.get(
                    "stop_sequence"
                )


class MessagesStream(Response):
    def __init__(self, upstream, model):
        super().__init__(media_type="text/event-stream")
        self.upstream = upstream
        self.events = MessagesEvents(model)

    async def __call__(self, scope, receive, send):
        pending = b""

        async def translate(message):
            nonlocal pending
            if message["type"] != "http.response.body":
                await send(message)
                return
            more = message.get("more_body", False)
            output = []
            if not self.events.ended:
                pending += message.get("body", b"")
                lines = pending.split(b"\n")
                pending = lines.pop()
                try:
                    if len(pending) > 2 * 1024 * 1024:
                        raise ValueError
                    for line in lines:
                        output.extend(self.events.feed(line))
                    if not more and not self.events.ended:
                        if pending:
                            output.extend(self.events.feed(pending))
                        if not self.events.ended:
                            raise ValueError
                except (
                    ValueError,
                    TypeError,
                    KeyError,
                    AttributeError,
                    RecursionError,
                ):
                    output.append(
                        _serialized(
                            "error",
                            error={
                                "type": "api_error",
                                "message": "上游模型响应中断或格式无效。",
                            },
                        )
                    )
                    self.events.ended = True
            if output or not more:
                await send({**message, "body": "".join(output).encode("utf-8")})

        # Preserve the gateway's original streaming disconnect and accounting lifecycle.
        await self.upstream(scope, receive, translate)


def adapt_response(response, model):
    if isinstance(response, StreamingResponse):
        return MessagesStream(response, model)
    if not 200 <= response.status_code < 300:
        headers = {
            name: response.headers[name]
            for name in ("retry-after", "www-authenticate")
            if name in response.headers
        }
        message = (
            json.loads(response.body).get("error", {}).get("message", "网关请求失败。")
        )
        return anthropic_error(response.status_code, message, headers)
    try:
        data = json.loads(response.body)
        choice = data["choices"][0]
        content = choice["message"]
        result = _message(model, _usage(data.get("usage")))
        if text := content.get("content"):
            result["content"].append({"type": "text", "text": text})
        reason, sequence = _stop(
            choice.get("finish_reason"), choice.get("stop_sequence")
        )
        if reason == "tool_use":
            for tool in content["tool_calls"]:
                function = tool["function"]
                result["content"].append(
                    _tool(
                        tool["id"], function["name"], [function.get("arguments") or ""]
                    )
                )
            if not content["tool_calls"]:
                raise ValueError
        result.update(stop_reason=reason, stop_sequence=sequence)
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RecursionError,
    ):
        return anthropic_error(502, "上游模型响应格式无效。")
    return JSONResponse(result)
