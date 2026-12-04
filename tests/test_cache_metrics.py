"""Cache rates must distinguish missing evidence and incomplete billing scopes."""

import json
from datetime import date, timedelta

import pytest

from cache_metrics import CacheMetrics
from usage import Usage


def reported(cached=80, **observation):
    return {
        "model": "test",
        "in": 100,
        "out": 20,
        "cache": cached,
        "ok": True,
        "observation": {
            "cache_reported": True,
            "usage_fields": ["in", "out", "cached"],
            "usage_complete": True,
            "usage_scope": "single_upstream",
            **observation,
        },
    }


def test_mixed_cache_evidence_does_not_dilute_known_token_rate():
    metrics = CacheMetrics()
    for row in [
        reported(),
        reported(0),
        reported(0, cache_reported=False),
        {"in": 100_000, "cache": 0},
        {"in": 100_000, "cache": 90_000},
        reported(101),
    ]:
        metrics.add(row)
    result = metrics.as_dict()
    assert [result[k] for k in ("hit", "zero", "unreported", "unknown", "invalid")] == [
        1,
        1,
        1,
        2,
        1,
    ]
    assert result["sampled_requests"] == 2
    assert result["sampled_input_tokens"] == 200
    assert result["sampled_cached_tokens"] == 80
    assert result["token_hit_ratio"] == 0.4


@pytest.mark.parametrize(
    "overrides",
    [
        {"usage_complete": False},
        {"usage_scope": "retried_final_only"},
        {"usage_scope": "bridge_initial_only"},
        {"usage_fields": ["cached"]},
    ],
)
def test_partial_cache_values_are_evidence_but_not_rate_samples(overrides):
    metrics = CacheMetrics()
    metrics.add(reported(**overrides))
    result = metrics.as_dict()
    assert result["hit"] == 1
    assert result["sampled_requests"] == 0
    assert result["token_hit_ratio"] is None


@pytest.mark.parametrize("cached", [-1, True, "80", None, 101])
def test_invalid_cache_counts_cannot_become_hits(cached):
    metrics = CacheMetrics()
    metrics.add(reported(cached))
    assert metrics.as_dict()["invalid"] == 1
    assert metrics.as_dict()["token_hit_ratio"] is None


def test_failed_and_zero_input_requests_have_no_rate_denominator():
    metrics = CacheMetrics()
    failed = reported()
    failed["ok"] = False
    empty = reported(0)
    empty["in"] = 0
    metrics.add(failed)
    metrics.add(empty)
    assert metrics.as_dict()["token_hit_ratio"] is None


def test_stats_aggregate_days_and_reload_without_reclassifying_legacy(tmp_path):
    today = date.today()
    yesterday = today - timedelta(days=1)
    current = reported(
        signature_cache={"lookups": 2, "hits": 1, "misses": 1, "degraded_calls": 1}
    )
    previous = reported(0, signature_cache={"evictions": 2})
    for day, records in [
        (today, [current, {"model": "legacy", "in": 900, "cache": 0}]),
        (yesterday, [previous]),
    ]:
        (tmp_path / f"{day}.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
        )
    stats = Usage(str(tmp_path)).stats(days=2)
    assert stats["today"]["cache_observation"]["token_hit_ratio"] == 0.8
    assert stats["today"]["cache_observation"]["unknown"] == 1
    total = stats["total"]["cache_observation"]
    assert total["token_hit_ratio"] == 0.4
    assert total["signature_cache"] == {
        "observed_requests": 2,
        "lookups": 2,
        "hits": 1,
        "misses": 1,
        "degraded_calls": 1,
        "evictions": 2,
    }
    # Existing totals and the old ratio remain available for API consumers.
    assert stats["today"]["cache_hit_ratio"] == 0.08
    assert stats["total"]["requests"] == 3
    assert Usage(str(tmp_path)).stats(days=2)["total"] == stats["total"]


def test_empty_metrics_are_unknown_ratio_with_zero_coverage():
    result = CacheMetrics().as_dict()
    assert result["token_hit_ratio"] is None
    assert result["sampled_requests"] == result["sampled_input_tokens"] == 0
    assert (
        sum(result[key] for key in ("hit", "zero", "unreported", "unknown", "invalid"))
        == 0
    )
    assert result["signature_cache"]["observed_requests"] == 0


@pytest.mark.parametrize(
    "scope",
    [
        "retried_final_only",
        "bridge_initial_only",
        "bridge_last_observed_only",
        "claude_adapter_terminal_only",
        "",
        None,
    ],
)
def test_all_incomplete_scopes_are_excluded_even_with_complete_flag(scope):
    metrics = CacheMetrics()
    metrics.add(reported(80, usage_scope=scope))
    result = metrics.as_dict()
    assert result["hit"] == 1
    assert (
        result["sampled_requests"],
        result["sampled_input_tokens"],
        result["sampled_cached_tokens"],
    ) == (0, 0, 0)
    assert result["token_hit_ratio"] is None


@pytest.mark.parametrize(
    "observation",
    [None, [], "bad", {}, {"cache_reported": "true"}, {"cache_reported": 1}],
)
def test_legacy_or_ambiguous_report_flags_never_become_confirmed_hit(observation):
    metrics = CacheMetrics()
    metrics.add({"in": 100, "cache": 80, "ok": True, "observation": observation})
    result = metrics.as_dict()
    assert result["unknown"] == 1
    assert result["hit"] == result["zero"] == result["sampled_requests"] == 0
    assert result["token_hit_ratio"] is None


@pytest.mark.parametrize("tin", [-1, True, "100", None, 100.5])
def test_invalid_reported_input_excludes_even_valid_cache_value(tin):
    record = reported(0)
    record["in"] = tin
    metrics = CacheMetrics()
    metrics.add(record)
    result = metrics.as_dict()
    assert result["invalid"] == 1
    assert result["sampled_input_tokens"] == 0
    assert result["token_hit_ratio"] is None


def test_invalid_usage_wins_over_reported_or_unreported_cache():
    metrics = CacheMetrics()
    metrics.add(reported(0, usage_invalid=True))
    metrics.add(reported(80, usage_invalid=True, cache_reported=False))
    result = metrics.as_dict()
    assert result["invalid"] == 2
    assert result["unreported"] == result["zero"] == result["hit"] == 0
    assert result["token_hit_ratio"] is None


def test_cache_only_positive_evidence_is_not_a_token_rate_sample():
    metrics = CacheMetrics()
    record = reported(80, usage_fields=["cached"], usage_complete=False)
    record.pop("in")
    metrics.add(record)
    result = metrics.as_dict()
    assert result["hit"] == 1
    assert result["sampled_requests"] == 0
    assert result["token_hit_ratio"] is None


def test_merge_weights_by_tokens_and_does_not_average_request_rates():
    first, second = CacheMetrics(), CacheMetrics()
    first.add(reported(100))
    large = reported(0)
    large["in"] = 900
    second.add(large)
    first_before = first.as_dict()
    second_before = second.as_dict()
    aggregate = CacheMetrics()
    aggregate.merge(first)
    aggregate.merge(second)
    result = aggregate.as_dict()
    assert result["token_hit_ratio"] == 0.1
    assert result["sampled_requests"] == 2
    assert result["sampled_input_tokens"] == 1000
    assert result["sampled_cached_tokens"] == 100
    assert first.as_dict() == first_before
    assert second.as_dict() == second_before


def test_signature_counters_accept_only_nonnegative_integers():
    metrics = CacheMetrics()
    metrics.add(
        reported(
            signature_cache={
                "lookups": 3,
                "hits": 2,
                "misses": 1,
                "degraded_calls": -1,
                "evictions": True,
                "unknown_event": 99,
            }
        )
    )
    metrics.add(
        reported(
            usage_complete=False,
            signature_cache={
                "lookups": "10",
                "hits": None,
                "misses": 0,
                "degraded_calls": 2,
                "evictions": 4,
            },
        )
    )
    result = metrics.as_dict()["signature_cache"]
    assert result == {
        "observed_requests": 2,
        "lookups": 3,
        "hits": 2,
        "misses": 1,
        "degraded_calls": 2,
        "evictions": 4,
    }


def test_stats_have_zero_coverage_for_empty_days_and_mixed_historical_records(tmp_path):
    today = date.today()
    yesterday = today - timedelta(days=1)
    records = [
        {"model": "old-positive", "in": 900, "out": 10, "cache": 800, "ok": True},
        {"model": "old-zero", "in": 100, "out": 10, "cache": 0, "ok": True},
        reported(0, cache_reported=False),
        reported(80, usage_complete=False),
        reported(80, usage_scope="retried_final_only"),
        reported(80, usage_scope="bridge_last_observed_only"),
        reported(80, usage_invalid=True),
    ]
    (tmp_path / f"{yesterday}.jsonl").write_text(
        "\n".join(json.dumps(row) for row in records) + "\n", encoding="utf-8"
    )
    stats = Usage(str(tmp_path)).stats(days=3)
    assert stats["today"]["cache_observation"]["token_hit_ratio"] is None
    assert stats["daily"][0]["cache_observation"]["sampled_requests"] == 0
    assert stats["daily"][2]["cache_observation"]["token_hit_ratio"] is None
    total = stats["total"]["cache_observation"]
    assert (total["unknown"], total["unreported"], total["hit"], total["invalid"]) == (
        2,
        1,
        3,
        1,
    )
    assert total["sampled_requests"] == total["sampled_input_tokens"] == 0
    assert total["token_hit_ratio"] is None
    assert stats["total"]["requests"] == 7
    assert stats["total"]["cached"] == sum(row["cache"] for row in records)


def test_live_records_and_reloaded_stats_keep_new_and_old_totals_consistent(tmp_path):
    usage = Usage(str(tmp_path))
    observation = reported()["observation"]
    usage.record("new", 100, 20, cached=80, observation=observation)
    usage.record("legacy", 900, 30, cached=0)
    before = usage.stats(days=1)
    after = Usage(str(tmp_path)).stats(days=1)
    assert before["today"]["cache_observation"] == after["today"]["cache_observation"]
    assert before["total"] == after["total"]
    assert after["today"]["cache_hit_ratio"] == 0.08
    assert after["today"]["cache_observation"]["token_hit_ratio"] == 0.8
    assert after["today"]["cache_observation"]["unknown"] == 1
    assert after["today"]["cache_observation"]["sampled_requests"] == 1
