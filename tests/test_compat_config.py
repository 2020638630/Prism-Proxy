# -*- coding: utf-8 -*-
"""兼容通道的配置热加载：改 .env 里的 key 免重启、provider 级代理开关。"""

from __future__ import annotations

import os

import openai_compat as compat


def _write_env(path, text, bump=0):
    path.write_text(text, encoding="utf-8")
    if bump:
        os.utime(path, (1_700_000_000 + bump, 1_700_000_000 + bump))


def test_api_key_picks_up_env_file_change_without_restart(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    _write_env(env_file, "MY_KEY=first-key\n", bump=1)
    monkeypatch.setattr(compat, "ENV_FILE", str(env_file))
    monkeypatch.delenv("MY_KEY", raising=False)

    cfg = {"api_key_env": "MY_KEY"}
    assert compat._api_key(cfg) == "first-key"

    _write_env(env_file, "MY_KEY=second-key\n", bump=2)
    assert compat._api_key(cfg) == "second-key"


def test_api_key_env_file_overrides_process_env(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    _write_env(env_file, "MY_KEY=from-file\n", bump=1)
    monkeypatch.setattr(compat, "ENV_FILE", str(env_file))
    monkeypatch.setenv("MY_KEY", "from-process")

    assert compat._api_key({"api_key_env": "MY_KEY"}) == "from-file"


def test_api_key_falls_back_to_process_env_when_file_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(compat, "ENV_FILE", str(tmp_path / "nope.env"))
    monkeypatch.setenv("MY_KEY", "from-process")

    assert compat._api_key({"api_key_env": "MY_KEY"}) == "from-process"


def test_api_key_inline_value_still_works(monkeypatch):
    monkeypatch.setattr(compat, "ENV_FILE", "does-not-exist.env")
    assert compat._api_key({"api_key": "inline-key"}) == "inline-key"


def test_provider_proxy_false_bypasses_proxy(monkeypatch):
    monkeypatch.setenv("UPSTREAM_PROXY", "http://127.0.0.1:7897")
    url = "https://developer.amd.com.cn/radeon/api/v1/chat/completions"

    assert compat._proxy_for(url) == "http://127.0.0.1:7897"
    assert compat._proxy_for(url, {"proxy": False}) is None


def test_provider_proxy_string_overrides(monkeypatch):
    monkeypatch.setenv("UPSTREAM_PROXY", "http://127.0.0.1:7897")
    url = "https://api.example.com/v1/chat/completions"

    assert (
        compat._proxy_for(url, {"proxy": "http://127.0.0.1:1080"})
        == "http://127.0.0.1:1080"
    )


def test_local_provider_never_uses_proxy(monkeypatch):
    monkeypatch.setenv("UPSTREAM_PROXY", "http://127.0.0.1:7897")
    url = "http://127.0.0.1:11434/v1/chat/completions"

    assert compat._proxy_for(url) is None
    assert compat._proxy_for(url, {"proxy": True}) is None


def test_client_uses_provider_proxy_setting(monkeypatch):
    """post_json 必须把 provider 的 proxy 配置传到 httpx.Client。"""
    seen = {}

    class FakeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, json=None, headers=None):
            class R:
                status_code = 200

                def json(self):
                    return {"ok": True}

            return R()

    monkeypatch.setattr(compat.httpx, "Client", FakeClient)
    monkeypatch.setenv("UPSTREAM_PROXY", "http://127.0.0.1:7897")

    cfg = {
        "base_url": "https://developer.amd.com.cn/radeon/api/v1",
        "api_key_env": "",
        "proxy": False,
    }
    compat.post_json(cfg, {"model": "x", "messages": []})

    assert "proxy" not in seen
    assert seen["trust_env"] is False


def test_blank_key_does_not_reuse_process_key(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("MY_KEY=\n", encoding="utf-8")
    monkeypatch.setattr(compat, "ENV_FILE", str(env_file))
    monkeypatch.setenv("MY_KEY", "old-key")
    assert compat._api_key({"api_key_env": "MY_KEY", "api_key": "fallback"}) == ""


def test_direct_client_ignores_system_proxy(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    with compat._client("https://example.com", {"proxy": False}) as client:
        assert all(transport is None for transport in client._mounts.values())


def test_blank_process_key_disables_inline_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(compat, "ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("MY_KEY", "")
    assert compat._api_key({"api_key_env": "MY_KEY", "api_key": "fallback"}) == ""


def test_ai_studio_native_catalog_edits_do_not_change_legacy_short_names(
    tmp_path, monkeypatch
):
    path = tmp_path / "providers.json"
    path.write_text(
        '{"aistudio":{"base_url":"https://example.test/v1","models":["legacy"],'
        '"native_chat_models":["gemini-4-carbon"]}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(compat, "CONFIG_FILE", str(path))
    assert compat.load_providers()["aistudio"]["models"] == ["gemini-4-carbon"]
    assert compat.resolve("gemini-4-carbon") is None
    compat.set_provider_models("aistudio", ["gemini-4-neon"])
    assert compat.load_providers()["aistudio"]["models"] == ["gemini-4-neon"]
    assert '"legacy"' in path.read_text(encoding="utf-8")
