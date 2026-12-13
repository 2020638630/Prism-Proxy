import json
import re
from pathlib import Path

from conftest import local_test_client
import prism_gateway as vp


def test_console_routes_share_index_and_serve_assets(monkeypatch, tmp_path):
    web = Path(vp.__file__).with_name("web")
    dist = web / "dist"
    with local_test_client(vp.app) as client:
        if (dist / "index.html").is_file():
            index = (dist / "index.html").read_bytes()
            for path in (
                "/dashboard",
                "/chat",
                "/model-settings",
                "/settings?tab=pricing",
            ):
                assert client.get(path).content == index
            for asset in re.findall(
                r'["\'](/assets/[^"\']+)["\']', index.decode("utf-8")
            ):
                assert client.get(asset).status_code == 200
        monkeypatch.setattr(vp, "WEB_ROOT", tmp_path)
        for name in ("dashboard.html", "model-settings.html"):
            (tmp_path / name).write_text(name, encoding="utf-8")
        assert client.get("/dashboard").text == "dashboard.html"
        assert client.get("/model-settings").text == "model-settings.html"
        assert client.get("/chat").status_code == 503


def test_console_has_no_compute_control_plane():
    paths = {route.path for route in vp.app.routes}
    assert not any(
        path.startswith(("/studio", "/local/colab-", "/local/studio-share"))
        for path in paths
    )
    assert "/v1/images/generations" in paths
    assert "/v1/agent/sessions" in paths
    defaults = json.loads(
        Path(vp.__file__).with_name("providers.json").read_text(encoding="utf-8")
    )
    assert "colab-image" not in defaults
    with local_test_client(vp.app) as client:
        assert client.get("/studio").status_code == 404
        assert (
            "colab_stop_available" not in client.get("/local/provider-settings").json()
        )


def test_retired_preset_does_not_rewrite_user_config(tmp_path, monkeypatch):
    path = tmp_path / "providers.json"
    monkeypatch.setattr(vp.compat, "CONFIG_FILE", str(path))
    config = {
        "base_url": "http://127.0.0.1:8000/v1",
        "api_key_env": "COLAB_IMAGE_API_KEY",
        "models": ["qwen-image-2.1"],
        "image_generation": True,
        "_note": "legacy",
    }
    original = json.dumps({"colab-image": config, "local-image": config}).encode()
    path.write_bytes(original)
    assert set(vp.compat.load_providers()) == {"local-image"}
    with local_test_client(vp.app) as client:
        names = {
            item["name"]
            for item in client.get("/local/provider-settings").json()["providers"]
        }
        assert "colab-image" not in names
        assert "local-image" in names
        ids = {item["id"] for item in client.get("/v1/models").json()["data"]}
        assert "colab-image/qwen-image-2.1" not in ids
        assert "local-image/qwen-image-2.1" in ids
    assert path.read_bytes() == original
    config["models"] = ["custom-image"]
    path.write_text(json.dumps({"colab-image": config}), encoding="utf-8")
    assert vp.compat.resolve("custom-image")[:2] == ("colab-image", "custom-image")
