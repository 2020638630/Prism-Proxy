"""Read-only aggregates and opaque session references for ledger statistics."""

from __future__ import annotations

import re
from collections import Counter

from cache_metrics import CacheMetrics
from provider_control import FALLBACK_STATUSES, MAX_FALLBACK_SWITCHES

SESSION_REF_RE = re.compile(r"s1\.[0-9a-f]{16}\.[0-9a-f]{24}")
_TIME_RE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]")


def session_reference(record: dict) -> tuple[str, str] | None:
    observation = record.get("observation")
    if not isinstance(observation, dict):
        return None
    ref = observation.get("session_ref")
    source = observation.get("session_source")
    if (
        isinstance(ref, str)
        and SESSION_REF_RE.fullmatch(ref)
        and source in ("explicit", "inferred")
        and observation.get("epoch") == ref.split(".")[1]
    ):
        return ref, source
    return None


def record_time(record: dict, day: str) -> str:
    value = record.get("ts")
    return (
        day + " " + value
        if isinstance(value, str) and _TIME_RE.fullmatch(value)
        else day
    )


_FALLBACK_REASONS = {
    "timeout",
    "connection_reset",
    *(f"http_{code}" for code in FALLBACK_STATUSES),
}


class FallbackLedger:
    """Attach bounded retry metadata to a single existing request record."""

    def __init__(self, ledger, source):
        self.ledger = ledger
        self.source = source
        self.effective_model = source
        self.reasons = []

    def record(self, *args, observation, **kwargs):
        return self.ledger.record(
            *args,
            observation={
                **observation,
                "fallback_from": self.source,
                "effective_model": self.effective_model,
                "fallback_reason": self.reasons[0],
                "fallback_reasons": self.reasons,
                "fallback_switches": len(self.reasons),
            },
            **kwargs,
        )


class StatsBucket:
    def __init__(self) -> None:
        self.requests = self.fail = self.tin = self.tout = self.cached = self.tools = 0
        self.cost = 0.0
        self.by_model: Counter = Counter()
        self.missing_prices: set[str] = set()
        self.cache = CacheMetrics()
        self.fallback_requests = self.fallback_switches = self.fallback_failed = 0
        self.fallback_reasons: Counter = Counter()

    def add(self, record: dict, cost: float, missing_prices: set[str]) -> None:
        self.requests += 1
        self.fail += int(not record.get("ok", True))
        self.tin += int(record.get("in") or 0)
        self.tout += int(record.get("out") or 0)
        self.cached += int(record.get("cache") or 0)
        self.tools += int(record.get("tools") or 0)
        model = str(record.get("model") or "?")
        self.by_model[model] += 1
        self.missing_prices.update(missing_prices)
        self.cost += cost
        self.cache.add(record)
        observation = record.get("observation")
        if isinstance(observation, dict):
            reasons = observation.get("fallback_reasons")
            if (
                isinstance(reasons, list)
                and 1 <= len(reasons) <= MAX_FALLBACK_SWITCHES
                and all(
                    isinstance(reason, str) and reason in _FALLBACK_REASONS
                    for reason in reasons
                )
            ):
                self.fallback_requests += 1
                self.fallback_switches += len(reasons)
                self.fallback_failed += int(not record.get("ok", True))
                self.fallback_reasons.update(reasons)

    def fallback_summary(self) -> dict:
        return {
            "requests": self.fallback_requests,
            "switches": self.fallback_switches,
            "failed_requests": self.fallback_failed,
            "by_reason": dict(self.fallback_reasons),
        }

    def merge(self, other: StatsBucket) -> None:
        for name in ("requests", "fail", "tin", "tout", "cached", "tools", "cost"):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.by_model.update(other.by_model)
        self.missing_prices.update(other.missing_prices)
        self.cache.merge(other.cache)
        self.fallback_requests += other.fallback_requests
        self.fallback_switches += other.fallback_switches
        self.fallback_failed += other.fallback_failed
        self.fallback_reasons.update(other.fallback_reasons)

    def as_dict(self) -> dict:
        return {
            "requests": self.requests,
            "fail": self.fail,
            "tokens_in": self.tin,
            "tokens_out": self.tout,
            "tokens": self.tin + self.tout,
            "tokens_total": self.tin + self.tout,
            "tokens_cached": self.cached,
            "tokens_uncached": max(0, self.tin - self.cached),
            "cached": self.cached,
            "tools": self.tools,
            "cost": round(self.cost, 4),
            "cache_hit_ratio": round(self.cached / self.tin, 4) if self.tin else 0.0,
            "by_model": dict(self.by_model),
            "cache_observation": self.cache.as_dict(),
            "fallback": self.fallback_summary(),
        }
