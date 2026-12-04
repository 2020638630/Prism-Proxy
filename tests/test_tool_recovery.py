import asyncio
import json

from fastapi import FastAPI
import pytest

from conftest import local_test_client
from test_proxy import FakeClient, resp_text
from tool_recovery import MAX_ADVICE_BODY_BYTES, AdviceRequest, advise
import prism_gateway as vp

PATH = "/v1/tool-recovery/advice"
MARKER = "SYNTHETIC_PRIVATE_METADATA"


def payload(**overrides):
    return {
        "version": 1,
        "failed_tool_id": "f1",
        "error_kind": "capability_mismatch",
        "expected_capability": "read_text",
        "same_failure_count": 1,
        "candidates": [{"id": "c1", "capability": "read_text"}],
        **overrides,
    }


def decision(body):
    return advise(AdviceRequest.model_validate(body)).model_dump(exclude_none=True)


def candidate(id, capability="read_text"):
    return {"id": id, "capability": capability}


def test_two_harness_event_formats_map_java_image_failure_to_text_reader():
    event_a = {
        "tool": "read_image",
        "path": f"/src/{MARKER}.java",
        "task": {"required_capability": "read_text"},
        "error": {"category": "file_type_mismatch", "message": "file is source text"},
        "repeat": 1,
        "toolbox": {"read": "read_text", "read_image": "read_image"},
    }
    event_b = {
        "invocation": {"operation": "inspect_picture", "targetType": "java"},
        "goal": {"resultType": "text_content"},
        "outcome": {"code": "UNSUPPORTED_INPUT_TYPE", "occurrence": 1},
        "available": [{"operation": "file_contents", "can": ["text"]}],
    }
    mapped_a = {
        "version": 1,
        "failed_tool_id": "f1",
        "error_kind": {"file_type_mismatch": "capability_mismatch"}[
            event_a["error"]["category"]
        ],
        "expected_capability": event_a["task"]["required_capability"],
        "same_failure_count": event_a["repeat"],
        "candidates": [
            candidate("c1", capability)
            for tool, capability in event_a["toolbox"].items()
            if tool != event_a["tool"]
        ],
    }
    mapped_b = {
        "version": 1,
        "failed_tool_id": "f1",
        "error_kind": {"UNSUPPORTED_INPUT_TYPE": "capability_mismatch"}[
            event_b["outcome"]["code"]
        ],
        "expected_capability": {"text_content": "read_text"}[
            event_b["goal"]["resultType"]
        ],
        "same_failure_count": event_b["outcome"]["occurrence"],
        "candidates": [
            candidate("c1", {"text": "read_text"}[item["can"][0]])
            for item in event_b["available"]
        ],
    }
    assert mapped_a == mapped_b
    assert (
        decision(mapped_a)
        == decision(mapped_b)
        == {
            "version": 1,
            "action": "use_tool",
            "reason": "unique_read_candidate",
            "candidate_id": "c1",
        }
    )
    assert MARKER not in json.dumps(mapped_a)


@pytest.mark.parametrize(
    "candidates,expected,count,result",
    [
        ([], "read_text", 1, ("abstain", "no_read_candidate")),
        ([], "read_text", 2, ("pause", "repeated_deterministic_failure")),
        ([candidate("f1")], "read_text", 1, ("abstain", "no_read_candidate")),
        (
            [candidate("f1"), candidate("c1")],
            "read_text",
            100,
            ("use_tool", "unique_read_candidate"),
        ),
        (
            [candidate("c1"), candidate("c2")],
            "read_text",
            100,
            ("abstain", "ambiguous_read_candidates"),
        ),
        ([candidate("c1", "other")], "read_text", 1, ("abstain", "no_read_candidate")),
        ([candidate("c1")], None, 1, ("abstain", "no_read_candidate")),
    ],
)
def test_read_capability_matches(candidates, expected, count, result):
    response = decision(
        payload(
            candidates=candidates,
            expected_capability=expected,
            same_failure_count=count,
        )
    )
    assert (response["action"], response["reason"]) == result
    assert response.get("candidate_id") == ("c1" if result[0] == "use_tool" else None)


@pytest.mark.parametrize(
    "error,failed_id,count,retry,action,reason",
    [
        ("invalid_arguments", "f1", 1, False, "abstain", "first_deterministic_failure"),
        ("invalid_arguments", "f1", 2, True, "pause", "repeated_deterministic_failure"),
        ("not_found", "c1", 1, False, "abstain", "first_deterministic_failure"),
        ("not_found", "c1", 2, False, "pause", "repeated_deterministic_failure"),
        ("permission_denied", "f1", 1, True, "pause", "permission_denied"),
        ("transient", "f1", 1, True, "retry_later", "first_safe_read_retry"),
        ("transient", "f1", 2, True, "pause", "retry_budget_exhausted"),
        ("transient", "f1", 1, False, "pause", "unsafe_retry"),
        ("unknown", "f1", 100, True, "abstain", "unknown_error"),
    ],
)
def test_other_rules(error, failed_id, count, retry, action, reason):
    assert decision(
        payload(
            error_kind=error,
            failed_tool_id=failed_id,
            same_failure_count=count,
            safe_read_retry=retry,
        )
    ) == {"version": 1, "action": action, "reason": reason}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("TOOL_RECOVERY_ENABLED", "1")
    return local_test_client(vp.app)


def asgi_post(chunks, headers=()):
    async def call():
        events = []
        received = 0
        scope = {
            "type": "http",
            "method": "POST",
            "path": PATH,
            "scheme": "http",
            "headers": [(b"host", b"127.0.0.1:4000"), *headers],
            "query_string": b"",
            "client": ("127.0.0.1", 52000),
            "server": ("127.0.0.1", 4000),
        }

        async def receive():
            nonlocal received
            chunk = chunks[received]
            received += 1
            return {
                "type": "http.request",
                "body": chunk,
                "more_body": received < len(chunks),
            }

        async def send(event):
            events.append(event)

        await vp.app(scope, receive, send)
        return events[0]["status"], received

    return asyncio.run(call())


def test_disabled_never_reads_body(monkeypatch):
    monkeypatch.delenv("TOOL_RECOVERY_ENABLED", raising=False)
    assert asgi_post([]) == (404, 0)
    monkeypatch.setenv("TOOL_RECOVERY_ENABLED", "0")
    assert asgi_post([b"<xml/>"]) == (404, 0)


def test_size_limit_checks_actual_chunk_bytes(client):
    body = json.dumps(payload()).encode()
    prefix = body.ljust(MAX_ADVICE_BODY_BYTES, b" ")
    assert asgi_post([prefix[:4000], prefix[4000:]]) == (200, 2)
    for headers in ((), ((b"content-length", b"1"),)):
        assert asgi_post([prefix, b" ", b"unread"], headers) == (413, 2)


def test_access_policy_applies_to_advice(client):
    allowed_origin = "https://harness.invalid"
    app = FastAPI()
    vp._install_access_policy(app, "synthetic-key", allowed_origin)
    app.add_api_route(PATH, vp.tool_recovery_advice, methods=["POST"])
    remote = local_test_client(app, peer="192.0.2.2")
    origin = {"Origin": allowed_origin}
    auth = {"Authorization": "Bearer synthetic-key"}
    assert remote.post(PATH, headers=origin, json=payload()).status_code == 401
    assert (
        remote.post(PATH, headers={**origin, **auth}, json=payload()).status_code == 200
    )
    assert (
        remote.post(
            PATH,
            headers={**auth, "Origin": "https://disallowed.invalid"},
            json=payload(),
        ).status_code
        == 403
    )
    preflight = remote.options(
        PATH,
        headers={
            **origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == allowed_origin
    assert (
        local_test_client(vp.app, peer="192.0.2.2")
        .post(PATH, json=payload())
        .status_code
        == 403
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"version": True},
        {"version": "1"},
        {"version": 1.0},
        {"version": 2},
        {"same_failure_count": "1"},
        {"same_failure_count": True},
        {"same_failure_count": 0},
        {"same_failure_count": 101},
        {"safe_read_retry": "true"},
        {"safe_read_retry": 1},
        {"error_kind": MARKER},
        {"expected_capability": "other"},
        {"failed_tool_id": f"/src/{MARKER}.java"},
        {"failed_tool_id": "中"},
        {"candidates": [candidate("")]},
        {"candidates": [candidate("c1\n")]},
        {"candidates": [candidate("x" * 33)]},
        {"candidates": [candidate("c1"), candidate("c1", "other")]},
        {"candidates": [candidate(f"c{i}") for i in range(17)]},
        {"candidates": [{**candidate("c1"), "path": MARKER}]},
        {"error_message": MARKER},
        {"session": MARKER},
        {"args": {"prompt": MARKER}},
    ],
)
def test_schema_rejections_are_fixed(client, overrides):
    response = client.post(PATH, json=payload(**overrides))
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "工具恢复建议请求格式无效。"
    assert MARKER not in response.text


def test_bad_json_and_xml_do_not_echo_or_log_content(client, caplog):
    for content, content_type in (
        (f'{{"{MARKER}"', "application/json"),
        (f"<tool>{MARKER}</tool>", "application/xml"),
        (f'{{"version":"{MARKER}",' + json.dumps(payload())[1:], "application/json"),
        (b"\xff", "application/json"),
        ("[" * 4000, "application/json"),
    ):
        response = client.post(
            PATH, content=content, headers={"Content-Type": content_type}
        )
        assert response.status_code == 400
        assert MARKER not in response.text
    assert MARKER not in caplog.text


def test_advice_has_no_model_tool_or_accounting_side_effects(
    client, monkeypatch, caplog
):
    def unexpected(*args, **kwargs):
        pytest.fail("Advice reached model routing, tool processing, or accounting")

    for name in (
        "get_client",
        "get_aistudio_client",
        "generate_with_bridge",
        "RequestObservation",
        "request_summary",
        "resolve_session",
    ):
        monkeypatch.setattr(vp, name, unexpected)
    monkeypatch.setattr(vp.compat, "resolve", unexpected)
    for name in ("admit", "record", "check"):
        monkeypatch.setattr(vp.USAGE, name, unexpected)

    for err, expected in (
        ("capability_mismatch", "use_tool"),
        ("unknown", "abstain"),
        ("permission_denied", "pause"),
        ("transient", "pause"),
    ):
        response = client.post(PATH, json=payload(error_kind=err))
        assert response.status_code == 200
        assert response.json()["action"] == expected
    assert client.post(PATH, json=payload(extra=MARKER)).status_code == 400
    assert MARKER not in caplog.text


def test_chat_route_still_reaches_fake_upstream_with_advice_enabled(
    client, monkeypatch, tmp_path
):
    fake = FakeClient([resp_text("offline chat")])
    monkeypatch.setattr(vp, "get_client", lambda: fake)
    monkeypatch.setattr(vp, "USAGE", vp.Usage(str(tmp_path)))
    response = client.post(
        "/v1/chat/completions",
        json={
            "model": "gemini-3.8-flash",
            "messages": [
                {"role": "user", "content": "offline tool recovery chat regression"}
            ],
        },
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "offline chat"
    assert len(fake.models.calls) == 1
