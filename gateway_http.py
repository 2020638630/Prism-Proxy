"""Shared HTTP contracts. Route modules never import the gateway entry point."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import Request
from fastapi.responses import JSONResponse
from proxy_access import GatewaySettings, ProxyAccessMiddleware, authorized

if TYPE_CHECKING:
    from agent_sessions import AgentSessionStore
    from provider_control import ProviderSwitches
    from usage import Usage


@dataclass(frozen=True, slots=True)
class GatewayServices:
    settings: GatewaySettings
    sessions: AgentSessionStore
    usage: Usage
    switches: ProviderSwitches
    web_root: Path
    models: list[str]
    image_input: Callable[[str], bool]
    configured_chat_model: Callable[[str], bool]
    can_clear_gateway_key: Callable[[Request], bool]


def services(request: Request) -> GatewayServices:
    """Resolve once per request. Settings and stores remain live shared objects."""
    if not hasattr(request.state, "prism_services"):
        request.state.prism_services = request.app.state.services()
    return request.state.prism_services


def error_response(
    message: str, status: int = 500, etype: str = "proxy_error"
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": etype, "code": status}},
    )


def can_manage_providers(request: Request) -> bool:
    host = request.headers.get("host", "")
    if (
        not request.client
        or request.client.host not in ("127.0.0.1", "::1")
        or not re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?", host)
    ):
        return False
    origin = request.headers.get("origin")
    if origin is None:
        return request.method == "GET"
    return origin == f"{request.url.scheme}://{host}"


def management_rejection(request: Request) -> JSONResponse | None:
    if not can_manage_providers(request):
        response = error_response("网关管理仅限本机同源访问", 403, "permission_error")
    elif not authorized(request.headers, services(request).settings.current_key()):
        response = ProxyAccessMiddleware.error(401, "需要有效的网关 Bearer 凭据。")
    else:
        return None
    response.headers["Cache-Control"] = "no-store"
    return response


class RequestTooLarge(ValueError):
    pass


async def local_json(request: Request, limit: int = 8192):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise RequestTooLarge
        raw.extend(chunk)
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError
    return payload
