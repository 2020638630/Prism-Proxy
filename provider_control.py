"""Local routing switches and upstream failover policy."""

from collections import deque
import errno
import json
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from local_settings import write_json_atomic


class ProviderStateError(Exception):
    pass


class ProviderSwitches:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()

    def disabled(self) -> set[str]:
        try:
            names = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return set()
        except (OSError, ValueError) as exc:
            raise ProviderStateError from exc
        if not isinstance(names, list) or any(not isinstance(n, str) for n in names):
            raise ProviderStateError
        return set(names)

    def set_enabled(self, name: str, enabled: bool) -> None:
        with self.lock:
            disabled = self.disabled()
            if enabled:
                disabled.discard(name)
            else:
                disabled.add(name)
            write_json_atomic(self.path, sorted(disabled))


MAX_FALLBACK_SWITCHES = 2
FALLBACK_STATUSES = frozenset({429, 502, 503, 504})
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_MODEL_REF = re.compile(r"[A-Za-z0-9_.:@+-]+(?:/[A-Za-z0-9_.:@+-]+)*")


def _configured_items(value, pattern):
    if not isinstance(value, list):
        return []
    return list(
        dict.fromkeys(
            item
            for item in value[:32]
            if isinstance(item, str) and len(item) <= 256 and pattern.fullmatch(item)
        )
    )


def is_vertex_provider(name, config):
    if name == "vertex-maas":
        return True
    try:
        host = urlsplit(config.get("base_url") or "").hostname or ""
    except ValueError:
        return False
    return host == "aiplatform.googleapis.com" or host.endswith(
        "-aiplatform.googleapis.com"
    )


def backup_key_names(config):
    primary = (config.get("api_key_env") or "").strip()
    return [
        name
        for name in _configured_items(config.get("api_key_envs"), _ENV_NAME)
        if name != primary
    ]


def configured_backup_key_count(config):
    count = len(backup_key_names(config))
    if config.get("api_key_env") or config.get("api_key"):
        return count
    return max(0, count - 1)


def fallback_models(config):
    return [
        model
        for model in _configured_items(config.get("fallback_models"), _MODEL_REF)
        if not any(part in {".", ".."} for part in model.split("/"))
    ]


def _key_configs(config, read_primary, read_env):
    names = backup_key_names(config)
    if not names:
        yield config
        return
    keys = dict.fromkeys(
        value
        for value in (read_primary(config), *(read_env(name) for name in names))
        if value
    )
    if not keys:
        yield config
    for value in keys:
        yield {**config, "api_key_env": "", "api_key": value}


def chat_attempts(initial, resolve, read_primary, read_env):
    """Try ordered keys first, then direct models before transitive candidates."""
    provider, model, config = initial
    seen_models = {(provider, model)}
    candidates = deque(fallback_models(config))
    for attempt in _key_configs(config, read_primary, read_env):
        yield provider, model, attempt

    scanned = 0
    while candidates and scanned < 64:
        candidate = candidates.popleft()
        scanned += 1
        routed = resolve(candidate)
        if routed is None:
            continue
        provider, model, config = routed
        target = (provider, model)
        if target in seen_models:
            continue
        seen_models.add(target)
        candidates.extend(fallback_models(config))
        for attempt in _key_configs(config, read_primary, read_env):
            yield provider, model, attempt


class UpstreamStreamError(Exception):
    def __init__(self, status):
        self.status = status


def upstream_status(error):
    if isinstance(error, httpx.HTTPStatusError):
        return getattr(error.response, "status_code", None)
    if isinstance(error, UpstreamStreamError):
        return error.status
    return None


def fallback_reason(error):
    status = upstream_status(error)
    if status in FALLBACK_STATUSES:
        return f"http_{status}"
    if isinstance(error, (httpx.ConnectTimeout, httpx.ReadTimeout)):
        return "timeout"
    if isinstance(error, (httpx.NetworkError, ConnectionResetError)):
        cause = error
        for _ in range(5):
            if (
                isinstance(cause, ConnectionResetError)
                or getattr(cause, "errno", None) == errno.ECONNRESET
                or getattr(cause, "winerror", None) == 10054
            ):
                return "connection_reset"
            cause = cause.__cause__
            if cause is None:
                break
        message = str(error).lower()
        if "connection reset" in message or "[winerror 10054]" in message:
            return "connection_reset"
    return None
