import json

import httpx
import pytest

from conftest import local_test_client
import openai_compat as compat
from provider_control import ProviderSwitches
import prism_gateway as gateway
from tools import audit_model_catalog
from usage import Usage


def _models(**options):
    return {
        "primary": {
            "base_url": "https://primary.invalid/v1",
            "models": ["chat", "next"],
            **options,
        },
        "secondary": {"base_url": "https://secondary.invalid/v1", "models": ["backup"]},
    }


@pytest.fixture
def setup(tmp_path, monkeypatch):
    switches = ProviderSwitches(tmp_path / "switches.json")
    usage = Usage(data_dir=str(tmp_path / "usage"))
    monkeypatch.setattr(gateway, "PROVIDER_SWITCHES", switches)
    monkeypatch.setattr(gateway, "USAGE", usage)
    for var in ("KEY_FIRST", "KEY_SECOND", "KEY_THIRD"):
        monkeypatch.setenv(var, "synthetic-" + var)

    def install(providers, reply):
        calls = []
        monkeypatch.setattr(compat, "load_providers", lambda: providers)

        def transport(request):
            payload = json.loads(request.content)
            calls.append(
                (
                    request.url.host,
                    payload["model"],
                    request.headers.get("authorization"),
                    payload,
                )
            )
            return reply(request, len(calls))

        monkeypatch.setattr(
            compat,
            "_client",
            lambda *args, **kwargs: httpx.Client(
                transport=httpx.MockTransport(transport)
            ),
        )
        return calls

    return usage, switches, install


class _BrokenStream(httpx.SyncByteStream):
    def __init__(self, first):
        self.first = first

    def __iter__(self):
        yield b'data: {"choices":[' + self.first + b"]}\n\n"
        raise httpx.ReadError("connection reset: synthetic-KEY_FIRST")


def _upstream_ok(stream):
    if not stream:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 2},
            },
        )
    return httpx.Response(
        200,
        content=(
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            b'data: {"usage":{"prompt_tokens":12,"completion_tokens":2}}\n\n'
            b"data: [DONE]\n\n"
        ),
    )


def _chat(client, stream):
    return client.post(
        "/v1/chat/completions",
        json={
            "model": "primary/chat",
            "stream": stream,
            "messages": [
                {
                    "role": "user",
                    "content": "check sk-abcdefghijklmnopqrstuvwxyz123456789",
                }
            ],
        },
    )


@pytest.mark.parametrize("stream", [True, False])
def test_key_then_model_failover_and_single_ledger_row(setup, stream, caplog):
    usage, _, install = setup
    usage.mode, usage.rpm = "block", 1
    providers = _models(
        api_key_env="KEY_FIRST",
        api_key_envs=["MISSING", "KEY_FIRST", "KEY_SECOND"],
        fallback_models=["primary/chat", "secondary/backup"],
    )

    def reply(request, number):
        if number == 1:
            return httpx.Response(
                429, json={"error": {"message": request.headers["authorization"]}}
            )
        if number == 2:
            raise httpx.ConnectTimeout("synthetic-KEY_SECOND")
        return _upstream_ok(stream)

    calls = install(providers, reply)
    with local_test_client(gateway.app) as client:
        response = _chat(client, stream)
        assert response.status_code == 200 and '"primary/chat"' in response.text
        stats = client.get("/stats").json()
        settings = client.get("/local/provider-settings").json()
    assert [(host, model, key) for host, model, key, _ in calls] == [
        ("primary.invalid", "chat", "Bearer synthetic-KEY_FIRST"),
        ("primary.invalid", "chat", "Bearer synthetic-KEY_SECOND"),
        ("secondary.invalid", "backup", None),
    ]
    assert all(
        "abcdefghijklmnopqrstuvwxyz123456789" not in str(payload)
        for *_, payload in calls
    )
    assert len(usage.window) == 1
    [row] = [json.loads(line) for line in open(usage._path(), encoding="utf-8")]
    assert (row["model"], row["in"], row["out"]) == ("secondary/backup", 12, 2)
    metadata = row["observation"]
    assert [
        metadata[key] for key in ("fallback_from", "effective_model", "fallback_reason")
    ] == [
        "primary/chat",
        "secondary/backup",
        "http_429",
    ]
    assert metadata["usage_scope"] == "retried_final_only"
    expected = {
        "requests": 1,
        "switches": 2,
        "failed_requests": 0,
        "by_reason": {"http_429": 1, "timeout": 1},
    }
    assert stats["today"]["fallback"] == stats["global_today"]["fallback"] == expected
    assert stats["today"]["requests"] == 1
    config = next(item for item in settings["providers"] if item["name"] == "primary")
    assert config["backup_key_count"] == 2
    assert config["fallback_models"] == ["primary/chat", "secondary/backup"]
    output = (
        response.text
        + json.dumps(stats)
        + json.dumps(settings)
        + json.dumps(row)
        + caplog.text
    )
    assert "synthetic-KEY_" not in output and "KEY_SECOND" not in output


@pytest.mark.parametrize(
    "first", [b'{"delta":{"content":"partial"}}', b'{"delta":{"role":"assistant"}}']
)
def test_no_fallback_after_first_sse_even_role_only(setup, first):
    _, _, install = setup
    calls = install(
        _models(
            api_key_env="KEY_FIRST",
            api_key_envs=["KEY_SECOND"],
            fallback_models=["secondary/backup"],
        ),
        lambda _request, _: httpx.Response(200, stream=_BrokenStream(first)),
    )
    with local_test_client(gateway.app) as client:
        response = _chat(client, True)
        stats = client.get("/stats").json()
    assert response.status_code == 200
    frame = next(
        line for line in response.text.splitlines() if line.startswith("data: ")
    )
    assert json.loads(frame[6:])["choices"][0] == json.loads(first)
    assert '"error"' in response.text
    assert "synthetic-KEY_FIRST" not in response.text
    assert len(calls) == 1
    assert stats["today"]["fallback"]["switches"] == 0


@pytest.mark.parametrize("status", [401, 500, 503])
def test_only_supported_start_errors_fallback_and_disabled_targets_are_skipped(
    setup, status
):
    _, switches, install = setup
    switches.set_enabled("secondary", False)
    calls = install(
        _models(
            fallback_models=["secondary/backup", "primary/not-listed", "primary/next"]
        ),
        lambda _request, number: (
            httpx.Response(
                200,
                content=f'data: {{"error":{{"status":{status},"message":"synthetic-KEY_FIRST"}}}}\n\n',
            )
            if number == 1
            else _upstream_ok(True)
        ),
    )
    with local_test_client(gateway.app) as client:
        response = _chat(client, True)
    assert [model for _, model, *_ in calls] == (
        ["chat", "next"] if status == 503 else ["chat"]
    )
    assert response.status_code == (200 if status == 503 else 502)
    assert "synthetic-KEY_FIRST" not in response.text


@pytest.mark.parametrize("reset", [True, False])
def test_only_explicit_connection_reset_switches_before_first_chunk(setup, reset):
    _, _, install = setup

    def reply(_request, number):
        if number == 1:
            if reset:
                raise httpx.ReadError(
                    "synthetic transport failure"
                ) from ConnectionResetError()
            raise httpx.ConnectError("Connection refused")
        return _upstream_ok(True)

    calls = install(_models(fallback_models=["secondary/backup"]), reply)
    with local_test_client(gateway.app) as client:
        response = _chat(client, True)
    assert response.status_code == (200 if reset else 502)
    assert [model for _, model, *_ in calls] == (
        ["chat", "backup"] if reset else ["chat"]
    )


def test_fallback_budget_blocks_new_attempt_without_second_admission(setup):
    usage, _, install = setup
    usage.mode, usage.daily_tokens = "block", 10

    def reply(_request, _number):
        usage.tokens_in = 10
        return httpx.Response(429)

    calls = install(_models(fallback_models=["secondary/backup"]), reply)
    with local_test_client(gateway.app) as client:
        response = _chat(client, True)
    assert response.status_code == 429
    assert len(calls) == len(usage.window) == 1
    assert usage.stats()["today"]["fallback"]["switches"] == 0


def test_cycles_and_hard_switch_limit(setup):
    usage, _, install = setup
    providers = _models(
        api_key_envs=["KEY_FIRST", "KEY_SECOND", "KEY_FIRST", "KEY_THIRD"],
        fallback_models=["primary/chat", "secondary/backup"],
    )
    providers["secondary"]["fallback_models"] = ["primary/chat"]
    calls = install(providers, lambda _request, _number: httpx.Response(504))
    with local_test_client(gateway.app) as client:
        assert _chat(client, False).status_code == 502
    assert [(model, key) for _, model, key, _ in calls] == [
        ("chat", "Bearer synthetic-KEY_FIRST"),
        ("chat", "Bearer synthetic-KEY_SECOND"),
        ("chat", "Bearer synthetic-KEY_THIRD"),
    ]
    assert usage.stats()["today"]["fallback"]["failed_requests"] == 1

    providers["primary"].pop("api_key_envs")
    calls = install(providers, lambda _request, _number: httpx.Response(502))
    with local_test_client(gateway.app) as client:
        assert _chat(client, False).status_code == 502
    assert [model for _, model, *_ in calls] == ["chat", "backup"]


def test_offline_price_report_uses_exact_billable_model_ids(
    monkeypatch, tmp_path, capsys
):
    providers = _models()
    providers["primary"]["models"] += ["free:free", "invalid"]
    providers["renderer"] = {
        "base_url": "http://localhost",
        "models": ["image"],
        "image_generation": True,
    }
    providers["vertex-maas"] = {
        "base_url": "https://fixture.invalid",
        "models": ["vertex"],
    }
    (tmp_path / "data").mkdir()
    ProviderSwitches(tmp_path / "data" / "provider-switches.json").set_enabled(
        "secondary", False
    )
    (tmp_path / "providers.json").write_text(json.dumps(providers), encoding="utf-8")
    path = tmp_path / "prices.json"
    rows = {
        name: {"in": 1, "out": 2}
        for name in (
            "primary/chat",
            "primary/obsolete",
            "secondary/backup",
            "next",
            "vertex-maas/vertex",
        )
    }
    rows["primary/invalid"] = {"in": "NaN", "out": 0}
    path.write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.setattr(audit_model_catalog, "ROOT", tmp_path)
    monkeypatch.setattr(
        audit_model_catalog,
        "audit_catalog",
        lambda *args: pytest.fail("network audit called"),
    )
    monkeypatch.setattr(
        httpx.Client, "send", lambda *args, **kwargs: pytest.fail("HTTP called")
    )
    monkeypatch.setattr("sys.argv", ["audit_model_catalog.py", "--check-prices"])
    monkeypatch.setenv("VERTEX_ENABLED", "0")
    monkeypatch.delenv("PRICES_FILE", raising=False)
    assert audit_model_catalog.main() == 1
    output = json.loads(capsys.readouterr().out)
    assert output["active_billable_models"] == 3
    assert output["coverage_percent"] == 33.33
    assert output["missing_prices"] == ["primary/invalid", "primary/next"]
    assert output["invalid_active_prices"] == ["primary/invalid"]
    assert output["orphan_prices"] == ["primary/obsolete"]
    assert output["inactive_provider_prices"] == [
        "secondary/backup",
        "vertex-maas/vertex",
    ]
    assert output["skipped_models"] == {
        "primary/free:free": "explicit_free",
        "renderer/image": "image_generation_not_token_billed",
    }
    rows["primary/next"] = rows["primary/invalid"] = {"in": 0, "out": 0}
    path.write_text(json.dumps(rows), encoding="utf-8")
    assert audit_model_catalog.main() == 0
