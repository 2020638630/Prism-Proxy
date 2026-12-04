"""Private session identities and budget-day admission membership.

Membership is guarded by Usage's budget lock, never by a second lock. It is
process-local and must not be reconstructed from diagnostic or usage records.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass

_IDENTITY_KEY = secrets.token_bytes(32)


@dataclass(frozen=True)
class SessionIdentity:
    key: str | None
    source: str
    identity_version: int = 1


def resolve_session(
    body: dict,
    model_scope: str,
    session_id: str | None = None,
    principal: str = "local",
) -> SessionIdentity:
    """Resolve a correlation identity; this does not authenticate the caller.

    principal is supplied by trusted deployment/authentication code, not by an
    arbitrary request header. The current local gateway has one shared scope.
    """
    if session_id is not None:
        if not 1 <= len(session_id) <= 256 or any(
            ord(c) < 33 or ord(c) > 126 for c in session_id
        ):
            raise ValueError("X-Session-ID 需为 1～256 个可见 ASCII 字符，不能含空格")
        source = "explicit"
        identity = [principal, source, session_id]
    else:
        first_user = next(
            (
                m
                for m in body.get("messages") or []
                if (m.get("role") or "").lower() == "user"
            ),
            None,
        )
        content = first_user.get("content") if first_user else None
        if (
            content is None
            or content == []
            or (isinstance(content, str) and not content.strip())
        ):
            return SessionIdentity(None, "request_only")
        source = "inferred"
        identity = [principal, source, model_scope, content]
    raw = json.dumps(
        [1, identity], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    key = hmac.new(_IDENTITY_KEY, raw.encode("utf-8", "replace"), hashlib.sha256)
    return SessionIdentity("v1:" + key.hexdigest(), source)


class SessionCapacityExceeded(RuntimeError):
    pass


class SessionAdmissions:
    """Accepted identities for one budget day. Caller must hold the budget lock."""

    def __init__(self, capacity: int = 1024) -> None:
        self.capacity = max(1, capacity)
        self._accepted: set[str] = set()

    def __len__(self) -> int:
        return len(self._accepted)

    def contains(self, identity: SessionIdentity) -> bool:
        return identity.key is not None and identity.key in self._accepted

    def accept(self, identity: SessionIdentity) -> None:
        if identity.key is None or self.contains(identity):
            return
        if len(self._accepted) >= self.capacity:
            raise SessionCapacityExceeded(
                "当前预算日的会话容量已满，暂时无法接纳新会话"
            )
        self._accepted.add(identity.key)

    def clear(self) -> None:
        self._accepted.clear()
