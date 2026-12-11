"""Request-local usage snapshots and bounded, content-free cache diagnostics."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any

from cache_metrics import SIGNATURE_EVENTS
from session_admission import SessionIdentity

log = logging.getLogger("usage-observe")
_KEY = secrets.token_bytes(32)  # Never persisted: fingerprints cannot cross restarts.
PROCESS_EPOCH = uuid.uuid4().hex[:16]
_SESSIONS: OrderedDict[str, list[str]] = OrderedDict()
_LOCK = threading.Lock()
MAX_SESSIONS = 128
MAX_MESSAGES = 512


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hmac.new(_KEY, raw.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[
        :24
    ]


def _enabled() -> bool:
    return os.getenv("USAGE_DIAGNOSTICS", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def request_summary(
    body: dict,
    user_agent: str,
    model_scope: str = "",
    identity: SessionIdentity | None = None,
) -> dict:
    """Only fixed labels, lengths, and keyed digests leave this function.

    Keep a bounded previous prefix per inferred conversation in RAM. No text,
    tool arguments, header values, or per-message fingerprint arrays are logged.
    """
    if not _enabled():
        return {}
    messages = body.get("messages") or []
    first_user = next((m for m in messages if m.get("role") == "user"), None)
    model_scope = model_scope or body.get("model") or ""
    session = _digest(
        ["session", model_scope, identity.key or uuid.uuid4().hex]
        if identity is not None
        else ["session", model_scope, first_user]
    )
    fingerprints = [_digest(m) for m in messages[:MAX_MESSAGES]]
    with _LOCK:
        previous = _SESSIONS.pop(session, None)
        common = 0
        if previous is not None:
            for left, right in zip(previous, fingerprints):
                if left != right:
                    break
                common += 1
        _SESSIONS[session] = fingerprints
        while len(_SESSIONS) > MAX_SESSIONS:
            _SESSIONS.popitem(last=False)
    ua = user_agent.lower()
    client = next(
        (
            label
            for needle, label in (
                ("deepseek-harness", "deepseek-harness"),
                ("deepseekharness", "deepseek-harness"),
                ("zcode", "zcode"),
                ("codex", "codex"),
                ("cursor", "cursor"),
                ("chatgpt", "chatgpt"),
                ("openai-python", "openai-python"),
                ("python", "python"),
                ("curl", "curl"),
            )
            if needle in ua
        ),
        "other",
    )
    roles: dict[str, int] = {}
    lengths: dict[str, int] = {}
    for message in messages:
        role = message.get("role")
        role = (
            role
            if role in ("system", "developer", "user", "assistant", "tool", "function")
            else "other"
        )
        roles[role] = roles.get(role, 0) + 1
        # JSON character count, including structured/tool-call content, not tokens.
        lengths[role] = lengths.get(role, 0) + len(
            json.dumps(message, ensure_ascii=False)
        )
    return {
        "epoch": PROCESS_EPOCH,
        "session_fp": session,
        "session_source": identity.source if identity is not None else "inferred",
        "model_fp": _digest(model_scope),
        "client": client,
        "system_fp": _digest([m for m in messages if m.get("role") == "system"]),
        "developer_fp": _digest([m for m in messages if m.get("role") == "developer"]),
        "tools_fp": _digest(body.get("tools") or []),
        "tools_count": len(body.get("tools") or []),
        "messages_count": len(messages),
        "roles": roles,
        "json_chars_by_role": lengths,
        "previous_seen": previous is not None,
        "common_prefix_messages": common if previous is not None else None,
        "first_divergence": (
            common
            if previous is not None and common < min(len(previous), len(fingerprints))
            else None
        ),
        "prefix_checked_messages": len(fingerprints),
        "prefix_truncated": len(messages) > MAX_MESSAGES,
        "previous_prefix_messages": len(previous) if previous is not None else None,
    }


def _field(source: Any, name: str) -> Any:
    return source.get(name) if isinstance(source, dict) else getattr(source, name, None)


class StreamToolCounter:
    """Count observed tool calls, rather than their SSE argument fragments."""

    def __init__(self) -> None:
        self.identities: dict[tuple, object] = {}
        self.calls: set[object] = set()

    def update(self, choices: list) -> int:
        for position, choice in enumerate(choices):
            if not isinstance(choice, dict):
                continue
            choice_index = choice.get("index", position)
            if not self._index(choice_index):
                choice_index = position
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            for call in delta.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                keys = []
                if self._index(call.get("index")):
                    keys.append((choice_index, "index", call["index"]))
                if isinstance(call.get("id"), str) and call["id"]:
                    keys.append((choice_index, "id", call["id"]))
                if not keys:
                    # An unidentifiable continuation cannot establish a new call.
                    continue
                known = {self.identities[key] for key in keys if key in self.identities}
                token = next(iter(known)) if known else object()
                if len(known) > 1:
                    # A later frame can link an earlier ID-only frame to an
                    # index-only one. Merge aliases without counting it twice.
                    for key, value in self.identities.items():
                        if value in known:
                            self.identities[key] = token
                    self.calls.difference_update(known)
                self.calls.add(token)
                for key in keys:
                    self.identities[key] = token
        return len(self.calls)

    @staticmethod
    def _index(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class UsageSnapshot:
    """Merge cumulative snapshots by field presence, within ONE upstream call.

    Missing/None is unknown, zero is reported. Never sum frames or take their
    maximum. Derive Gemini billed output only after merging raw metadata.
    """

    def __init__(self, kind: str = "gemini"):
        self.kind = kind
        self.raw: dict[str, int] = {}
        self.reported: set[str] = set()
        self.usage_present = False
        self.invalid = False
        self.tool_use_prompt_tokens: int | None = None

    def _store(self, target: str, value: Any) -> None:
        self.reported.add(target)
        try:
            parsed = int(value)
            if (
                isinstance(value, bool)
                or parsed < 0
                or (isinstance(value, float) and parsed != value)
            ):
                raise ValueError("invalid token count")
        except (TypeError, ValueError, OverflowError):
            self.invalid = True
            return
        self.raw[target] = parsed

    def _put(self, source: Any, fields: dict[str, str]) -> None:
        for source_name, target in fields.items():
            value = _field(source, source_name)
            if value is not None:
                self._store(target, value)

    def merge(self, source: Any) -> None:
        if source is None:
            return
        self.usage_present = True
        if self.kind == "gemini":
            self._put(
                source,
                {
                    "prompt_token_count": "in",
                    "candidates_token_count": "candidate",
                    "thoughts_token_count": "thoughts",
                    "total_token_count": "total",
                    "cached_content_token_count": "cached",
                },
            )
            extra = _field(source, "tool_use_prompt_token_count")
            if type(extra) is int and extra >= 0:
                self.tool_use_prompt_tokens = extra
        else:
            # Precedence is based on presence, so an explicit zero cannot fall
            # through to a different provider alias.
            for target, names in {
                "in": ("prompt_tokens", "input_tokens", "in"),
                "out": ("completion_tokens", "output_tokens", "out"),
                "total": ("total_tokens",),
                "cached": (
                    "prompt_cache_hit_tokens",
                    "cache_read_input_tokens",
                    "cached",
                ),
            }.items():
                for name in names:
                    value = _field(source, name)
                    if value is not None:
                        self._store(target, value)
                        break
            details = _field(source, "prompt_tokens_details")
            self._put(details, {"cached_tokens": "cached"})
            self._put(
                _field(source, "completion_tokens_details"),
                {"reasoning_tokens": "thoughts"},
            )

    @property
    def values(self) -> dict[str, int]:
        raw = self.raw
        tin = raw.get("in", 0)
        if self.kind == "gemini":
            # This max reconciles components of the SAME merged snapshot; it
            # does not retain historical high-water marks from earlier frames.
            total_out = raw["total"] - tin if {"in", "total"}.issubset(raw) else 0
            tout = max(raw.get("candidate", 0) + raw.get("thoughts", 0), total_out, 0)
        else:
            # OpenAI completion_tokens already includes reasoning tokens.
            tout = raw.get("out", 0)
        return {
            "in": tin,
            "out": tout,
            "cached": raw.get("cached", 0),
            "thoughts": raw.get("thoughts", 0),
        }

    @property
    def complete(self) -> bool:
        output = (
            ("candidate" in self.raw or "total" in self.raw)
            if self.kind == "gemini"
            else "out" in self.raw
        )
        return "in" in self.raw and output and not self.invalid

    def openai(self) -> dict:
        v = self.values
        result = {
            "prompt_tokens": v["in"],
            "completion_tokens": v["out"],
            "total_tokens": v["in"] + v["out"],
        }
        if self.kind == "gemini":
            result.update(thoughts_token_count=v["thoughts"], cached_tokens=v["cached"])
        else:
            # Sparse compat frames must not invent confirmed zero input/output.
            if "in" not in self.raw:
                result.pop("prompt_tokens")
            if "out" not in self.raw:
                result.pop("completion_tokens")
            if "total" in self.raw:
                result["total_tokens"] = self.raw["total"]
            elif not {"in", "out"}.issubset(self.raw):
                result.pop("total_tokens")
            if "cached" in self.raw:
                result["prompt_tokens_details"] = {"cached_tokens": v["cached"]}
            if "thoughts" in self.raw:
                result["completion_tokens_details"] = {
                    "reasoning_tokens": v["thoughts"]
                }
        return result


class RequestObservation:
    """One ledger record per accepted client request, even on disconnect."""

    def __init__(
        self,
        ledger: Any,
        model: str,
        stream: bool,
        summary: dict,
        session_source: str | None = None,
        session_key: str | None = None,
    ):
        self.orchestration = {}
        self.ledger, self.model, self.stream = ledger, model, stream
        self.request_id = uuid.uuid4().hex
        self.started = time.monotonic()
        self.provider = "gemini"
        self.snapshot = UsageSnapshot()
        self.scope = "single_upstream"
        self.done = False
        self.tools = 0
        self.summary = summary
        self.session_source = session_source or summary.get("session_source")
        self.session_ref = (
            "s1." + PROCESS_EPOCH + "." + _digest(["stats-session", session_key])
            if session_key
            else None
        )
        self.signature_cache: dict[str, int] = {}
        self.bridge_usage: dict[str, dict[str, int]] | None = None
        self.bridge_calls = 0
        self.bridge_complete = True
        self.bridge_reported: set[str] = set()
        self.bridge_fields: set[str] = set()
        self.bridge_invalid = False
        self.bridge_usage_present = False
        self.bridge_tool_prompt_tokens: dict[str, int] = {}
        self.start_summary(summary)

    def start_summary(self, summary: dict) -> None:
        """Attach diagnostics once request preparation and admission succeed."""
        self.summary = summary
        if summary:
            log.info(
                "request_shape %s",
                json.dumps(
                    {"request_id": self.request_id, "stream": self.stream, **summary},
                    ensure_ascii=False,
                ),
            )

    def observe_signatures(self) -> None:
        if not self.done and not self.signature_cache:
            self.signature_cache = dict.fromkeys(SIGNATURE_EVENTS, 0)

    def signature_event(self, event: str, count: int = 1) -> None:
        if not self.done and event in SIGNATURE_EVENTS and count > 0:
            self.observe_signatures()
            self.signature_cache[event] = self.signature_cache.get(event, 0) + count

    def begin_bridge(self) -> None:
        if self.bridge_usage is not None:
            return
        self.bridge_complete = self.scope == "single_upstream"
        self.scope = "bridge_aggregate"
        self.bridge_usage = {}
        self.record_bridge_call(self.model, self.snapshot)

    def record_bridge_call(self, model: str, snapshot: UsageSnapshot) -> None:
        if self.bridge_usage is None or self.done:
            return
        self.bridge_calls += 1
        self.bridge_complete &= snapshot.complete
        self.bridge_reported.update(snapshot.reported)
        self.bridge_fields.update(snapshot.raw)
        self.bridge_invalid |= snapshot.invalid
        self.bridge_usage_present |= snapshot.usage_present
        counts = self.bridge_usage.setdefault(
            model, dict.fromkeys(("in", "out", "cached", "thoughts"), 0)
        )
        for key, value in snapshot.values.items():
            counts[key] += value
        if snapshot.tool_use_prompt_tokens is not None:
            self.bridge_tool_prompt_tokens[model] = (
                self.bridge_tool_prompt_tokens.get(model, 0)
                + snapshot.tool_use_prompt_tokens
            )

    def note_retry(self) -> None:
        if self.bridge_usage is not None:
            self.bridge_complete = False
        elif self.scope == "single_upstream":
            self.scope = "retried_final_only"

    def proxy_usage(self) -> dict:
        if self.bridge_usage is None:
            return {"complete": False, "scope": self.scope}
        return {
            "complete": self.bridge_complete,
            "scope": self.scope,
            "calls": self.bridge_calls,
            "by_model": self.bridge_usage,
        }

    def finish(
        self, ok: bool, error: str = "", *, status_code: int | None = None
    ) -> None:
        if self.done:
            return
        self.done = True
        v = self.snapshot.values
        metadata = {
            **self.orchestration,
            "schema_version": 1,
            "epoch": PROCESS_EPOCH,
            "request_id": self.request_id,
            "stream": self.stream,
            "usage_present": self.snapshot.usage_present,
            "cache_reported": "cached" in self.snapshot.reported,
            "usage_fields": sorted(self.snapshot.raw),
            "usage_invalid": self.snapshot.invalid,
            "usage_complete": self.snapshot.complete
            and self.scope == "single_upstream"
            and ok,
            "usage_scope": self.scope,
        }
        if self.session_source:
            metadata["session_source"] = self.session_source
        if status_code is not None:
            metadata["status_code"] = status_code
        if self.session_ref:
            metadata["session_ref"] = self.session_ref
        if self.signature_cache:
            metadata["signature_cache"] = dict(self.signature_cache)
        tool_prompt_tokens = self.snapshot.tool_use_prompt_tokens
        if self.bridge_usage is not None:
            v = {
                key: sum(counts[key] for counts in self.bridge_usage.values())
                for key in v
            }
            metadata.update(
                usage_present=self.bridge_usage_present,
                cache_reported="cached" in self.bridge_reported,
                usage_fields=sorted(self.bridge_fields),
                usage_invalid=self.bridge_invalid,
                usage_complete=self.bridge_complete and ok,
                usage_calls=self.bridge_calls,
                usage_by_model=self.bridge_usage,
            )
            tool_prompt_tokens = None
            if self.bridge_tool_prompt_tokens:
                tool_prompt_tokens = sum(self.bridge_tool_prompt_tokens.values())
                metadata["usage_extra_by_model"] = {
                    model: {"tool_use_prompt_token_count": count}
                    for model, count in self.bridge_tool_prompt_tokens.items()
                }
        if tool_prompt_tokens is not None:
            metadata["usage_extra"] = {
                "tool_use_prompt_token_count": tool_prompt_tokens
            }
        self.ledger.record(
            self.model,
            v["in"],
            v["out"],
            int((time.monotonic() - self.started) * 1000),
            ok=ok,
            error=error,
            tools=self.tools,
            provider=self.provider,
            thoughts=v["thoughts"],
            cached=v["cached"],
            observation=metadata,
        )
        if self.summary:
            log.info(
                "request_usage %s",
                json.dumps({**metadata, "epoch": PROCESS_EPOCH, "ok": ok, **v}),
            )
