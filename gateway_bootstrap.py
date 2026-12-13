"""Process initialization and construction of the local ASGI application."""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import time
from collections.abc import Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import APIRouter, FastAPI
from fastapi.staticfiles import StaticFiles

import app_paths
from local_settings import load_local_environment
from proxy_access import (
    GatewaySettings,
    ObservedCORSMiddleware,
    ProxyAccessMiddleware,
    RejectedOriginLog,
    configured_origins,
)
from provider_control import ProviderSwitches

if TYPE_CHECKING:
    from gateway_http import GatewayServices
    from usage import Usage


def prepare_environment() -> None:
    """Must precede imports that capture configured data paths."""
    load_local_environment()
    app_paths.ensure_user_files()


def _num_env(key: str, default: float) -> float:
    try:
        return float(os.getenv(key, str(default)) or default)
    except ValueError:
        return default


def configure_logging(log_dir: str) -> str:
    """返回日志文件路径；失败时退化为仅控制台。"""
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)-12s %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.addHandler(console)

    # 测试或临时调试可以只打控制台，避免污染生产日志（conftest 会设 0）
    if (os.getenv("LOG_TO_FILE") or "1").strip().lower() in ("0", "false", "no", "off"):
        return ""

    path = os.path.join(log_dir, "proxy.log")
    try:
        os.makedirs(log_dir, exist_ok=True)
        max_mb = max(0.2, _num_env("LOG_MAX_MB", 5))
        backups = max(1, int(_num_env("LOG_BACKUPS", 5)))
        fh = logging.handlers.RotatingFileHandler(
            path,
            maxBytes=int(max_mb * 1024 * 1024),
            backupCount=backups,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except Exception as exc:  # 磁盘只读之类，不能因为日志挂了导致服务起不来
        logging.getLogger("prism").warning("文件日志初始化失败: %s", exc)
        return ""
    return path


def _omit_search_query(record: logging.LogRecord) -> bool:
    args = record.args
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
        path = args[2].partition("?")[0]
        if path == "/v1/agent/sessions/search":
            record.args = (*args[:2], path, *args[3:])
    return True


@dataclass(frozen=True, slots=True)
class Runtime:
    usage: Usage
    settings: GatewaySettings
    switches: ProviderSwitches
    started_at: float
    host: str
    port: int
    origins: str
    log_file: str


def initialize_runtime(log_dir: str) -> Runtime:
    """Process-wide resources; building another router must not reset these."""
    from usage import Usage

    # 日志固定 UTF-8 输出，避免 Windows 下重定向到文件时按 GBK 写坏中文
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass

    log_file = configure_logging(log_dir)
    logging.getLogger("uvicorn.access").addFilter(_omit_search_query)
    usage = Usage(budget_file=app_paths.budget_settings_file())
    started_at = time.time()
    usage.touch_alive(force=True)
    return Runtime(
        usage=usage,
        started_at=started_at,
        log_file=log_file,
        host=os.getenv("PROXY_HOST", "127.0.0.1"),
        port=int(os.getenv("PROXY_PORT", "4000") or 4000),
        origins=os.getenv("CORS_ORIGINS", ""),
        switches=ProviderSwitches(app_paths.provider_switches_file()),
        settings=GatewaySettings(
            os.getenv("PROXY_API_KEY", "").strip(),
            os.getenv("DEFAULT_MODEL") or "aistudio/gemini-3.8-flash",
        ),
    )


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    import pi_runtime

    try:
        yield
    finally:
        await pi_runtime.shutdown_mcp()


def install_access_policy(
    app: FastAPI, key: str | GatewaySettings, origins_value: str
) -> None:
    origins = configured_origins(
        origins_value, key.current_key() if isinstance(key, GatewaySettings) else key
    )
    rejected_origins = RejectedOriginLog()
    app.add_middleware(
        ProxyAccessMiddleware,
        key=key,
        origins=origins,
        rejected_origins=rejected_origins,
    )
    if origins:
        # Outermost so allowed preflights bypass bearer auth and errors keep CORS headers.
        app.add_middleware(
            ObservedCORSMiddleware,
            rejected_origins=rejected_origins,
            allow_origins=origins,
            allow_methods=["GET", "POST"],
            allow_headers=["*"],
        )


def build_application(
    services: Callable[[], GatewayServices],
    origins: str,
    routers: Iterable[APIRouter],
    handlers: dict,
) -> FastAPI:
    resources = services()
    app = FastAPI(
        title="Prism", version="1.0.0", lifespan=_lifespan, exception_handlers=handlers
    )
    app.state.services = services
    assets = resources.web_root / "dist" / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="console-assets")
    install_access_policy(app, resources.settings, origins)
    for router in routers:
        app.include_router(router)
    return app
