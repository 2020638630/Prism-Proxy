"""Shared provider eligibility and model capabilities for HTTP and inference."""

import os

from fastapi.responses import JSONResponse

import openai_compat as compat
from gateway_http import error_response
from local_settings import editable_key_name
from provider_control import backup_key_names, is_vertex_provider as _vertex_provider


def flag(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def vertex_provider_disabled(name: str, config: dict) -> bool:
    return not flag("VERTEX_ENABLED", False) and _vertex_provider(name, config)


def vertex_disabled_error() -> JSONResponse:
    return error_response(
        "Vertex AI 已停用。请从 /v1/models 选择其他模型，AI Studio 模型使用 aistudio/ 前缀。",
        404,
        "provider_disabled",
    )


def fallback_route(model, providers):
    if model.split("/", 1)[0] == "aistudio":
        return None
    routed = compat.resolve(model, providers)
    if routed is None:
        return None
    provider, upstream, cfg = routed
    if (
        provider == "aistudio"
        or upstream not in (cfg.get("models") or ())
        or cfg.get("image_generation") is True
    ):
        return None
    return routed


def gemini_reasoning_levels(model: str) -> tuple[str, ...]:
    return ("low", "high") if model.startswith(("gemini-3", "gemini-4")) else ()


def provider_availability(name: str, cfg: dict) -> dict:
    key_env = cfg.get("api_key_env")
    managed = editable_key_name(key_env)
    has_primary = bool(compat._env_value(key_env)) if managed else False
    primary_available = bool(compat._api_key(cfg))
    supports_backups = name != "aistudio" and cfg.get("image_generation") is not True
    has_backup = supports_backups and any(
        compat._env_value(variable) for variable in backup_key_names(cfg)
    )
    requires_key = cfg.get("custom") is not True and bool(
        key_env or cfg.get("api_key") or (supports_backups and backup_key_names(cfg))
    )
    return {
        "configured": bool((cfg.get("base_url") or "").strip())
        and (primary_available or has_backup or not requires_key),
        "api_key_env": managed,
        "key_configured": has_primary,
        "key_required": requires_key,
    }
