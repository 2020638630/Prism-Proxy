"""Exercise the image route and HTTP forwarding with a fake upstream."""

import json
from pathlib import Path

import httpx
import pytest
from conftest import local_test_client as TestClient

import openai_compat as compat
import prism_gateway as vp
from usage import Usage

MODEL = "qwen-image-2.1"
QUALIFIED_MODEL = "colab-image/" + MODEL
ROUTE = "/v1/images/generations"
UPSTREAM = "http://127.0.0.1:8000" + ROUTE
IMAGE_RESPONSE = {
    "created": 123,
    "elapsed_seconds": 77.26,
    "data": [{"b64_json": "aW1hZ2U="}],
}


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("LIMIT_MODE", "warn")
    monkeypatch.setenv("SANITIZE_ENABLED", "1")
    monkeypatch.setenv("SANITIZE_PII", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://should-not-be-used.invalid:8888")
    monkeypatch.setenv("UPSTREAM_PROXY", "http://should-not-be-used.invalid:8888")
    monkeypatch.delenv("COLAB_IMAGE_API_KEY", raising=False)
    monkeypatch.setattr(
        compat, "CONFIG_FILE", str(Path(vp.__file__).with_name("providers.json"))
    )
    ledger = Usage(str(tmp_path))
    monkeypatch.setattr(vp, "USAGE", ledger)
    with TestClient(vp.app) as client:
        yield client, ledger


@pytest.fixture
def upstream(monkeypatch):
    client_class = httpx.Client

    def install(handler):
        def client(**kwargs):
            assert kwargs["trust_env"] is False
            assert "proxy" not in kwargs
            assert kwargs["timeout"].read == 300
            return client_class(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(compat.httpx, "Client", client)

    return install


def ledger_row(ledger):
    [path] = Path(ledger.dir).glob("*.jsonl")
    [line] = path.read_text(encoding="utf-8").splitlines()
    return json.loads(line)


@pytest.mark.parametrize("model", [MODEL, QUALIFIED_MODEL])
def test_image_generation_forwarding(gateway, upstream, monkeypatch, model):
    client, ledger = gateway
    heartbeats = []

    def heartbeat():
        heartbeats.append(True)
        raise RuntimeError("synthetic heartbeat scheduling failure")

    monkeypatch.setattr(vp.COLAB_RUNTIME, "touch_heartbeat", heartbeat)
    secret = "private-user@example.com"
    bearer = "test-colab-bearer" if model == QUALIFIED_MODEL else None
    if bearer:
        monkeypatch.setenv("COLAB_IMAGE_API_KEY", bearer)

    def handler(request):
        assert request.method == "POST"
        assert str(request.url) == UPSTREAM
        assert request.headers.get("authorization") == (
            f"Bearer {bearer}" if bearer else None
        )
        payload = json.loads(request.content)
        prompt = payload.pop("prompt")
        assert prompt.startswith("画一棵树 ")
        assert secret not in prompt
        assert payload == {
            "model": MODEL,
            "size": "1024x1024",
            "n": 1,
            "steps": 45,
            "seed": 42,
            "response_format": "b64_json",
        }
        return httpx.Response(200, json=IMAGE_RESPONSE)

    upstream(handler)
    result = client.post(
        ROUTE,
        json={
            "model": model,
            "prompt": "画一棵树 " + secret,
            "steps": 45,
            "seed": 42,
            "extra": "discard",
        },
    )
    assert result.status_code == 200
    assert result.json() == IMAGE_RESPONSE
    assert heartbeats == [True]
    row = ledger_row(ledger)
    assert row["model"] == QUALIFIED_MODEL
    assert row["provider"] == "colab-image"
    assert row["ok"] is True
    assert row["in"] == row["out"] == row["cache"] == 0
    assert row["ms"] >= 0
    assert row["observation"]["status_code"] == 200
    assert secret not in str(row)
    assert IMAGE_RESPONSE["data"][0]["b64_json"] not in str(row)
    stats = client.get("/stats").json()
    assert stats["total"]["requests"] == 1
    assert stats["total"]["cost"] == 0
    assert stats["total"]["cache_observation"]["unreported"] == 0
    assert stats["missing_prices"] == []


def test_other_image_provider_does_not_touch_colab(gateway, monkeypatch):
    client, _ = gateway
    cfg = {"image_generation": True, "models": [MODEL]}
    monkeypatch.setattr(compat, "resolve", lambda model: ("other-image", MODEL, cfg))
    monkeypatch.setattr(
        compat, "forward_images_generations", lambda *args: (200, IMAGE_RESPONSE)
    )

    def unexpected():
        pytest.fail("A non-Colab image provider touched the Colab heartbeat")

    monkeypatch.setattr(vp.COLAB_RUNTIME, "touch_heartbeat", unexpected)
    assert (
        client.post(ROUTE, json={"model": MODEL, "prompt": "test"}).status_code == 200
    )


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (httpx.ConnectError, 503),
        (httpx.ReadTimeout, 502),
        (400, 400),
        (503, 503),
        (200, 502),
    ],
)
def test_image_generation_errors(gateway, upstream, monkeypatch, failure, status):
    client, ledger = gateway
    private = "private upstream response content"

    def unexpected():
        pytest.fail("A failed Colab image request touched the heartbeat")

    monkeypatch.setattr(vp.COLAB_RUNTIME, "touch_heartbeat", unexpected)

    def handler(request):
        assert json.loads(request.content)["response_format"] == "unsupported"
        if isinstance(failure, int):
            return httpx.Response(failure, text=private)
        raise failure(private, request=request)

    upstream(handler)
    result = client.post(
        ROUTE, json={"model": MODEL, "prompt": "test", "response_format": "unsupported"}
    )
    assert result.status_code == status
    error = result.json()["error"]
    assert error["code"] == status
    assert error["type"] == "upstream_error"
    assert private not in result.text
    if failure is httpx.ConnectError:
        assert "端口转发" in error["message"]
    row = ledger_row(ledger)
    assert row["ok"] is False
    assert row["observation"]["status_code"] == status
    assert private not in str(row)
    assert client.get("/stats").json()["errors"][0]["status_code"] == status


def test_colab_success_status_without_images_does_not_touch_heartbeat(
    gateway, upstream, monkeypatch
):
    client, _ = gateway
    upstream(lambda request: httpx.Response(200, json={"data": []}))

    def unexpected():
        pytest.fail("An empty Colab image result touched the heartbeat")

    monkeypatch.setattr(vp.COLAB_RUNTIME, "touch_heartbeat", unexpected)
    result = client.post(ROUTE, json={"model": MODEL, "prompt": "test"})
    assert result.status_code == 200
    assert result.json() == {"data": []}


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"model": MODEL, "prompt": "  "}, 400),
        ({"model": MODEL, "prompt": {"text": "do not echo this"}}, 400),
        ({"model": "ollama/qwen2.5:7b", "prompt": "test"}, 404),
        ({"model": "colab-image/nonexistent", "prompt": "test"}, 404),
    ],
)
def test_image_route_rejects_invalid_requests(gateway, upstream, body, status):
    client, ledger = gateway
    upstream(lambda request: pytest.fail("Invalid request went upstream"))
    result = client.post(ROUTE, json=body)
    assert result.status_code == status
    assert result.json()["error"]["type"] == "invalid_request_error"
    assert "do not echo this" not in result.text
    assert ledger.snapshot()["requests"] == 0


def test_image_model_discovery_and_chat_rejection(gateway, upstream):
    client, _ = gateway
    upstream(lambda request: pytest.fail("Chat request went to an image provider"))
    assert QUALIFIED_MODEL in {m["id"] for m in client.get("/v1/models").json()["data"]}
    result = client.post(
        "/v1/chat/completions",
        json={"model": MODEL, "messages": [{"role": "user", "content": "test"}]},
    )
    assert result.status_code == 400
