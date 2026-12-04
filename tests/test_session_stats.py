"""Session filters use persisted evidence and never narrow global budgets."""

from __future__ import annotations

import json
import builtins
from datetime import date, timedelta

import pytest
from conftest import local_test_client as TestClient

import openai_compat as compat
import usage as usage_module
import usage_observation as observation
import prism_gateway as vp
from usage import Usage

EPOCH = "a" * 16
REF_A = f"s1.{EPOCH}.{'1' * 24}"
REF_B = f"s1.{EPOCH}.{'2' * 24}"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(usage_module, "_PRICE_CACHE", {"mtime": -1.0, "prices": {}})
    for key, value in {
        "LIMIT_MODE": "warn",
        "RPM_LIMIT": "0",
        "DAILY_COST_LIMIT": "0",
        "DAILY_TOKEN_LIMIT": "0",
        "DAILY_UNCACHED_LIMIT": "0",
        "DAILY_REQ_LIMIT": "0",
        "LIMIT_HARD_MULTIPLIER": "0",
        "USAGE_DIAGNOSTICS": "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        usage_module,
        "load_prices",
        lambda: {
            "m1": {"in": 2.0, "out": 4.0, "cached_in": 0.2},
            "m2": {"in": 3.0, "out": 5.0, "cached_in": 0.3},
        },
    )
    value = Usage(str(tmp_path))
    monkeypatch.setattr(vp, "USAGE", value)
    return value


def metadata(ref=REF_A, source="explicit", *, reported=True, complete=True):
    return {
        "epoch": ref.split(".")[1],
        "session_ref": ref,
        "session_source": source,
        "cache_reported": reported,
        "usage_fields": ["in", "out", "cached"] if reported else ["in", "out"],
        "usage_complete": complete,
        "usage_scope": "single_upstream",
    }


def populate(ledger):
    yesterday = date.today() - timedelta(days=1)
    with open(ledger._path(str(yesterday)), "w", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "ts": "12:00:00",
                    "model": "m1",
                    "in": 300,
                    "out": 10,
                    "cache": 240,
                    "tools": 3,
                    "ok": True,
                    "observation": metadata(),
                }
            )
            + "\n"
        )
    ledger.record("m1", 100, 10, cached=80, tools=2, observation=metadata())
    ledger.record("m2", 200, 20, tools=1, observation=metadata(reported=False))
    ledger.record(
        "m1",
        1000,
        30,
        cached=900,
        tools=1,
        ok=False,
        error="B-only error",
        observation=metadata(REF_B, "inferred", complete=False),
    )
    ledger.record("legacy-unknown-price", 40, 5)


def test_session_filter_applies_to_all_metrics_but_preserves_global_budget(ledger):
    populate(ledger)
    before = ledger.snapshot()
    data = ledger.stats(days=2, session=REF_A)
    assert data["scope"] == {"kind": "session", "session": REF_A}
    assert data["today"]["requests"] == 2
    assert data["today"]["tokens_in"] == 300
    assert data["today"]["by_model"] == {"m1": 1, "m2": 1}
    assert data["total"]["requests"] == 3
    assert data["total"]["tokens"] == 640
    assert data["total"]["tools"] == 6
    assert data["total"]["cost"] == pytest.approx(0.0010)
    assert data["total"]["cache_observation"]["token_hit_ratio"] == 0.8
    assert data["total"]["cache_observation"]["unreported"] == 1
    assert data["errors"] == []
    assert data["missing_prices"] == []
    assert data["global_missing_prices"] == ["legacy-unknown-price"]
    assert data["global_today"]["requests"] == 4
    assert data["global_today"]["tokens_total"] == before["tokens_total"]
    assert data["global_today"]["limits"] == before["limits"]
    assert ledger.snapshot() == before
    groups = {s["ref"]: s for s in data["sessions"]}
    assert set(groups) == {REF_A, REF_B}
    assert groups[REF_A]["requests"] == 3
    assert groups[REF_A]["models"] == ["m1", "m2"]
    assert groups[REF_A]["first_seen"].startswith(str(date.today() - timedelta(days=1)))
    assert groups[REF_B]["source"] == "inferred"
    assert data["unattributed_requests"] == 1


def test_other_session_errors_and_unattributed_history_are_separate(ledger):
    populate(ledger)
    b = ledger.stats(session=REF_B)
    assert b["total"]["requests"] == b["total"]["fail"] == 1
    assert b["errors"][0]["err"] == "B-only error"
    assert b["total"]["cache_observation"]["token_hit_ratio"] is None
    unknown = ledger.stats(session="unattributed")
    assert unknown["scope"]["kind"] == "unattributed"
    assert unknown["total"]["requests"] == 1
    assert unknown["total"]["cache_observation"]["unknown"] == 1
    assert unknown["missing_prices"] == ["legacy-unknown-price"]
    assert len(unknown["sessions"]) == 2
    all_data = ledger.stats()
    assert all_data["scope"]["kind"] == "all"
    assert all_data["total"]["requests"] == 5
    assert all_data["today"]["requests"] == 4


def test_valid_missing_reference_is_empty_without_losing_options(ledger):
    populate(ledger)
    data = ledger.stats(session=f"s1.{EPOCH}.{'9' * 24}")
    assert data["total"]["requests"] == data["today"]["requests"] == 0
    assert data["total"]["cache_observation"]["token_hit_ratio"] is None
    assert len(data["daily"]) == 7
    assert len(data["sessions"]) == 2


def test_statistics_repricing_never_overwrites_actual_budget_cost(ledger):
    populate(ledger)
    ledger.cost = 12.5
    for selected in ("", REF_A, "unattributed"):
        data = ledger.stats(session=selected)
        assert data["global_today"]["cost"] == 12.5
        assert data["today"]["cost"] < 1
        assert ledger.snapshot()["cost"] == 12.5


def test_ledger_read_failure_does_not_zero_global_budget(ledger, monkeypatch):
    populate(ledger)
    ledger.cost = 12.5
    original_open = builtins.open

    def deny_today(path, *args, **kwargs):
        if str(path) == ledger._path():
            raise PermissionError("offline unreadable ledger")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", deny_today)
    data = ledger.stats(days=1, session=REF_A)
    assert data["read_errors"] == [str(date.today())]
    assert data["global_today"]["cost"] == 12.5
    assert data["global_today"]["requests"] == 4
    assert data["today"]["requests"] == 0


def test_session_filter_is_preserved_after_ledger_reload(ledger):
    populate(ledger)
    before = ledger.stats(days=2, session=REF_A)
    after = Usage(ledger.dir).stats(days=2, session=REF_A)
    for key in ("today", "total", "daily", "sessions", "scope", "errors"):
        assert after[key] == before[key]


@pytest.mark.parametrize(
    "value", ["raw-private-session", "<script>", "../data", "s1.bad.bad"]
)
def test_invalid_query_rejected_without_model_calls(ledger, value):
    response = TestClient(vp.app).get("/stats", params={"session": value})
    assert response.status_code == 400
    assert ledger.snapshot()["requests"] == 0
    assert value not in response.text


def test_malformed_or_inconsistent_metadata_is_never_invented_as_a_session(ledger):
    for changes in (
        {"session_ref": "raw-id"},
        {"epoch": "b" * 16},
        {"session_source": "request_only"},
    ):
        ledger.record("m1", 10, 2, observation={**metadata(), **changes})
    data = ledger.stats(session="unattributed")
    assert data["unattributed_requests"] == data["total"]["requests"] == 3
    assert data["sessions"] == []


def test_bad_line_does_not_hide_later_records_or_create_fake_coverage(ledger):
    ledger.record("m1", 10, 2, observation=metadata())
    with open(ledger._path(), "a", encoding="utf-8") as f:
        f.write("{broken JSON\n")
    ledger.record("m1", 20, 2, observation=metadata())
    data = ledger.stats(session=REF_A)
    assert data["skipped_records"] == 1
    assert data["total"]["requests"] == 2
    assert data["total"]["tokens_in"] == 30


def test_route_persists_private_reference_with_diagnostics_disabled(
    ledger, monkeypatch
):
    monkeypatch.setattr(
        compat, "resolve", lambda m: ("offline", m.split("/", 1)[1], {})
    )
    monkeypatch.setattr(
        compat,
        "post_json",
        lambda *a: {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        },
    )
    client = TestClient(vp.app)

    def post(model="offline/a", session="private-real-session"):
        return client.post(
            "/v1/chat/completions",
            headers={"X-Session-ID": session},
            json={
                "model": model,
                "messages": [{"role": "user", "content": "private task body"}],
            },
        )

    assert post().status_code == post("offline/b").status_code == 200
    assert post(session="another-private-session").status_code == 200
    data = client.get("/stats").json()
    assert len(data["sessions"]) == 2
    first = next(g for g in data["sessions"] if g["requests"] == 2)
    selected = client.get("/stats", params={"session": first["ref"]}).json()
    assert selected["total"]["requests"] == 2
    assert first["models"] == ["offline/a", "offline/b"]
    assert first["source"] == "explicit"
    assert (
        "private"
        not in json.dumps(data) + open(ledger._path(), encoding="utf-8").read()
    )
    monkeypatch.setattr(observation, "PROCESS_EPOCH", "b" * 16)
    assert post().status_code == 200
    assert len(client.get("/stats").json()["sessions"]) == 3
