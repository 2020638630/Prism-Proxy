"""Offline real-route/JSONL regressions for trustworthy usage observations."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace as NS

import anyio
import pytest
from conftest import local_test_client as TestClient
from google.genai import types

import openai_compat as compat
import usage_observation as observation
import prism_gateway as vp
from local_settings import ModelPriceSettings
from usage import Usage
from usage_observation import UsageSnapshot, request_summary


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("LIMIT_MODE", "warn")
    monkeypatch.setenv("USAGE_DIAGNOSTICS", "1")
    monkeypatch.setenv("SERVER_TOOL_BRIDGE", "0")
    monkeypatch.setenv("RETRY_MAX_ATTEMPTS", "1")
    value = Usage(str(tmp_path))
    monkeypatch.setattr(vp, "USAGE", value)
    monkeypatch.setattr(compat, "resolve", lambda model: None)
    observation._SESSIONS.clear()
    vp._SIG_CACHE.clear()
    return value


def rows(ledger):
    result = []
    for path in Path(ledger.dir).glob("*.jsonl"):
        result.extend(
            json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
        )
    return result


@pytest.mark.parametrize("stream", [False, True])
def test_signature_events_are_request_local_and_survive_into_stats(
    ledger, monkeypatch, tmp_path, stream
):
    monkeypatch.setattr(vp, "_SIG_FILE", str(tmp_path / "sig" / "signatures.jsonl"))
    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 1)
    saved = types.Part(function_call=types.FunctionCall(name="Read", args={}))
    saved.thought_signature = b"PRIVATE-SIGNATURE"
    vp._remember_part("known", saved)
    new_part = types.Part(function_call=types.FunctionCall(name="Read", args={}))
    new_part.thought_signature = b"NEXT-SIGNATURE"
    response = types.GenerateContentResponse(
        candidates=[
            types.Candidate(content=types.Content(role="model", parts=[new_part]))
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=100,
            candidates_token_count=2,
            cached_content_token_count=0,
        ),
    )
    monkeypatch.setattr(
        vp,
        "get_client",
        lambda: NS(
            models=NS(
                generate_content=lambda **kwargs: response,
                generate_content_stream=lambda **kwargs: iter([response]),
            )
        ),
    )
    messages = [{"role": "user", "content": "private-task"}]
    for call_id in ("known", "missing"):
        messages.extend(
            [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "Read", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": call_id, "content": "private-result"},
            ]
        )
    result = post(stream=stream, messages=messages)
    assert result.status_code == 200
    [row] = rows(ledger)
    events = row["observation"]["signature_cache"]
    assert events == {
        "lookups": 2,
        "hits": 1,
        "misses": 1,
        "degraded_calls": 1,
        "evictions": 1,
    }
    assert "PRIVATE-SIGNATURE" not in json.dumps(row)
    assert "private-task" not in json.dumps(row)
    assert "private-result" not in json.dumps(row)
    stats = TestClient(vp.app).get("/stats").json()
    cache = stats["today"]["cache_observation"]
    assert cache["zero"] == 1
    assert cache["token_hit_ratio"] == 0
    assert cache["signature_cache"]["degraded_calls"] == 1
    assert "明确零值 1" in TestClient(vp.app).get("/stats?format=html").text
    post(stream=stream)
    second = rows(ledger)[1]["observation"]["signature_cache"]
    assert second["lookups"] == 0
    assert second["degraded_calls"] == 0


def post(stream=True, model="gemini-3.8-flash", **kwargs):
    return TestClient(vp.app).post(
        "/v1/chat/completions",
        json={
            "model": model,
            "messages": [{"role": "user", "content": "usage observation test"}],
            "stream": stream,
            "stream_options": {"include_usage": True},
            **kwargs,
        },
    )


def chunks(response):
    return [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line[6:] != "[DONE]"
    ]


def piece(metadata=None, text="text"):
    return NS(text=text, candidates=[], usage_metadata=metadata)


def gemini_stream(monkeypatch, script):
    def generate(**kwargs):
        for value in script:
            if isinstance(value, Exception):
                raise value
            yield value

    monkeypatch.setattr(
        vp, "get_client", lambda: NS(models=NS(generate_content_stream=generate))
    )


def compat_stream(monkeypatch, script):
    monkeypatch.setattr(compat, "resolve", lambda model: ("fake", "model", {}))

    def generate(*args):
        for value in script:
            if isinstance(value, Exception):
                raise value
            yield copy.deepcopy(value)

    monkeypatch.setattr(compat, "iter_chunks", generate)


@pytest.mark.parametrize("cache_tail, expected_cache", [(None, 8), (0, 0), (4, 4)])
def test_gemini_partial_metadata_and_no_usage_tail(
    ledger, monkeypatch, cache_tail, expected_cache
):
    # Real SDK types default omitted fields to None; zero must stay distinct.
    meta = {
        "candidates_token_count": 5,
        "thoughts_token_count": 3,
        "total_token_count": 18,
    }
    if cache_tail is not None:
        meta["cached_content_token_count"] = cache_tail
    gemini_stream(
        monkeypatch,
        [
            piece(
                types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=10, cached_content_token_count=8
                )
            ),
            piece(types.GenerateContentResponseUsageMetadata(**meta)),
            piece(),
            piece(NS(candidates_token_count=5)),
            piece(),
        ],
    )
    result = post()
    assert result.status_code == 200
    usage = chunks(result)[-1]["usage"]
    assert (
        usage["prompt_tokens"],
        usage["completion_tokens"],
        usage["thoughts_token_count"],
        usage["cached_tokens"],
    ) == (10, 8, 3, expected_cache)
    [row] = rows(ledger)
    assert (row["in"], row["out"], row["th"], row["cache"]) == (
        10,
        8,
        3,
        expected_cache,
    )
    assert row["observation"]["usage_present"] is True
    assert row["observation"]["cache_reported"] is True
    assert row["observation"]["usage_complete"] is True


@pytest.mark.parametrize("provider", ["gemini", "compat"])
def test_stream_explicit_zero_is_not_high_water_mark(ledger, monkeypatch, provider):
    if provider == "gemini":
        gemini_stream(
            monkeypatch,
            [
                piece(
                    NS(
                        prompt_token_count=10,
                        candidates_token_count=4,
                        thoughts_token_count=2,
                        total_token_count=16,
                        cached_content_token_count=8,
                    )
                ),
                piece(
                    NS(
                        prompt_token_count=0,
                        candidates_token_count=0,
                        thoughts_token_count=0,
                        total_token_count=0,
                        cached_content_token_count=0,
                    )
                ),
            ],
        )
    else:
        compat_stream(
            monkeypatch,
            [
                {
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 4,
                        "prompt_tokens_details": {"cached_tokens": 8},
                    }
                },
                {
                    "usage": {
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "prompt_tokens_details": {"cached_tokens": 0},
                    }
                },
            ],
        )
    result = post(model="ollama/fake" if provider == "compat" else "gemini-3.8-flash")
    assert result.status_code == 200
    [row] = rows(ledger)
    assert (row["in"], row["out"], row["cache"]) == (0, 0, 0)
    assert row["observation"]["cache_reported"] is True


@pytest.mark.parametrize("provider", ["gemini", "compat"])
def test_cache_only_update_does_not_clear_other_fields(ledger, monkeypatch, provider):
    if provider == "gemini":
        gemini_stream(
            monkeypatch,
            [
                piece(NS(prompt_token_count=10, candidates_token_count=4)),
                piece(NS(cached_content_token_count=7)),
                piece(),
            ],
        )
    else:
        compat_stream(
            monkeypatch,
            [
                {"usage": {"prompt_tokens": 10, "completion_tokens": 4}},
                {"usage": {"prompt_tokens_details": {"cached_tokens": 7}}},
                {"choices": []},
            ],
        )
    result = post()
    assert result.status_code == 200
    [row] = rows(ledger)
    assert (row["in"], row["out"], row["cache"]) == (10, 4, 7)
    usage = [c["usage"] for c in chunks(result) if "usage" in c][-1]
    assert usage["prompt_tokens"] == 10 and usage["completion_tokens"] == 4


@pytest.mark.parametrize("reported", [None, 0])
def test_unknown_cache_distinct_from_reported_zero(ledger, monkeypatch, reported):
    fields = {"prompt_token_count": 10, "candidates_token_count": 4}
    if reported is not None:
        fields["cached_content_token_count"] = reported
    gemini_stream(monkeypatch, [piece(NS(**fields)), piece()])
    assert post().status_code == 200
    [row] = rows(ledger)
    assert row["cache"] == 0
    assert row["observation"]["cache_reported"] is (reported is not None)


@pytest.mark.parametrize("provider", ["gemini", "compat"])
@pytest.mark.parametrize("fail_at_start", [False, True])
def test_stream_failure_records_once_with_known_tokens(
    ledger, monkeypatch, provider, fail_at_start
):
    if provider == "gemini":
        script = (
            []
            if fail_at_start
            else [
                piece(
                    NS(
                        prompt_token_count=10,
                        candidates_token_count=4,
                        cached_content_token_count=7,
                    )
                )
            ]
        )
        gemini_stream(
            monkeypatch, [*script, RuntimeError(" 400 test upstream failure")]
        )
    else:
        script = (
            []
            if fail_at_start
            else [
                {
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 4,
                        "prompt_cache_hit_tokens": 7,
                    },
                    "choices": [],
                }
            ]
        )
        compat_stream(
            monkeypatch, [*script, RuntimeError(" 400 test upstream failure")]
        )
    response = post()
    assert response.status_code == (502 if fail_at_start else 200)
    [row] = rows(ledger)
    assert row["ok"] is False
    assert (row["in"], row["out"], row["cache"]) == (
        (0, 0, 0) if fail_at_start else (10, 4, 7)
    )
    assert row["observation"]["usage_complete"] is False
    assert row["observation"]["usage_present"] is (not fail_at_start)


def test_compat_cumulative_snapshots_are_not_added(ledger, monkeypatch):
    compat_stream(
        monkeypatch,
        [
            {
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 1,
                    "prompt_cache_hit_tokens": 8,
                }
            },
            {"usage": {"completion_tokens": 3}},
            {"usage": {"completion_tokens": 3}},
            {"choices": []},
        ],
    )
    result = post()
    [row] = rows(ledger)
    assert (row["in"], row["out"], row["cache"]) == (10, 3, 8)
    assert [c["usage"] for c in chunks(result) if "usage" in c][-1][
        "prompt_tokens_details"
    ]["cached_tokens"] == 8


def test_independent_requests_do_not_share_snapshots(ledger, monkeypatch):
    gemini_stream(
        monkeypatch,
        [
            piece(
                NS(
                    prompt_token_count=10,
                    candidates_token_count=4,
                    cached_content_token_count=7,
                )
            )
        ],
    )
    post()
    gemini_stream(
        monkeypatch, [piece(NS(prompt_token_count=20, candidates_token_count=5))]
    )
    post()
    first, second = rows(ledger)
    assert first["cache"] == 7 and second["cache"] == 0
    assert second["observation"]["cache_reported"] is False
    assert first["observation"]["request_id"] != second["observation"]["request_id"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("rounds", [1, 2])
def test_bridge_aggregates_independent_calls_but_returns_final_usage(
    ledger, monkeypatch, stream, rounds
):
    monkeypatch.setenv("SERVER_TOOL_BRIDGE", "1")
    call = types.Part(
        function_call=types.FunctionCall(
            name="Google:web_search", args={"query": "test"}
        )
    )
    initial = NS(
        text="",
        candidates=[NS(content=NS(parts=[call]))],
        usage_metadata=NS(
            prompt_token_count=10,
            candidates_token_count=4,
            cached_content_token_count=7,
            tool_use_prompt_token_count=2,
        ),
    )
    final = NS(
        text="answer",
        candidates=[],
        usage_metadata=NS(
            prompt_token_count=20,
            candidates_token_count=5,
            tool_use_prompt_token_count=3,
        ),
    )
    monkeypatch.setenv("BRIDGE_SEARCH_MODEL", "gemini-2.5-flash")
    search = NS(
        text="search result",
        usage_metadata=NS(
            prompt_token_count=3,
            candidates_token_count=2,
            tool_use_prompt_token_count=5,
        ),
    )
    model = NS(
        generate_content_stream=lambda **kwargs: iter([initial]),
        generate_content=lambda **kwargs: next(responses),
    )
    tail = [search, initial] * (rounds - 1) + [search, final]
    responses = iter(tail if stream else [initial, *tail])
    monkeypatch.setattr(vp, "get_client", lambda: NS(models=model))
    result = post(stream=stream)
    assert result.status_code == 200
    [row] = rows(ledger)
    assert (row["in"], row["out"], row["cache"]) == (
        20 + 13 * rounds,
        5 + 6 * rounds,
        7 * rounds,
    )
    assert row["observation"]["usage_complete"] is True
    assert row["observation"]["usage_scope"] == "bridge_aggregate"
    assert row["observation"]["usage_extra"] == {
        "tool_use_prompt_token_count": 7 * rounds + 3
    }
    assert row["observation"]["usage_extra_by_model"] == {
        row["model"]: {"tool_use_prompt_token_count": 2 * rounds + 3},
        "gemini-3.5-flash-lite": {"tool_use_prompt_token_count": 5 * rounds},
    }
    assert row["observation"]["usage_by_model"] == {
        row["model"]: {
            "in": 20 + 10 * rounds,
            "out": 5 + 4 * rounds,
            "cached": 7 * rounds,
            "thoughts": 0,
        },
        "gemini-3.5-flash-lite": {
            "in": 3 * rounds,
            "out": 2 * rounds,
            "cached": 0,
            "thoughts": 0,
        },
    }
    payload = chunks(result)[-1] if stream else result.json()
    assert payload["usage"]["prompt_tokens"] == 20
    assert payload["proxy_usage"]["complete"] is True
    assert payload["proxy_usage"]["calls"] == 1 + 2 * rounds
    assert "tool_use_prompt_token_count" not in json.dumps(payload)
    assert ledger.stats()["total"]["cache_observation"]["sampled_requests"] == 0


@pytest.mark.parametrize(
    "last, expected", [({}, 7), ({"tool_use_prompt_token_count": 0}, 0)]
)
def test_gemini_tool_prompt_diagnostic_uses_latest_valid_snapshot(
    ledger, monkeypatch, last, expected
):
    gemini_stream(
        monkeypatch,
        [
            piece(
                {
                    "prompt_token_count": 10,
                    "candidates_token_count": 4,
                    "total_token_count": 21,
                    "cached_content_token_count": 3,
                    "tool_use_prompt_token_count": 10,
                    "other_integer_field": 11,
                }
            ),
            piece(NS(tool_use_prompt_token_count=7)),
            piece(NS(tool_use_prompt_token_count=True)),
            piece(NS(tool_use_prompt_token_count=-1)),
            piece(NS(tool_use_prompt_token_count=1.5)),
            piece(NS(tool_use_prompt_token_count="100")),
            piece(last),
        ],
    )
    result = post()
    assert result.status_code == 200
    [row] = rows(ledger)
    meta = row["observation"]
    assert meta["usage_extra"] == {"tool_use_prompt_token_count": expected}
    assert "usage_extra_by_model" not in meta
    assert meta["usage_complete"] is True and meta["usage_invalid"] is False
    assert meta["usage_fields"] == ["cached", "candidate", "in", "total"]
    assert (row["in"], row["out"], row["cache"]) == (10, 11, 3)
    assert chunks(result)[-1]["usage"]["completion_tokens"] == 11
    assert "tool_use_prompt_token_count" not in result.text
    assert ledger.stats()["total"]["cache_observation"]["sampled_requests"] == 1


def test_tool_prompt_diagnostic_absent_when_unreported_or_compat(ledger, monkeypatch):
    for kind in ("gemini", "compat"):
        obs = observation.RequestObservation(ledger, kind, False, {})
        obs.snapshot = UsageSnapshot(kind)
        count = 5 if kind == "compat" else None
        obs.snapshot.merge(
            {"tool_use_prompt_token_count": count, "other_integer_field": 10}
        )
        obs.finish(True)
    assert all("usage_extra" not in row["observation"] for row in rows(ledger))


def test_bridge_price_replay_reprice_and_missing_models(ledger, tmp_path, monkeypatch):
    path = tmp_path / "prices.json"
    path.write_text(
        json.dumps({"primary": {"in": 10, "out": 20}, "search": {"in": 1, "out": 2}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("PRICES_FILE", str(path))
    obs = observation.RequestObservation(ledger, "primary", False, {})
    obs.snapshot.merge(NS(prompt_token_count=1_000_000, candidates_token_count=0))
    obs.begin_bridge()
    search = UsageSnapshot()
    search.merge(NS(prompt_token_count=1_000_000, candidates_token_count=1_000_000))
    obs.record_bridge_call("search", search)
    obs.record_bridge_call("unpriced-tool", search)
    obs.finish(True)
    [row] = rows(ledger)
    assert row["observation"]["missing_prices"] == ["unpriced-tool"]
    assert ledger.snapshot()["requests"] == 1
    assert ledger.snapshot()["cost"] == ledger.stats()["today"]["cost"] == 13.0
    assert ledger.stats()["missing_prices"] == ["unpriced-tool"]
    ledger.save_model_price(
        ModelPriceSettings(model="unrelated", currency="USD", input=100, output=200)
    )
    assert ledger.snapshot()["cost"] == 13.0
    assert Usage(ledger.dir).snapshot()["cost"] == 13.0
    ledger.save_model_price(
        ModelPriceSettings(model="unpriced-tool", currency="USD", input=1, output=0)
    )
    assert ledger.stats()["missing_prices"] == []
    assert ledger.snapshot()["cost"] == ledger.stats()["today"]["cost"] == 14.0


@pytest.mark.parametrize("provider", ["gemini", "compat"])
def test_asgi_disconnect_closes_upstream_and_records_once(
    ledger, monkeypatch, provider
):
    closed = []

    def upstream():
        try:
            if provider == "gemini":
                yield piece(
                    NS(
                        prompt_token_count=10,
                        candidates_token_count=4,
                        cached_content_token_count=7,
                    )
                )
                yield piece()
            else:
                yield {
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 4,
                        "prompt_cache_hit_tokens": 7,
                    },
                    "choices": [],
                }
                yield {"choices": []}
        finally:
            closed.append(True)

    if provider == "gemini":
        monkeypatch.setattr(
            vp,
            "get_client",
            lambda: NS(models=NS(generate_content_stream=lambda **kw: upstream())),
        )
    else:
        monkeypatch.setattr(compat, "resolve", lambda model: ("fake", "model", {}))
        monkeypatch.setattr(compat, "iter_chunks", lambda *args: upstream())

    async def request():
        sent = anyio.Event()
        delivered = False
        body = json.dumps(
            {
                "model": "gemini-3.8-flash",
                "messages": [{"role": "user", "content": "disconnect test"}],
                "stream": True,
            }
        ).encode()

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await sent.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                sent.set()
                await anyio.sleep(0)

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

    anyio.run(request)
    [row] = rows(ledger)
    assert row["ok"] is False
    assert (row["in"], row["out"], row["cache"]) == (10, 4, 7)
    assert closed == [True]


def test_diagnostics_stable_changed_bounded_and_content_free(monkeypatch):
    monkeypatch.setenv("USAGE_DIAGNOSTICS", "1")
    observation._SESSIONS.clear()
    body = {
        "messages": [
            {"role": "system", "content": "private system"},
            {"role": "developer", "content": "private developer"},
            {"role": "user", "content": "private task"},
        ],
        "tools": [
            {
                "function": {
                    "name": "private function",
                    "parameters": {"secret": "private arguments"},
                }
            }
        ],
    }
    first = request_summary(body, "DeepSeekHarness openai-python private-UA")
    second = request_summary(body, "deepseek-harness")
    assert first["client"] == second["client"] == "deepseek-harness"
    for key in ("session_fp", "system_fp", "developer_fp", "tools_fp", "epoch"):
        assert first[key] == second[key]
    assert second["common_prefix_messages"] == 3
    assert (
        request_summary(body, "", "aistudio/model")["session_fp"] != first["session_fp"]
    )
    changed = copy.deepcopy(body)
    changed["messages"][1]["content"] += " changed"
    third = request_summary(changed, "unrecognized private UA")
    assert third["session_fp"] == first["session_fp"]
    assert third["developer_fp"] != first["developer_fp"]
    assert third["first_divergence"] == third["common_prefix_messages"] == 1
    changed["tools"][0]["function"]["name"] += " changed"
    assert request_summary(changed, "")["tools_fp"] != third["tools_fp"]
    assert "private" not in json.dumps([first, second, third])
    for i in range(observation.MAX_SESSIONS + 10):
        request_summary({"messages": [{"role": "user", "content": str(i)}]}, "")
    assert len(observation._SESSIONS) == observation.MAX_SESSIONS
    long = {"messages": [{"role": "user", "content": "x"}] * 600}
    summary = request_summary(long, "")
    assert summary["prefix_truncated"] is True
    assert summary["prefix_checked_messages"] == observation.MAX_MESSAGES
    assert max(map(len, observation._SESSIONS.values())) <= observation.MAX_MESSAGES
    assert len(json.dumps(summary)) < 1600
    monkeypatch.setattr(observation, "_KEY", b"another process key")
    assert request_summary(body, "")["system_fp"] != first["system_fp"]
    monkeypatch.setenv("USAGE_DIAGNOSTICS", "0")
    assert request_summary(body, "codex") == {}


def test_route_diagnostics_use_sanitized_body_no_headers_or_payload_dump(
    ledger, monkeypatch
):
    logs = []
    monkeypatch.setattr(
        observation.log, "info", lambda fmt, value: logs.append(fmt % value)
    )
    compat_stream(monkeypatch, [RuntimeError(" 400 failure")])
    secret = "DB_PASSWORD=private-db-password-2026"
    body = {
        "model": "fake",
        "messages": [
            {"role": "system", "content": secret},
            {"role": "user", "content": "private prompt body"},
        ],
        "stream": True,
    }
    result = TestClient(vp.app).post(
        "/v1/chat/completions",
        json=body,
        headers={
            "User-Agent": "DeepSeekHarness-private-raw-UA",
            "Authorization": "Bearer private-api-key",
            "X-Session-ID": "private-session-header",
        },
    )
    assert result.status_code == 502
    sanitized = copy.deepcopy(body)
    sanitized["messages"][0]["content"] = "DB_PASSWORD=[[SECRET_1]]"
    expected = request_summary(sanitized, "")
    shape = json.loads(logs[0].split(" ", 1)[1])
    assert shape["system_fp"] == expected["system_fp"]
    assert shape["client"] == "deepseek-harness"
    [row] = rows(ledger)
    assert row["observation"]["request_id"] == shape["request_id"]
    assert "private" not in json.dumps(logs) + json.dumps(row)


def test_compat_explicit_zero_alias_priority():
    assert compat.map_usage(
        {
            "prompt_tokens": 0,
            "input_tokens": 5,
            "completion_tokens": 0,
            "output_tokens": 6,
            "prompt_tokens_details": {"cached_tokens": 0},
            "prompt_cache_hit_tokens": 7,
        }
    ) == {"in": 0, "out": 0, "cached": 0}


def test_usage_snapshot_thoughts_and_total_merge_before_derivation():
    value = UsageSnapshot()
    value.merge(
        NS(
            prompt_token_count=100,
            candidates_token_count=10,
            total_token_count=115,
            cached_content_token_count=80,
        )
    )
    value.merge(NS(thoughts_token_count=5))
    assert value.values == {"in": 100, "out": 15, "cached": 80, "thoughts": 5}
    value.merge(None)
    assert value.values["out"] == 15


def test_nonstream_bridge_failure_preserves_last_observed_usage(ledger, monkeypatch):
    monkeypatch.setenv("SERVER_TOOL_BRIDGE", "1")
    call = types.Part(
        function_call=types.FunctionCall(
            name="Google:web_search", args={"query": "test"}
        )
    )
    initial = NS(
        text="",
        candidates=[NS(content=NS(parts=[call]))],
        usage_metadata=NS(
            prompt_token_count=100,
            candidates_token_count=10,
            cached_content_token_count=60,
        ),
    )
    count = 0

    def generate(**kwargs):
        nonlocal count
        count += 1
        if count == 1:
            return initial
        raise RuntimeError("second round failed")

    monkeypatch.setattr(
        vp, "get_client", lambda: NS(models=NS(generate_content=generate))
    )
    monkeypatch.setattr(vp, "run_server_tool", lambda *args: "result")
    result = post(stream=False)
    assert result.status_code == 502
    [row] = rows(ledger)
    assert (row["in"], row["out"], row["cache"]) == (100, 10, 60)
    assert row["ok"] is False
    assert row["observation"]["usage_complete"] is False
    assert row["observation"]["usage_scope"] == "bridge_aggregate"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("provider", ["gemini", "compat"])
def test_cancel_before_response_handoff_records_once(
    ledger, monkeypatch, stream, provider
):
    if provider == "compat":
        monkeypatch.setattr(compat, "resolve", lambda model: ("fake", "model", {}))
    else:
        monkeypatch.setattr(vp, "get_client", lambda: object())

    async def exercise():
        entered = anyio.Event()

        async def waiting(*args, **kwargs):
            entered.set()
            await anyio.sleep_forever()

        monkeypatch.setattr(vp, "run_in_threadpool", waiting)
        from starlette.requests import Request

        body = vp.ChatRequest(
            model="gemini-3.8-flash",
            messages=[{"role": "user", "content": "cancel before handoff"}],
            stream=stream,
        )
        req = Request({"type": "http", "headers": []})
        cancelled = []

        async def call():
            try:
                await vp.chat_completions(body, req)
            except anyio.get_cancelled_exc_class():
                cancelled.append(True)
                raise

        async with anyio.create_task_group() as group:
            group.start_soon(call)
            await entered.wait()
            group.cancel_scope.cancel()
        assert cancelled == [True]

    anyio.run(exercise)
    [row] = rows(ledger)
    assert row["ok"] is False
    assert row["observation"]["stream"] is stream
    assert row["observation"]["usage_present"] is False
    assert row["observation"]["usage_complete"] is False


def test_compat_usage_extensions_survive_snapshot_merge(ledger, monkeypatch):
    compat_stream(
        monkeypatch,
        [
            {
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 2,
                    "prompt_tokens_details": {"cached_tokens": 8},
                }
            },
            {
                "usage": {
                    "completion_tokens": 3,
                    "prompt_tokens_details": {"audio_tokens": 2},
                    "extra_properties": {"marker": "provider-value"},
                    "prompt_cache_miss_tokens": 2,
                }
            },
        ],
    )
    result = post()
    final = [chunk["usage"] for chunk in chunks(result) if "usage" in chunk][-1]
    assert final["extra_properties"] == {"marker": "provider-value"}
    assert final["prompt_cache_miss_tokens"] == 2
    assert final["prompt_tokens_details"] == {"audio_tokens": 2, "cached_tokens": 8}
    [row] = rows(ledger)
    assert (row["in"], row["out"], row["cache"]) == (10, 3, 8)


def test_compat_sparse_usage_does_not_invent_response_input(ledger, monkeypatch):
    compat_stream(monkeypatch, [{"usage": {"completion_tokens": 3}}, {"choices": []}])
    result = post()
    usage = [chunk["usage"] for chunk in chunks(result) if "usage" in chunk][-1]
    assert usage == {"completion_tokens": 3}
    [row] = rows(ledger)
    assert row["observation"]["usage_complete"] is False
    assert row["observation"]["usage_fields"] == ["out"]


def test_old_ledger_and_optional_observation_reload(ledger):
    ledger.record("legacy", 10, 4, cached=3)
    ledger.record(
        "new", 20, 5, observation={"usage_present": True, "cache_reported": False}
    )
    [old, new] = rows(ledger)
    assert "observation" not in old
    assert new["observation"]["cache_reported"] is False
    again = Usage(ledger.dir)
    snapshot = again.snapshot()
    assert snapshot["requests"] == 2
    assert (
        snapshot["tokens_in"],
        snapshot["tokens_out"],
        snapshot["tokens_cached"],
    ) == (30, 9, 3)


def test_malformed_usage_is_flagged_without_inventing_counts():
    value = UsageSnapshot("compat")
    value.merge(
        {
            "prompt_tokens": 10,
            "completion_tokens": "invalid",
            "prompt_tokens_details": {"cached_tokens": -1},
        }
    )
    assert value.usage_present is True
    assert value.invalid is True
    assert value.complete is False
    assert value.openai() == {"prompt_tokens": 10}


def test_claude_preserves_existing_adapter_input_semantics(ledger, monkeypatch):
    monkeypatch.setattr(vp.claude_adapter, "get_client", lambda: object())
    response = NS(
        content=[NS(type="text", text="answer")],
        stop_reason="end_turn",
        usage=NS(
            input_tokens=5,
            output_tokens=3,
            cache_read_input_tokens=100,
            cache_creation_input_tokens=50,
        ),
    )
    monkeypatch.setattr(vp.claude_adapter, "create", lambda *args: response)
    result = post(stream=False, model="claude-sonnet-4-5@20250929")
    assert result.status_code == 200
    [row] = rows(ledger)
    assert (row["in"], row["out"], row["cache"]) == (5, 3, 0)
    assert row["observation"]["cache_reported"] is False
    assert row["observation"]["usage_scope"] == "claude_adapter_terminal_only"
    assert row["observation"]["usage_complete"] is False


@pytest.mark.parametrize("provider", ["gemini", "compat"])
def test_normal_no_usage_is_unknown_not_confirmed_zero(ledger, monkeypatch, provider):
    if provider == "gemini":
        gemini_stream(monkeypatch, [piece(), piece()])
    else:
        compat_stream(monkeypatch, [{"choices": []}, {"choices": []}])
    assert post().status_code == 200
    [row] = rows(ledger)
    assert row["ok"] is True
    assert row["observation"]["schema_version"] == 1
    assert row["observation"]["epoch"] == observation.PROCESS_EPOCH
    assert row["observation"]["usage_present"] is False
    assert row["observation"]["cache_reported"] is False
    assert row["observation"]["usage_complete"] is False


@pytest.mark.parametrize("stream", [False, True])
def test_retry_uses_one_final_snapshot_and_marks_coverage(ledger, monkeypatch, stream):
    monkeypatch.setenv("RETRY_MAX_ATTEMPTS", "2")
    monkeypatch.setattr(vp.time, "sleep", lambda _: None)
    calls = []
    response = NS(
        text="answer",
        candidates=[],
        usage_metadata=NS(
            prompt_token_count=10,
            candidates_token_count=4,
            cached_content_token_count=7,
        ),
    )

    def generate(**kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("429 retry test")
        return iter([response]) if stream else response

    models = NS(generate_content=generate, generate_content_stream=generate)
    monkeypatch.setattr(vp, "get_client", lambda: NS(models=models))
    assert post(stream=stream).status_code == 200
    assert len(calls) == 2
    [row] = rows(ledger)
    assert (row["in"], row["out"], row["cache"]) == (10, 4, 7)
    assert row["observation"]["usage_scope"] == "retried_final_only"
    assert row["observation"]["usage_complete"] is False
