"""Aggregate cache evidence without inventing misses or expiry causes."""

from __future__ import annotations

from collections import Counter
from typing import Any

SIGNATURE_EVENTS = ("lookups", "hits", "misses", "degraded_calls", "evictions")
CACHE_STATES = ("hit", "zero", "unreported", "unknown", "invalid")


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class CacheMetrics:
    def __init__(self) -> None:
        self.states: Counter = Counter()
        self.sampled_requests = 0
        self.input_tokens = 0
        self.cached_tokens = 0
        self.signature_requests = 0
        self.signature: Counter = Counter()

    def add(self, record: dict) -> None:
        observation = record.get("observation")
        if not isinstance(observation, dict):
            observation = {}
        signature = observation.get("signature_cache")
        if isinstance(signature, dict):
            self.signature_requests += 1
            for key in SIGNATURE_EVENTS:
                value = signature.get(key)
                if _count(value):
                    self.signature[key] += value
        if observation.get("usage_scope") in ("image_generation", "bridge_aggregate"):
            return
        reported = observation.get("cache_reported")
        cached = record.get("cache")
        tin = record.get("in")
        fields = observation.get("usage_fields")
        fields = fields if isinstance(fields, list) else []
        if observation.get("usage_invalid") is True:
            state = "invalid"
        elif reported is False:
            state = "unreported"
        elif reported is not True:
            state = "unknown"
        elif (
            "cached" not in fields
            or not _count(cached)
            or ("in" in fields and (not _count(tin) or cached > tin))
        ):
            state = "invalid"
        else:
            state = "hit" if cached > 0 else "zero"
        self.states[state] += 1

        # Partial, failed, retried and bridged calls are useful evidence, but
        # cannot provide a complete token-weighted denominator.
        if (
            state in ("hit", "zero")
            and observation.get("usage_complete") is True
            and observation.get("usage_scope") == "single_upstream"
            and record.get("ok") is True
            and "in" in fields
            and _count(tin)
            and tin > 0
        ):
            self.sampled_requests += 1
            self.input_tokens += tin
            self.cached_tokens += cached

    def merge(self, other: CacheMetrics) -> None:
        self.states.update(other.states)
        self.sampled_requests += other.sampled_requests
        self.input_tokens += other.input_tokens
        self.cached_tokens += other.cached_tokens
        self.signature_requests += other.signature_requests
        self.signature.update(other.signature)

    def as_dict(self) -> dict:
        return {
            **{key: self.states[key] for key in CACHE_STATES},
            "sampled_requests": self.sampled_requests,
            "sampled_input_tokens": self.input_tokens,
            "sampled_cached_tokens": self.cached_tokens,
            "token_hit_ratio": (
                round(self.cached_tokens / self.input_tokens, 4)
                if self.input_tokens
                else None
            ),
            "signature_cache": {
                "observed_requests": self.signature_requests,
                **{key: self.signature[key] for key in SIGNATURE_EVENTS},
            },
        }
