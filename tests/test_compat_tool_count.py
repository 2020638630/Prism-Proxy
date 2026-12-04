"""Real-ASGI, fake-upstream regressions for compat stream tool accounting."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import anyio
import pytest
from conftest import local_test_client as TestClient

import openai_compat as compat
import prism_gateway as vp
from usage import Usage


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("LIMIT_MODE", "warn")
    monkeypatch.setenv("USAGE_DIAGNOSTICS", "0")
    value = Usage(str(tmp_path))
    monkeypatch.setattr(vp, "USAGE", value)
    monkeypatch.setattr(compat, "resolve", lambda model: ("offline", "upstream", {}))
    return value


def ledger_rows(ledger):
    return [
        json.loads(line)
        for path in Path(ledger.dir).glob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


def frame(*calls, choice=0, **extra):
    return {
        "id": "upstream-response",
        "choices": [
            {
                "index": choice,
                "delta": {"tool_calls": list(calls)},
                "finish_reason": None,
            }
        ],
        **extra,
    }


def call(index=0, call_id=None, name=None, arguments=""):
    value = {"function": {"arguments": arguments}}
    if index is not None:
        value["index"] = index
    if call_id is not None:
        value.update(id=call_id, type="function")
    if name is not None:
        value["function"]["name"] = name
    return value


def fake_stream(monkeypatch, script):
    def generate(*args):
        for value in script:
            if isinstance(value, Exception):
                raise value
            yield copy.deepcopy(value)

    monkeypatch.setattr(compat, "iter_chunks", generate)


def request_body():
    return {
        "model": "offline/test",
        "stream": True,
        "messages": [{"role": "user", "content": "offline tool accounting"}],
    }


def post():
    return TestClient(vp.app).post("/v1/chat/completions", json=request_body())


def received_frames(response):
    return [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line[6:] != "[DONE]"
    ]


def test_one_tool_argument_fragments_count_once(ledger, monkeypatch):
    fake_stream(
        monkeypatch,
        [
            frame(call(call_id="call_read", name="read", arguments='{"path":')),
            frame(call(arguments='"sample.md"')),
            frame(call(arguments="}")),
        ],
    )
    result = post()
    assert result.status_code == 200
    [row] = ledger_rows(ledger)
    assert row["ok"] is True
    assert row["tools"] == 1


def test_parallel_tools_with_interleaved_fragments_count_twice(ledger, monkeypatch):
    fake_stream(
        monkeypatch,
        [
            frame(
                call(0, "call_a", "read", '{"path":'),
                call(1, "call_b", "read_image", '{"file_path":'),
            ),
            frame(call(1, arguments='"image.png"}')),
            frame(call(0, arguments='"sample.md"}')),
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ],
    )
    assert post().status_code == 200
    [row] = ledger_rows(ledger)
    assert row["tools"] == 2


@pytest.mark.parametrize("tool_index", [0, None])
def test_same_tool_slot_or_id_in_distinct_choices_counts_separately(
    ledger, monkeypatch, tool_index
):
    first = frame(call(tool_index, "same_id", "read", "{}"), choice=0)
    second = frame(call(tool_index, "same_id", "read", "{}"), choice=1)
    fake_stream(
        monkeypatch, [{"choices": first["choices"] + second["choices"]}, first, second]
    )
    assert post().status_code == 200
    [row] = ledger_rows(ledger)
    assert row["tools"] == 2


@pytest.mark.parametrize("tool_index", [0, None])
def test_repeated_id_and_cumulative_snapshots_do_not_repeat_count(
    ledger, monkeypatch, tool_index
):
    initial = frame(call(tool_index, "repeated", "read", '{"path":'))
    cumulative = frame(call(tool_index, "repeated", "read", '{"path":"sample.md"}'))
    fake_stream(monkeypatch, [initial, initial, cumulative, cumulative])
    assert post().status_code == 200
    [row] = ledger_rows(ledger)
    assert row["tools"] == 1


def test_stable_id_links_indexless_frame_to_later_indexed_frame(ledger, monkeypatch):
    fake_stream(
        monkeypatch,
        [
            frame(call(None, "same_call", "read", '{"path":')),
            frame(call(0, "same_call", arguments='"sample.md"}')),
        ],
    )
    assert post().status_code == 200
    [row] = ledger_rows(ledger)
    assert row["tools"] == 1


@pytest.mark.parametrize(
    "script",
    [
        [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "plain text"},
                        "finish_reason": "stop",
                    }
                ]
            }
        ],
        [{"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}],
        [
            {
                "choices": [
                    {"index": 0, "delta": {"tool_calls": []}, "finish_reason": "stop"}
                ]
            }
        ],
    ],
)
def test_text_usage_and_empty_tool_lists_count_zero(ledger, monkeypatch, script):
    fake_stream(monkeypatch, script)
    assert post().status_code == 200
    [row] = ledger_rows(ledger)
    assert row["tools"] == 0


def test_tool_count_does_not_change_names_arguments_ids_indexes_or_extensions(
    ledger, monkeypatch
):
    first = frame(
        call(0, "call_wire", "rea", '{"path":"D:\\\\sample'),
        extra_properties={"upstream_extension": 1},
    )
    first["choices"][0]["delta"]["tool_calls"][0]["extra_properties"] = {
        "nested_extension": True
    }
    script = [
        first,
        frame(call(0, name="d", arguments='\\\\notes.md"}')),
        frame(call(1, "call_image", "read_image", '{"file_path":"image.png"}')),
    ]
    fake_stream(monkeypatch, script)
    result = post()
    assert result.status_code == 200
    received = received_frames(result)
    assert len(received) == len(script)
    for original, forwarded in zip(script, received):
        assert forwarded.pop("model") == "offline/test"
        assert forwarded == original
    [row] = ledger_rows(ledger)
    assert row["tools"] == 2


def test_midstream_failure_keeps_observed_count_and_one_ledger_row(ledger, monkeypatch):
    fake_stream(
        monkeypatch,
        [
            frame(
                call(0, "a", "read", "{}"),
                call(1, "b", "read_image", "{}"),
                usage={"prompt_tokens": 10, "completion_tokens": 3},
            ),
            frame(call(0, arguments="")),
            RuntimeError("offline interrupted upstream"),
        ],
    )
    result = post()
    assert result.status_code == 200
    assert any("error" in chunk for chunk in received_frames(result))
    [row] = ledger_rows(ledger)
    assert row["tools"] == 2
    assert row["ok"] is False
    assert (row["in"], row["out"]) == (10, 3)


def test_tool_ids_do_not_leak_across_client_requests(ledger, monkeypatch):
    fake_stream(monkeypatch, [frame(call(0, "same_across_requests", "read", "{}"))])
    assert post().status_code == post().status_code == 200
    first, second = ledger_rows(ledger)
    assert [first["tools"], second["tools"]] == [1, 1]
    assert first["observation"]["request_id"] != second["observation"]["request_id"]


@pytest.mark.parametrize("disconnect_before_body", [False, True])
def test_asgi_disconnect_keeps_tool_count_and_closes_upstream_once(
    ledger, monkeypatch, disconnect_before_body
):
    closed = []
    sent_messages = []

    def generate(*args):
        try:
            yield frame(
                call(0, "a", "read", "{}"),
                call(1, "b", "read_image", "{}"),
                usage={"prompt_tokens": 10, "completion_tokens": 3},
            )
            yield frame(call(0, arguments=""))
        finally:
            closed.append(True)

    monkeypatch.setattr(compat, "iter_chunks", generate)

    async def exercise():
        sent = anyio.Event()
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {
                    "type": "http.request",
                    "body": json.dumps(request_body()).encode(),
                    "more_body": False,
                }
            await sent.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent_messages.append(message["type"])
            disconnect_now = (
                message["type"] == "http.response.start"
                if disconnect_before_body
                else message["type"] == "http.response.body" and message.get("body")
            )
            if disconnect_now:
                sent.set()
                # Hold the sender until the ASGI disconnect listener cancels it.
                await anyio.sleep_forever()

        await vp.app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/v1/chat/completions",
                "raw_path": b"/v1/chat/completions",
                "query_string": b"",
                "root_path": "",
                "headers": [(b"content-type", b"application/json")],
                "client": ("127.0.0.1", 1234),
                "server": ("test", 80),
            },
            receive,
            send,
        )

    anyio.run(exercise)
    [row] = ledger_rows(ledger)
    assert row["tools"] == 2
    assert row["ok"] is False
    assert row["err"] == "cancelled_or_disconnected"
    assert (row["in"], row["out"]) == (10, 3)
    assert closed == [True]
    if disconnect_before_body:
        # The first upstream frame was prefetched but the SSE body generator
        # never started. Accounting must come from the captured first frame.
        assert sent_messages == ["http.response.start"]


def test_late_frame_links_separate_id_and_index_aliases_without_double_count(
    ledger, monkeypatch
):
    fake_stream(
        monkeypatch,
        [
            frame(call(None, "call_alias", "read", '{"path":')),
            frame(call(0, arguments='"sample.md"')),
            frame(call(0, "call_alias", arguments="}")),
            frame(call(None, "call_alias", arguments="")),
            frame(call(0, arguments="")),
        ],
    )
    assert post().status_code == 200
    [row] = ledger_rows(ledger)
    assert row["tools"] == 1
