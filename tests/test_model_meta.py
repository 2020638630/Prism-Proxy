# -*- coding: utf-8 -*-
"""/v1/models 附带上下文元数据。"""

from __future__ import annotations

from conftest import local_test_client as TestClient

import prism_gateway as vp


def test_list_models_includes_context_window():
    client = TestClient(vp.app)
    data = client.get("/v1/models").json()["data"]
    by_id = {m["id"]: m for m in data}

    # 核实过的模型带上下文字段
    assert by_id["gemini-3.8-flash"]["context_window"] == 1048576
    assert by_id["gemini-3.8-flash"]["max_output_tokens"] == 65536
    assert "gemini-2.5-pro" not in by_id
    assert by_id["deepseek/deepseek-flash"]["context_window"] == 1048576
    assert by_id["deepseek/deepseek-flash"]["max_output_tokens"] == 393216


def test_unknown_model_has_no_fake_numbers():
    """未核实的模型不能编造上下文长度（gemini-4-argon / 3.8-flash 就是这种）。"""
    entry = vp._model_entry("gemini-4-argon", "google", 0)
    assert "context_window" not in entry
    assert entry["id"] == "gemini-4-argon"


def test_provider_models_are_exposed_with_prefix():
    entry = vp._model_entry("glm/glm-4.5-air", "glm", 0)
    assert entry["context_window"] == 131072


def test_carbon_is_listed_and_keeps_vertex_route():
    client = TestClient(vp.app)
    models = client.get("/v1/models").json()["data"]
    assert sum(model["id"] == "gemini-4-carbon" for model in models) == 1
    assert vp.normalize_model("vertex/gemini-4-carbon") == "gemini-4-carbon"
    assert vp.compat.resolve("gemini-4-carbon") is None
    assert client.get("/v1/models/gemini-4-carbon").status_code == 200


def test_gemini_4_ai_studio_entries_do_not_steal_vertex_short_names():
    client = TestClient(vp.app)
    response = client.get("/v1/models")
    assert response.status_code == 200
    entries = {entry["id"]: entry for entry in response.json()["data"]}
    for model in (
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-4-hydrogen",
    ):
        assert entries[model]["owned_by"] == "google"
        assert entries["aistudio/" + model]["owned_by"] == "aistudio"
        assert entries["aistudio/" + model]["context_window"] == 1048576
        assert vp.compat.resolve(model) is None
    assert entries["gemini-4-argon"]["owned_by"] == "google"
    assert "aistudio/gemini-4-argon" not in entries
