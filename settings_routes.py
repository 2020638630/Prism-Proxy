"""Local provider, credential, MCP and budget management routes."""

from __future__ import annotations

import json
import re
from unicodedata import category

import anyio
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictBool
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

import app_paths
import openai_compat as compat
import pi_runtime
from gateway_http import (
    can_manage_providers,
    error_response,
    local_json,
    management_rejection,
    services,
)
from gateway_models import (
    fallback_route,
    flag,
    gemini_reasoning_levels,
    provider_availability,
    vertex_disabled_error,
    vertex_provider_disabled,
)
from local_settings import (
    BudgetSettings,
    ModelListSettings,
    ModelPriceSettings,
    editable_key_name,
    write_gateway_setting,
    write_provider_key,
)
from provider_control import configured_backup_key_count, fallback_models
from usage import model_price_settings

router = APIRouter()


class ProviderSwitchRequest(BaseModel):
    enabled: StrictBool


def _safe_custom_url(cfg):
    try:
        return bool(compat.custom_base_url(cfg.get("base_url") or ""))
    except (ValueError, TypeError):
        return False


@router.get("/local/provider-settings")
def provider_settings(request: Request):
    if not can_manage_providers(request):
        return error_response("模型管理仅限本机访问", 403)
    disabled = services(request).switches.disabled()
    providers = (
        {
            name: cfg
            for name, cfg in compat.load_providers().items()
            if not vertex_provider_disabled(name, cfg)
        }
        if compat
        else {}
    )
    vertex_enabled = flag("VERTEX_ENABLED", False)
    return JSONResponse(
        {
            "providers": [
                {
                    "name": name,
                    "models": [f"{name}/{m}" for m in cfg.get("models") or []],
                    **(
                        {
                            "custom": True,
                            "display_name": cfg.get("display_name", name),
                            "base_url": (
                                cfg.get("base_url") if _safe_custom_url(cfg) else ""
                            ),
                        }
                        if cfg.get("custom") is True
                        else {}
                    ),
                    "upstream_models": cfg.get("models") or [],
                    **provider_availability(name, cfg),
                    "enabled": name not in disabled,
                    "kind": "image" if cfg.get("image_generation") is True else "chat",
                    **(
                        {
                            "backup_key_count": configured_backup_key_count(cfg),
                            "fallback_models": [
                                model
                                for model in fallback_models(cfg)
                                if fallback_route(model, providers) is not None
                            ],
                        }
                        if name != "aistudio"
                        and cfg.get("image_generation") is not True
                        else {}
                    ),
                }
                for name, cfg in providers.items()
            ],
            "native_models": services(request).models if vertex_enabled else [],
            "vertex_enabled": vertex_enabled,
            "reasoning_efforts": {
                **{
                    model: levels
                    for model in (services(request).models if vertex_enabled else ())
                    if (levels := gemini_reasoning_levels(model))
                },
                **{
                    f"{name}/{model}": levels
                    for name, cfg in providers.items()
                    for model in cfg.get("models") or []
                    if (
                        levels := (
                            gemini_reasoning_levels(model)
                            if name == "aistudio"
                            else compat.reasoning_levels(name, model)
                        )
                    )
                },
            },
        },
        headers={"Cache-Control": "no-store"},
    )


@router.put("/local/provider-settings/{name}")
def set_provider_enabled(name: str, req: ProviderSwitchRequest, request: Request):
    if rejected := management_rejection(request):
        return rejected
    cfg = compat.load_providers().get(name) if compat else None
    if cfg and vertex_provider_disabled(name, cfg):
        return vertex_disabled_error()
    if not cfg or not (cfg.get("base_url") or "").strip():
        return error_response("通道不存在或尚未配置", 404)
    try:
        services(request).switches.set_enabled(name, req.enabled)
    except OSError:
        return error_response("通道开关保存失败", 503)
    return {"name": name, "enabled": req.enabled}


@router.put("/local/provider-settings/{name}/models")
def set_provider_models(name: str, req: ModelListSettings, request: Request):
    if rejected := management_rejection(request):
        return rejected
    if not compat:
        return error_response("兼容通道不可用", 503)
    cfg = compat.load_providers().get(name)
    if cfg and vertex_provider_disabled(name, cfg):
        return vertex_disabled_error()
    try:
        compat.set_provider_models(name, req.models)
    except KeyError:
        return error_response("通道不存在", 404)
    except (OSError, ValueError):
        return error_response("模型列表保存失败，请检查 providers.json", 503)
    return {"name": name}


def _custom_change(name, payload=None, *, create=False, clear_key=False):
    try:
        cleaned = compat.change_custom_provider(
            name, payload, create=create, clear_key=clear_key
        )
    except compat.CustomConflict as exc:
        return error_response(
            str(exc) or "通道标识已占用或属于内置通道。", 409, "invalid_request_error"
        )
    except KeyError:
        return error_response("通道不存在。", 404, "invalid_request_error")
    except ValueError:
        return error_response("通道标识或地址无效。", 400, "invalid_request_error")
    except OSError:
        return error_response("无法保存通道配置。", 503)
    return {"ok": True, "key_cleanup_pending": not cleaned}


async def _custom_payload(request: Request, *, create: bool):
    try:
        payload = await local_json(request, 65536)
        fields = {
            "display_name",
            "base_url",
            "models",
            "api_key",
            "key_action",
            "confirm_reuse_key_for_new_url",
        }
        if create:
            fields.add("name")
        if set(payload) - fields:
            raise ValueError
        name = payload.get("name")
        if create and not isinstance(name, str):
            raise ValueError
        label, base = payload.get("display_name"), payload.get("base_url")
        key = payload.get("api_key")
        action = payload.get("key_action", "keep")
        confirm = payload.get("confirm_reuse_key_for_new_url", False)
        if (
            not isinstance(label, str)
            or not label.strip()
            or len(label) > 80
            or any(not char.isprintable() for char in label)
            or not isinstance(base, str)
            or type(confirm) is not bool
            or action not in ("keep", "reuse", "clear")
            or (
                key is not None
                and (
                    not isinstance(key, str)
                    or not re.fullmatch(r"[!-~]{1,4096}", key)
                    or action != "keep"
                    or confirm
                )
            )
            or (action == "clear" and confirm)
        ):
            raise ValueError
        payload["display_name"] = label.strip()
        if confirm:
            payload["key_action"] = "reuse"
        if "models" in payload:
            payload["models"] = ModelListSettings(models=payload["models"]).models
        return payload
    except (ValueError, RecursionError, ClientDisconnect):
        return None


@router.post("/local/provider-settings/custom")
@router.put("/local/provider-settings/custom/{name}")
async def save_custom_provider(request: Request, name: str | None = None):
    if rejected := management_rejection(request):
        return rejected
    create = name is None
    payload = await _custom_payload(request, create=create)
    if payload is None:
        return error_response("自定义通道配置无效。", 400, "invalid_request_error")
    if create:
        name = payload.pop("name")
    # Also exclude the actual accepted socket port for ASGI dev deployments.
    server = request.scope.get("server")
    try:
        base = compat.custom_base_url(payload["base_url"])
        url = httpx.URL(base)
        if (
            server
            and url.host in {"127.0.0.1", "::1", "localhost"}
            and (url.port or (443 if url.scheme == "https" else 80)) == server[1]
        ):
            raise ValueError
    except ValueError:
        return error_response(
            "通道地址无效或指向当前 Prism。", 400, "invalid_request_error"
        )
    return await run_in_threadpool(lambda: _custom_change(name, payload, create=create))


@router.delete("/local/provider-settings/custom/{name}")
def remove_custom_provider(request: Request, name: str, clear_key: bool = False):
    if rejected := management_rejection(request):
        return rejected
    return _custom_change(name, clear_key=clear_key)


@router.post("/local/provider-settings/{name}/fetch-models")
async def discover_provider_models(name: str, request: Request):
    if rejected := management_rejection(request):
        return rejected
    cfg = compat.load_providers().get(name) if compat else None
    if not cfg or not cfg.get("base_url"):
        return error_response("通道不存在或没有上游地址。", 404)
    if cfg.get("image_generation") or vertex_provider_disabled(name, cfg):
        return error_response("该通道不支持模型发现。", 400, "invalid_request_error")
    server = request.scope.get("server")
    try:
        with anyio.fail_after(6):
            models = await anyio.to_thread.run_sync(
                compat.fetch_models,
                {**cfg, "_listener_port": server[1] if server else None},
                abandon_on_cancel=True,
            )
    except TimeoutError:
        return error_response("拉取模型超时。", 504, "upstream_error")
    except (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL, RecursionError):
        return error_response(
            "无法读取上游模型列表，请检查地址、上游 Key 与 /models 支持。",
            502,
            "upstream_error",
        )
    return JSONResponse({"models": models}, headers={"Cache-Control": "no-store"})


def _gateway_settings_summary(request):
    return {
        "default_model": services(request).settings.default_model,
        "proxy_key_configured": bool(services(request).settings.key),
        "auth_required": bool(services(request).settings.key),
        "can_clear_proxy_key": services(request).can_clear_gateway_key(request),
        "configuration_precedence": "dotenv_over_process_environment",
    }


@router.get("/local/gateway-settings")
def read_gateway_settings(request: Request):
    if rejected := management_rejection(request):
        return rejected
    with services(request).settings.lock:
        return JSONResponse(
            _gateway_settings_summary(request), headers={"Cache-Control": "no-store"}
        )


def _mcp_response(data):
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.get("/local/mcp-servers")
def local_mcp_servers(request: Request):
    if rejected := management_rejection(request):
        return rejected
    import mcp_client

    try:
        return _mcp_response(mcp_client.registry_status())
    except (OSError, ValueError, TypeError):
        return error_response("MCP 配置无法读取，请检查本机 JSON 文件。", 409)


@router.put("/local/mcp-servers/{name}")
@router.delete("/local/mcp-servers/{name}")
async def local_mcp_save(name: str, request: Request):
    if rejected := management_rejection(request):
        return rejected
    import mcp_client

    try:
        body = await local_json(request, 64 * 1024) if request.method == "PUT" else None
        await run_in_threadpool(mcp_client.save_server, name, body)
    except KeyError:
        return error_response("MCP 服务不存在。", 404)
    except PermissionError:
        return error_response("MCP 注册表为只读，或文件系统拒绝写入。", 403)
    except (ValueError, TypeError):
        return error_response(
            "MCP 配置无效，请检查名称、本机程序路径、参数、目录和风险类型。", 400
        )
    except OSError:
        return error_response("MCP 配置无法保存，请检查本机程序及目录。", 409)
    return _mcp_response({"ok": True})


@router.post("/local/mcp-servers/{name}/{action}")
async def local_mcp_action(name: str, action: str, request: Request):
    if rejected := management_rejection(request):
        return rejected
    import mcp_client

    try:
        if action == "details":
            return _mcp_response(
                await run_in_threadpool(mcp_client.server_details, name)
            )
        if action not in {"probe-preview", "probe"}:
            return error_response("MCP 操作不存在。", 404)
        body = await local_json(request)
        selection = body.get("workspace_path")
        workspace = (
            await run_in_threadpool(pi_runtime.workspace_root, selection)
            if isinstance(selection, str)
            else None
        )
        if workspace is None:
            return error_response(
                "请选择有效的本机工作区。", 400, "invalid_request_error"
            )
        if action == "probe-preview":
            return _mcp_response(
                await run_in_threadpool(mcp_client.probe_preview, name, workspace)
            )
        revision = body.get("revision")
        if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision):
            return error_response(
                "请先确认即将启动的 MCP 命令。", 400, "invalid_request_error"
            )
        return _mcp_response(
            {"tools": await mcp_client.probe(name, workspace, revision)}
        )
    except KeyError:
        return error_response("MCP 服务不存在。", 404)
    except (
        OSError,
        ValueError,
        TypeError,
        TimeoutError,
        anyio.BrokenResourceError,
        anyio.ClosedResourceError,
    ):
        return error_response(
            "MCP 无法完成操作，请检查配置和工作区，重新确认后再试。", 409
        )


def _update_gateway_setting(request: Request, name: str, value: str):
    with services(request).settings.lock:
        if rejected := management_rejection(request):
            return rejected
        if (
            name == "PROXY_API_KEY"
            and not value
            and not services(request).can_clear_gateway_key(request)
        ):
            return error_response(
                "当前监听方式或跨域设置要求保留网关 Key。", 409, "invalid_request_error"
            )
        if name == "DEFAULT_MODEL" and not services(request).configured_chat_model(
            value
        ):
            return error_response(
                "请选择已配置且启用的聊天模型。", 400, "invalid_request_error"
            )
        try:
            write_gateway_setting(app_paths.env_file(), name, value)
        except (OSError, ValueError):
            return error_response("无法保存网关配置，请检查本地数据目录权限。", 503)
        if name == "PROXY_API_KEY":
            services(request).settings.key = value
        else:
            services(request).settings.default_model = value
        return JSONResponse(
            _gateway_settings_summary(request), headers={"Cache-Control": "no-store"}
        )


@router.put("/local/gateway-settings/default-model")
async def update_default_model(request: Request):
    if rejected := management_rejection(request):
        return rejected
    try:
        payload = await local_json(request)
        value = payload.get("default_model")
        if (
            set(payload) != {"default_model"}
            or not isinstance(value, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,199}", value)
        ):
            raise ValueError
    except (ValueError, RecursionError, ClientDisconnect):
        return error_response("默认模型格式无效。", 400, "invalid_request_error")
    return await run_in_threadpool(
        _update_gateway_setting, request, "DEFAULT_MODEL", value
    )


@router.put("/local/gateway-settings/proxy-key")
async def rotate_gateway_key(request: Request):
    if rejected := management_rejection(request):
        return rejected
    try:
        payload = await local_json(request)
        value = payload.get("api_key")
        if (
            set(payload) != {"api_key"}
            or not isinstance(value, str)
            or not re.fullmatch(r"[!-~]{1,4096}", value)
        ):
            raise ValueError
    except (ValueError, RecursionError, ClientDisconnect):
        return error_response(
            "网关 Key 仅接受不含空格的 ASCII 可打印字符。", 400, "invalid_request_error"
        )
    return await run_in_threadpool(
        _update_gateway_setting, request, "PROXY_API_KEY", value
    )


@router.delete("/local/gateway-settings/proxy-key")
def clear_gateway_key(request: Request):
    return _update_gateway_setting(request, "PROXY_API_KEY", "")


def _change_provider_key(name: str, value: str | None):
    cfg = compat.load_providers().get(name) if compat else None
    if not cfg:
        return error_response("通道不存在", 404)
    if vertex_provider_disabled(name, cfg):
        return vertex_disabled_error()
    if cfg.get("custom") is True:
        return error_response(
            "请在编辑通道时指定上游地址与新的密钥设置。", 409, "invalid_request_error"
        )
    variable = editable_key_name(cfg.get("api_key_env"))
    if variable is None:
        return error_response(
            "该通道没有可从控制台管理的密钥变量。", 400, "invalid_request_error"
        )
    try:
        write_provider_key(app_paths.env_file(), variable, value)
    except (OSError, ValueError):
        return error_response("无法保存密钥配置，请检查本地数据目录权限。", 503)
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


@router.put("/local/provider-settings/{name}/key")
async def put_provider_key(name: str, request: Request):
    if (rejection := management_rejection(request)) is not None:
        return rejection
    raw = bytearray()
    try:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 8192:
                return error_response(
                    "密钥请求超过 8 KiB。", 413, "invalid_request_error"
                )
            raw.extend(chunk)
        payload = json.loads(raw)
        value = (
            payload.get("api_key")
            if isinstance(payload, dict) and len(payload) == 1
            else None
        )
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 4096
            or any(category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in value)
        ):
            raise ValueError
    except (ValueError, RecursionError, ClientDisconnect):
        return error_response(
            "请输入有效密钥，且不得包含换行或控制字符。", 400, "invalid_request_error"
        )
    return await run_in_threadpool(_change_provider_key, name, value.strip())


@router.delete("/local/provider-settings/{name}/key")
def delete_provider_key(name: str, request: Request):
    if (rejection := management_rejection(request)) is not None:
        return rejection
    return _change_provider_key(name, None)


@router.get("/local/budget-settings")
def budget_settings(request: Request):
    if not can_manage_providers(request):
        return error_response("限额配置仅限本机访问", 403)
    return JSONResponse(
        services(request).usage.budget_settings(), headers={"Cache-Control": "no-store"}
    )


@router.put("/local/budget-settings")
def set_budget_settings(req: BudgetSettings, request: Request):
    if rejected := management_rejection(request):
        return rejected
    try:
        services(request).usage.save_budget(req)
    except OSError:
        return error_response("限额保存失败", 503)
    return services(request).usage.budget_settings()


@router.get("/local/model-prices")
def get_model_prices(request: Request):
    if not can_manage_providers(request):
        return error_response("价格配置仅限本机访问", 403)
    data = model_price_settings()
    data["used_models"] = list(services(request).usage.snapshot()["by_model"])
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.put("/local/model-prices")
def set_model_price(req: ModelPriceSettings, request: Request):
    if rejected := management_rejection(request):
        return rejected
    if req.model.endswith(":free"):
        return error_response("免费模型固定按零费用记账", 400, "invalid_request_error")
    try:
        services(request).usage.save_model_price(req)
    except ValueError:
        return error_response("价格保存失败，请检查币种和价格文件", 400)
    except OSError:
        return error_response("价格文件不可写", 503)
    return {"model": req.model}
