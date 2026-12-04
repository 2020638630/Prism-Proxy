# -*- coding: utf-8 -*-
"""thought_signature 缓存持久化：重启后旧会话仍能续聊。"""

from __future__ import annotations

import json
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import pytest

import prism_gateway as vp
from google.genai import types


@pytest.fixture(autouse=True)
def isolate_signature_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(vp, "_SIG_CACHE", OrderedDict())
    monkeypatch.setattr(vp, "_SIG_FILE", str(tmp_path / "sig.jsonl"))
    monkeypatch.setattr(vp, "_sig_writes", 0)


def test_sig_cache_survives_restart(tmp_path, monkeypatch):
    sig_file = tmp_path / "sig.jsonl"
    monkeypatch.setattr(vp, "_SIG_FILE", str(sig_file))
    vp._SIG_CACHE.clear()

    part = types.Part(function_call=types.FunctionCall(name="TodoWrite", args={"a": 1}))
    part.thought_signature = b"\x00\x01\xfe\xffSIG"
    vp._remember_part("call_abc", part)

    assert sig_file.exists(), "签名应落盘"
    line = json.loads(sig_file.read_text(encoding="utf-8").strip())
    assert line["id"] == "call_abc"
    assert "__sig_b64" in line["part"]

    # 模拟进程重启：内存清空后从磁盘恢复
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()

    restored = vp._SIG_CACHE.get(vp._sig_key("call_abc", "vertex"))
    assert restored is not None, "重启后应能恢复"
    assert restored.thought_signature == b"\x00\x01\xfe\xffSIG"
    assert restored.function_call.name == "TodoWrite"
    assert restored.function_call.args == {"a": 1}


def test_missing_signature_is_reused_in_replay(tmp_path, monkeypatch):
    """回放历史时，用恢复出来的签名替换重建的 part。"""
    sig_file = tmp_path / "sig.jsonl"
    monkeypatch.setattr(vp, "_SIG_FILE", str(sig_file))
    vp._SIG_CACHE.clear()

    part = types.Part(
        function_call=types.FunctionCall(name="Read", args={"path": "a.py"})
    )
    part.thought_signature = b"SIG-1"
    vp._remember_part("call_1", part)

    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "Read", "arguments": '{"path": "a.py"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "content"},
    ]
    _system, contents = vp.build_contents(messages)
    model_turn = [c for c in contents if c.role == "model"][0]
    assert model_turn.parts[0].thought_signature == b"SIG-1"


def test_signatures_are_namespaced_per_backend(tmp_path, monkeypatch):
    """Vertex 产出的签名不能喂给 AI Studio，两边必须分开存。"""
    monkeypatch.setattr(vp, "_SIG_FILE", str(tmp_path / "sig.jsonl"))
    vp._SIG_CACHE.clear()

    part = types.Part(function_call=types.FunctionCall(name="Read", args={}))
    part.thought_signature = b"VERTEX-SIG"
    vp._remember_part("call_x", part, backend="vertex")

    # 同一 call_id 在 AI Studio 侧不应命中 Vertex 的签名
    assert vp._SIG_CACHE.get(vp._sig_key("call_x", "aistudio")) is None
    assert vp._SIG_CACHE.get(vp._sig_key("call_x", "vertex")) is not None

    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_x",
                    "type": "function",
                    "function": {"name": "Read", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_x", "content": "x"},
    ]
    _s, contents = vp.build_contents(messages, backend="aistudio")
    model_turn = [c for c in contents if c.role == "model"][0]
    assert not getattr(model_turn.parts[0], "thought_signature", None)


def test_reads_refresh_lru_and_compaction_preserves_active_entries(monkeypatch):
    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 2)
    part = types.Part(function_call=types.FunctionCall(name="Read", args={}))
    part.thought_signature = b"SIG"
    for call_id in ("active", "stale"):
        vp._remember_part(call_id, part)
    assert vp._cached_part("active", "vertex") is part
    vp._remember_part("new", part)
    assert vp._cached_part("stale", "vertex") is None
    vp._compact_sig_file()
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()
    assert list(vp._SIG_CACHE) == ["vertex:active", "vertex:new"]
    assert vp._cached_part("active", "vertex").thought_signature == b"SIG"


def test_concurrent_writes_and_compaction_keep_valid_bounded_cache(monkeypatch):
    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 8)
    part = types.Part(function_call=types.FunctionCall(name="Read", args={}))

    def write(index):
        vp._remember_part(str(index), part)
        vp._cached_part(str(index), "vertex")
        if index % 3 == 0:
            vp._compact_sig_file()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(32)))
    vp._compact_sig_file()
    before = list(vp._SIG_CACHE)
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()
    assert list(vp._SIG_CACHE) == before
    assert len(vp._SIG_CACHE) == 8


@pytest.mark.parametrize("value, expected", [("4", 4), ("0", 2000), ("bad", 2000)])
def test_capacity_configuration(monkeypatch, value, expected):
    monkeypatch.setenv("SIG_CACHE_MAX", value)
    assert vp._sig_capacity() == expected


def signed_part(index):
    part = types.Part(
        function_call=types.FunctionCall(name="Read", args={"index": index})
    )
    part.thought_signature = ("signature-" + str(index)).encode()
    return part


def test_overwriting_entry_promotes_it_without_eviction(monkeypatch):
    from usage_observation import RequestObservation

    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 2)
    observation = RequestObservation(None, "test", False, {})
    observation.observe_signatures()
    vp._remember_part("a", signed_part(1), observation=observation)
    vp._remember_part("b", signed_part(2), observation=observation)
    updated = signed_part(3)
    vp._remember_part("a", updated, observation=observation)
    assert list(vp._SIG_CACHE) == ["vertex:b", "vertex:a"]
    assert observation.signature_cache["evictions"] == 0
    vp._remember_part("c", signed_part(4), observation=observation)
    assert list(vp._SIG_CACHE) == ["vertex:a", "vertex:c"]
    assert vp._cached_part("a", "vertex") is updated
    assert observation.signature_cache["evictions"] == 1


def test_backend_entries_have_independent_values_and_lru(monkeypatch):
    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 2)
    vertex, studio = signed_part(1), signed_part(2)
    vp._remember_part("same", vertex, "vertex")
    vp._remember_part("same", studio, "aistudio")
    assert vp._cached_part("same", "vertex") is vertex
    vp._remember_part("new", signed_part(3), "vertex")
    assert list(vp._SIG_CACHE) == ["vertex:same", "vertex:new"]
    assert vp._cached_part("same", "aistudio") is None
    vp._compact_sig_file()
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()
    assert (
        vp._cached_part("same", "vertex").thought_signature == vertex.thought_signature
    )
    assert vp._cached_part("same", "aistudio") is None


def test_automatic_compaction_at_write_threshold_is_reentrant_and_reloadable(
    monkeypatch,
):
    from pathlib import Path

    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 3)
    for index in range(3):
        vp._remember_part(str(index), signed_part(index))
    assert vp._cached_part("0", "vertex") is not None
    monkeypatch.setattr(vp, "_sig_writes", 499)
    # _remember_part already holds the lock when automatic compaction acquires it.
    vp._remember_part("3", signed_part(3))
    assert vp._sig_writes == 500
    assert list(vp._SIG_CACHE) == ["vertex:2", "vertex:0", "vertex:3"]
    persisted = [
        json.loads(line)
        for line in Path(vp._SIG_FILE).read_text(encoding="utf-8").splitlines()
    ]
    assert [row["id"] for row in persisted] == ["2", "0", "3"]
    assert not Path(vp._SIG_FILE + ".tmp").exists()
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()
    assert list(vp._SIG_CACHE) == ["vertex:2", "vertex:0", "vertex:3"]
    for index in (2, 0, 3):
        restored = vp._cached_part(str(index), "vertex")
        assert restored.function_call.args == {"index": index}
        assert restored.thought_signature == signed_part(index).thought_signature


def test_read_lru_is_persisted_on_compaction_not_on_each_lookup():
    from pathlib import Path

    vp._remember_part("first", signed_part(1))
    vp._remember_part("second", signed_part(2))
    persisted_before = Path(vp._SIG_FILE).read_bytes()
    vp._cached_part("first", "vertex")
    assert list(vp._SIG_CACHE) == ["vertex:second", "vertex:first"]
    assert Path(vp._SIG_FILE).read_bytes() == persisted_before
    vp._compact_sig_file()
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()
    assert list(vp._SIG_CACHE) == ["vertex:second", "vertex:first"]


def test_failed_atomic_replace_keeps_previous_valid_snapshot(monkeypatch):
    from pathlib import Path

    vp._remember_part("a", signed_part(1))
    vp._remember_part("b", signed_part(2))
    before = Path(vp._SIG_FILE).read_bytes()

    def fail_replace(*args):
        raise OSError("test replace failure")

    monkeypatch.setattr(vp.os, "replace", fail_replace)
    vp._compact_sig_file()
    assert Path(vp._SIG_FILE).read_bytes() == before
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()
    assert list(vp._SIG_CACHE) == ["vertex:a", "vertex:b"]
    assert vp._cached_part("a", "vertex").thought_signature == b"signature-1"


def test_loader_skips_corruption_and_restores_legacy_backend_and_latest_value(
    monkeypatch,
):
    from pathlib import Path

    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 20)
    records = [
        {"id": "old", "part": vp._dump_part(signed_part(1))},
        {"id": "same", "backend": "vertex", "part": vp._dump_part(signed_part(2))},
        {"id": "same", "backend": "aistudio", "part": vp._dump_part(signed_part(3))},
        {"id": "same", "backend": "vertex", "part": vp._dump_part(signed_part(4))},
    ]
    lines = [json.dumps(row) for row in records]
    lines.insert(2, "{truncated-json")
    lines.insert(3, json.dumps({"id": "missing-part"}))
    Path(vp._SIG_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8")
    vp._load_sig_cache()
    assert list(vp._SIG_CACHE) == ["vertex:old", "aistudio:same", "vertex:same"]
    assert vp._cached_part("old", "vertex").thought_signature == b"signature-1"
    assert vp._cached_part("same", "vertex").thought_signature == b"signature-4"
    assert vp._cached_part("same", "aistudio").thought_signature == b"signature-3"


def test_probe_extraction_does_not_write_or_evict_until_real_delivery(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    from usage_observation import RequestObservation

    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 1)
    existing = signed_part(0)
    vp._remember_part("active", existing)
    before = Path(vp._SIG_FILE).read_bytes()
    observation = RequestObservation(None, "test", False, {})
    observation.observe_signatures()
    response = SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(parts=[signed_part(1)]))]
    )
    for _ in range(5):
        assert (
            len(
                vp.extract_tool_calls(response, observation=observation, remember=False)
            )
            == 1
        )
    assert Path(vp._SIG_FILE).read_bytes() == before
    assert list(vp._SIG_CACHE) == ["vertex:active"]
    assert observation.signature_cache["evictions"] == 0
    calls = vp.extract_tool_calls(response, observation=observation)
    records = [
        json.loads(line)
        for line in Path(vp._SIG_FILE).read_text(encoding="utf-8").splitlines()
    ]
    assert len([row for row in records if "part" in row]) == 2
    assert observation.signature_cache["evictions"] == 1
    assert vp._cached_part(calls[0]["id"], "vertex").thought_signature == b"signature-1"


def test_parallel_unique_signatures_keep_payload_backend_and_counters_consistent(
    monkeypatch,
):
    from pathlib import Path
    from usage_observation import RequestObservation

    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 8)

    def write(index):
        backend = "vertex" if index % 2 else "aistudio"
        observation = RequestObservation(None, "test", False, {})
        observation.observe_signatures()
        vp._remember_part(str(index), signed_part(index), backend, observation)
        vp._cached_part(str(index), backend, observation)
        vp._cached_part("definitely-absent", backend, observation)
        if index % 4 == 0:
            vp._compact_sig_file()
        return observation.signature_cache

    with ThreadPoolExecutor(max_workers=6) as pool:
        counts = list(pool.map(write, range(48)))
    assert sum(row["evictions"] for row in counts) == 40
    assert all(row["lookups"] == row["hits"] + row["misses"] == 2 for row in counts)
    vp._compact_sig_file()
    before = list(vp._SIG_CACHE)
    persisted = [
        json.loads(line)
        for line in Path(vp._SIG_FILE).read_text(encoding="utf-8").splitlines()
    ]
    assert len(persisted) == len(before) == 8
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()
    assert list(vp._SIG_CACHE) == before
    for key, part in vp._SIG_CACHE.items():
        backend, index = key.split(":", 1)
        assert backend == ("vertex" if int(index) % 2 else "aistudio")
        assert part.function_call.args == {"index": int(index)}
        assert part.thought_signature == ("signature-" + index).encode()


def test_restart_without_compaction_preserves_actual_lru_members(monkeypatch):
    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 2)
    vp._remember_part("A", signed_part(1))
    vp._remember_part("B", signed_part(2))
    vp._cached_part("A", "vertex")
    vp._remember_part("C", signed_part(3))
    assert set(vp._SIG_CACHE) == {"vertex:A", "vertex:C"}
    assert vp._sig_writes == 3  # No manual or 500-write automatic compaction.
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()
    assert set(vp._SIG_CACHE) == {"vertex:A", "vertex:C"}
    assert vp._cached_part("B", "vertex") is None
    assert vp._cached_part("A", "vertex").thought_signature == b"signature-1"


def test_replay_tombstones_is_backend_specific_and_accepts_reinsertion(monkeypatch):
    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 2)
    vp._remember_part("same", signed_part(1), "vertex")
    vp._remember_part("same", signed_part(2), "aistudio")
    vp._cached_part("same", "vertex")
    vp._remember_part("new", signed_part(3), "vertex")  # Evicts only aistudio:same.
    vp._remember_part("same", signed_part(4), "aistudio")  # Reinsert after tombstone.
    before = set(vp._SIG_CACHE)
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()
    assert set(vp._SIG_CACHE) == before == {"vertex:new", "aistudio:same"}
    assert vp._cached_part("same", "vertex") is None
    assert vp._cached_part("same", "aistudio").thought_signature == b"signature-4"


def test_full_log_replay_retains_unique_entries_despite_repeated_updates(monkeypatch):
    monkeypatch.setattr(vp, "_SIG_CACHE_MAX", 2)
    vp._remember_part("A", signed_part(1))
    vp._remember_part("B", signed_part(2))
    for index in range(10):
        vp._remember_part("B", signed_part(index + 10))
    vp._SIG_CACHE.clear()
    vp._load_sig_cache()
    assert list(vp._SIG_CACHE) == ["vertex:A", "vertex:B"]
    assert vp._cached_part("A", "vertex").thought_signature == b"signature-1"
    assert vp._cached_part("B", "vertex").thought_signature == b"signature-19"
