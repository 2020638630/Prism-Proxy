import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import provider_control as control
import prism_gateway as vp
from usage import Usage

BASE = "http://127.0.0.1:4000"
ORIGIN = {"Origin": BASE}
SETTINGS = "/local/provider-settings"
STOP = "/local/colab-stop"
IMAGE = "colab-image/qwen-image-2.1"


def _local_client(peer="127.0.0.1"):
    async def app(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": (peer, 52000)}
        await vp.app(scope, receive, send)

    return TestClient(app, base_url=BASE)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(
        vp, "PROVIDER_SWITCHES", control.ProviderSwitches(tmp_path / "switches.json")
    )
    providers = tmp_path / "providers.json"
    shutil.copyfile(Path(vp.__file__).with_name("providers.json"), providers)
    monkeypatch.setattr(vp.compat, "CONFIG_FILE", str(providers))
    env = tmp_path / ".env"
    monkeypatch.setenv("ENV_FILE", str(env))
    monkeypatch.setattr(vp.compat, "ENV_FILE", str(env))
    monkeypatch.delenv("COLAB_IMAGE_API_KEY", raising=False)
    prices = tmp_path / "prices.json"
    prices.write_text(
        json.dumps({"_note": "test note", "_fx": {"CNY": 7}}), encoding="utf-8"
    )
    monkeypatch.setenv("PRICES_FILE", str(prices))
    monkeypatch.setenv("LIMIT_MODE", "block")
    monkeypatch.setenv("DAILY_TOKEN_LIMIT", "200000000")
    monkeypatch.setattr(
        vp,
        "USAGE",
        Usage(str(tmp_path / "usage"), budget_file=tmp_path / "budget.json"),
    )
    with _local_client() as value:
        yield value


def test_dashboard_inventory_and_persistent_switch(client, monkeypatch):
    def never(*args):
        pytest.fail("Disabled provider was called")

    monkeypatch.setattr(vp.compat, "forward_images_generations", never)
    inventory = client.get(SETTINGS).json()
    colab = next(p for p in inventory["providers"] if p["name"] == "colab-image")
    assert colab == {
        "name": "colab-image",
        "models": [IMAGE],
        "upstream_models": ["qwen-image-2.1"],
        "configured": True,
        "api_key_env": "COLAB_IMAGE_API_KEY",
        "key_configured": False,
        "key_required": False,
        "enabled": True,
        "kind": "image",
    }
    route = SETTINGS + "/colab-image"
    assert client.put(route, headers=ORIGIN, json={"enabled": False}).status_code == 200
    reloaded = control.ProviderSwitches(vp.PROVIDER_SWITCHES.path)
    assert reloaded.disabled() == {"colab-image"}
    assert IMAGE not in {m["id"] for m in client.get("/v1/models").json()["data"]}
    for model in (IMAGE, "qwen-image-2.1"):
        response = client.post(
            "/v1/images/generations", json={"model": model, "prompt": "test"}
        )
        assert response.status_code == 503
        assert response.json()["error"]["type"] == "provider_disabled"
    assert client.put(route, headers=ORIGIN, json={"enabled": True}).status_code == 200
    assert reloaded.disabled() == set()
    assert IMAGE in {m["id"] for m in client.get("/v1/models").json()["data"]}


@pytest.mark.parametrize(
    "model",
    ["deepseek-flash", "deepseek/deepseek-flash", "aistudio/gemini-flash-latest"],
)
def test_disabled_chat_never_falls_back_to_a_different_provider(client, model):
    provider = "aistudio" if model.startswith("aistudio/") else "deepseek"
    assert (
        client.put(
            SETTINGS + "/" + provider, headers=ORIGIN, json={"enabled": False}
        ).status_code
        == 200
    )
    response = client.post(
        "/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "test"}]},
    )
    assert response.status_code == 503
    assert response.json()["error"]["type"] == "provider_disabled"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": "https://cross-site.invalid"},
        {"Host": "rebind.invalid", "Origin": "http://rebind.invalid"},
    ],
)
def test_mutations_require_loopback_same_origin(client, monkeypatch, headers):
    monkeypatch.setattr(
        vp.COLAB_RUNTIME, "stop", lambda: pytest.fail("Rejected request ran CLI")
    )
    assert client.post(STOP, headers=headers).status_code == 403
    assert (
        client.put(
            SETTINGS + "/colab-image", headers=headers, json={"enabled": False}
        ).status_code
        == 403
    )
    assert vp.PROVIDER_SWITCHES.disabled() == set()
    assert (
        client.put(
            SETTINGS + "/colab-image/models",
            headers=headers,
            json={"models": ["new-image"]},
        ).status_code
        == 403
    )
    settings = client.get("/local/budget-settings").json()
    assert (
        client.put("/local/budget-settings", headers=headers, json=settings).status_code
        == 403
    )
    assert (
        client.put(
            "/local/model-prices",
            headers=headers,
            json={"model": "test", "input": 1, "output": 2, "currency": "USD"},
        ).status_code
        == 403
    )


def test_remote_peer_cannot_use_management_even_with_loopback_headers(monkeypatch):
    monkeypatch.setattr(
        vp.COLAB_RUNTIME, "stop", lambda: pytest.fail("Remote request ran CLI")
    )
    with _local_client("192.0.2.4") as remote:
        assert remote.get(SETTINGS).status_code == 403
        assert remote.post(STOP, headers=ORIGIN).status_code == 403


def test_release_uses_fixed_cli_command_and_excludes_proxy_secrets(
    client, tmp_path, monkeypatch
):
    cli = tmp_path / "qwen_image_cli.py"
    cli.touch()
    runtime = control.ColabRuntime(cli)
    monkeypatch.setattr(runtime, "available", lambda: True)
    monkeypatch.setattr(vp, "COLAB_RUNTIME", runtime)
    monkeypatch.setenv("COLAB_IMAGE_API_KEY", "not-for-cli")
    monkeypatch.setenv("COLAB_WSL_DISTRO", "Ubuntu-test")
    calls = []

    def simulated(args, **kwargs):
        assert args == [
            control.sys.executable,
            "-I",
            str(cli),
            "stop",
            "--session",
            "qwen-img",
        ]
        assert kwargs["timeout"] == 60
        assert kwargs["cwd"] == cli.parent
        assert "COLAB_IMAGE_API_KEY" not in kwargs["env"]
        assert kwargs["env"]["COLAB_WSL_DISTRO"] == "Ubuntu-test"
        assert runtime.stop() == "busy"
        calls.append(args)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(control.subprocess, "run", simulated)
    result = client.post(STOP, headers=ORIGIN, json={"session": "different-session"})
    assert result.status_code == 200
    assert result.json() == {"status": "stopped"}
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("result", "status"), [("failed", 502), ("timeout", 504), ("busy", 409)]
)
def test_release_reports_unconfirmed_stop(client, monkeypatch, result, status):
    monkeypatch.setattr(vp.COLAB_RUNTIME, "stop", lambda: result)
    assert client.post(STOP, headers=ORIGIN).status_code == status


def test_health_checks_fixed_local_target_without_system_proxy(client, monkeypatch):
    original = httpx.Client

    def handler(request):
        assert request.method == "GET"
        assert str(request.url) == "http://127.0.0.1:8000/health"
        return httpx.Response(
            200, json={"status": "loading", "gpu": "NVIDIA L4", "other": "not exposed"}
        )

    def fake_client(**kwargs):
        assert kwargs["trust_env"] is False
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(control.httpx, "Client", fake_client)
    assert client.get("/local/colab-health?url=https://untrusted.invalid").json() == {
        "status": "loading",
        "phase": "loading_model",
        "tunnel_running": False,
        "gpu": "NVIDIA L4",
        "model": "qwen-image-2.1",
        "started_at": None,
        "last_error": None,
        "colab_control_available": vp.COLAB_RUNTIME.available(),
    }


def test_model_list_edit_preserves_other_provider_fields(client):
    path = Path(vp.compat.CONFIG_FILE)
    before = json.loads(path.read_text(encoding="utf-8"))
    route = SETTINGS + "/colab-image/models"
    assert (
        client.put(
            route, headers=ORIGIN, json={"models": ["test-image", "test-image"]}
        ).status_code
        == 200
    )
    before["colab-image"]["models"] = ["test-image"]
    assert json.loads(path.read_text(encoding="utf-8")) == before
    assert vp.compat.resolve("test-image")[:2] == ("colab-image", "test-image")
    found = {m["id"] for m in client.get("/v1/models").json()["data"]}
    assert "colab-image/test-image" in found
    assert IMAGE not in found
    assert (
        client.put(
            route,
            headers=ORIGIN,
            json={"models": ["test-image"], "base_url": "http://other"},
        ).status_code
        == 422
    )
    assert json.loads(path.read_text(encoding="utf-8")) == before


def test_limit_changes_while_running_and_survive_restart(client, monkeypatch):
    route = "/local/budget-settings"
    settings = client.get(route).json()
    assert settings["daily_tokens"] == 200_000_000
    vp.USAGE.record("existing", in_tokens=21)
    settings.update(daily_tokens=20, daily_uncached=0, daily_cost=0, rpm=0)
    assert client.put(route, headers=ORIGIN, json=settings).status_code == 200
    assert client.get("/stats").json()["global_today"]["requests"] == 1
    monkeypatch.setattr(
        vp.compat,
        "forward_images_generations",
        lambda *args: pytest.fail("Quota did not apply"),
    )
    response = client.post(
        "/v1/images/generations", json={"model": IMAGE, "prompt": "test"}
    )
    assert response.status_code == 429
    reopened = Usage(vp.USAGE.dir, budget_file=vp.USAGE.budget_file)
    assert reopened.budget_settings() == settings
    assert (
        client.put(
            route, headers=ORIGIN, json={**settings, "daily_tokens": -1}
        ).status_code
        == 422
    )
    assert vp.USAGE.budget_settings() == settings


def test_model_price_reprices_stats_and_live_budget(client):
    vp.USAGE.record(
        "test-model", in_tokens=1_000_000, out_tokens=1_000_000, cached=500_000
    )
    route = "/local/model-prices"
    price = {
        "model": "test-model",
        "input": 14,
        "output": 7,
        "cached_input": 0,
        "currency": "CNY",
    }
    assert client.put(route, headers=ORIGIN, json=price).status_code == 200
    table = client.get(route).json()
    assert table["prices"]["test-model"] == {
        k: v for k, v in price.items() if k != "model"
    }
    assert "CNY" in table["currencies"]
    stats = client.get("/stats").json()
    assert stats["prices_note"] == "test note"
    assert stats["global_today"]["cost"] == stats["today"]["cost"] == 2.0
    assert stats["missing_prices"] == []
    assert (
        client.put(route, headers=ORIGIN, json={**price, "currency": "XXX"}).status_code
        == 400
    )
    assert (
        client.put(route, headers=ORIGIN, json={**price, "input": -1}).status_code
        == 422
    )
    assert (
        client.put(
            route, headers=ORIGIN, json={**price, "cached_input": None}
        ).status_code
        == 200
    )
    assert client.get("/stats").json()["global_today"]["cost"] == 2.1
    reopened = Usage(vp.USAGE.dir, budget_file=vp.USAGE.budget_file)
    assert reopened.snapshot()["cost"] == 2.1


def test_short_and_qualified_model_names_share_price(client, monkeypatch):
    monkeypatch.setattr(
        vp.compat,
        "post_json",
        lambda *args: {"choices": [], "usage": {"prompt_tokens": 100}},
    )
    model = "deepseek/deepseek-flash"
    price = {"model": model, "currency": "USD", "input": 10, "output": 0}
    assert (
        client.put("/local/model-prices", json=price, headers=ORIGIN).status_code == 200
    )
    for requested in ("deepseek-flash", model):
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": requested,
                "messages": [{"role": "user", "content": "test"}],
            },
        )
        assert response.status_code == 200
        assert response.json()["model"] == requested
    today = client.get("/stats").json()["global_today"]
    assert today["by_model"] == {model: 2}
    assert today["cost"] == 0.002


KEY_ROUTE = SETTINGS + "/deepseek/key"
KEY_NAME = "DEEPSEEK_API_KEY"
FIXTURE_KEY = r"fixture' \ " + chr(36) + "{UNEXPANDED} # stable"


def test_provider_key_save_clear_and_no_echo(client, monkeypatch, caplog):
    monkeypatch.setenv(KEY_NAME, "fixture-old")
    path = Path(vp.compat.ENV_FILE)
    path.write_text(
        "OTHER_SETTING='two\nlines'\nexport DEEPSEEK_API_KEY=fixture-old\n# keep\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(vp.GATEWAY_SETTINGS, "key", "fixture-gateway")
    headers = {**ORIGIN, "Authorization": "Bearer fixture-gateway"}
    response = client.put(
        KEY_ROUTE, json={"api_key": " " + FIXTURE_KEY + " "}, headers=headers
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert path.read_text(encoding="utf-8").startswith(
        "OTHER_SETTING='two\nlines'\n# keep\n"
    )
    assert vp.os.environ[KEY_NAME] == FIXTURE_KEY
    cfg = vp.compat.load_providers()["deepseek"]
    assert vp.compat._headers(cfg)["Authorization"] == "Bearer " + FIXTURE_KEY
    inventory = client.get(SETTINGS)
    provider = next(
        item for item in inventory.json()["providers"] if item["name"] == "deepseek"
    )
    assert provider["configured"] and provider["key_configured"]
    assert provider["api_key_env"] == KEY_NAME
    for secret in (
        FIXTURE_KEY,
        FIXTURE_KEY[:6] + "'",
        "fixture-old",
        "fixture-gateway",
    ):
        assert secret not in inventory.text + response.text + caplog.text
    if vp.os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600

    response = client.delete(KEY_ROUTE, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert vp.compat._api_key(cfg) == ""
    assert KEY_NAME not in vp.os.environ
    assert KEY_NAME not in path.read_text(encoding="utf-8")
    provider = next(
        item
        for item in client.get(SETTINGS).json()["providers"]
        if item["name"] == "deepseek"
    )
    assert not provider["configured"] and not provider["key_configured"]


@pytest.mark.parametrize(
    "payload, code",
    [
        ({"api_key": "fixture-input\nAPP_SECRET=value"}, 400),
        ({"api_key": "fixture-input\u0000"}, 400),
        ({"api_key": "fixture-input\u0085"}, 400),
        ({"api_key": "fixture-input\u2028"}, 400),
        ({"api_key": "fixture-input", "name": "PATH"}, 400),
        ({"api_key": ["fixture-input"]}, 400),
        ({"api_key": "fixture-input" * 8192}, 413),
    ],
)
def test_key_payload_is_bounded_and_validation_never_echoes(
    client, caplog, payload, code
):
    response = client.put(KEY_ROUTE, headers=ORIGIN, json=payload)
    assert response.status_code == code
    assert "fixture-input" not in response.text + caplog.text
    assert not Path(vp.compat.ENV_FILE).exists()


@pytest.mark.parametrize(
    "variable",
    [
        "PATH",
        "LD_PRELOAD",
        "PROXY_API_KEY",
        "PRISM_OTHER_KEY",
        "PYTHON_CONFIG_KEY",
        "PATH_SECRET",
    ],
)
def test_key_storage_rejects_unsafe_declared_variables(client, variable):
    path = Path(vp.compat.CONFIG_FILE)
    catalog = json.loads(path.read_text(encoding="utf-8"))
    catalog["deepseek"]["api_key_env"] = variable
    path.write_text(json.dumps(catalog), encoding="utf-8")
    assert (
        client.put(
            KEY_ROUTE, headers=ORIGIN, json={"api_key": "fixture-input"}
        ).status_code
        == 400
    )
    assert client.delete(KEY_ROUTE, headers=ORIGIN).status_code == 400
    assert not Path(vp.compat.ENV_FILE).exists()


def test_key_mutation_checks_peer_origin_and_gateway_bearer(client, monkeypatch):
    monkeypatch.setattr(vp.GATEWAY_SETTINGS, "key", "fixture-gateway")
    for method in ("PUT", "DELETE"):
        data = {"json": {"api_key": "fixture-input"}} if method == "PUT" else {}
        assert (
            client.request(
                method,
                KEY_ROUTE,
                headers={"Authorization": "Bearer fixture-gateway"},
                **data,
            ).status_code
            == 403
        )
        assert (
            client.request(
                method,
                KEY_ROUTE,
                headers={**ORIGIN, "Authorization": "Bearer wrong"},
                **data,
            ).status_code
            == 401
        )
        assert (
            client.request(
                method,
                KEY_ROUTE,
                headers={
                    "Origin": "https://foreign.invalid",
                    "Authorization": "Bearer fixture-gateway",
                },
                **data,
            ).status_code
            == 403
        )
        with _local_client("203.0.113.9") as remote:
            assert (
                remote.request(
                    method,
                    KEY_ROUTE,
                    headers={**ORIGIN, "Authorization": "Bearer fixture-gateway"},
                    **data,
                ).status_code
                == 403
            )
    assert not Path(vp.compat.ENV_FILE).exists()


def test_failed_atomic_replacement_preserves_disk_and_process_state(
    client, monkeypatch, caplog
):
    import local_settings

    monkeypatch.setenv(KEY_NAME, "fixture-old")
    path = Path(vp.compat.ENV_FILE)
    previous = b"DEEPSEEK_API_KEY=fixture-old\n"
    path.write_bytes(previous)
    replace = local_settings.os.replace

    def fail_replace(source, destination, *args, **kwargs):
        if Path(source).name.startswith(".prism-config-"):
            raise OSError("fixture-error-detail")
        return replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(local_settings.os, "replace", fail_replace)
    response = client.put(KEY_ROUTE, headers=ORIGIN, json={"api_key": "fixture-input"})
    assert response.status_code == 503
    assert "fixture-input" not in response.text + caplog.text
    assert "fixture-error-detail" not in response.text + caplog.text
    assert path.read_bytes() == previous
    assert vp.os.environ[KEY_NAME] == "fixture-old"
    assert not list(path.parent.glob(".prism-env-*"))


def test_aistudio_initialization_and_upstream_errors_do_not_echo_keys(
    monkeypatch, caplog
):
    from unittest.mock import Mock

    monkeypatch.setenv("GOOGLE_AI_STUDIO_KEY", "synthetic-test-credential")
    monkeypatch.setattr(vp.genai, "Client", Mock())
    monkeypatch.setattr(vp, "_ai_client", None)
    monkeypatch.setattr(vp, "_ai_client_key", "")
    vp.get_aistudio_client()
    failure = RuntimeError("429 RESOURCE_EXHAUSTED synthetic-test-credential synthe...")
    text = vp._upstream_msg(failure, "aistudio/gemini-fixture")
    assert "配额" in text
    assert "synthe" not in text + caplog.text
