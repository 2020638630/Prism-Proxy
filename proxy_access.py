"""Browser and bearer access rules for the OpenAI-facing routes."""

from collections import OrderedDict
from hmac import compare_digest
import logging
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
import re

from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette._utils import get_route_path

LOOPBACK_PEERS = frozenset(("127.0.0.1", "::1"))
LOOPBACK_HOSTS = LOOPBACK_PEERS | {"localhost"}
log = logging.getLogger("proxy-access")
_LOG_ORIGIN = re.compile(
    r"[a-z][a-z0-9+.-]*://(?:[a-z0-9_.:-]+|\[[0-9a-f:.]+\](?::[0-9]+)?)?",
    re.I | re.ASCII,
)


def normalize_origin(value: str) -> str:
    if value == "null":
        return value
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("CORS_ORIGINS 需要合法的 HTTP(S) 来源") from None
    if (
        parts.scheme not in ("http", "https")
        or not host
        or parts.path not in ("", "/")
        or not re.fullmatch(
            r"(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:.]+\])(?::[0-9]+)?", parts.netloc
        )
        or re.search(r"[\s?#]", value)
        or port == 0
    ):
        raise ValueError("CORS_ORIGINS 需要合法的 HTTP(S) 来源")
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if parts.scheme == "https" else 80):
        authority += f":{port}"
    return f"{parts.scheme}://{authority}"


def configured_origins(value: str, key: str) -> list[str]:
    origins = [item.strip() for item in value.split(",") if item.strip()]
    if "*" in origins:
        if not key or origins != ["*"]:
            raise ValueError("CORS_ORIGINS=* 只能单独配置，且必须设置 PROXY_API_KEY")
        return origins
    return list(dict.fromkeys(normalize_origin(origin) for origin in origins))


def validate_bind(host: str, key: str) -> None:
    if host.lower() not in LOOPBACK_HOSTS and not key:
        raise ValueError("非本机监听必须先设置 PROXY_API_KEY")


def _is_model_api(scope) -> bool:
    path = get_route_path(scope) if scope["type"] == "http" else ""
    return path == "/v1" or path.startswith("/v1/")


def _is_preflight(scope, headers: Headers) -> bool:
    return scope["method"] == "OPTIONS" and "access-control-request-method" in headers


class RejectedOriginLog:
    """Share a bounded, per-origin cooldown across access and CORS checks."""

    def __init__(self, capacity: int = 256):
        self.capacity = capacity
        self.recent: OrderedDict[str, float] = OrderedDict()
        self.lock = Lock()

    def warn(self, origin: str, *, preflight: bool) -> None:
        label = "".join(char for char in origin[:200] if char.isprintable()).lower()
        if label != "null" and not _LOG_ORIGIN.fullmatch(label):
            label = "<无效来源>"
        with self.lock:
            now = monotonic()
            while self.recent and next(iter(self.recent.values())) <= now - 60:
                self.recent.popitem(last=False)
            # Do not evict a live entry: rotating origins must not defeat the cooldown.
            if label in self.recent or len(self.recent) >= self.capacity:
                return
            self.recent[label] = now
        log.warning(
            "Origin 未获允许（%s）origin=%r。如信任该来源，请检查 CORS_ORIGINS。",
            "OPTIONS 预检" if preflight else "普通请求",
            label,
        )


class ObservedCORSMiddleware(CORSMiddleware):
    def __init__(self, app, *, rejected_origins: RejectedOriginLog, **kwargs):
        super().__init__(app, **kwargs)
        self.rejected_origins = rejected_origins

    async def __call__(self, scope, receive, send):
        if _is_model_api(scope):
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            if (
                origin is not None
                and _is_preflight(scope, headers)
                and not self.is_allowed_origin(origin)
            ):
                self.rejected_origins.warn(origin, preflight=True)
        await super().__call__(scope, receive, send)


class ProxyAccessMiddleware:
    def __init__(
        self, app, *, key: str, origins: list[str], rejected_origins: RejectedOriginLog
    ):
        self.app = app
        self.key = key.encode("utf-8")
        self.origins = frozenset(origins)
        self.rejected_origins = rejected_origins

    async def __call__(self, scope, receive, send):
        if _is_model_api(scope):
            rejection = self.rejection(scope)
            if rejection is not None:
                await rejection(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def rejection(self, scope):
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        host = headers.get("host", "")
        peer = scope.get("client")
        if not self.key and (
            not peer
            or peer[0] not in LOOPBACK_PEERS
            or (
                host
                and not re.fullmatch(
                    r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?", host, re.I
                )
            )
        ):
            return self.error(
                403, "模型接口仅允许本机地址，远程访问需要配置 PROXY_API_KEY。"
            )
        if origin is not None:
            same_origin = bool(host) and origin == f"{scope['scheme']}://{host}"
            if not (
                same_origin
                or origin in self.origins
                or ("*" in self.origins and origin != "null")
            ):
                self.rejected_origins.warn(
                    origin, preflight=_is_preflight(scope, headers)
                )
                return self.error(403, "浏览器来源未获允许，请检查 CORS_ORIGINS。")
        if self.key:
            scheme, _, token = headers.get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not compare_digest(
                token.encode("latin-1"), self.key
            ):
                return self.error(401, "需要有效的 Bearer 凭据。")
        return None

    @staticmethod
    def error(status: int, message: str):
        return JSONResponse(
            status_code=status,
            content={
                "error": {
                    "message": message,
                    "type": (
                        "authentication_error" if status == 401 else "permission_error"
                    ),
                    "code": status,
                }
            },
            headers={"WWW-Authenticate": "Bearer"} if status == 401 else None,
        )
