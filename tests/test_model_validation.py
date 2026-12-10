from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import local_test_client
from usage import Usage
import prism_gateway as vp


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("LIMIT_MODE", "warn")
    monkeypatch.delenv("VERTEX_EXTRA_MODELS", raising=False)
    monkeypatch.delenv("UNKNOWN_MODEL_FALLBACK", raising=False)
    monkeypatch.setattr(vp.GATEWAY_SETTINGS, "default_model", "gemini-2.5-pro")
    monkeypatch.setattr(vp, "USAGE", Usage(str(tmp_path / "ledger")))
    monkeypatch.setattr(
        vp.compat,
        "CONFIG_FILE",
        str(Path(vp.__file__).resolve().parents[0] / "providers.json"),
    )
    monkeypatch.setattr(vp, "preflight_network", lambda: None)
    calls = []

    def make_client(backend):
        def generate_content(*, model, **kwargs):
            calls.append((backend, model))
            return SimpleNamespace(text="ok", candidates=[], usage_metadata=None)

        return SimpleNamespace(
            models=SimpleNamespace(generate_content=generate_content)
        )

    monkeypatch.setattr(vp, "get_client", lambda: make_client("vertex"))
    monkeypatch.setattr(vp, "get_aistudio_client", lambda: make_client("aistudio"))

    def send(model):
        return local_test_client(vp.app).post(
            "/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": "offline"}]},
        )

    return send, calls


@pytest.mark.parametrize(
    ("model", "target"),
    [
        (None, "gemini-3.8-flash"),
        ("gemini-4-argon", "gemini-4-argon"),
        ("gemini-4-carbon", "gemini-4-carbon"),
        ("gemini-4-hydrogen", "gemini-4-hydrogen"),
        (" google/models/gemini-1.5-pro ", "gemini-3.8-flash"),
        ("vertex_ai/gemini-2.0-flash", "gemini-3.5-flash-lite"),
        ("gemini-2.5-flash-lite", "gemini-3.5-flash-lite"),
        ("vertex/gemini-3.8-flash", "gemini-3.8-flash"),
        (
            "publishers/google/models/gemini-4-argon",
            "publishers/google/models/gemini-4-argon",
        ),
        (
            "projects/my-project/locations/global/publishers/google/models/gemini-4-argon",
            "projects/my-project/locations/global/publishers/google/models/gemini-4-argon",
        ),
        (
            "projects/123/locations/us-central1/endpoints/456",
            "projects/123/locations/us-central1/endpoints/456",
        ),
        (
            "projects/p/locations/us-central1/models/456@2",
            "projects/p/locations/us-central1/models/456@2",
        ),
    ],
)
def test_native_names_reach_same_sdk_target(gateway, model, target):
    send, calls = gateway
    assert send(model).status_code == 200
    assert calls == [("vertex", target)]


@pytest.mark.parametrize(
    "model",
    [
        "gemini-4-agron",
        "unregistered-plain-model",
        "deepseak/deepseek-flash",
        "publishers/google/model/gemini-4-argon",
        "projects/p/locations/global/publishers/google/models/../gemini",
        "aistudio/",
    ],
)
def test_unknown_model_is_rejected_before_budget_or_upstream(
    gateway, monkeypatch, model
):
    send, calls = gateway
    monkeypatch.setattr(
        vp.USAGE, "admit", lambda *args: pytest.fail("unknown model consumed admission")
    )
    result = send(model)
    assert result.status_code == 404
    error = result.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert model in error["message"]
    assert "/v1/models" in error["message"]
    if model == "gemini-4-agron":
        assert "gemini-4-argon" in error["message"]
    assert calls == []
    assert vp.USAGE.snapshot()["requests"] == 0
    assert not vp.USAGE.window


def test_grouped_compat_id_and_maas_aliases_still_route(gateway, monkeypatch):
    send, calls = gateway
    seen = []

    def post_json(config, payload):
        seen.append(payload["model"])
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(vp.compat, "post_json", post_json)
    for model in (
        "deepseek-v4.1-flash-maas",
        "deepseek-ai/deepseek-v4.1-flash-maas",
        "vertex-maas/deepseek-ai/deepseek-v4.1-flash-maas",
        "deepseek/vendor-custom",
    ):
        assert send(model).status_code == 200
    assert seen == ["deepseek-ai/deepseek-v4.1-flash-maas"] * 3 + ["vendor-custom"]
    assert calls == []


def test_explicit_native_ai_studio_names_still_route(gateway):
    send, calls = gateway
    assert send("aistudio/gemini-flash-latest").status_code == 200
    assert send("aistudio/models/gemini-flash-latest").status_code == 200
    assert send("aistudio/gemini-4-hydrogen").status_code == 200
    assert send("aistudio/gemini-4-argon").status_code == 200
    assert send("gemini-4-hydrogen").status_code == 200
    assert calls == [
        ("aistudio", "gemini-flash-latest"),
        ("aistudio", "models/gemini-flash-latest"),
        ("aistudio", "gemini-4-hydrogen"),
        ("aistudio", "gemini-4-argon"),
        ("vertex", "gemini-4-hydrogen"),
    ]


def test_configured_default_extra_model_and_legacy_opt_out(gateway, monkeypatch):
    send, calls = gateway
    monkeypatch.setattr(vp.GATEWAY_SETTINGS, "default_model", "my-deployed-model")
    monkeypatch.setenv("VERTEX_EXTRA_MODELS", "another-deployed-model")
    assert send(None).status_code == 200
    assert send("another-deployed-model").status_code == 200
    assert send("undiscovered-model").status_code == 404
    monkeypatch.setenv("UNKNOWN_MODEL_FALLBACK", "1")
    assert send("undiscovered-model").status_code == 200
    assert calls == [
        ("vertex", m)
        for m in ("my-deployed-model", "another-deployed-model", "undiscovered-model")
    ]
