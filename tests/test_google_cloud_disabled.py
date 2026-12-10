import pytest

from conftest import local_test_client
from test_proxy import FakeClient, resp_text
import prism_gateway as vp


@pytest.fixture
def disabled_vertex(monkeypatch):
    monkeypatch.setenv("VERTEX_ENABLED", "0")
    monkeypatch.setattr(
        vp.GATEWAY_SETTINGS, "default_model", "aistudio/gemini-3.8-flash"
    )

    def unexpected(*args, **kwargs):
        pytest.fail("A disabled Vertex route reached upstream code")

    monkeypatch.setattr(vp, "get_client", unexpected)
    monkeypatch.setattr(vp.claude_adapter, "get_client", unexpected)
    monkeypatch.setattr(vp.compat, "post_json", unexpected)
    monkeypatch.setattr(vp.compat, "forward_images_generations", unexpected)


@pytest.mark.parametrize(
    "model",
    [
        "gemini-3.8-flash",
        "deepseek-v4.1-flash-maas",
        "deepseek-v4.1-flash-maas-no-read-image",
        "vertex-maas/deepseek-ai/deepseek-v4.1-flash-maas",
        "claude-sonnet-4-5@20250929",
        "projects/example/locations/global/publishers/google/models/gemini-3.8-flash",
    ],
)
def test_vertex_blocked_before_upstream(disabled_vertex, model):
    with local_test_client(vp.app) as client:
        body = {"model": model, "messages": [{"role": "user", "content": "synthetic"}]}
        response = client.post("/v1/chat/completions", json=body)
        assert response.status_code == 404
        assert response.json()["error"]["type"] == "provider_disabled"
        assert client.get(f"/v1/models/{model}").status_code == 404


def test_vertex_absent_by_default_and_ai_studio_still_routes(
    disabled_vertex, monkeypatch
):
    monkeypatch.delenv("VERTEX_ENABLED")
    monkeypatch.setattr(
        vp,
        "get_aistudio_client",
        lambda: FakeClient([resp_text("simulated AI Studio")]),
    )
    with local_test_client(vp.app) as client:
        inventory = client.get("/local/provider-settings").json()
        assert inventory["vertex_enabled"] is False
        assert inventory["native_models"] == []
        assert {"aistudio", "deepseek", "colab-image"} <= {
            provider["name"] for provider in inventory["providers"]
        }
        assert all(
            provider["name"] != "vertex-maas" for provider in inventory["providers"]
        )
        models = {item["id"] for item in client.get("/v1/models").json()["data"]}
        assert "aistudio/gemini-3.8-flash" in models
        assert "gemini-3.8-flash" not in models
        assert not any(model.startswith("vertex-maas/") for model in models)
        body = {"messages": [{"role": "user", "content": "synthetic"}]}
        response = client.post("/v1/chat/completions", json=body)
        assert response.status_code == 200, response.text
        assert (
            response.json()["choices"][0]["message"]["content"] == "simulated AI Studio"
        )


def test_vertex_disable_takes_precedence_over_legacy_fallback_and_custom_cloud_url(
    disabled_vertex, monkeypatch
):
    monkeypatch.setenv("UNKNOWN_MODEL_FALLBACK", "1")
    monkeypatch.setattr(
        vp.compat,
        "load_providers",
        lambda: {
            "custom": {
                "base_url": "https://us-central1-aiplatform.googleapis.com/v1",
                "models": ["mock"],
            },
            "custom-image": {
                "base_url": "https://aiplatform.googleapis.com/v1",
                "models": ["image"],
                "image_generation": True,
            },
        },
    )
    with local_test_client(vp.app) as client:
        for model in ("unlisted-native-name", "custom/mock"):
            response = client.post(
                "/v1/chat/completions",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "test"}],
                },
            )
            assert response.json()["error"]["type"] == "provider_disabled"
        response = client.post(
            "/v1/images/generations",
            json={"model": "custom-image/image", "prompt": "test"},
        )
        assert response.json()["error"]["type"] == "provider_disabled"
        assert client.get("/v1/models").json()["data"] == []
