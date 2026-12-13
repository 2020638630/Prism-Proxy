import json
import socket
from time import monotonic, sleep
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Thread

import anthropic
import pytest
import uvicorn

import local_settings
import openai_compat as compat
import prism_gateway as gateway
from conftest import local_test_client

BASE = "http://127.0.0.1:4000"
MANAGE = {"Origin": BASE}
SETTINGS = "/local/gateway-settings"
CUSTOM = "/local/provider-settings/custom"
CHAT = "/v1/chat/completions"


@pytest.fixture
def system(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    providers = tmp_path / "providers.json"
    providers.write_text(
        json.dumps(
            {
                "_note": "preserve",
                "fixture": {
                    "base_url": "https://upstream.example/v1",
                    "models": ["demo"],
                    "_note": "preserve",
                },
                "keyed": {
                    "base_url": "https://keyed.example/v1",
                    "models": ["demo"],
                    "api_key_env": "M9_MISSING_FIXTURE_KEY",
                },
                "imagebox": {
                    "base_url": "https://images.example/v1",
                    "models": ["draw"],
                    "image_generation": True,
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("M9_MISSING_FIXTURE_KEY", raising=False)
    monkeypatch.setenv("ENV_FILE", str(env))
    monkeypatch.setattr(compat, "ENV_FILE", str(env))
    monkeypatch.setattr(compat, "CONFIG_FILE", str(providers))
    monkeypatch.setattr(gateway.GATEWAY_SETTINGS, "key", "")
    monkeypatch.setattr(gateway.GATEWAY_SETTINGS, "default_model", "fixture/demo")
    monkeypatch.setattr(
        gateway,
        "PROVIDER_SWITCHES",
        gateway.ProviderSwitches(tmp_path / "switches.json"),
    )
    # The write path updates process state. Register restoration for these fixture variables.
    monkeypatch.setenv("DEFAULT_MODEL", "fixture/demo")
    monkeypatch.setenv("PROXY_API_KEY", "")
    return local_test_client(gateway.app), env, providers


@pytest.fixture
def sdk_gateway(system):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                gateway.app, lifespan="off", log_config=None, access_log=False
            )
        )
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 5
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


def bearer(value):
    return {**MANAGE, "Authorization": f"Bearer {value}"}


def test_default_model_rejects_unknown_image_and_paused(system):
    client, env, _ = system
    for model in ("fixture/unknown", "imagebox/draw", "keyed/demo"):
        assert (
            client.put(
                SETTINGS + "/default-model",
                headers=MANAGE,
                json={"default_model": model},
            ).status_code
            == 400
        )
    gateway.PROVIDER_SWITCHES.set_enabled("fixture", False)
    assert (
        client.put(
            SETTINGS + "/default-model",
            headers=MANAGE,
            json={"default_model": "fixture/demo"},
        ).status_code
        == 400
    )
    gateway.PROVIDER_SWITCHES.set_enabled("fixture", True)
    result = client.put(
        SETTINGS + "/default-model",
        headers=MANAGE,
        json={"default_model": "fixture/demo"},
    )
    assert (
        result.status_code == 200 and result.json()["default_model"] == "fixture/demo"
    )
    assert "DEFAULT_MODEL=" in env.read_text()


def test_key_rotation_rejects_wrong_or_stale_key_and_survives_disk_failure(
    system, monkeypatch
):
    client, env, _ = system
    proxy = SETTINGS + "/proxy-key"
    assert (
        client.put(proxy, headers=MANAGE, json={"api_key": "fixture-old"}).status_code
        == 200
    )
    old = env.read_bytes()
    assert "fixture-old" not in client.get(SETTINGS, headers=bearer("fixture-old")).text
    assert client.get("/v1/models").status_code == 401
    assert client.get("/v1/models", headers=bearer("fixture-old")).status_code == 200
    assert (
        client.put(
            proxy, headers=bearer("fixture-wrong"), json={"api_key": "never-store"}
        ).status_code
        == 401
    )

    def disk_failure(*args):
        raise OSError("simulated replacement failure")

    monkeypatch.setattr(local_settings, "replace_pinned", disk_failure)
    response = client.put(
        proxy, headers=bearer("fixture-old"), json={"api_key": "fixture-new"}
    )
    assert response.status_code == 503 and "fixture-new" not in response.text
    assert env.read_bytes() == old
    assert client.get("/v1/models", headers=bearer("fixture-old")).status_code == 200


def test_only_one_competing_key_rotation_commits(system):
    client, env, _ = system
    proxy = SETTINGS + "/proxy-key"
    assert (
        client.put(proxy, headers=MANAGE, json={"api_key": "fixture-old"}).status_code
        == 200
    )
    ready = Barrier(2)

    def rotate(key):
        ready.wait(timeout=5)
        with local_test_client(gateway.app) as concurrent:
            response = concurrent.put(
                proxy, headers=bearer("fixture-old"), json={"api_key": key}
            )
        return key, response.status_code, response.text

    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(rotate, ("fixture-one", "fixture-two")))
    assert sorted(code for _, code, _ in results) == [200, 401]
    winner = next(key for key, code, _ in results if code == 200)
    assert winner in env.read_text()
    assert all(key not in response for key, _, response in results)
    assert client.get("/v1/models", headers=bearer(winner)).status_code == 200
    assert client.delete(proxy, headers=bearer(winner)).status_code == 409


@pytest.fixture
def mock_upstreams():
    calls = {"old": [], "new": []}
    servers = []
    for name in calls:

        def factory(label):
            class Upstream(BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def reply(self, body, status=200):
                    data = json.dumps(body).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

                def do_GET(self):
                    calls[label].append((self.path, self.headers.get("Authorization")))
                    if self.path == "/redirect/models":
                        self.send_response(302)
                        self.send_header(
                            "Location",
                            f"http://127.0.0.1:{servers[1][0].server_port}/v1/models",
                        )
                        self.end_headers()
                        return
                    if self.path == "/large/models":
                        self.reply({"data": [{"id": "x" * (1024 * 1024)}]})
                        return
                    self.reply(
                        {
                            "data": [
                                {"id": "demo"},
                                {"id": "demo"},
                                {"id": "../bad"},
                                {"id": "extra"},
                            ]
                        }
                    )

                def do_POST(self):
                    calls[label].append((self.path, self.headers.get("Authorization")))
                    self.rfile.read(int(self.headers["Content-Length"]))
                    self.reply(openai_message("ok"))

            return Upstream

        server = ThreadingHTTPServer(("127.0.0.1", 0), factory(name))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((server, thread))
    try:
        yield calls, *(f"http://127.0.0.1:{s.server_port}/v1" for s, _ in servers)
    finally:
        for server, thread in servers:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


def openai_message(content=None, tools=None):
    msg = {"role": "assistant", "content": content}
    if tools is not None:
        msg["tool_calls"] = tools
    return {
        "id": "chatcmpl-fixture",
        "object": "chat.completion",
        "created": 1,
        "choices": [
            {
                "index": 0,
                "message": msg,
                "finish_reason": "tool_calls" if tools else "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 14,
            "completion_tokens": 3,
            "prompt_tokens_details": {"cached_tokens": 4},
        },
    }


@pytest.mark.parametrize("path", ["redirect", "large"])
def test_model_discovery_rejects_redirect_and_oversized_body(
    system, mock_upstreams, path
):
    client, _, _ = system
    calls, old, _ = mock_upstreams
    request = {
        "name": "test-discovery",
        "display_name": "Test",
        "base_url": old.removesuffix("/v1") + "/" + path,
        "api_key": "fixture-probe-secret",
    }
    assert client.post(CUSTOM, headers=MANAGE, json=request).status_code == 200
    result = client.post(
        "/local/provider-settings/test-discovery/fetch-models", headers=MANAGE
    )
    assert result.status_code == 502
    assert "fixture-probe-secret" not in result.text and calls["new"] == []
    assert (
        client.delete(
            CUSTOM + "/test-discovery?clear_key=true", headers=MANAGE
        ).status_code
        == 200
    )


def test_key_clear_uses_explicit_empty_value_and_rejects_wildcard(system, monkeypatch):
    client, env, _ = system
    monkeypatch.setattr(gateway, "__name__", "__main__")
    monkeypatch.setattr(gateway, "HOST", "127.0.0.1")
    monkeypatch.setattr(gateway, "_CORS_ORIGINS", "*")
    proxy = SETTINGS + "/proxy-key"
    assert (
        client.put(proxy, headers=MANAGE, json={"api_key": "fixture-old"}).status_code
        == 200
    )
    assert client.delete(proxy, headers=bearer("fixture-old")).status_code == 409
    monkeypatch.setattr(gateway, "_CORS_ORIGINS", "")
    assert client.delete(proxy, headers=bearer("fixture-old")).status_code == 200
    assert local_settings.provider_environment(env)["PROXY_API_KEY"] == ""
    assert client.get("/v1/models").status_code == 200


def test_custom_provider_crud_discovery_and_safe_retarget(system, mock_upstreams):
    client, env, providers = system
    calls, old, new = mock_upstreams
    config = {
        "name": "local-demo",
        "display_name": "Local demo",
        "base_url": old,
        "models": ["demo"],
        "api_key": "fixture-old-secret",
    }
    assert client.post(CUSTOM, headers=MANAGE, json=config).status_code == 200
    endpoint = CUSTOM + "/local-demo"
    discovery = "/local/provider-settings/local-demo/fetch-models"
    result = client.post(discovery, headers=MANAGE)
    assert result.json() == {"models": ["demo", "extra"]}
    assert calls["old"] == [("/v1/models", "Bearer fixture-old-secret")]
    assert "fixture-old-secret" not in client.get("/local/provider-settings").text

    mutation = {"base_url": new, "display_name": "Local demo"}
    assert client.put(endpoint, headers=MANAGE, json=mutation).status_code == 409
    assert client.post(discovery, headers=MANAGE).status_code == 200
    assert calls["new"] == []
    assert (
        client.put(
            endpoint, headers=MANAGE, json={**mutation, "api_key": "fixture-new-secret"}
        ).status_code
        == 200
    )
    assert client.post(discovery, headers=MANAGE).status_code == 200
    reply = client.post(
        CHAT,
        json={
            "model": "local-demo/demo",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert reply.status_code == 200, reply.text
    assert calls["new"] == [
        ("/v1/models", "Bearer fixture-new-secret"),
        ("/v1/chat/completions", "Bearer fixture-new-secret"),
    ]
    document = json.loads(providers.read_text(encoding="utf-8"))
    assert document["_note"] == document["fixture"]["_note"] == "preserve"
    assert document["local-demo"]["custom"] is True
    assert "fixture-new-secret" not in providers.read_text(encoding="utf-8")
    assert client.delete(CUSTOM + "/fixture", headers=MANAGE).status_code == 409
    assert (
        client.delete(endpoint + "?clear_key=true", headers=MANAGE).status_code == 200
    )
    assert "fixture-new-secret" not in env.read_text()
    assert "local-demo" not in json.loads(providers.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/config",
        "https://u:p@example.org/v1",
        "http://example.org/v1",
        "http://127.0.0.1:4000/v1",
        "https://example.org/v1?secret=x",
        "https://example.org/../v1",
        "https://example.org\r/v1",
    ],
)
def test_custom_url_rejects_invalid_destination(system, url):
    client, _, _ = system
    assert (
        client.post(
            CUSTOM,
            headers=MANAGE,
            json={"name": "invalid", "display_name": "Test", "base_url": url},
        ).status_code
        == 400
    )


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "169.254.169.254",
        "10.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "64:ff9b::a9fe:a9fe",
    ],
)
def test_public_destination_cannot_resolve_to_local_or_metadata(monkeypatch, address):
    monkeypatch.setattr(
        compat.socket,
        "getaddrinfo",
        lambda *a, **k: [(None, None, None, None, (address, 443))],
    )
    with pytest.raises(ValueError):
        compat._destination("https://upstream.example/v1/models")


def test_destination_pins_ip_and_keeps_hostname_in_tls(monkeypatch):
    monkeypatch.setattr(
        compat.socket,
        "getaddrinfo",
        lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 443))],
    )
    import httpx

    with httpx.Client() as client:
        request = compat._custom_request(
            client, "GET", "https://upstream.example/v1/models", {}
        )
    assert request.url.host == "93.184.216.34"
    assert request.headers["host"] == "upstream.example"
    assert request.extensions["sni_hostname"] == "upstream.example"


def test_standard_anthropic_sdk_text_tools_and_usage(system, sdk_gateway, monkeypatch):
    client, _, _ = system
    assert (
        client.put(
            SETTINGS + "/proxy-key", headers=MANAGE, json={"api_key": "sdk-fixture"}
        ).status_code
        == 200
    )
    sdk = anthropic.Anthropic(
        base_url=sdk_gateway, api_key="sdk-fixture", max_retries=0
    )
    call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "read_file", "arguments": '{"path":"doc.md"}'},
    }
    recorded = []

    def upstream(config, body):
        recorded.append(body)
        return (
            openai_message(tools=[call])
            if len(recorded) == 1
            else openai_message("Finished")
        )

    monkeypatch.setattr(compat, "post_json", upstream)
    messages = [{"role": "user", "content": "Read doc"}]
    response = sdk.messages.create(
        model="fixture/demo",
        max_tokens=40,
        system=[{"type": "text", "text": "Be concise"}],
        messages=messages,
        tools=[{"name": "read_file", "input_schema": {"type": "object"}}],
        tool_choice={"type": "tool", "name": "read_file"},
    )
    result = response.content[0]
    assert response.stop_reason == "tool_use" and result.input == {"path": "doc.md"}
    assert (
        response.usage.input_tokens == 10
        and response.usage.cache_read_input_tokens == 4
    )
    messages.extend(
        [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": result.id,
                        "name": result.name,
                        "input": result.input,
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": result.id,
                        "content": "MARKER",
                    }
                ],
            },
        ]
    )
    final = sdk.messages.create(model="fixture/demo", max_tokens=40, messages=messages)
    assert final.content[0].text == "Finished" and final.stop_reason == "end_turn"
    assert recorded[1]["messages"][-1]["tool_call_id"] == "call_1"
    assert recorded[1]["messages"][-1]["content"] == "MARKER"


def test_standard_anthropic_sdk_stream_with_tool_json_fragments(
    system, sdk_gateway, monkeypatch
):
    sdk = anthropic.Anthropic(
        base_url=sdk_gateway, api_key="sdk-fixture", max_retries=0
    )

    def upstream(config, body):
        assert body["stream"] and body["stream_options"]["include_usage"]
        yield {"choices": [{"delta": {"content": "Reading."}, "index": 0}]}
        for index, piece in enumerate(['{"path":', '"doc.md"}']):
            tool = {"index": 0, "function": {"arguments": piece}}
            if index == 0:
                tool.update(id="call_1", type="function")
                tool["function"]["name"] = "read_file"
            yield {"choices": [{"delta": {"tool_calls": [tool]}, "index": 0}]}
        yield {"choices": [{"delta": {}, "index": 0, "finish_reason": "tool_calls"}]}
        yield {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}

    monkeypatch.setattr(compat, "iter_chunks", upstream)
    with sdk.messages.stream(
        model="fixture/demo",
        max_tokens=40,
        messages=[{"role": "user", "content": "hi"}],
    ) as stream:
        deltas = [
            event.delta.partial_json
            for event in stream
            if event.type == "content_block_delta"
            and event.delta.type == "input_json_delta"
        ]
        final = stream.get_final_message()
    assert "".join(deltas) == '{"path":"doc.md"}'
    assert final.content[0].text == "Reading." and final.content[1].input == {
        "path": "doc.md"
    }
    assert final.stop_reason == "tool_use" and final.usage.output_tokens == 3


def test_rejected_chat_and_messages_do_not_admit_or_record(
    system, sdk_gateway, monkeypatch
):
    client, _, _ = system
    monkeypatch.setattr(gateway.GATEWAY_SETTINGS, "key", "sdk-fixture")

    def forbidden(*a, **k):
        pytest.fail("rejected request reached admission or accounting")

    monkeypatch.setattr(gateway.USAGE, "admit", forbidden)
    monkeypatch.setattr(gateway.USAGE, "record", forbidden)
    messages = [{"role": "user", "content": "hi"}]
    for route in (CHAT, "/v1/messages?beta=true"):
        body = {"model": "fixture/demo", "messages": messages, "max_tokens": 10}
        assert client.post(route, json=body, headers=bearer("wrong")).status_code == 401
        assert (
            client.post(
                route,
                json=body,
                headers={**bearer("sdk-fixture"), "Origin": "https://other.example"},
            ).status_code
            == 403
        )
        response = client.post(
            route, json={**body, "model": "wrong-model"}, headers=bearer("sdk-fixture")
        )
        assert response.status_code == 404, response.text
        if route != CHAT:
            assert response.json()["error"]["type"] == "not_found_error"
    sdk = anthropic.Anthropic(base_url=sdk_gateway, api_key="wrong", max_retries=0)
    with pytest.raises(anthropic.AuthenticationError):
        sdk.messages.create(model="fixture/demo", max_tokens=10, messages=messages)
    assert (
        client.post(
            "/v1/messages",
            json=body,
            headers={**bearer("sdk-fixture"), "x-api-key": "conflicting"},
        ).status_code
        == 401
    )
    assert (
        client.post(CHAT, json=body, headers={"x-api-key": "sdk-fixture"}).status_code
        == 401
    )


def test_anthropic_sdk_gets_typed_rate_limit_without_upstream_payload(
    sdk_gateway, monkeypatch
):
    import httpx

    def rejected(*args):
        request = httpx.Request("POST", "https://upstream.example/v1/chat/completions")
        response = httpx.Response(429, text="fixture-upstream-secret", request=request)
        raise httpx.HTTPStatusError(
            "fixture-upstream-secret", request=request, response=response
        )

    monkeypatch.setattr(compat, "post_json", rejected)
    with anthropic.Anthropic(
        base_url=sdk_gateway, api_key="sdk-fixture", max_retries=0
    ) as sdk:
        with pytest.raises(anthropic.RateLimitError) as failure:
            sdk.messages.create(
                model="fixture/demo",
                max_tokens=10,
                messages=[{"role": "user", "content": "hi"}],
            )
    assert failure.value.body["error"]["type"] == "rate_limit_error"
    assert "fixture-upstream-secret" not in str(failure.value)


def test_existing_local_configuration_writes_also_require_current_key(
    system, monkeypatch
):
    client, _, _ = system
    monkeypatch.setattr(gateway.GATEWAY_SETTINGS, "key", "admin-fixture")
    body = {"model": "fixture/demo", "currency": "USD", "input": 1, "output": 2}
    assert (
        client.put("/local/model-prices", headers=MANAGE, json=body).status_code == 401
    )
    assert (
        client.post(
            "/local/provider-settings/custom", headers=MANAGE, json={}
        ).status_code
        == 401
    )
