"""Replay an OpenAI-compatible tool failure through the proxy with a fake MaaS upstream."""

from copy import deepcopy
import json

import httpx
import pytest

from conftest import local_test_client
import openai_compat as compat
from tool_recovery import apply_chat_recovery_hint, next_tool_suppression
from usage import Usage
import prism_gateway as vp


@pytest.fixture
def chat(request):
    suffix = getattr(request, "param", ".java")
    path = f"src/RecoveryProbe{suffix}"
    return {
        "model": "deepseek-v4.1-flash-maas",
        "messages": [
            {"role": "user", "content": "Read the Java source."},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-probe",
                        "type": "function",
                        "function": {
                            "name": "read_image",
                            "arguments": json.dumps({"file_path": path}),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call-probe",
                "content": (
                    f'Error: cannot read "{path}": the {suffix} extension does not declare '
                    "a supported image format; read_image accepts PNG/JPEG/WebP/GIF files, "
                    "including extension-less files in those formats"
                ),
            },
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "parameters": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "file_path": {
                                "type": "string",
                                "description": "Path to read",
                            },
                            "offset": {"type": "number"},
                        },
                        "required": ["file_path"],
                    },
                },
            }
        ],
    }


@pytest.mark.parametrize("chat", [".java", ".md"], indirect=True)
def test_appends_hint_once(chat):
    chat["tools"].append({"type": "function", "function": {"name": "read_image"}})
    original = deepcopy(chat)
    assert apply_chat_recovery_hint(chat)
    assert chat["messages"][:-1] == original["messages"][:-1]
    assert chat["messages"][-1]["content"].startswith(
        original["messages"][-1]["content"] + "\n\n"
    )
    arguments = original["messages"][1]["tool_calls"][0]["function"]["arguments"]
    assert f"use read with {arguments}" in chat["messages"][-1]["content"]
    assert (
        "read_image with the actual supported image path"
        in chat["messages"][-1]["content"]
    )
    assert chat["tools"] == original["tools"]
    assert next_tool_suppression(original) is None
    assert not apply_chat_recovery_hint(chat)


@pytest.mark.parametrize(
    "case",
    [
        "no_candidate",
        "other_id",
        "placeholder",
        "permission",
        "success",
        "later_user",
        "forced_tool",
        "duplicate_candidate",
        "other_required_arg",
        "parallel",
        "invalid_args",
        "limited_path",
        "schema_constraint",
        "wrong_result_name",
        "wrong_extension",
        "binary_document",
        "png",
    ],
)
def test_leaves_other_requests_unchanged(chat, case):
    tool_calls = chat["messages"][1]["tool_calls"]
    if case == "no_candidate":
        chat["tools"].clear()
    elif case == "other_id":
        chat["messages"][-1]["tool_call_id"] = "other"
    elif case == "placeholder":
        tool_calls[0]["function"]["arguments"] = '{"file_path":"x"}'
        chat["messages"][-1][
            "content"
        ] = 'Error: cannot read "x" as an image: model does not declare image input'
    elif case in {"permission", "success"}:
        chat["messages"][-1]["content"] = (
            "Error: Permission denied"
            if case == "permission"
            else "File read successfully"
        )
    elif case == "later_user":
        chat["messages"].append({"role": "user", "content": "Continue"})
    elif case == "forced_tool":
        chat["tool_choice"] = "required"
    elif case == "duplicate_candidate":
        chat["tools"].append(deepcopy(chat["tools"][0]))
    elif case == "other_required_arg":
        chat["tools"][0]["function"]["parameters"]["required"].append("mode")
    elif case == "parallel":
        tool_calls.append({**tool_calls[0], "id": "other"})
    elif case == "invalid_args":
        tool_calls[0]["function"]["arguments"] = '{"file_path":'
    elif case == "limited_path":
        chat["tools"][0]["function"]["parameters"]["properties"]["file_path"][
            "enum"
        ] = ["another.java"]
    elif case == "schema_constraint":
        chat["tools"][0]["function"]["parameters"]["maxProperties"] = 0
    elif case == "wrong_result_name":
        chat["messages"][-1]["name"] = "other_tool"
    elif case == "wrong_extension":
        chat["messages"][-1]["content"] = chat["messages"][-1]["content"].replace(
            "the .java extension",
            "the .md extension",
        )
    elif case in {"binary_document", "png"}:
        call = tool_calls[0]["function"]
        suffix = ".pdf" if case == "binary_document" else ".png"
        call["arguments"] = call["arguments"].replace(".java", suffix)
        chat["messages"][-1]["content"] = chat["messages"][-1]["content"].replace(
            ".java", suffix
        )
    original = deepcopy(chat)
    assert not apply_chat_recovery_hint(chat)
    assert chat == original


@pytest.mark.parametrize("stream", [False, True])
def test_default_and_enabled_through_chat_entry_point(
    chat, stream, tmp_path, monkeypatch, caplog
):
    monkeypatch.delenv("PROXY_API_KEY", raising=False)
    monkeypatch.delenv("TOOL_RECOVERY_AUTO_ENABLED", raising=False)
    monkeypatch.setattr(compat, "ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-vertex-key")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "synthetic-project")
    monkeypatch.setattr(vp, "USAGE", Usage(data_dir=str(tmp_path / "usage")))
    requests = []

    def upstream(request):
        requests.append(json.loads(request.content))
        if stream:
            return httpx.Response(
                200,
                text=(
                    'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
                    "data: [DONE]\n\n"
                ),
                headers={"Content-Type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    monkeypatch.setattr(
        compat,
        "_client",
        lambda *args: httpx.Client(transport=httpx.MockTransport(upstream)),
    )
    chat["stream"] = stream
    with local_test_client(vp.app) as client, caplog.at_level("INFO"):
        baseline = client.post("/v1/chat/completions", json=chat)
        monkeypatch.setenv("TOOL_RECOVERY_AUTO_ENABLED", "1")
        experiment = client.post("/v1/chat/completions", json=chat)
    assert baseline.status_code == experiment.status_code == 200
    before, after = requests
    assert before["tools"] == after["tools"]
    assert before["messages"][:-1] == after["messages"][:-1]
    assert before["messages"][-1]["content"] == chat["messages"][-1]["content"]
    assert after["messages"][-1]["content"].startswith(
        before["messages"][-1]["content"] + "\n\nRecovery suggestion:"
    )
    records = [
        r.message for r in caplog.records if r.message.startswith("tool_recovery_hint ")
    ]
    assert len(records) == 1 and "reason=source_image_mismatch" in records[0]
    assert "RecoveryProbe.java" not in records[0]


def append_failure(chat, call_id, path="src/RecoveryProbe.java"):
    assistant, result = deepcopy(chat["messages"][1:3])
    call = assistant["tool_calls"][0]
    call["id"] = result["tool_call_id"] = call_id
    old_path = json.loads(call["function"]["arguments"])["file_path"]
    call["function"]["arguments"] = json.dumps({"file_path": path})
    result["content"] = result["content"].replace(old_path, path)
    chat["messages"].extend([assistant, result])


@pytest.mark.parametrize("chat", [".md"], indirect=True)
def test_recovery_is_local_to_each_document_before_a_real_image(chat):
    image_tool = {"type": "function", "function": {"name": "read_image"}}
    chat["tools"].append(image_tool)

    def append_success(name, path, call_id, content):
        chat["messages"].extend(
            [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps({"file_path": path}),
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": call_id, "content": content},
            ]
        )

    first = deepcopy(chat)
    assert apply_chat_recovery_hint(first)
    assert first["tools"] == chat["tools"]
    append_success("read", "src/RecoveryProbe.md", "read-one", "FIRST MARKER")
    second_path = "docs/second note.md"
    append_failure(chat, "image-two", second_path)
    assert next_tool_suppression(chat) is None
    second = deepcopy(chat)
    assert apply_chat_recovery_hint(second)
    hint = second["messages"][-1]["content"].split("\n\n")[-1]
    assert json.dumps({"file_path": second_path}) in hint
    assert "RecoveryProbe" not in hint
    assert second["tools"] == chat["tools"]
    append_success("read", second_path, "read-two", "SECOND MARKER")
    append_success(
        "read_image", "docs/figure.png", "read-figure", "PNG read successfully"
    )
    assert not apply_chat_recovery_hint(chat)
    assert next_tool_suppression(chat) is None
    assert image_tool in chat["tools"]


@pytest.mark.parametrize(
    "case",
    [
        "first",
        "second",
        "third",
        "duplicate_id",
        "interruption",
        "later_user",
        "forced",
        "missing_replacement",
    ],
)
def test_suppression_only_on_transition_to_two_failures(chat, case):
    if case != "first":
        if case == "interruption":
            chat["messages"].append({"role": "user", "content": "Start a new task."})
        append_failure(
            chat,
            "call-probe" if case == "duplicate_id" else "call-second",
            "./src/RecoveryProbe.java",
        )
    if case == "third":
        append_failure(chat, "call-third")
    if case == "later_user":
        chat["messages"].append({"role": "user", "content": "Continue."})
    if case == "forced":
        chat["tool_choice"] = {"type": "function", "function": {"name": "read_image"}}
    if case == "missing_replacement":
        chat["tools"].clear()
    original = deepcopy(chat)
    decision = next_tool_suppression(chat)
    assert chat == original
    if case == "second":
        assert decision is not None and decision.tool == "read_image"
        assert next_tool_suppression(chat) == decision
    else:
        assert decision is None


@pytest.mark.parametrize(
    "case",
    [
        "parallel_first",
        "parallel_second",
        "reordered_results",
        "parallel_third",
        "missing_result",
        "duplicate_result",
        "duplicate_call",
        "unknown_result",
        "repeated_id_across_batches",
        "success_in_batch",
        "other_tool_in_batch",
    ],
)
def test_suppression_matches_complete_parallel_batches(chat, case):
    append_failure(chat, "call-second")
    if case == "parallel_first":
        del chat["messages"][3:5]
        assistant, result = chat["messages"][1:3]
    else:
        assistant, result = chat["messages"][3:5]
    second_call = deepcopy(assistant["tool_calls"][0])
    second_result = deepcopy(result)
    second_call["id"] = second_result["tool_call_id"] = "parallel-extra"
    assistant["tool_calls"].append(second_call)
    chat["messages"].append(second_result)

    if case == "reordered_results":
        chat["messages"][-2:] = reversed(chat["messages"][-2:])
    elif case == "parallel_third":
        append_failure(chat, "call-third")
    elif case == "missing_result":
        chat["messages"].pop()
    elif case == "duplicate_result":
        second_result["tool_call_id"] = result["tool_call_id"]
    elif case == "duplicate_call":
        second_call["id"] = assistant["tool_calls"][0]["id"]
    elif case == "unknown_result":
        second_result["tool_call_id"] = "unrelated"
    elif case == "repeated_id_across_batches":
        second_call["id"] = second_result["tool_call_id"] = "call-probe"
    elif case == "success_in_batch":
        second_result["content"] = "Read succeeded."
    elif case == "other_tool_in_batch":
        second_call["function"]["name"] = "other_tool"

    decision = next_tool_suppression(chat)
    if case in {"parallel_second", "reordered_results"}:
        assert decision is not None and decision.tool == "read_image"
        assert decision.call_ids == frozenset({"call-second", "parallel-extra"})
    else:
        assert decision is None


@pytest.mark.parametrize("chat", [".java", ".md"], indirect=True)
def test_one_request_suppression_preserves_history_and_restores_tools(
    chat, tmp_path, monkeypatch, caplog
):
    monkeypatch.delenv("PROXY_API_KEY", raising=False)
    monkeypatch.delenv("TOOL_RECOVERY_SUPPRESS_ENABLED", raising=False)
    monkeypatch.setenv("TOOL_RECOVERY_AUTO_ENABLED", "1")
    monkeypatch.setattr(compat, "ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-vertex-key")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "synthetic-project")
    monkeypatch.setattr(vp, "USAGE", Usage(data_dir=str(tmp_path / "usage")))
    payloads = []

    def upstream(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    monkeypatch.setattr(
        compat,
        "_client",
        lambda *args: httpx.Client(transport=httpx.MockTransport(upstream)),
    )
    chat["tools"].extend(
        {
            "type": "function",
            "function": {"name": name, "parameters": {"type": "object"}},
        }
        for name in ("read_image", "glob")
    )
    first_call = chat["messages"][1]["tool_calls"][0]
    path = json.loads(first_call["function"]["arguments"])["file_path"]
    append_failure(chat, "call-second", path)
    resumed = deepcopy(chat)
    resumed["messages"].extend(
        [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call-read",
                        "type": "function",
                        "function": {
                            "name": "read",
                            "arguments": first_call["function"]["arguments"],
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call-read", "content": "Read succeeded"},
        ]
    )
    with local_test_client(vp.app) as client, caplog.at_level("INFO"):
        assert client.post("/v1/chat/completions", json=chat).status_code == 200
        monkeypatch.setenv("TOOL_RECOVERY_SUPPRESS_ENABLED", "1")
        assert client.post("/v1/chat/completions", json=chat).status_code == 200
        assert client.post("/v1/chat/completions", json=resumed).status_code == 200
    default, filtered, restored = payloads
    assert default["tools"] == restored["tools"] == chat["tools"]
    assert filtered["tools"] == [chat["tools"][0], chat["tools"][2]]
    assert filtered["messages"] == chat["messages"]
    assert restored["messages"] == resumed["messages"]
    records = [
        r.message
        for r in caplog.records
        if r.message.startswith("tool_recovery_suppressed ")
    ]
    assert (
        len(records) == 1
        and "tool=read_image reason=source_image_mismatch" in records[0]
    )
    assert path not in records[0]
