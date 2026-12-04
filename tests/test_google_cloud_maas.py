"""Vertex MaaS routing, API-key transport and accounting, with no network."""

import json
from pathlib import Path

import httpx
import pytest
from conftest import local_test_client as TestClient

import openai_compat as compat
import prism_gateway as vp
from usage import Usage, cost_of, load_prices
from sanitizer import Sanitizer

MODEL = "vertex-maas/deepseek-ai/deepseek-v4.1-flash-maas"
UPSTREAM = "deepseek-ai/deepseek-v4.1-flash-maas"


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    monkeypatch.setattr(compat, "ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setenv("GEMINI_API_KEY", "test-vertex-key")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    return compat.load_providers()["vertex-maas"]


@pytest.mark.parametrize(
    "name",
    [
        MODEL,
        "deepseek-v4.1-flash-maas",
        UPSTREAM,
        "vertex-maas/deepseek-v4.1-flash-maas",
        "vertex/deepseek-v4.1-flash-maas",
    ],
)
def test_maas_names_use_canonical_route(name, cfg):
    model = vp.normalize_model(name)
    assert model == MODEL
    provider, upstream, _ = compat.resolve(model)
    assert (provider, upstream) == ("vertex-maas", UPSTREAM)
    assert compat.resolve("DeepSeek-V4.1-Flash")[0] == "amd"


def test_maas_header_and_project_hot_reload(cfg, monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("GEMINI_API_KEY=changed-key\nGOOGLE_CLOUD_PROJECT=changed-project\n")
    monkeypatch.setattr(compat, "ENV_FILE", str(env))
    headers = compat._headers(cfg)
    assert headers["x-goog-api-key"] == "changed-key"
    assert "Authorization" not in headers
    assert (
        "/projects/changed-project/locations/global/endpoints/openapi/"
        in compat._url(cfg)
    )
    env.write_text("GEMINI_API_KEY=\nGOOGLE_CLOUD_PROJECT=\n")
    compat._ENV_CACHE["mtime"] = -1
    assert "x-goog-api-key" not in compat._headers(cfg)
    with pytest.raises(ValueError, match="GOOGLE_CLOUD_PROJECT"):
        compat._url(cfg)


def test_project_value_cannot_change_endpoint(cfg, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test/../other?key=x")
    assert "test%2F..%2Fother%3Fkey%3Dx" in compat._url(cfg)


def test_maas_pi_write_arguments_keep_escapes(cfg, monkeypatch):
    source = 'class HelloWorld {\n    String greeting = "Hello, World!";\n    String path = "C:\\\\Temp";\n}\n'
    inserted = '"quoted"\\path\nsecond line'
    original = {"file_path": "HelloWorld.java", "content": source + "[[SECRET_1]]"}
    raw = json.dumps(original)
    split = raw.index(r"\n") + 1
    frames = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_write",
                                "type": "function",
                                "function": {
                                    "name": "propose_create_file",
                                    "arguments": raw[:split],
                                },
                            }
                        ]
                    },
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": raw[split:]},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        },
    ]
    sse = (
        "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
        + "data: [DONE]\n\n"
    )
    monkeypatch.setattr(
        compat,
        "_client",
        lambda *args: httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text=sse)),
        ),
    )
    sanitizer = Sanitizer()
    sanitizer.map["SECRET_1"] = inserted
    monkeypatch.setattr(vp, "_make_sanitizer", lambda: sanitizer)
    observed = []
    monkeypatch.setattr(
        vp.pi_runtime,
        "log_write_shape",
        lambda stage, call, fields, **extra: observed.append(
            (stage, call, fields, extra)
        ),
    )
    response = TestClient(vp.app).post(
        "/v1/chat/completions",
        headers={"x-pi-workspace-write": "1"},
        json={
            "model": MODEL,
            "stream": True,
            "messages": [{"role": "user", "content": "Write Java."}],
        },
    )
    forwarded = "".join(
        json.loads(line[6:])["choices"][0]["delta"]["tool_calls"][0]["function"][
            "arguments"
        ]
        for line in response.text.splitlines()
        if line.startswith("data: {") and '"tool_calls"' in line
    )
    expected = {**original, "content": source + inserted}
    assert json.loads(forwarded) == expected
    assert observed == [
        (
            "upstream",
            "call_write",
            original,
            {"valid_json": True, "proxy_changed": True},
        ),
        (
            "forwarded",
            "call_write",
            expected,
            {"valid_json": True, "proxy_changed": True},
        ),
    ]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("source_profile", [False, True])
def test_maas_http_transport_and_accounting(
    cfg, monkeypatch, tmp_path, stream, source_profile
):
    prices_file = str(Path(vp.__file__).with_name("prices.json"))
    monkeypatch.setenv("PRICES_FILE", prices_file)
    monkeypatch.setenv("LIMIT_MODE", "warn")
    ledger = Usage(data_dir=str(tmp_path / "usage"))
    monkeypatch.setattr(vp, "USAGE", ledger)
    tool = {
        "id": "call_sum",
        "type": "function",
        "function": {"name": "add_numbers", "arguments": '{"a":17,"b":25}'},
    }
    usage = {
        "prompt_tokens": 1_000_000,
        "completion_tokens": 100_000,
        "prompt_tokens_details": {"cached_tokens": 500_000},
    }

    def handle(request):
        assert request.url.host == "aiplatform.googleapis.com"
        assert (
            request.url.path
            == "/v1/projects/test-project/locations/global/endpoints/openapi/chat/completions"
        )
        assert request.headers["x-goog-api-key"] == "test-vertex-key"
        assert "authorization" not in request.headers
        payload = json.loads(request.content)
        assert payload["model"] == UPSTREAM
        assert [item["function"]["name"] for item in payload["tools"]] == (
            ["add_numbers", "read"]
            if source_profile
            else ["add_numbers", "read", "read_image"]
        )
        if stream:
            assert payload["stream_options"]["include_usage"] is True
            chunks = [
                {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"tool_calls": [{"index": 0, **tool}]},
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
                {"choices": [], "usage": usage},
            ]
            sse = (
                "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
                + "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, text=sse, headers={"Content-Type": "text/event-stream"}
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [tool],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": usage,
            },
        )

    monkeypatch.setattr(
        compat,
        "_client",
        lambda *args: httpx.Client(transport=httpx.MockTransport(handle)),
    )
    response = TestClient(vp.app).post(
        "/v1/chat/completions",
        json={
            "model": (
                vp.MAAS_SOURCE_MODEL if source_profile else "deepseek-v4.1-flash-maas"
            ),
            "messages": [{"role": "user", "content": "Add 17 and 25"}],
            "stream": stream,
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "add_numbers",
                        "parameters": {"type": "object"},
                    },
                },
                {
                    "type": "function",
                    "function": {"name": "read", "parameters": {"type": "object"}},
                },
                {
                    "type": "function",
                    "function": {
                        "name": "read_image",
                        "parameters": {"type": "object"},
                    },
                },
            ],
        },
    )
    assert response.status_code == 200
    if stream:
        assert response.text.strip().endswith("[DONE]")
        assert "add_numbers" in response.text
    else:
        assert response.json()["choices"][0]["message"]["tool_calls"][0] == tool
    data = ledger.stats(days=1)
    assert data["today"]["by_model"] == {MODEL: 1}
    assert data["today"]["cost"] == pytest.approx(0.285)
    assert MODEL not in data["missing_prices"]
    assert cost_of(
        load_prices(), MODEL, 1_000_000, 0, cached=1_000_000
    ) == pytest.approx(0.03)


def test_maas_is_discoverable(cfg):
    entries = TestClient(vp.app).get("/v1/models").json()["data"]
    assert sum(entry["id"] == MODEL for entry in entries) == 1
    assert any(entry["id"] == "deepseek-v4.1-flash-maas" for entry in entries)
    assert any(entry["id"] == vp.MAAS_SOURCE_MODEL for entry in entries)


@pytest.mark.parametrize(
    "choice",
    ["required", {"type": "function", "function": {"name": "read_image"}}],
)
def test_source_profile_rejects_required_image_tool_before_admission(
    cfg, monkeypatch, choice
):
    def unexpected(*args):
        pytest.fail("request with a forbidden tool reached admission")

    monkeypatch.setattr(vp.USAGE, "admit", unexpected)
    response = TestClient(vp.app).post(
        "/v1/chat/completions",
        json={
            "model": vp.MAAS_SOURCE_MODEL,
            "messages": [{"role": "user", "content": "test"}],
            "tools": [{"type": "function", "function": {"name": "read_image"}}],
            "tool_choice": choice,
        },
    )
    assert response.status_code == 400
    assert "read_image" in response.json()["error"]["message"]
