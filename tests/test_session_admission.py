"""Offline route and concurrency regressions for atomic session admission."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import local_test_client as TestClient

import openai_compat as compat
import prism_gateway as vp
from usage import Usage


@pytest.fixture
def route(tmp_path, monkeypatch):
    for key, value in {
        "LIMIT_MODE": "block",
        "RPM_LIMIT": "0",
        "DAILY_REQ_LIMIT": "0",
        "DAILY_TOKEN_LIMIT": "0",
        "DAILY_UNCACHED_LIMIT": "0",
        "DAILY_COST_LIMIT": "0",
        "LIMIT_HARD_MULTIPLIER": "0",
        "USAGE_DIAGNOSTICS": "0",
        "SESSION_MAX_ADMISSIONS": "1024",
    }.items():
        monkeypatch.setenv(key, value)
    usage = Usage(str(tmp_path / "usage"))
    monkeypatch.setattr(vp, "USAGE", usage)
    monkeypatch.setattr(compat, "resolve", lambda model: ("offline", model, {}))
    calls = []
    outcome = {"error": None}

    def fake_post(config, payload):
        calls.append(payload)
        if outcome["error"] is not None:
            raise outcome["error"]
        return {
            "id": "offline-response",
            "model": payload["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    monkeypatch.setattr(compat, "post_json", fake_post)
    return SimpleNamespace(
        usage=usage, client=TestClient(vp.app), calls=calls, outcome=outcome
    )


def request(
    route,
    text="first user",
    session=None,
    model="offline/a",
    messages=None,
    headers=None,
):
    sent_headers = dict(headers or {})
    if session is not None:
        sent_headers["X-Session-ID"] = session
    return route.client.post(
        "/v1/chat/completions",
        json={
            "model": model,
            "messages": (
                messages
                if messages is not None
                else [{"role": "user", "content": text}]
            ),
        },
        headers=sent_headers,
    )


def rows(usage):
    return [
        json.loads(line)
        for path in Path(usage.dir).glob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


def exceed(usage):
    usage.daily_tokens = 10
    usage.record("offline/seed", 20, 0)


def test_rejected_inferred_session_retries_do_not_gain_admission(route):
    exceed(route.usage)
    for _ in range(4):
        response = request(route, "never admitted")
        assert response.status_code == 429
        assert "retry-after" in response.headers
    assert route.calls == []
    assert len(rows(route.usage)) == 1


def resolve(
    text="first user", session=None, model="offline/a", principal="local", messages=None
):
    from session_admission import resolve_session

    return resolve_session(
        {
            "messages": (
                messages
                if messages is not None
                else [{"role": "user", "content": text}]
            )
        },
        model,
        session_id=session,
        principal=principal,
    )


def test_previously_admitted_a_and_b_survive_alternation_while_c_stays_rejected(route):
    assert request(route, "task A").status_code == 200
    assert request(route, "task B").status_code == 200
    exceed(route.usage)
    for text, expected in [
        ("task A", 200),
        ("task C", 429),
        ("task B", 200),
        ("task C", 429),
        ("task A", 200),
        ("task B", 200),
    ]:
        assert request(route, text).status_code == expected
    assert len(route.calls) == 6
    assert len(rows(route.usage)) == 7


def test_same_first_user_with_distinct_explicit_ids_does_not_share_admission(route):
    assert request(route, session="session-A").status_code == 200
    exceed(route.usage)
    for _ in range(3):
        assert request(route, session="session-B").status_code == 429
    assert request(route, session="session-A").status_code == 200
    assert len(route.calls) == 2


def test_explicit_id_survives_model_switch_and_first_user_replacement(route):
    assert (
        request(
            route, "original first user", session="stable-session", model="offline/a"
        ).status_code
        == 200
    )
    exceed(route.usage)
    assert (
        request(
            route, "compacted first user", session="stable-session", model="offline/b"
        ).status_code
        == 200
    )
    assert (
        request(
            route, "compacted first user", session="new-session", model="offline/b"
        ).status_code
        == 429
    )
    assert len(route.calls) == 2


def test_inferred_identity_is_model_scoped_but_survives_history_growth(route):
    assert request(route, "same first user", model="offline/a").status_code == 200
    exceed(route.usage)
    grown = [
        {"role": "user", "content": "same first user"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "continue"},
    ]
    assert request(route, messages=grown, model="offline/a").status_code == 200
    assert request(route, messages=grown, model="offline/b").status_code == 429


def test_missing_reliable_user_does_not_grant_shared_empty_identity(route):
    history = [{"role": "assistant", "content": "no reliable first user"}]
    assert request(route, messages=history).status_code == 200
    exceed(route.usage)
    for _ in range(3):
        assert request(route, messages=history).status_code == 429
    assert len(route.calls) == 1


def test_invalid_request_does_not_reserve_explicit_session(route):
    assert request(route, messages=[], session="invalid-first").status_code == 400
    assert route.calls == []
    exceed(route.usage)
    assert request(route, session="invalid-first").status_code == 429
    assert route.calls == []


def test_upstream_failure_does_not_revoke_successful_local_admission(route):
    route.outcome["error"] = RuntimeError("offline upstream failure")
    assert request(route, session="already-admitted").status_code == 502
    [failed] = rows(route.usage)
    assert failed["ok"] is False
    route.outcome["error"] = None
    exceed(route.usage)
    assert request(route, session="already-admitted").status_code == 200
    assert request(route, session="not-admitted").status_code == 429
    assert len(route.calls) == 2


@pytest.mark.parametrize(
    "limit", ["daily_req", "daily_tokens", "daily_uncached", "daily_cost"]
)
def test_each_daily_budget_blocks_only_new_sessions(route, limit):
    assert request(route, session="active").status_code == 200
    setattr(route.usage, limit, 1)
    # Accounting seed only; there is no actual model call.
    route.usage.record("gemini-4-argon", 1_000_000, 0)
    assert request(route, session="active").status_code == 200
    for _ in range(2):
        assert request(route, session="new").status_code == 429
    assert len(route.calls) == 2


def test_capacity_rejects_new_sessions_without_evicting_existing_one(
    route, monkeypatch, tmp_path
):
    monkeypatch.setenv("SESSION_MAX_ADMISSIONS", "1")
    value = Usage(str(tmp_path / "capacity"))
    route.usage = value
    monkeypatch.setattr(vp, "USAGE", value)
    assert request(route, session="active").status_code == 200
    for _ in range(3):
        response = request(route, session="new")
        assert response.status_code == 503
    assert request(route, session="active").status_code == 200
    assert len(value.admissions) == 1
    assert len(route.calls) == 2


def test_rpm_still_blocks_admitted_session_until_window_passes(route, monkeypatch):
    import usage as usage_module

    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(usage_module.time, "time", lambda: clock["now"])
    route.usage.rpm = 1
    assert request(route, session="active").status_code == 200
    response = request(route, session="active")
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0
    clock["now"] += 61
    assert request(route, session="active").status_code == 200
    assert len(route.calls) == 2


@pytest.mark.parametrize("basis", ["tokens", "cost"])
def test_hard_fuse_blocks_existing_admission_without_revoking_it(route, basis):
    assert request(route, session="active").status_code == 200
    if basis == "tokens":
        exceed(route.usage)
    else:
        route.usage.daily_cost = 1
        route.usage.record("gemini-4-argon", 1_000_000, 0)
    route.usage.hard_mult = 2
    assert request(route, session="active").status_code == 429
    assert len(route.calls) == 1
    route.usage.hard_mult = 0
    assert request(route, session="active").status_code == 200
    assert len(route.calls) == 2


def test_midnight_rechecks_admission_against_new_day_budget(route, monkeypatch):
    import usage as usage_module

    clock = {"day": "2040-01-01"}
    monkeypatch.setattr(usage_module, "_today", lambda: clock["day"])
    assert request(route, session="yesterday").status_code == 200
    clock["day"] = "2040-01-02"
    exceed(route.usage)
    assert route.usage.snapshot()["date"] == clock["day"]
    assert route.usage.snapshot()["tokens_total"] == 20
    for _ in range(2):
        assert request(route, session="yesterday").status_code == 429
    assert len(route.calls) == 1


def test_midnight_does_not_clear_global_rpm_window(route, monkeypatch):
    import usage as usage_module

    clock = {"day": "2040-01-01", "now": 1_800_000_000.0}
    monkeypatch.setattr(usage_module, "_today", lambda: clock["day"])
    monkeypatch.setattr(usage_module.time, "time", lambda: clock["now"])
    route.usage.rpm = 1
    assert request(route, session="before-midnight").status_code == 200
    clock.update(day="2040-01-02", now=clock["now"] + 10)
    assert request(route, session="after-midnight").status_code == 429
    # The denied attempt also occupies the global RPM window.
    clock["now"] += 61
    assert request(route, session="after-midnight").status_code == 200
    assert len(route.calls) == 2


def test_restart_restores_usage_but_requires_fresh_admission(route, monkeypatch):
    assert request(route, session="active-before-restart").status_code == 200
    exceed(route.usage)
    before = route.usage.snapshot()["tokens_total"]
    monkeypatch.setenv("DAILY_TOKEN_LIMIT", "10")
    restarted = Usage(route.usage.dir)
    monkeypatch.setattr(vp, "USAGE", restarted)
    route.usage = restarted
    assert restarted.snapshot()["tokens_total"] == before
    assert len(restarted.admissions) == 0
    for _ in range(2):
        assert request(route, session="active-before-restart").status_code == 429
    assert len(route.calls) == 1


def test_concurrent_retries_of_rejected_identity_all_remain_rejected(route):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from usage import BudgetExceeded

    exceed(route.usage)
    identity = resolve(session="never-admitted")
    barrier = Barrier(8)

    def admit():
        barrier.wait(timeout=10)
        try:
            route.usage.admit(identity)
            return "allowed"
        except BudgetExceeded:
            return "blocked"

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(lambda _: admit(), range(8)))
    assert statuses == ["blocked"] * 8
    assert len(route.usage.admissions) == 0
    assert len(rows(route.usage)) == 1


def test_concurrent_active_a_and_new_b_cannot_poison_each_other(route):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from usage import BudgetExceeded

    active = resolve(session="active")
    rejected = resolve(session="new")
    route.usage.admit(active)
    exceed(route.usage)
    barrier = Barrier(8)

    def admit(index):
        identity = active if index % 2 == 0 else rejected
        barrier.wait(timeout=10)
        try:
            route.usage.admit(identity)
            return index, "allowed"
        except BudgetExceeded:
            return index, "blocked"

    with ThreadPoolExecutor(max_workers=8) as pool:
        result = list(pool.map(admit, range(8)))
    assert all(
        status == ("allowed" if index % 2 == 0 else "blocked")
        for index, status in result
    )
    assert len(route.usage.admissions) == 1


def test_concurrent_distinct_sessions_cannot_overfill_registry(route, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from session_admission import SessionAdmissions, SessionCapacityExceeded

    route.usage.admissions = SessionAdmissions(capacity=2)
    barrier = Barrier(8)

    def admit(index):
        identity = resolve(session=f"session-{index}")
        barrier.wait(timeout=10)
        try:
            route.usage.admit(identity)
            return "allowed"
        except SessionCapacityExceeded:
            return "capacity"

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(admit, range(8)))
    assert statuses.count("allowed") == 2
    assert statuses.count("capacity") == 6
    assert len(route.usage.admissions) == 2


def test_concurrent_identical_sessions_use_one_registry_entry(route):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from session_admission import SessionAdmissions

    route.usage.admissions = SessionAdmissions(capacity=1)
    identity = resolve(session="same")
    barrier = Barrier(8)

    def admit(_):
        barrier.wait(timeout=10)
        route.usage.admit(identity)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(admit, range(8)))
    assert len(route.usage.admissions) == 1


def test_concurrent_rpm_is_global_across_distinct_sessions(route):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from usage import BudgetExceeded

    route.usage.rpm = 3
    barrier = Barrier(8)

    def admit(index):
        barrier.wait(timeout=10)
        try:
            route.usage.admit(resolve(session=f"rpm-session-{index}"))
            return "allowed"
        except BudgetExceeded:
            return "blocked"

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(admit, range(8)))
    assert statuses.count("allowed") == 3
    assert statuses.count("blocked") == 5
    assert len(route.usage.admissions) == 3


def test_identity_scopes_are_deterministic_and_explicit_id_crosses_models():
    explicit = resolve("one user", session="stable", model="offline/a")
    assert explicit.source == "explicit"
    assert (
        explicit.key
        == resolve("different user", session="stable", model="offline/b").key
    )
    assert explicit.key != resolve(session="stable", principal="another-principal").key
    inferred = resolve("same first user")
    assert inferred.source == "inferred"
    assert inferred.key == resolve("same first user").key
    assert inferred.key != resolve("same first user", model="offline/b").key
    assert inferred.key != resolve("same first user", principal="another-principal").key


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"role": "assistant", "content": "only assistant"}],
        [{"role": "user", "content": None}],
        [{"role": "user", "content": ""}],
        [{"role": "user", "content": []}],
    ],
)
def test_unreliable_user_identity_is_request_only(messages):
    identity = resolve(messages=messages)
    assert identity.key is None
    assert identity.source == "request_only"


@pytest.mark.parametrize(
    "session_id", ["", "contains\nnewline", "\u4f1a\u8bdd", "x" * 257, "\x7f"]
)
def test_explicit_session_id_validation_rejects_unsafe_values(session_id):
    with pytest.raises(ValueError):
        resolve(session=session_id)


@pytest.mark.parametrize("session_id", ["0", "a", "safe-ASCII_09:~", "x" * 256])
def test_explicit_session_id_accepts_ascii_length_boundaries(session_id):
    identity = resolve(session=session_id)
    assert identity.key is not None
    assert identity.source == "explicit"


def test_route_rejects_invalid_header_without_upstream_or_admission(route):
    response = request(route, session="x" * 257)
    assert response.status_code == 400
    assert route.calls == []
    assert len(route.usage.admissions) == 0
    assert rows(route.usage) == []


def test_raw_session_identity_prompt_and_credentials_do_not_enter_logs_or_ledger(
    route, monkeypatch, caplog
):
    import logging

    monkeypatch.setenv("USAGE_DIAGNOSTICS", "1")
    session = "private-session-ADMISSION-test"
    prompt = "private-first-message-ADMISSION-test"
    credential = "private-credential-ADMISSION-test"
    with caplog.at_level(logging.INFO):
        response = request(
            route,
            prompt,
            session=session,
            headers={"Authorization": "Bearer " + credential},
        )
    assert response.status_code == 200
    persisted = json.dumps(rows(route.usage), ensure_ascii=False) + caplog.text
    for raw in (session, prompt, credential):
        assert raw not in persisted
    diagnostic = [
        json.loads(record.getMessage().split(" ", 1)[1])
        for record in caplog.records
        if record.name == "usage-observe"
        and record.getMessage().startswith("request_shape ")
    ]

    def has_source(value):
        if isinstance(value, dict):
            return any(
                (key.endswith("source") and item == "explicit") or has_source(item)
                for key, item in value.items()
            )
        if isinstance(value, list):
            return any(has_source(item) for item in value)
        return False

    assert diagnostic and any(has_source(item) for item in diagnostic)
    assert route.calls[0]["messages"][0]["content"] == prompt


@pytest.mark.parametrize(
    "session_id, messages, expected_source",
    [
        ("explicit", [{"role": "user", "content": "source test"}], "explicit"),
        (None, [{"role": "user", "content": "source test"}], "inferred"),
        (None, [{"role": "assistant", "content": "source test"}], "request_only"),
    ],
)
def test_identity_source_is_recorded_even_when_shape_diagnostics_disabled(
    route, session_id, messages, expected_source
):
    assert request(route, session=session_id, messages=messages).status_code == 200
    [row] = rows(route.usage)
    assert row["observation"]["session_source"] == expected_source


def test_untrusted_headers_do_not_create_new_principal_scope(route):
    assert (
        request(
            route,
            session="local-session",
            headers={
                "Authorization": "Bearer first",
                "User-Agent": "first",
                "X-Principal": "first",
            },
        ).status_code
        == 200
    )
    exceed(route.usage)
    assert (
        request(
            route,
            session="local-session",
            headers={
                "Authorization": "Bearer second",
                "User-Agent": "second",
                "X-Principal": "second",
            },
        ).status_code
        == 200
    )
    assert len(route.usage.admissions) == 1


def test_warn_mode_locally_allows_admission_without_changing_later_block_semantics(
    route,
):
    exceed(route.usage)
    route.usage.mode = "warn"
    assert request(route, session="allowed-in-warn").status_code == 200
    route.usage.mode = "block"
    assert request(route, session="allowed-in-warn").status_code == 200
    assert request(route, session="never-admitted").status_code == 429


def test_legacy_check_does_not_grant_session_admission(route):
    route.usage.check(new_session=False)
    route.usage.check(new_session=True)
    assert len(route.usage.admissions) == 0
    exceed(route.usage)
    assert request(route, session="not-actually-admitted").status_code == 429


def test_request_only_identity_does_not_consume_capacity(route):
    from session_admission import SessionAdmissions

    route.usage.admissions = SessionAdmissions(capacity=1)
    assert request(route, session="registered").status_code == 200
    no_user = [{"role": "assistant", "content": "request only"}]
    assert request(route, messages=no_user).status_code == 200
    assert len(route.usage.admissions) == 1
    exceed(route.usage)
    assert request(route, messages=no_user).status_code == 429
    assert request(route, session="registered").status_code == 200


def native_upstream(route, monkeypatch):
    monkeypatch.setattr(compat, "resolve", lambda model: None)
    monkeypatch.setenv("SERVER_TOOL_BRIDGE", "0")

    def generate(**kwargs):
        route.calls.append(kwargs)
        part = SimpleNamespace(text="ok", function_call=None, function_response=None)
        return SimpleNamespace(
            text="ok",
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(parts=[part]),
                    finish_reason=SimpleNamespace(name="STOP"),
                )
            ],
            usage_metadata=SimpleNamespace(
                prompt_token_count=1,
                candidates_token_count=1,
                thoughts_token_count=0,
                total_token_count=2,
                cached_content_token_count=0,
            ),
        )

    monkeypatch.setattr(
        vp,
        "get_client",
        lambda: SimpleNamespace(models=SimpleNamespace(generate_content=generate)),
    )


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "system", "content": "only local system instructions"}],
        [{"role": "user", "content": None}],
        [
            {
                "role": "user",
                "content": [
                    {"type": "unsupported_offline_block", "value": "not convertible"}
                ],
            }
        ],
    ],
)
def test_native_local_400_cannot_reserve_session_or_emit_request_shape(
    route, monkeypatch, caplog, messages
):
    import logging

    native_upstream(route, monkeypatch)
    monkeypatch.setenv("USAGE_DIAGNOSTICS", "1")
    with caplog.at_level(logging.INFO):
        response = request(
            route,
            model="gemini-3.8-flash",
            session="invalid-native-first",
            messages=messages,
        )
        assert response.status_code == 400
        assert len(route.usage.admissions) == 0
        assert route.calls == []
        assert rows(route.usage) == []
        assert not any(
            record.name == "usage-observe"
            and record.getMessage().startswith("request_shape ")
            for record in caplog.records
        )
        exceed(route.usage)
        for _ in range(2):
            denied = request(
                route,
                model="gemini-3.8-flash",
                session="invalid-native-first",
                text="now a convertible user message",
            )
            assert denied.status_code == 429
        assert len(route.usage.admissions) == 0
        assert route.calls == []
        assert len(rows(route.usage)) == 1  # Only the explicit accounting seed.
        assert not any(
            record.name == "usage-observe"
            and record.getMessage().startswith("request_shape ")
            for record in caplog.records
        )


@pytest.mark.parametrize(
    "session_id, expected_source", [("native-explicit", "explicit"), (None, "inferred")]
)
def test_native_success_keeps_session_source_when_shape_diagnostics_disabled(
    route, monkeypatch, caplog, session_id, expected_source
):
    native_upstream(route, monkeypatch)
    assert (
        request(route, model="gemini-3.8-flash", session=session_id).status_code == 200
    )
    [row] = rows(route.usage)
    assert row["observation"]["session_source"] == expected_source
    assert len(route.calls) == 1
    assert not any(
        record.name == "usage-observe"
        and record.getMessage().startswith("request_shape ")
        for record in caplog.records
    )
