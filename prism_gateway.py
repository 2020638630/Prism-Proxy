# -*- coding: utf-8 -*-
"""
prism_gateway.py
======================
Prism 的 OpenAI 兼容网关和本地控制台。
统一接入多个模型通道，提供对话、用量统计、生图和工作区 Agent。

启动:  python prism_gateway.py      (默认 http://127.0.0.1:4000)
文档:  http://127.0.0.1:4000/docs
"""

from __future__ import annotations

import base64
from difflib import get_close_matches
import itertools
import json
import logging
import os
import random
import re
import socket
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import app_paths
import gateway_bootstrap
from gateway_bootstrap import (
    install_access_policy as _install_access_policy,
    _omit_search_query,
)

gateway_bootstrap.prepare_environment()

import anyio
import httpx
from fastapi import APIRouter, FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from google import genai
from google.genai import types
from pydantic import BaseModel, ConfigDict

import agent_routes
import agent_tools
import anthropic_inbound
import console_routes
import openai_compat as compat
import pi_orchestrator as orchestration
import pi_runtime
import settings_routes
from agent_routes import _browse_workspace_directory
from agent_sessions import SESSIONS
from gateway_http import GatewayServices, error_response, local_json, RequestTooLarge
from gateway_models import (
    flag,
    vertex_disabled_error,
    vertex_provider_disabled,
    fallback_route,
    gemini_reasoning_levels,
    provider_availability,
)
from local_settings import load_local_environment
from proxy_access import anthropic_error, validate_bind
from provider_control import (
    MAX_FALLBACK_SWITCHES,
    ProviderStateError,
    ProviderSwitches,
    UpstreamStreamError,
    chat_attempts,
    fallback_reason,
    is_vertex_provider as _vertex_provider,
    upstream_status,
)
from sanitizer import Sanitizer, StreamRestorer
from session_admission import SessionCapacityExceeded, resolve_session
from tool_recovery import (
    Advice,
    MAX_ADVICE_BODY_BYTES,
    advise,
    apply_chat_recovery_hint,
    next_tool_suppression,
    parse_advice_request,
)
from usage import BudgetExceeded, Usage
from usage_stats import FallbackLedger
from usage_observation import (
    RequestObservation,
    StreamToolCounter,
    UsageSnapshot,
    request_summary,
)

try:  # anthropic 是可选依赖：没装也不影响 Gemini 链路
    import claude_adapter
except Exception:  # pragma: no cover
    claude_adapter = None  # type: ignore[assignment]

log = logging.getLogger("prism")
LOG_DIR = str(app_paths.logs_dir())


def setup_logging() -> str:
    return gateway_bootstrap.configure_logging(LOG_DIR)


_runtime = gateway_bootstrap.initialize_runtime(LOG_DIR)
LOG_FILE = _runtime.log_file
USAGE = _runtime.usage
GATEWAY_SETTINGS = _runtime.settings
PROVIDER_SWITCHES = _runtime.switches
START_TS = _runtime.started_at
HOST = _runtime.host
PORT = _runtime.port
_CORS_ORIGINS = _runtime.origins
WEB_ROOT = app_paths.app_dir() / "web"
DEFAULT_BRIDGE_SEARCH_MODEL = "gemini-3.5-flash-lite"
MAAS_SOURCE_MODEL = "deepseek-v4.1-flash-maas-no-read-image"

# 可选 Google Cloud 通道的模型目录。可用性取决于项目、凭据和区域。
MODELS = [
    "deepseek-v4.1-flash-maas",
    MAAS_SOURCE_MODEL,
    "gemini-4-carbon",
    "gemini-4-argon",
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-pro-preview",
    "gemini-3.1-flash-lite",
]

# 常见但当前项目不可用的名字 -> 自动改写到可用模型，避免客户端硬编码 404
MODEL_ALIASES = {
    MAAS_SOURCE_MODEL: "vertex-maas/deepseek-ai/deepseek-v4.1-flash-maas",
    "deepseek-v4.1-flash-maas": "vertex-maas/deepseek-ai/deepseek-v4.1-flash-maas",
    "deepseek-ai/deepseek-v4.1-flash-maas": "vertex-maas/deepseek-ai/deepseek-v4.1-flash-maas",
    "vertex-maas/deepseek-v4.1-flash-maas": "vertex-maas/deepseek-ai/deepseek-v4.1-flash-maas",
    "gemini-2.5-pro": "gemini-3.8-flash",
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
    "gemini-2.5-flash-lite": "gemini-3.5-flash-lite",
    "gemini-2.0-flash": "gemini-3.5-flash-lite",
    "gemini-2.0-flash-lite": "gemini-3.5-flash-lite",
    "gemini-2.0-flash-001": "gemini-3.5-flash-lite",
    "gemini-1.5-pro": "gemini-3.8-flash",
    "gemini-1.5-flash": "gemini-3.5-flash-lite",
    "gemini-pro": "gemini-3.8-flash",
    "gemini-pro-latest": "gemini-3.8-flash",
    "gemini-flash-latest": "gemini-3.5-flash-lite",
}

_MODEL_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9_.@-]*"
_VERTEX_PUBLISHER_MODEL = rf"publishers/{_MODEL_SEGMENT}/models/{_MODEL_SEGMENT}"
_VERTEX_RESOURCE = re.compile(
    rf"(?:{_VERTEX_PUBLISHER_MODEL}|projects/{_MODEL_SEGMENT}/locations/"
    rf"{_MODEL_SEGMENT}/(?:{_VERTEX_PUBLISHER_MODEL}|(?:models|endpoints)/{_MODEL_SEGMENT}))"
)
_CLAUDE_MODEL = re.compile(rf"claude-{_MODEL_SEGMENT}", re.I)
_AISTUDIO_MODEL = re.compile(rf"(?:(?:models|tunedModels)/)?{_MODEL_SEGMENT}")

# --------------------------------------------------------------------------
# thought_signature 缓存
# 3.8-flash / 4-argon 要求回传的 functionCall 必须带原始 thought_signature，
# 但 OpenAI 协议里没有这个字段，客户端回传历史时必然丢失。
# 这里在网关内按 tool_call_id 记住原始 part，回传时原样塞回去。
# 缓存落盘到 data/sig-cache.jsonl，容量由 SIG_CACHE_MAX 配置；缺失记录按下方逻辑降级。
# --------------------------------------------------------------------------
_SIG_CACHE: "OrderedDict[str, Any]" = OrderedDict()


def _sig_capacity() -> int:
    try:
        value = int(os.getenv("SIG_CACHE_MAX", "2000"))
        return value if value > 0 else 2000
    except ValueError:
        return 2000


_SIG_CACHE_MAX = _sig_capacity()
_SIG_LOCK = threading.RLock()
_SIG_FILE = str(app_paths.sig_cache_file())
_sig_writes = 0


def _dump_part(part: Any) -> Dict[str, Any]:
    """Part -> 可 JSON 化的 dict（bytes 签名转 base64）。"""
    data = part.model_dump(exclude_none=True)
    sig = data.pop("thought_signature", None)
    if isinstance(sig, (bytes, bytearray)):
        data["__sig_b64"] = base64.b64encode(sig).decode()
    return data


def _load_part(data: Dict[str, Any]) -> Any:
    sig = data.pop("__sig_b64", None)
    part = types.Part.model_validate(data)
    if sig:
        try:
            part.thought_signature = base64.b64decode(sig)
        except Exception:
            pass
    return part


def _load_sig_cache() -> None:
    """启动时把上次进程写下的签名读回来，避免重启后旧会话续聊 400。"""
    try:
        if not os.path.exists(_SIG_FILE):
            return
        with _SIG_LOCK:
            with open(_SIG_FILE, encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                        if isinstance(rec.get("evicted"), str):
                            _SIG_CACHE.pop(rec["evicted"], None)
                            continue
                        # 老记录没有 backend 字段，都是 Vertex 产出的
                        key = _sig_key(rec["id"], rec.get("backend") or "vertex")
                        _SIG_CACHE[key] = _load_part(rec["part"])
                        _SIG_CACHE.move_to_end(key)
                        while len(_SIG_CACHE) > _SIG_CACHE_MAX:
                            _SIG_CACHE.popitem(last=False)
                    except Exception:
                        continue
        log.info("已恢复 %d 条工具调用签名缓存", len(_SIG_CACHE))
    except Exception as exc:
        log.warning("恢复签名缓存失败: %s", exc)


def _sig_key(call_id: str, backend: str) -> str:
    """签名是分后端签发的：Vertex 的签名喂给 AI Studio 会被拒，必须分开存。"""
    return "%s:%s" % (backend or "vertex", call_id)


def _cached_part(
    call_id: str,
    backend: str,
    observation: Optional[RequestObservation] = None,
) -> Any:
    key = _sig_key(call_id, backend)
    with _SIG_LOCK:
        part = _SIG_CACHE.get(key)
        if part is not None:
            _SIG_CACHE.move_to_end(key)
    if observation is not None:
        observation.signature_event("lookups")
        observation.signature_event("hits" if part is not None else "misses")
    return part


def _remember_part(
    call_id: str,
    part: Any,
    backend: str = "vertex",
    observation: Optional[RequestObservation] = None,
) -> None:
    global _sig_writes
    if not call_id or part is None:
        return
    key = _sig_key(call_id, backend)
    with _SIG_LOCK:
        _SIG_CACHE[key] = part
        _SIG_CACHE.move_to_end(key)
        evicted_keys = []
        while len(_SIG_CACHE) > _SIG_CACHE_MAX:
            evicted_key, _ = _SIG_CACHE.popitem(last=False)
            evicted_keys.append(evicted_key)
        if observation is not None:
            observation.signature_event("evictions", len(evicted_keys))
        # 落盘：重启后 3.8-flash / 4-argon 的旧对话才还能续
        try:
            os.makedirs(os.path.dirname(os.path.abspath(_SIG_FILE)), exist_ok=True)
            with open(_SIG_FILE, "a", encoding="utf-8") as f:
                # 读取会刷新内存 LRU，因此仅凭磁盘追加顺序无法还原实际成员。
                # 先持久化实际逐出，再添加新 part；重放无需保存每次纯读取。
                records = [{"evicted": key} for key in evicted_keys]
                records.append(
                    {"id": call_id, "backend": backend, "part": _dump_part(part)}
                )
                f.write(
                    "".join(
                        json.dumps(record, ensure_ascii=False) + "\n"
                        for record in records
                    )
                )
            _sig_writes += 1
            if _sig_writes % 500 == 0:  # 定期截断，避免无限增长
                _compact_sig_file()
        except Exception as exc:
            log.warning("写入签名缓存失败: %s", exc)


def _compact_sig_file() -> None:
    with _SIG_LOCK:
        try:
            tmp = _SIG_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for key, part in _SIG_CACHE.items():
                    backend, call_id = key.split(":", 1)
                    f.write(
                        json.dumps(
                            {
                                "id": call_id,
                                "backend": backend,
                                "part": _dump_part(part),
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
            os.replace(tmp, _SIG_FILE)
        except Exception as exc:
            log.warning("压缩签名缓存失败: %s", exc)


_load_sig_cache()


catalog_router = APIRouter()
inference_router = APIRouter()

# --------------------------------------------------------------------------
# 客户端（全局单例）
# --------------------------------------------------------------------------
_client: Optional[genai.Client] = None
_client_sig: Optional[str] = None


def _auth_mode() -> Tuple[str, str, str, str]:
    """解析鉴权方式，返回 (mode, key, project, location)。

    mode = "service_account" 走标准 Vertex（项目配额，TPM 高）
         = "api_key"         走 Express（共享池，配额小、易 429）
    VERTEX_AUTH=auto 时：配置了服务账号就优先用它。
    """
    auth = (os.getenv("VERTEX_AUTH") or "auto").strip().lower()
    key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    project = (os.getenv("GOOGLE_CLOUD_PROJECT") or "").strip()
    location = (os.getenv("GOOGLE_CLOUD_LOCATION") or "").strip()
    sa_path = (os.getenv("VERTEX_SA_JSON") or "").strip()
    adc = (os.getenv("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()

    has_sa = bool(
        (sa_path and os.path.exists(sa_path)) or (adc and os.path.exists(adc))
    )
    if auth == "service_account":
        mode = "service_account"
    elif auth == "api_key":
        mode = "api_key"
    else:
        mode = "service_account" if (has_sa and project and location) else "api_key"
    return mode, key, project, location


_ai_client: Optional[genai.Client] = None
_ai_client_key: str = ""


def get_aistudio_client() -> genai.Client:
    """AI Studio（Gemini 官方接口）客户端：api_key 鉴权，不用服务账号。"""
    global _ai_client, _ai_client_key
    load_local_environment()
    key = (os.getenv("GOOGLE_AI_STUDIO_KEY") or "").strip()
    if not key:
        raise RuntimeError(
            "GOOGLE_AI_STUDIO_KEY 为空：请在 .env 填入 AI Studio 的 key（aistudio.google.com/apikey）"
        )
    if _ai_client is not None and _ai_client_key == key:
        return _ai_client
    _ai_client = genai.Client(api_key=key)
    _ai_client_key = key
    log.info("AI Studio client 已初始化")
    return _ai_client


def get_client() -> genai.Client:
    """惰性初始化：即使 .env 还没填 Key，服务也能起来并给出可读报错。"""
    global _client, _client_sig

    # 每次请求前重读 .env：填 Key / 换 Key 后都无需重启服务
    load_local_environment()
    mode, key, project, location = _auth_mode()

    if mode == "service_account":
        sa_path = (os.getenv("VERTEX_SA_JSON") or "").strip()
        if sa_path and os.path.exists(sa_path):
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = sa_path
        sig = "sa|%s|%s|%s" % (
            project,
            location,
            os.getenv("GOOGLE_APPLICATION_CREDENTIALS"),
        )
    else:
        sig = "key|%s|%s|%s" % (key, project, location)

    if _client is not None and _client_sig == sig:
        return _client

    if mode == "service_account":
        if not project or not location:
            raise RuntimeError(
                "服务账号模式需要 GOOGLE_CLOUD_PROJECT 与 GOOGLE_CLOUD_LOCATION"
            )
        if not os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
            raise RuntimeError(
                "服务账号模式需要 VERTEX_SA_JSON 指向密钥文件，"
                "或设置环境变量 GOOGLE_APPLICATION_CREDENTIALS"
            )
        kwargs: Dict[str, Any] = {
            "vertexai": True,
            "project": project,
            "location": location,
        }
    else:
        if not key:
            raise RuntimeError(
                "GEMINI_API_KEY 为空：请在本地 .env 或模型与服务中配置密钥。"
            )
        kwargs = {"vertexai": True, "api_key": key}
        if project and location:
            kwargs.update(project=project, location=location)

    # 出站代理：本机 Python 进程访问 Google 必须走代理（ZCode -> 本代理是 localhost，不受影响）
    proxy = (
        os.getenv("UPSTREAM_PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("https_proxy")
        or os.getenv("HTTP_PROXY")
        or os.getenv("http_proxy")
        or ""
    ).strip()
    if proxy:
        # 显式传给 httpx，避免依赖 trust_env 的解析细节
        kwargs["http_options"] = types.HttpOptions(
            client_args={"proxy": proxy, "trust_env": True},
            async_client_args={"proxy": proxy, "trust_env": True},
            timeout=int(os.getenv("VERTEX_TIMEOUT_MS", "600000")),
        )

    _client = genai.Client(**kwargs)
    _client_sig = sig
    log.info(
        "genai.Client 已初始化 (mode=%s, project=%s, proxy=%s)",
        mode,
        project or "express",
        proxy or "direct",
    )
    return _client


# --------------------------------------------------------------------------
# 数据模型
# --------------------------------------------------------------------------
class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")  # 忽略 stream_options 等多余字段

    model: Optional[str] = None
    messages: List[Dict[str, Any]] = []
    stream: bool = False
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_tokens: Optional[int] = None
    max_completion_tokens: Optional[int] = None
    stop: Optional[Any] = None
    response_format: Optional[Dict[str, Any]] = None


class ImageGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str
    prompt: str
    size: str = "1024x1024"
    n: int = 1
    steps: int = 30
    seed: int = -1
    response_format: str = "b64_json"


# --------------------------------------------------------------------------
# OpenAI <-> Gemini 消息转换
# --------------------------------------------------------------------------
MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 单张图上限，防客户端塞超大 base64
_IMAGE_EXTS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _read_local_image(path: str) -> Optional[types.Part]:
    """本地图片路径 -> inline_data。

    ZCode 这类客户端会把图片缓存到本地，只把路径塞进 image_url；
    而 Vertex 只认 gs:// 与 https://，所以必须由我们读成字节再传。
    """
    p = path
    if p.lower().startswith("file://"):
        p = p[7:]
        if len(p) > 2 and p[0] == "/" and p[2] == ":":  # /C:/xxx -> C:/xxx
            p = p[1:]

    ext = os.path.splitext(p)[1].lower()
    if ext not in _IMAGE_EXTS:
        log.warning("本地图片后缀不支持（%s），已跳过：%s", ext or "无后缀", p[:120])
        return None
    try:
        size = os.path.getsize(p)
    except OSError:
        log.warning("本地图片读不到，已跳过：%s", p[:120])
        return None
    if size > MAX_IMAGE_BYTES:
        log.warning(
            "本地图片 %.1f MB 超过上限 %d MB，已跳过：%s",
            size / 1048576,
            MAX_IMAGE_BYTES // 1048576,
            p[:120],
        )
        return None
    try:
        with open(p, "rb") as f:
            data = f.read()
    except OSError as exc:
        log.warning("读取本地图片失败（%s）：%s", exc, p[:120])
        return None
    log.debug("本地图片 %s -> inline_data（%d 字节）", os.path.basename(p), len(data))
    return types.Part(inline_data=types.Blob(mime_type=_IMAGE_EXTS[ext], data=data))


def _image_part(src: Any, mime_hint: Optional[str] = None) -> Optional[types.Part]:
    """图片块归一：data URL / 本地路径 / file:// / http(s) / {type:base64}。"""
    if isinstance(src, dict):
        if not mime_hint:
            mime_hint = src.get("media_type") or src.get("mime_type")
        if (src.get("type") or "").lower() == "base64" and src.get("data"):
            try:
                return types.Part(
                    inline_data=types.Blob(
                        mime_type=mime_hint or "image/png",
                        data=base64.b64decode(src["data"]),
                    )
                )
            except Exception:
                return None
        src = src.get("url") or ""
    url = str(src or "").strip()
    if not url:
        return None

    if url.startswith("data:") and ";base64," in url:
        head, b64 = url.split(";base64,", 1)
        try:
            return types.Part(
                inline_data=types.Blob(
                    mime_type=head[5:] or mime_hint or "image/png",
                    data=base64.b64decode(b64),
                )
            )
        except Exception:
            log.warning("base64 图片解码失败，已跳过")
            return None

    if url.startswith(("http://", "https://", "gs://")):
        return types.Part(
            file_data=types.FileData(file_uri=url, mime_type=mime_hint or "image/png")
        )

    # 其余当作本地路径（ZCode 的 image-cache 就是这种）
    return _read_local_image(url)


def _part_from_block(block: Dict[str, Any]) -> Optional[types.Part]:
    """OpenAI 内容块 -> google-genai Part（兼容多种图片块写法）"""
    btype = (block.get("type") or "").lower()

    if btype in ("text", "input_text"):
        text = block.get("text") or ""
        return types.Part(text=text) if text else None

    # image_url（OpenAI 经典）/ input_image（新版）/ image（部分客户端）
    if btype in ("image_url", "input_image", "image"):
        src = (
            block.get("image_url")
            or block.get("image")
            or block.get("source")
            or block.get("data")
        )
        hint = block.get("media_type") or block.get("mime_type")
        part = _image_part(src, hint)
        if part is None:
            log.warning("图片块无法解析，已跳过（type=%s）", btype)
        return part

    return None


def _content_parts(content: Any) -> List[types.Part]:
    if content is None:
        return []
    if isinstance(content, str):
        return [types.Part(text=content)] if content else []
    if isinstance(content, list):
        parts = []
        images = 0
        for block in content:
            if isinstance(block, str):
                if block:
                    parts.append(types.Part(text=block))
            elif isinstance(block, dict):
                p = _part_from_block(block)
                if p is not None:
                    parts.append(p)
                    if getattr(p, "inline_data", None) or getattr(p, "file_data", None):
                        images += 1
        if images:
            log.info("本条消息含 %d 个图片块，已转换为上游输入", images)
        return parts
    return [types.Part(text=str(content))]


def _as_text(content: Any) -> str:
    """把 tool 结果/多模态 content 压平成纯文本"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for block in content:
            if isinstance(block, str):
                chunks.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                chunks.append(block["text"])
        return "\n".join(chunks)
    return str(content)


_last_missed_key: str = ""


def _log_missing_sig(missed: List[str]) -> None:
    """记录"哪些历史调用丢了签名"，同一批只告警一次（否则每轮都刷同样的告警）。"""
    global _last_missed_key
    key = "|".join(sorted(missed))
    detail = "、".join(missed[:8]) + ("…" if len(missed) > 8 else "")
    if key == _last_missed_key:
        log.debug("历史调用缺签名（同上一批，%d 个）：%s", len(missed), detail)
        return
    _last_missed_key = key
    log.warning(
        "%d 个历史工具调用缺 thought_signature，已降级为文本：%s"
        "（若重建裸 functionCall，模型会把调用写成文本，客户端就无法执行）",
        len(missed),
        detail,
    )


def build_contents(
    messages: List[Dict[str, Any]],
    backend: str = "vertex",
    require_sig: bool = False,
    observation: Optional[RequestObservation] = None,
) -> Tuple[Optional[types.Content], List[types.Content]]:
    """返回 (system_instruction, contents)，含 tool_calls / tool 结果的双向映射

    require_sig=True 时（Gemini 3/4 系），历史工具调用若查不到 thought_signature，
    不再重建裸 functionCall —— 那样会让模型"降级"，把工具调用写成文本
    （`call:default_api:Bash{...}`），客户端收不到 tool_calls，整轮就卡死。
    改为把该调用和它的结果都降级成纯文本，保住本轮的调用能力。
    """
    system_chunks: List[str] = []
    if observation is not None:
        observation.observe_signatures()
    contents: List[types.Content] = []
    call_id_to_name: Dict[str, str] = {}
    degraded_ids: set = set()

    # 一轮工具调用可能包含多个并行调用（例如一次读 5 个文件）。
    # Gemini 要求这些结果【必须在同一个 turn 里，且数量与调用数一一对应】，
    # 拆成多个 user turn 会报 "number of function response parts is equal to ..."。
    call_order: List[Tuple[str, str]] = []  # 本轮调用的 (id, name)，保持模型发起顺序
    call_results: Dict[str, str] = {}
    open_turn = False

    def flush_tool_turn() -> None:
        nonlocal call_order, call_results, open_turn
        if not open_turn:
            return
        out_parts: List[types.Part] = []
        for cid, cname in call_order:
            text = call_results.pop(cid, None)
            if text is None:
                log.warning("工具 %s 缺少执行结果，已补占位以对齐调用数", cname)
                text = "(客户端未返回该工具的执行结果)"
            out_parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        name=cname, response={"result": text}
                    )
                )
            )
        if out_parts:
            contents.append(types.Content(role="user", parts=out_parts))
        call_order, call_results, open_turn = [], {}, False

    for msg in messages or []:
        role = (msg.get("role") or "user").lower()
        parts = _content_parts(msg.get("content"))

        # 部分客户端（Claude 风格）把 system 塞进 content 数组
        if role in ("system", "developer"):
            system_chunks.extend(p.text for p in parts if getattr(p, "text", None))
            continue

        # 遇到非工具消息说明上一轮工具结果已经齐了，整体落盘
        if role != "tool":
            flush_tool_turn()

        # 工具执行结果：OpenAI 的 role=tool -> Gemini 的 functionResponse
        if role == "tool":
            tcid = str(msg.get("tool_call_id") or "")
            text = _as_text(msg.get("content"))
            if tcid in degraded_ids:
                # 调用已降级成文本，结果也必须降级，否则会出现"无对应调用的 functionResponse"
                contents.append(
                    types.Content(
                        role="user",
                        parts=[types.Part(text="[此前的工具结果] " + text)],
                    )
                )
                continue
            if open_turn:
                if tcid in dict(call_order):
                    call_results[tcid] = text
                else:
                    log.warning(
                        "工具结果 tool_call_id=%r 不在本轮调用列表里，已丢弃", tcid
                    )
            else:
                # 没有对应的调用轮（异常情况），单独成一轮
                name = call_id_to_name.get(tcid) or "tool_result"
                contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                function_response=types.FunctionResponse(
                                    name=name, response={"result": text}
                                )
                            )
                        ],
                    )
                )
            continue

        # 助手发起工具调用：OpenAI 的 tool_calls -> Gemini 的 functionCall
        tool_calls = msg.get("tool_calls") or []
        if role == "assistant" and tool_calls:
            call_parts: List[types.Part] = list(parts)
            missed_sig = 0
            missed_list: List[str] = []
            for tc in tool_calls:
                fn = tc.get("function") or {}
                fname = fn.get("name")
                if not fname:
                    continue
                try:
                    fargs = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    fargs = {"_raw": fn.get("arguments")}
                if not isinstance(fargs, dict):
                    fargs = {"value": fargs}
                cached = _cached_part(str(tc.get("id") or ""), backend, observation)
                if cached is not None:
                    # 用当初下发的原始 part，把 thought_signature 一并还原
                    call_parts.append(cached)
                elif require_sig:
                    # 缺签名：降级成纯文本，避免模型跟着降级（见函数 docstring）
                    missed_sig += 1
                    if observation is not None:
                        observation.signature_event("degraded_calls")
                    cid0 = str(tc.get("id") or "")
                    if cid0:
                        degraded_ids.add(cid0)
                    missed_list.append("%s(%s)" % ((cid0 or "无id")[:14], fname))
                    call_parts.append(
                        types.Part(
                            text="[此前的工具调用] %s(%s)"
                            % (fname, json.dumps(fargs, ensure_ascii=False)[:500])
                        )
                    )
                else:
                    call_parts.append(
                        types.Part(
                            function_call=types.FunctionCall(name=fname, args=fargs)
                        )
                    )
                if tc.get("id"):
                    call_id_to_name[str(tc["id"])] = fname
            if missed_sig:
                _log_missing_sig(missed_list)
            if call_parts:
                contents.append(types.Content(role="model", parts=call_parts))
                call_order = []
                for idx, tc in enumerate(tool_calls):
                    cname = (tc.get("function") or {}).get("name")
                    if not cname:
                        continue
                    cid = str(tc.get("id") or "") or ("_noid_%d" % idx)
                    if cid in degraded_ids:
                        continue  # 已降级成文本，不能再期待 functionResponse
                    call_order.append((cid, cname))
                call_results = {}
                open_turn = bool(call_order)
            continue

        grole = "model" if role == "assistant" else "user"
        if not parts:
            continue

        # Gemini 要求 user/model 交替：连续的相同角色合并。
        # 但含 functionResponse 的 turn 绝不能并入正文，否则 Vertex 会报
        # "Requests ending with a model turn are not supported"（实测 3.8-flash/4-argon 必现）
        last = contents[-1] if contents else None
        mergeable = (
            last is not None
            and last.role == grole
            and not any(
                getattr(p, "function_response", None) for p in (last.parts or [])
            )
        )
        if mergeable:
            last.parts.extend(parts)  # type: ignore[union-attr]
        else:
            contents.append(types.Content(role=grole, parts=parts))

    flush_tool_turn()

    if contents and contents[0].role != "user":
        contents.insert(
            0, types.Content(role="user", parts=[types.Part(text="Continue.")])
        )

    system = None
    system_text = "\n\n".join(c for c in system_chunks if c.strip())
    if system_text:
        system = types.Content(parts=[types.Part(text=system_text)])
    return system, contents


# 这些 JSON Schema 关键字 Gemini 不接受，直接剔掉，否则会 400
_SCHEMA_DROP = {
    "$schema",
    "$id",
    "$comment",
    "additionalProperties",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "strict",
    "definitions",
    "$defs",
}


def _clean_schema(node: Any) -> Any:
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k in _SCHEMA_DROP:
                continue
            out[k] = _clean_schema(v)
        return out
    if isinstance(node, list):
        return [_clean_schema(v) for v in node]
    return node


_tools_dumped = False


def convert_tools(body: Dict[str, Any]) -> Tuple[Optional[List[types.Tool]], Any]:
    """OpenAI tools / tool_choice -> (Gemini Tool 列表, ToolConfig)"""
    global _tools_dumped
    raw_tools = body.get("tools") or []
    decls: List[types.FunctionDeclaration] = []
    for t in raw_tools:
        if not isinstance(t, dict) or t.get("type") not in (None, "function"):
            continue
        fn = t.get("function") or {}
        name = fn.get("name")
        if not name:
            continue
        params = fn.get("parameters") or {"type": "object", "properties": {}}
        decls.append(
            types.FunctionDeclaration(
                name=name,
                description=fn.get("description") or "",
                parameters_json_schema=_clean_schema(params),
            )
        )

    if not decls:
        return None, None

    # 第一次拿到工具清单时打印一次，便于排查"模型选错工具"
    if not _tools_dumped:
        _tools_dumped = True
        log.info("工具清单(%d): %s", len(decls), [d.name for d in decls])

    mode, allowed = "AUTO", None
    choice = body.get("tool_choice")
    if choice == "none":
        mode = "NONE"
    elif choice == "required":
        mode = "ANY"
    elif isinstance(choice, dict) and (choice.get("function") or {}).get("name"):
        mode = "ANY"
        allowed = [choice["function"]["name"]]

    tool_config = types.ToolConfig(
        function_calling_config=types.FunctionCallingConfig(
            mode=mode, allowed_function_names=allowed
        )
    )
    return [types.Tool(function_declarations=decls)], tool_config


_TEXT_CALL_RE = re.compile(
    r"(default_api:|call:\s*[A-Za-z_][\w.]*\s*\{|\b[A-Za-z_]+\(command[:=])"
)


def looks_like_text_toolcall(text: str) -> bool:
    """模型是否把工具调用"念"成了文本（客户端只会展示、不会执行）。"""
    return bool(text and _TEXT_CALL_RE.search(text[:2000]))


def extract_tool_calls(
    resp: Any,
    backend: str = "vertex",
    observation: Optional[RequestObservation] = None,
    remember: bool = True,
) -> List[Dict[str, Any]]:
    """从 Gemini 响应里抽出 functionCall，转成 OpenAI tool_calls 结构"""
    calls: List[Dict[str, Any]] = []
    try:
        parts = resp.candidates[0].content.parts or []
    except Exception:
        return calls

    for part in parts:
        fc = getattr(part, "function_call", None)
        if not fc or not getattr(fc, "name", None):
            continue
        args = getattr(fc, "args", None)
        call_id = "call_" + uuid.uuid4().hex[:24]
        if remember:
            _remember_part(call_id, part, backend, observation)
        calls.append(
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": fc.name,
                    "arguments": json.dumps(
                        args if args is not None else {}, ensure_ascii=False
                    ),
                },
            }
        )
    return calls


# 模型能力元数据：context_window / max_output_tokens
# 只收「核实过」的值（官方 /models 接口或公开规格），未核实的留空，避免给客户端错误信息
MODEL_META: Dict[str, Dict[str, int]] = {
    # Vertex Gemini（公开规格）
    # 实测：999999 会返回 "supported range is from 1 to 65537 (exclusive)"
    "gemini-3.8-flash": {"context_window": 1048576, "max_output_tokens": 65536},
    # AI Studio models.list reports these input limits. Gemini 4 has separate
    # long-output modes, so do not impose a static output cap on this family.
    "aistudio/gemini-4-carbon": {"context_window": 1048576},
    "aistudio/gemini-4-argon": {"context_window": 1048576},
    "aistudio/gemini-4-neon": {"context_window": 1048576},
    "aistudio/gemini-4-hydrogen": {"context_window": 1048576},
    "aistudio/gemini-3.8-flash": {
        "context_window": 1048576,
        "max_output_tokens": 65536,
    },
    "aistudio/gemini-3.5-flash-lite": {
        "context_window": 1048576,
        "max_output_tokens": 65536,
    },
    # 通用通道：数值来自各家 /models 接口
    "deepseek/deepseek-flash": {"context_window": 1048576, "max_output_tokens": 393216},
    "deepseek/deepseek-v4-pro": {
        "context_window": 1048576,
        "max_output_tokens": 393216,
    },
    "aistudio/gemini-flash-latest": {
        "context_window": 1048576,
        "max_output_tokens": 65536,
    },
    "aistudio/gemini-3.1-flash-lite": {
        "context_window": 1048576,
        "max_output_tokens": 65536,
    },
    "aistudio/gemini-3-flash-preview": {
        "context_window": 1048576,
        "max_output_tokens": 65536,
    },
    "aistudio/gemini-pro-latest": {
        "context_window": 1048576,
        "max_output_tokens": 65536,
    },
    "aistudio/gemini-3.1-pro-preview": {
        "context_window": 1048576,
        "max_output_tokens": 65536,
    },
    "glm/glm-4.5-air": {"context_window": 131072},
    "glm/glm-4.7": {"context_window": 204800},
    "glm/glm-5": {"context_window": 204800},
    "glm/glm-5-turbo": {"context_window": 204800},
    "groq/openai/gpt-oss-20b": {"context_window": 131072},
    "groq/allam-2-7b": {"context_window": 4096},
    "ollama/qwen2.5:7b": {"context_window": 32768},
    "ollama/qwen2.5:7b-fast": {"context_window": 32768},
    "ollama/qwen2.5vl:7b": {"context_window": 128000},
}


def clamp_output_tokens(value: Any, model: str) -> Any:
    """把客户端的 max_tokens 压到模型支持的上限内。

    客户端常按「上下文长度」填输出上限（例如给 3.8-flash 填 128000），
    而上游只接受 1~65536，会直接 400。这里按 MODEL_META 静默截断并记日志。
    """
    cap = (MODEL_META.get(model) or {}).get("max_output_tokens")
    try:
        n = int(value)
    except (TypeError, ValueError):
        return value
    if cap and n > cap:
        log.warning("max_tokens=%s 超过 %s 的输出上限 %s，已截断", n, model, cap)
        return cap
    return n


def _model_name(name: Optional[str]) -> str:
    default = GATEWAY_SETTINGS.default_model
    name = (name or default).strip()
    for prefix in ("google/", "models/", "vertex_ai/", "vertex/"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
    return name or default


def normalize_model(name: Optional[str]) -> str:
    name = _model_name(name)
    return MODEL_ALIASES.get(name, name)


def _known_vertex_model(model: str) -> bool:
    return (
        model in MODELS
        or model == normalize_model(None)
        or model in _extra_vertex_models()
        or (".." not in model and _VERTEX_RESOURCE.fullmatch(model) is not None)
    )


def _extra_vertex_models() -> set[str]:
    return {
        name.strip()
        for name in os.getenv("VERTEX_EXTRA_MODELS", "").split(",")
        if name.strip()
    }


def _unknown_model(raw_model: Optional[str], model: str) -> JSONResponse:
    known = set()
    if flag("VERTEX_ENABLED", False):
        known = set(MODELS) | MODEL_ALIASES.keys() | _extra_vertex_models()
    known.add(normalize_model(None))
    if compat:
        disabled = PROVIDER_SWITCHES.disabled()
        for provider, config in compat.load_providers().items():
            if (
                provider in disabled
                or vertex_provider_disabled(provider, config)
                or not (config.get("base_url") or "").strip()
                or config.get("image_generation") is True
            ):
                continue
            for name in config.get("models") or []:
                known.add(f"{provider}/{name}")
                if provider != "aistudio":
                    known.add(name)
    suggestions = get_close_matches(model, sorted(known), n=3)
    message = f"未知模型：{(raw_model or model).strip()[:160]}。"
    if suggestions:
        message += "你可能想用：" + "、".join(suggestions) + "。"
    return error_response(
        message + "可通过 GET /v1/models 查看已配置的模型。",
        404,
        "invalid_request_error",
    )


def _finish_reason(resp: Any) -> str:
    try:
        fr = resp.candidates[0].finish_reason
    except Exception:
        return "stop"
    fr_name = getattr(fr, "name", str(fr))
    return "length" if "MAX_TOKENS" in fr_name else "stop"


def _usage(resp: Any) -> Dict[str, int]:
    snapshot = UsageSnapshot()
    snapshot.merge(getattr(resp, "usage_metadata", None))
    return snapshot.openai()


# --------------------------------------------------------------------------
# 服务端内置工具桥接
# Gemini 不允许 google_search 与 functionDeclarations 混用（实测 400），
# 而 ZCode 把 Google:web_search / Google:python_interpreter 当普通函数发过来，
# 前端又没有实现 -> 只能由本代理代执行，再把结果回灌给模型。
# --------------------------------------------------------------------------
_SERVER_TOOL_ALIASES: Dict[str, set] = {
    "search": {
        "google:web_search",
        "google_web_search",
        "web_search",
        "google_search",
        "googlesearch",
        "search_web",
    },
    "code": {
        "google:python_interpreter",
        "google_python_interpreter",
        "python_interpreter",
        "code_execution",
        "google:code_execution",
    },
}


def server_tool_kind(name: str) -> Optional[str]:
    low = (name or "").strip().lower()
    if low in _SERVER_TOOL_ALIASES["search"]:
        return "search"
    # 代码执行默认不代执行：Gemini 的 code_execution 跑在沙箱里，
    # 能算出结果但不会把文件真正写到本机，代执行会让模型误以为文件已生成。
    if low in _SERVER_TOOL_ALIASES["code"] and flag("BRIDGE_CODE_EXEC", False):
        return "code"
    return None


def _first_arg_text(args: Any) -> str:
    if isinstance(args, dict):
        for key in ("query", "q", "search_query", "url", "prompt", "code", "input"):
            v = args.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
        for v in args.values():
            if isinstance(v, str) and v.strip():
                return v.strip()
        return json.dumps(args, ensure_ascii=False)
    if isinstance(args, str):
        return args
    return json.dumps(args, ensure_ascii=False)


def run_server_tool(
    client: Any,
    model: str,
    kind: str,
    args: Any,
    observation: Optional[RequestObservation] = None,
) -> str:
    """在网关内部代执行服务端工具（搜索 / 代码执行）。"""
    need = _first_arg_text(args)
    if kind == "search":
        tools = [types.Tool(google_search=types.GoogleSearch())]
        prompt = (
            "请联网检索以下需求，用简洁中文给出事实性结果。"
            "只给结论与数据，不要寒暄，不要描述你的检索过程：\n" + need
        )
        # 搜索固定用快模型：实测 gemini-4-argon 带 grounding 要 49~170 秒，会把客户端卡死
        use_model = (
            os.getenv("BRIDGE_SEARCH_MODEL") or DEFAULT_BRIDGE_SEARCH_MODEL
        ).strip()
        if not use_model or use_model == "gemini-2.5-flash":
            use_model = DEFAULT_BRIDGE_SEARCH_MODEL
    else:
        tools = [types.Tool(code_execution=types.ToolCodeExecution())]
        prompt = (
            "请用 Python 代码执行完成以下需求，并给出执行结果，不要只贴代码：\n" + need
        )
        use_model = model

    resp = _generate(
        client,
        use_model,
        prompt,
        types.GenerateContentConfig(tools=tools, max_output_tokens=4096),
        observation,
    )
    if observation is not None:
        snapshot = UsageSnapshot()
        snapshot.merge(getattr(resp, "usage_metadata", None))
        billing_model = use_model
        if observation.model.startswith("aistudio/"):
            billing_model = "aistudio/" + use_model
        observation.record_bridge_call(billing_model, snapshot)
    text = (resp.text or "").strip()
    log.info("服务端工具命中 %s（模型 %s）", kind, use_model)
    return text or "(工具没有返回内容)"


# --------------------------------------------------------------------------
# 链路预检：区分「值得重试」和「重试也没用」
# 没开代理 / 没联网 / DNS 挂了 —— 重试只会让用户多等，直接给人话。
# --------------------------------------------------------------------------
class UpstreamUnreachable(RuntimeError):
    """本地网络或代理不通，重试没有意义。"""


_NO_RETRY_MARKERS = (
    "connection refused",
    "actively refused",
    "winerror 10061",
    "getaddrinfo",
    "name or service not known",
    "temporary failure in name resolution",
    "no route to host",
    "network is unreachable",
)

_NET_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.RemoteProtocolError,
    httpx.PoolTimeout,
)


def _proxy_endpoint() -> Optional[Tuple[str, int]]:
    proxy = (
        os.getenv("UPSTREAM_PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("HTTP_PROXY")
        or ""
    ).strip()
    m = re.match(r"^(?:https?|socks5h?)://([^:/]+):(\d+)", proxy)
    return (m.group(1), int(m.group(2))) if m else None


def _tcp_ok(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


_pf_until = 0.0


def preflight_network(force: bool = False) -> None:
    """开跑前探一次链路。不通就抛 UpstreamUnreachable（带人话），不做重试。"""
    global _pf_until
    if (os.getenv("PREFLIGHT") or "1").strip().lower() in ("0", "false", "no", "off"):
        return
    now = time.time()
    if not force and now < _pf_until:
        return

    ep = _proxy_endpoint()
    if ep:
        if not _tcp_ok(*ep):
            raise UpstreamUnreachable(
                "Clash/VPN 的代理端口 %s:%d 连不上 —— 请先开启 Clash，"
                "或把 .env 里的 UPSTREAM_PROXY 改成实际端口"
                "（换节点/重开客户端后端口可能变）。这类错误重试没有意义，已直接返回"
                % ep
            )
    else:
        host = (
            "aiplatform.googleapis.com"
            if flag("VERTEX_ENABLED", False)
            else "generativelanguage.googleapis.com"
        )
        if not _tcp_ok(host, 443, 3.0):
            raise UpstreamUnreachable(
                f"本机连不上 Google（{host}:443）—— 可能没联网；"
                "若在国内，还需要在 .env 里配置 UPSTREAM_PROXY 指向 Clash"
                "（如 http://127.0.0.1:7897）"
            )
    _pf_until = now + 10


# --------------------------------------------------------------------------
# 上游重试：限流与网络抖动自动退避，配置类错误立刻失败
# --------------------------------------------------------------------------
def _retry_cfg() -> Tuple[int, float, float]:
    def _num(key: str, default: str) -> float:
        try:
            return float(os.getenv(key, default) or default)
        except ValueError:
            return float(default)

    return (
        max(1, int(_num("RETRY_MAX_ATTEMPTS", "3"))),
        _num("RETRY_BASE_DELAY", "8"),
        _num("RETRY_MAX_DELAY", "60"),
    )


def _retryable(exc: BaseException) -> bool:
    s = str(exc).lower()
    # 代理没开 / DNS 失败 / 网络不可达：重试只会让人多等三十秒
    if any(k in s for k in _NO_RETRY_MARKERS):
        return False
    if isinstance(exc, _NET_ERRORS):
        return True
    return any(
        k in s
        for k in ("429", "resource_exhausted", "503", "unavailable", "500", "internal")
    )


def _backoff(attempt: int, base: float, cap: float) -> float:
    delay = min(cap, base * (2**attempt))
    return delay + random.uniform(0, 1)


def _retry_wait(
    exc: Exception, model: str, attempt: int, base: float, cap: float
) -> float:
    if not model.rsplit("/", 1)[-1].lower().startswith("gemini-"):
        return _backoff(attempt, base, cap)
    status_code = (
        exc.response.status_code
        if isinstance(exc, httpx.HTTPStatusError)
        else getattr(exc, "code", None)
    )
    if status_code is None:
        message = str(exc)
        limited = (
            re.match(r"\s*429\b", message) or "RESOURCE_EXHAUSTED" in message.upper()
        )
    else:
        limited = str(status_code) == "429"
    if not limited:
        return _backoff(attempt, base, cap)
    # Add jitter to spread retries from concurrent clients.
    lower = min(50, 30 + 10 * attempt)
    return random.uniform(lower, lower + 10)


def _generate(
    client: Any,
    model: str,
    contents: Any,
    config: Any,
    observation: Optional[RequestObservation] = None,
) -> Any:
    """带退避重试的非流式调用。"""
    preflight_network()
    attempts, base, cap = _retry_cfg()
    for i in range(attempts):
        try:
            return client.models.generate_content(
                model=model, contents=contents, config=config
            )
        except Exception as exc:
            if not _retryable(exc) or i >= attempts - 1:
                raise
            if observation is not None:
                observation.note_retry()
            wait = _retry_wait(exc, model, i, base, cap)
            log.warning(
                "上游限流/故障，%.0f 秒后重试（%d/%d）: %s",
                wait,
                i + 1,
                attempts,
                type(exc).__name__,
            )
            time.sleep(wait)
    raise RuntimeError("unreachable")


def _open_stream(
    client: Any,
    model: str,
    contents: Any,
    config: Any,
    observation: Optional[RequestObservation] = None,
) -> Tuple[Any, Any]:
    """建立上游流并预取首帧：限流在这里重试，硬错误在响应头之前抛出。"""
    preflight_network()
    attempts, base, cap = _retry_cfg()
    for i in range(attempts):
        try:
            iterator = client.models.generate_content_stream(
                model=model, contents=contents, config=config
            )
            first = next(iterator, None)  # 触发首次请求，错误在这里暴露
            return iterator, first
        except Exception as exc:
            if not _retryable(exc) or i >= attempts - 1:
                raise
            if observation is not None:
                observation.note_retry()
            wait = _retry_wait(exc, model, i, base, cap)
            log.warning(
                "上游限流/故障，%.0f 秒后重试（%d/%d）: %s",
                wait,
                i + 1,
                attempts,
                type(exc).__name__,
            )
            time.sleep(wait)
    raise RuntimeError("unreachable")


def generate_with_bridge(
    client: Any,
    model: str,
    contents: List[types.Content],
    config: Optional[types.GenerateContentConfig],
    enabled: bool,
    max_rounds: int = 3,
    backend: str = "vertex",
    observation: Optional[RequestObservation] = None,
) -> Any:
    """带服务端工具自动代执行的生成；遇到前端工具则原样交回客户端。"""
    work = list(contents)
    resp: Any = None

    for round_no in range(max_rounds + 1):
        resp = _generate(client, model, work, config, observation)
        if observation is not None:
            observation.snapshot = UsageSnapshot()
            observation.snapshot.merge(getattr(resp, "usage_metadata", None))
            observation.record_bridge_call(observation.model, observation.snapshot)
        if not enabled:
            return resp

        # 桥接仅探测工具，原始 part 会直接回灌；只为下发客户端的调用保存签名。
        calls = extract_tool_calls(resp, backend, remember=False)
        if not calls:
            return resp

        bridge = [c for c in calls if server_tool_kind(c["function"]["name"])]
        if not bridge:
            return resp
        if len(bridge) != len(calls):
            log.warning("本轮混有服务端工具与前端工具调用，交回客户端处理")
            return resp
        if round_no >= max_rounds:
            log.warning("服务端工具桥接已达上限 %d 轮，直接返回", max_rounds)
            return resp

        try:
            model_parts = resp.candidates[0].content.parts
        except Exception:
            return resp

        if observation is not None:
            observation.begin_bridge()
        work.append(types.Content(role="model", parts=model_parts))
        resp_parts: List[types.Part] = []
        for c in calls:
            fn = c["function"]
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            kind = server_tool_kind(fn["name"]) or "search"
            text = run_server_tool(client, model, kind, args, observation)
            log.info("服务端代执行 %s -> %d 字符", fn["name"], len(text))
            resp_parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        name=fn["name"], response={"result": text}
                    )
                )
            )
        work.append(types.Content(role="user", parts=resp_parts))

    return resp


def _make_sanitizer() -> Sanitizer:
    """按 .env 开关构造本次请求专用的脱敏器（映射逐请求隔离）。"""
    if not flag("SANITIZE_ENABLED", True):
        return Sanitizer(secrets=False, pii=False, network=False, restore=False)
    return Sanitizer(
        secrets=flag("SANITIZE_SECRETS", True),
        pii=flag("SANITIZE_PII", True),
        network=flag("SANITIZE_NETWORK", False),
        restore=flag("SANITIZE_RESTORE", True),
    )


async def _provider_state_error(request: Request, exc: ProviderStateError):
    message = "无法读取通道开关配置，请检查 data/provider-switches.json。"
    if request.url.path.rstrip("/") == "/v1/messages":
        return anthropic_error(503, message)
    return error_response(message, 503)


async def _validation_error(request: Request, exc: RequestValidationError):
    if request.scope.get("endpoint") is agent_routes.pi_chat:
        return error_response(
            "Agent 请求格式无效，请检查消息、工作区和 MCP 服务选择。",
            422,
            "invalid_request_error",
        )
    if request.scope.get("endpoint") is images_generations:
        return error_response(
            "生图请求格式无效，请检查 model、prompt 和参数类型。",
            400,
            "invalid_request_error",
        )
    return await request_validation_exception_handler(request, exc)


def _budget_response(exc: BudgetExceeded) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={
            "error": {
                "message": "[额度] %s。明日 00:00 自动重置；"
                "可在看板的「模型与服务」中调整限额" % exc,
                "type": "rate_limit",
                "code": 429,
            }
        },
        headers={"Retry-After": str(getattr(exc, "retry_after", 60))},
    )


def _hide_sdk_credentials(text: str) -> str:
    _, vertex_key, _, _ = _auth_mode()
    for key in (_ai_client_key, vertex_key):
        if key:
            text = text.replace(key, "[密钥已省略]")
            if len(key) >= 6:
                text = text.replace(key[:6], "[密钥已省略]")
    return text


def _upstream_msg(exc: Exception, model: str) -> str:
    """把 SDK 异常翻译成对客户端有用的提示。"""
    if isinstance(exc, UpstreamUnreachable):
        return "[网络不可达] " + _hide_sdk_credentials(str(exc))
    s = str(exc)
    text = (
        type(exc).__name__ + "：AI Studio 上游请求失败。"
        if model.startswith("aistudio/")
        else _hide_sdk_credentials(f"{type(exc).__name__}: {s}")
    )
    if isinstance(exc, _NET_ERRORS) or any(k in s.lower() for k in _NO_RETRY_MARKERS):
        text += (
            " | 提示：本机到 Google 的连接不通或被打断（Clash/VPN 未开、节点失效、"
            "或本机无网络）。检查网络后重试；这类错误已自动重试过，不必反复手动重发"
        )
    elif "NOT_FOUND" in s or "was not found" in s:
        text += " | 提示：project/location 下找不到模型 %s，当前环境可用模型为 %s" % (
            model,
            ", ".join(MODELS),
        )
    elif "UNAUTHENTICATED" in s or "API key not valid" in s or " 401 " in s:
        text += " | 提示：GEMINI_API_KEY 无效或不是 Vertex 可用的 Key"
    elif "PERMISSION_DENIED" in s or " 403 " in s:
        text += " | 提示：Key 无权访问该模型，或该 API 未在 GCP 项目启用"
    elif "thought_signature" in s:
        text += (
            " | 提示：该模型要求回传工具调用时带 thought_signature，"
            "而代理重启后缓存已丢（会话里的旧 tool_call 找不回签名）。"
            "请新建一个对话继续；或用 gemini-2.5 系列（不强制签名）"
        )
    elif "429" in s or "RESOURCE_EXHAUSTED" in s:
        text += (
            " | 提示：上游配额暂时用尽。搜索类请求会额外消耗 2 倍调用；"
            "稍等 30~60 秒重试，或改用 gemini-3.5-flash-lite，或设 SERVER_TOOL_BRIDGE=0 关掉代执行"
        )
    return text


# --------------------------------------------------------------------------
# 路由
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# 通用 OpenAI 兼容通道
# --------------------------------------------------------------------------
def _compat_err(exc: Exception) -> str:
    # Upstream error bodies and transport exception strings may echo a key.
    status = upstream_status(exc)
    hint = {
        401: "，请检查上游 API Key",
        403: "，请检查上游 API Key 和模型访问权限",
        404: "，请检查模型 ID 和通道地址",
        429: "，上游限流或余额不足",
    }.get(status, "")
    if type(status) is int and 400 <= status <= 599:
        return f"兼容通道返回 HTTP {status}{hint}。"
    if isinstance(exc, httpx.TimeoutException):
        return "等待兼容通道响应超时。"
    if isinstance(exc, httpx.NetworkError):
        return "连不上兼容通道，请检查服务是否已启动及上游网络。"
    return "兼容通道未能完成请求。"


def _compat_chunk(chunk):
    if not isinstance(chunk, dict) or "error" not in chunk:
        return chunk
    error = chunk["error"]
    status = None
    if isinstance(error, dict):
        for name in ("status", "status_code", "code"):
            value = error.get(name)
            if (
                isinstance(value, str)
                and len(value) == 3
                and value.isascii()
                and value.isdigit()
            ):
                value = int(value)
            if type(value) is int and 400 <= value <= 599:
                status = value
                break
    raise UpstreamStreamError(status)


def _open_compat(cfg, payload):
    source = iter(compat.iter_chunks(cfg, payload))
    try:
        first = next(
            (_compat_chunk(chunk) for chunk in source if isinstance(chunk, dict)), None
        )
        return source, first
    except BaseException:
        close = getattr(source, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass
        raise


class _ObservedStreamingResponse(StreamingResponse):
    def __init__(self, source, observation, upstream, **kwargs):
        self.source = source
        self.observation = observation
        self.upstream = upstream
        super().__init__(source, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Starlette's iterate_in_threadpool does not close its sync source
            # on disconnect. Shield cleanup after its worker has returned.
            with anyio.CancelScope(shield=True):
                try:
                    await run_in_threadpool(self.source.close)
                finally:
                    try:
                        close = getattr(self.upstream, "close", None)
                        if close:
                            await run_in_threadpool(close)
                    except Exception as exc:
                        log.warning("关闭上游流失败: %s", type(exc).__name__)
                    finally:
                        self.observation.finish(False, "cancelled_or_disconnected")


async def _compat_completions(
    body: Dict[str, Any],
    san: Sanitizer,
    model: str,
    routed: Any,
    stream: bool,
    observation: RequestObservation,
    *,
    trace_pi_writes: bool = False,
    anthropic: bool = False,
):
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    has_images = any(
        isinstance(part, dict)
        and part.get("type") in {"image_url", "input_image", "image"}
        for message in body.get("messages") or []
        for part in (
            message.get("content") if isinstance(message.get("content"), list) else ()
        )
    )
    providers = None

    def resolve_backup(candidate):
        nonlocal providers
        if providers is None:
            providers = compat.load_providers()
        target = fallback_route(candidate, providers)
        if (
            target
            and has_images
            and target[1] not in (target[2].get("image_input_models") or ())
        ):
            return None
        return target

    def observed_model(attempt):
        name, upstream, config = attempt
        return (
            f"{name}/{upstream}"
            if upstream in (config.get("models") or ())
            else "unlisted_model"
        )

    def allowed(attempt):
        name, _, config = attempt
        return (
            name not in PROVIDER_SWITCHES.disabled()
            and not vertex_provider_disabled(name, config)
        )

    attempts = chat_attempts(routed, resolve_backup, compat._api_key, compat._env_value)
    attempt = next(attempts)
    trace = None
    switches = 0
    while True:
        provider, upstream_model, cfg = attempt
        observation.provider = provider
        observation.model = f"{provider}/{upstream_model}"
        observation.snapshot = UsageSnapshot("compat")
        payload = compat.build_payload(body, upstream_model, provider=provider)
        if payload.get("max_tokens") is not None:
            payload["max_tokens"] = clamp_output_tokens(
                payload["max_tokens"], model if switches == 0 else observation.model
            )
        try:
            if stream:
                gen, first = await run_in_threadpool(_open_compat, cfg, payload)
            else:
                data = _compat_chunk(
                    await run_in_threadpool(compat.post_json, cfg, payload)
                )
                if not isinstance(data, dict):
                    raise ValueError("Invalid upstream response")
            break
        except Exception as exc:
            reason = fallback_reason(exc)
            backup = (
                next((candidate for candidate in attempts if allowed(candidate)), None)
                if reason and switches < MAX_FALLBACK_SWITCHES
                else None
            )
            if backup is None:
                status = upstream_status(exc)
                log.warning("兼容通道请求失败 status=%s", status or "transport")
                mapped_status = status if anthropic and status in {429, 503} else 502
                observation.finish(
                    False,
                    "upstream_error:" + type(exc).__name__,
                    status_code=mapped_status,
                )
                return error_response(_compat_err(exc), mapped_status, "upstream_error")
            try:
                USAGE.check_fallback()
            except BudgetExceeded as denied:
                observation.finish(False, "fallback_budget_blocked", status_code=429)
                return _budget_response(denied)
            if trace is None:
                trace = FallbackLedger(observation.ledger, observed_model(routed))
                observation.ledger = trace
            trace.reasons.append(reason)
            trace.effective_model = observed_model(backup)
            observation.note_retry()
            switches += 1
            attempt = backup

    if not stream:
        tools = 0
        for ch in data.get("choices") or []:
            msg = ch.get("message") or {}
            if msg.get("content"):
                msg["content"] = san.restore(msg["content"])
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                if fn.get("arguments"):
                    fn["arguments"] = san.restore(fn["arguments"], json_string=True)
                tools += 1
        data["model"] = model
        observation.snapshot.merge(data.get("usage"))
        v = observation.snapshot.values
        u = {"in": v["in"], "out": v["out"], "cached": v["cached"]}
        log.info(
            "POST stream=False provider=%s model=%s->%s in=%d cache=%d out=%d tools=%d",
            provider,
            model,
            upstream_model,
            u["in"],
            u["cached"],
            u["out"],
            tools,
        )
        observation.tools = tools
        observation.finish(True)
        return JSONResponse(data)

    # ---------------- 流式 ----------------
    tool_counter = StreamToolCounter()

    if isinstance(first, dict):
        observation.snapshot.merge(first.get("usage"))
        observation.tools = tool_counter.update(first.get("choices") or [])

    def event_stream():
        restorer = StreamRestorer(san)
        write_calls = {}
        try:
            chunks = itertools.chain([first], gen) if first is not None else gen
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                _compat_chunk(chunk)
                observation.tools = tool_counter.update(chunk.get("choices") or [])
                if isinstance(chunk.get("usage"), dict):
                    observation.snapshot.merge(chunk["usage"])
                    original_usage = chunk["usage"]
                    merged_usage = observation.snapshot.openai()
                    # Preserve provider extensions and nested usage details.
                    for key in ("prompt_tokens_details", "completion_tokens_details"):
                        if (
                            isinstance(original_usage.get(key), dict)
                            and key in merged_usage
                        ):
                            merged_usage[key] = {
                                **original_usage[key],
                                **merged_usage[key],
                            }
                    chunk["usage"] = {**original_usage, **merged_usage}
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        delta["content"] = restorer.feed(delta["content"])
                    for tc in delta.get("tool_calls") or []:
                        fn = tc.get("function") or {}
                        arguments = fn.get("arguments")
                        if fn.get("arguments"):
                            fn["arguments"] = san.restore(arguments, json_string=True)
                        if trace_pi_writes:
                            slot = (choice.get("index", 0), tc.get("index", 0))
                            if (
                                len(write_calls) < 8
                                and fn.get("name")
                                in {
                                    "write",
                                    "edit",
                                    "propose_create_file",
                                    "propose_edit",
                                }
                                and isinstance(tc.get("id"), str)
                            ):
                                write_calls.setdefault(slot, (tc["id"], [], [], 0))
                            if (
                                slot in write_calls
                                and isinstance(arguments, str)
                                and arguments
                            ):
                                call_id, upstream, forwarded, size = write_calls[slot]
                                size += len(arguments) + len(fn["arguments"])
                                if size <= 2 * 1024 * 1024:
                                    upstream.append(arguments)
                                    forwarded.append(fn["arguments"])
                                write_calls[slot] = (call_id, upstream, forwarded, size)
                chunk["model"] = model
                yield _sse(chunk)
            tail = restorer.flush()
            if tail:
                yield _sse(_chunk_obj(cid, created, model, {"content": tail}))
            for call_id, upstream, forwarded, size in write_calls.values():
                if size > 2 * 1024 * 1024:
                    continue
                original, sent = "".join(upstream), "".join(forwarded)
                for stage, value in (("upstream", original), ("forwarded", sent)):
                    try:
                        fields = json.loads(value)
                    except ValueError:
                        fields = None
                    valid = isinstance(fields, dict)
                    pi_runtime.log_write_shape(
                        stage,
                        call_id,
                        fields if valid else {},
                        valid_json=valid,
                        proxy_changed=original != sent,
                    )
            yield "data: [DONE]\n\n"
            observation.finish(True)
        except Exception as exc:
            log.warning("兼容通道流中断 status=%s", upstream_status(exc) or "transport")
            observation.finish(False, "upstream_error:" + type(exc).__name__)
            yield _sse({"error": {"message": _compat_err(exc)}})
            yield "data: [DONE]\n\n"
        finally:
            observation.finish(False, "cancelled_or_disconnected")

    return _ObservedStreamingResponse(
        event_stream(),
        observation,
        gen,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --------------------------------------------------------------------------
# Claude（AnthropicVertex）分支
# --------------------------------------------------------------------------
def _sse(obj: Any) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _chunk_obj(
    cid: str, created: int, model: str, delta: Dict[str, Any], finish: Any = None
):
    return {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _claude_err(exc: Exception) -> str:
    if isinstance(exc, UpstreamUnreachable):
        return "[网络不可达] %s" % exc
    s = str(exc)
    text = "Claude: " + s
    if isinstance(exc, _NET_ERRORS) or any(k in s.lower() for k in _NO_RETRY_MARKERS):
        text += (
            " | 提示：本机到 Google 的连接不通或被打断（Clash/VPN 未开、节点失效、"
            "或本机无网络）"
        )
    elif "429" in s or "RESOURCE_EXHAUSTED" in s:
        text += (
            " | 提示：该 Claude 模型的在线预测配额为 0。去控制台 IAM→配额，"
            "按 base model `anthropic-claude-*` 申请提额后再试"
        )
    elif "404" in s:
        text += (
            " | 提示：模型 ID 不存在或项目未启用。实测 Claude 只在 location=global 上架，"
            "其他区域一律 404；可用 ID 见 /v1/models"
        )
    elif "PERMISSION_DENIED" in s or "403" in s:
        text += " | 提示：服务账号缺少 roles/aiplatform.user，或该模型未在 Model Garden 启用"
    return text


async def _claude_completions(
    body: Dict[str, Any],
    san: Sanitizer,
    model: str,
    stream: bool,
    observation: RequestObservation,
):
    observation.provider = "claude"
    observation.snapshot = UsageSnapshot("compat")
    observation.scope = "claude_adapter_terminal_only"
    if claude_adapter is None:
        observation.finish(False, "config_error")
        return error_response(
            '未安装 anthropic SDK：pip install "anthropic[vertex]"', 500, "config_error"
        )
    try:
        client = claude_adapter.get_client()
    except Exception as exc:
        observation.finish(False, "config_error:" + type(exc).__name__)
        return error_response(str(exc), 500, "config_error")

    kwargs = claude_adapter.build_kwargs(body, model)
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())

    # ---------------- 非流式 ----------------
    if not stream:
        try:
            resp = await run_in_threadpool(claude_adapter.create, client, kwargs)
        except Exception as exc:
            observation.finish(False, "upstream_error:" + type(exc).__name__)
            log.exception("Claude 非流式失败")
            return error_response(_claude_err(exc), 502, "upstream_error")

        payload = claude_adapter.to_openai(resp, model, cid, created)
        msg = payload["choices"][0]["message"]
        if msg.get("content"):
            msg["content"] = san.restore(msg["content"])
        for tc in msg.get("tool_calls") or []:
            tc["function"]["arguments"] = san.restore(tc["function"]["arguments"])
        log.info(
            "POST stream=False provider=claude model=%s tool_calls=%d",
            model,
            len(msg.get("tool_calls") or []),
        )
        native_usage = getattr(resp, "usage", None)
        # Preserve this adapter's existing input/output semantics. Anthropic
        # cache_read tokens are additional to input_tokens, not its subset.
        observation.snapshot.merge(
            {
                key: getattr(native_usage, field, None)
                for key, field in (("in", "input_tokens"), ("out", "output_tokens"))
            }
            if native_usage is not None
            else None
        )
        observation.tools = len(msg.get("tool_calls") or [])
        observation.finish(True)
        return JSONResponse(payload)

    # ---------------- 流式 ----------------
    gen = claude_adapter.iter_stream(client, kwargs)
    try:
        first = await run_in_threadpool(next, gen, None)
    except Exception as exc:
        observation.finish(False, "upstream_error:" + type(exc).__name__)
        log.exception("Claude 建流失败")
        return error_response(_claude_err(exc), 502, "upstream_error")

    def event_stream():
        restorer = StreamRestorer(san)
        finish = "stop"
        try:
            events = itertools.chain([first], gen) if first is not None else gen
            for ev in events:
                if ev["type"] == "text":
                    piece = restorer.feed(ev["text"])
                    if piece:
                        yield _sse(_chunk_obj(cid, created, model, {"content": piece}))
                elif ev["type"] == "tool_calls":
                    calls = ev["calls"]
                    for i, c in enumerate(calls):
                        c["function"]["arguments"] = san.restore(
                            c["function"]["arguments"]
                        )
                        c["index"] = i
                    yield _sse(_chunk_obj(cid, created, model, {"tool_calls": calls}))
                    finish = "tool_calls"
                elif ev["type"] == "finish":
                    finish = ev["reason"]
                    observation.snapshot.merge(ev.get("usage"))
            tail = restorer.flush()
            if tail:
                yield _sse(_chunk_obj(cid, created, model, {"content": tail}))
            yield _sse(_chunk_obj(cid, created, model, {}, finish))
            yield "data: [DONE]\n\n"
            log.info(
                "POST stream=True provider=claude model=%s finish=%s", model, finish
            )
            observation.finish(True)
        except Exception as exc:
            observation.finish(False, "upstream_error:" + type(exc).__name__)
            log.exception("Claude 流式失败")
            yield _sse(
                {"error": {"message": _claude_err(exc), "type": "upstream_error"}}
            )
            yield "data: [DONE]\n\n"
        finally:
            observation.finish(False, "cancelled_or_disconnected")

    return _ObservedStreamingResponse(
        event_stream(),
        observation,
        gen,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@catalog_router.get("/")
def root() -> Dict[str, Any]:
    return {
        "service": "prism",
        "base_url": "http://%s:%d/v1" % (HOST, PORT),
        "key_loaded": bool((os.getenv("GEMINI_API_KEY") or "").strip()),
        "models": MODELS,
    }


def _model_entry(model_id: str, owner: str, now: int) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "id": model_id,
        "object": "model",
        "created": now,
        "owned_by": owner,
    }
    meta = MODEL_META.get(model_id)
    if meta:
        entry.update(meta)  # 客户端可用来预填上下文长度，读不到也无害
    return entry


@catalog_router.get("/v1/models")
def list_models() -> Dict[str, Any]:
    now = int(time.time())
    data = (
        [_model_entry(m, "google", now) for m in MODELS]
        if flag("VERTEX_ENABLED", False)
        else []
    )
    # 通用通道里配置的模型，统一以 provider/model 形式暴露，客户端可直接选
    if compat:
        disabled = PROVIDER_SWITCHES.disabled()
        for name, cfg in compat.load_providers().items():
            if (
                name in disabled
                or vertex_provider_disabled(name, cfg)
                or not (cfg.get("base_url") or "").strip()
            ):
                continue
            for m in cfg.get("models") or []:
                data.append(_model_entry("%s/%s" % (name, m), name, now))
    return {"object": "list", "data": data}


@catalog_router.get("/v1/models/{model_id:path}")
def get_model(model_id: str):
    model = normalize_model(model_id)
    routed = compat.resolve(model) if compat else None
    if (
        not flag("VERTEX_ENABLED", False)
        and not model.startswith("aistudio/")
        and (
            model.startswith(("vertex-maas/", "claude-"))
            or _known_vertex_model(model)
            or (routed and _vertex_provider(routed[0], routed[2]))
        )
    ):
        return vertex_disabled_error()
    return {
        "id": model_id,
        "object": "model",
        "created": int(time.time()),
        "owned_by": "google",
    }


@catalog_router.get("/healthz")
def healthz() -> Dict[str, Any]:
    USAGE.touch_alive()  # 心跳：让 /stats 能区分「没运行」与「运行了但 0 调用」
    return {"ok": True, "limit_mode": USAGE.mode, "uptime": int(time.time() - START_TS)}


def _pi_image_input(model: str) -> bool:
    model = normalize_model(model)
    tail = model.rsplit("/", 1)[-1].lower()
    if tail.startswith("gemini-") and (
        _known_vertex_model(model) or model.startswith("aistudio/")
    ):
        return True
    routed = compat.resolve(model) if compat else None
    return routed is not None and routed[1] in (
        routed[2].get("image_input_models") or ()
    )


def _can_clear_gateway_key(request: Request) -> bool:
    server = request.scope.get("server")
    # Wildcard listeners are not distinguishable from their accepted socket's
    # local address in ASGI. External Uvicorn launches are conservatively read-only for clear.
    return (
        __name__ == "__main__"
        and HOST.lower() in {"127.0.0.1", "::1", "localhost"}
        and bool(server and server[0] in {"127.0.0.1", "::1", "localhost"})
        and "*" not in {item.strip() for item in _CORS_ORIGINS.split(",")}
    )


def _configured_chat_model(model: str) -> bool:
    canonical = normalize_model(model)
    entries = list_models()["data"]
    routed = compat.resolve(canonical) if compat else None
    if routed:
        name, upstream, cfg = routed
        return (
            not cfg.get("image_generation")
            and provider_availability(name, cfg)["configured"]
            and any(item["id"] == f"{name}/{upstream}" for item in entries)
        )
    return any(item["id"] == canonical for item in entries)


@inference_router.post("/v1/images/generations")
def images_generations(req: ImageGenerationRequest):
    if not req.prompt.strip() or not req.model.strip():
        return error_response("prompt 和 model 不能为空", 400, "invalid_request_error")

    model = normalize_model(req.model)
    routed = compat.resolve(model) if compat else None
    if not routed or routed[2].get("image_generation") is not True:
        return error_response(
            "找不到支持生图的通道或模型", 404, "invalid_request_error"
        )
    provider, upstream_model, cfg = routed
    if vertex_provider_disabled(provider, cfg):
        return vertex_disabled_error()
    if upstream_model not in (cfg.get("models") or []):
        return error_response(
            "找不到支持生图的通道或模型", 404, "invalid_request_error"
        )
    if provider in PROVIDER_SWITCHES.disabled():
        return error_response("该生图通道已暂停接单", 503, "provider_disabled")

    # Each image generation is independent and consumes one request slot.
    try:
        USAGE.check(new_session=True)
    except BudgetExceeded as exc:
        log.warning("额度拦截: %s", exc)
        return _budget_response(exc)

    body = req.model_dump()
    body["prompt"] = _make_sanitizer().scrub(req.prompt)
    observation = RequestObservation(USAGE, f"{provider}/{upstream_model}", False, {})
    observation.provider = provider
    observation.scope = "image_generation"
    status, data = compat.forward_images_generations(body, upstream_model, cfg)
    try:
        response = JSONResponse(status_code=status, content=data)
    except ValueError:
        response = error_response(
            "生图服务返回了无效的 JSON 响应。", 502, "upstream_error"
        )
    status = response.status_code
    ok = 200 <= status < 300
    observation.finish(
        ok, "" if ok else f"upstream_error:HTTP {status}", status_code=status
    )
    return response


@inference_router.post(
    "/v1/tool-recovery/advice", response_model=Advice, response_model_exclude_none=True
)
async def tool_recovery_advice(request: Request):
    if not flag("TOOL_RECOVERY_ENABLED"):
        return error_response("工具恢复建议未启用。", 404, "not_found")

    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_ADVICE_BODY_BYTES:
                return error_response(
                    "工具恢复建议请求体超过 8 KiB。", 413, "invalid_request_error"
                )
            body.extend(chunk)
        advice_request = parse_advice_request(body)
    except (ValueError, RecursionError, ClientDisconnect):
        # Validation errors contain submitted values. Only return fixed text.
        return error_response(
            "工具恢复建议请求格式无效。", 400, "invalid_request_error"
        )
    return advise(advice_request)


@inference_router.post("/v1/messages")
async def anthropic_messages(request: Request):
    try:
        raw = await local_json(request, 4 * 1024 * 1024)
        body = anthropic_inbound.chat_payload(raw)
    except RequestTooLarge:
        return anthropic_error(413, "Messages 请求超过 4 MiB。")
    except (ValueError, RecursionError, ClientDisconnect) as exc:
        # Only emit our fixed compatibility hints, never an exception string
        # generated by a parser or a validator handling user content.
        hint = exc.args[0] if type(exc) is ValueError and exc.args else None
        if hint not in (
            "当前协议转译不支持 Anthropic 签名思考，请关闭 thinking。",
            "当前协议仅支持由客户端执行的自定义工具。",
        ):
            hint = "Messages 请求格式无效或包含不支持的功能。"
        return anthropic_error(400, hint)
    requested = body["model"]
    target = GATEWAY_SETTINGS.default_model if requested == "default" else requested
    if not _configured_chat_model(target):
        return anthropic_error(404, "找不到已配置且启用的聊天模型。")
    body["model"] = target
    response = await _chat_completions(ChatRequest(**body), request, anthropic=True)
    return anthropic_inbound.adapt_response(response, requested)


@inference_router.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, request: Request):
    return await _chat_completions(req, request)


async def _chat_completions(req: ChatRequest, request: Request, *, anthropic=False):
    body = req.model_dump()
    model = normalize_model(body.get("model"))
    stream = bool(body.get("stream"))
    pi_thoughts = (
        stream
        and request.headers.get("x-pi-reasoning") == "1"
        and request.client is not None
        and request.client.host in {"127.0.0.1", "::1"}
    )

    if not body.get("messages"):
        return error_response("messages 不能为空", 400, "invalid_request_error")

    legacy = flag("UNKNOWN_MODEL_FALLBACK")
    is_claude = _CLAUDE_MODEL.fullmatch(model) is not None or (
        legacy and model.lower().startswith("claude")
    )
    is_aistudio = model.lower().startswith("aistudio/")
    routed = (
        compat.resolve(model) if compat and not (is_claude or is_aistudio) else None
    )
    if routed and routed[2].get("custom") is True:
        server = request.scope.get("server")
        routed = (
            *routed[:2],
            {**routed[2], "_listener_port": server[1] if server else None},
        )
    if (
        not flag("VERTEX_ENABLED", False)
        and not is_aistudio
        and (
            is_claude
            or model.startswith("vertex-maas/")
            or (
                _vertex_provider(routed[0], routed[2])
                if routed
                else (_known_vertex_model(model) or legacy)
            )
        )
    ):
        return vertex_disabled_error()
    if is_aistudio:
        if not legacy and (
            ".." in model or not _AISTUDIO_MODEL.fullmatch(model.split("/", 1)[1])
        ):
            return _unknown_model(req.model, model)
    elif not (is_claude or routed or legacy or _known_vertex_model(model)):
        return _unknown_model(req.model, model)
    try:
        identity = resolve_session(body, model, request.headers.get("x-session-id"))
    except ValueError as exc:
        return error_response(str(exc), 400, "invalid_request_error")

    suppressed_tool = None
    if compat is not None and flag("TOOL_RECOVERY_SUPPRESS_ENABLED"):
        failure = next_tool_suppression(body)
        if failure is not None:
            filtered = compat.without_function_tool(body, failure.tool)
            if filtered.get("tools") != body.get("tools"):
                body = filtered
                suppressed_tool = failure
    recovery_hint_added = (
        suppressed_tool is None
        and flag("TOOL_RECOVERY_AUTO_ENABLED")
        and apply_chat_recovery_hint(body)
    )

    # 出站脱敏：在转换成 Gemini 结构之前，先把密钥/口令/隐私换成占位符
    san = _make_sanitizer()
    san.scrub_messages(body.get("messages") or [])
    if anthropic:
        anthropic_inbound.scrub_tools(body.get("tools") or [], san)
    if san.total:
        log.info("脱敏 %d 处 %s", san.total, san.counts)
    if flag("SANITIZE_DEBUG") and san.total:
        log.info(
            "出站内容: %s", json.dumps(body.get("messages"), ensure_ascii=False)[:1000]
        )

    observation = RequestObservation(
        USAGE,
        model,
        stream,
        {},
        session_source=identity.source,
        session_key=identity.key,
    )
    observation.orchestration = orchestration.ledger_context(request.headers)
    admitted = False

    def begin():
        nonlocal admitted
        # Prepare locally before granting continuation privileges. Denials
        # neither create membership nor leave an unfinished request_shape.
        try:
            USAGE.admit(identity)
        except BudgetExceeded as exc:
            log.warning("额度拦截: %s", exc)
            return _budget_response(exc)
        except SessionCapacityExceeded as exc:
            return error_response(str(exc), 503, "session_capacity")
        admitted = True
        observation.start_summary(
            request_summary(
                body, request.headers.get("user-agent", ""), model, identity
            )
        )
        if recovery_hint_added:
            log.info(
                "tool_recovery_hint request_id=%s reason=source_image_mismatch",
                observation.request_id,
            )
        if suppressed_tool is not None:
            log.info(
                "tool_recovery_suppressed request_id=%s tool=%s reason=%s",
                observation.request_id,
                suppressed_tool.tool,
                suppressed_tool.rule,
            )
        return None

    try:
        # claude-* 走 AnthropicVertex 分支（Gemini 与 Claude 结构不兼容，必须分开转换）
        if is_claude:
            denial = begin()
            if denial is not None:
                return denial
            return await _claude_completions(body, san, model, stream, observation)

        # AI Studio 本质是 Gemini 官方接口，必须走原生通道：
        # 它的 OpenAI 兼容层要求回传 functionCall 的 thought_signature，
        # 而 OpenAI 协议里没这个字段，多轮工具调用必然 400。
        backend = "vertex"
        api_model = model
        if is_aistudio:
            if "aistudio" in PROVIDER_SWITCHES.disabled():
                return error_response("该通道已关闭", 503, "provider_disabled")
            backend = "aistudio"
            api_model = model.split("/", 1)[1]
            log.info("AI Studio 原生通道: %s -> %s", model, api_model)

        # 通用 OpenAI 兼容通道（DeepSeek / GLM / OpenAI / Ollama / 自定义通道）
        if routed:
            if routed[0] in PROVIDER_SWITCHES.disabled():
                return error_response("该通道已关闭", 503, "provider_disabled")
            if routed[2].get("image_generation") is True:
                return error_response(
                    "此通道使用 /v1/images/generations", 400, "invalid_request_error"
                )
            if _model_name(req.model) == MAAS_SOURCE_MODEL:
                try:
                    body = compat.without_function_tool(body, "read_image")
                except ValueError as exc:
                    return error_response(str(exc), 400, "invalid_request_error")
            denial = begin()
            if denial is not None:
                return denial
            return await _compat_completions(
                body,
                san,
                model,
                routed,
                stream,
                observation,
                anthropic=anthropic,
                trace_pi_writes=request.headers.get("x-pi-workspace-write") == "1"
                and request.client is not None
                and request.client.host in {"127.0.0.1", "::1"},
            )

        # Gemini 3/4 系要求历史 functionCall 必须带 thought_signature；
        # 缺了就降级成文本，否则模型会跟着降级、把工具调用写成文本
        signature_model = api_model.rsplit("/", 1)[-1] if backend == "vertex" else model
        require_sig = signature_model.lower().startswith(("gemini-3", "gemini-4"))
        system, contents = build_contents(
            body.get("messages") or [], backend, require_sig, observation
        )

        if not contents:
            return error_response("messages 不能为空", 400, "invalid_request_error")

        gemini_tools, tool_config = convert_tools(body)
        if body.get("tools") and not gemini_tools:
            log.warning("客户端传了 tools，但没有可转换的 function 声明（已忽略）")

        cfg: Dict[str, Any] = {}
        if gemini_tools:
            cfg["tools"] = gemini_tools
            if tool_config is not None:
                cfg["tool_config"] = tool_config
        if system is not None:
            cfg["system_instruction"] = system
        if body.get("temperature") is not None:
            cfg["temperature"] = float(body["temperature"])
        if body.get("top_p") is not None:
            cfg["top_p"] = float(body["top_p"])
        max_tokens = body.get("max_tokens") or body.get("max_completion_tokens")
        if max_tokens:
            cfg["max_output_tokens"] = int(clamp_output_tokens(max_tokens, model))
        stop = body.get("stop")
        if isinstance(stop, str):
            cfg["stop_sequences"] = [stop]
        elif isinstance(stop, list) and stop:
            cfg["stop_sequences"] = [str(s) for s in stop]
        if (body.get("response_format") or {}).get("type") == "json_object":
            cfg["response_mime_type"] = "application/json"

        # 思考预算：2.5-pro 默认一直思考（首字延迟高），可用 .env 的 THINKING_BUDGET 压低
        budget = (os.getenv("THINKING_BUDGET") or "").strip()
        effort = body.get("reasoning_effort")
        include_thoughts = pi_thoughts or flag("INCLUDE_THOUGHTS", False)
        if effort in gemini_reasoning_levels(api_model):
            cfg["thinking_config"] = types.ThinkingConfig(
                thinking_level=effort.upper(),
                include_thoughts=include_thoughts,
            )
        elif budget:
            try:
                cfg["thinking_config"] = types.ThinkingConfig(
                    thinking_budget=int(budget),
                    include_thoughts=include_thoughts,
                )
            except ValueError:
                log.warning("THINKING_BUDGET=%s 不是整数，已忽略", budget)
        if (
            pi_thoughts
            and "thinking_config" not in cfg
            and (
                gemini_reasoning_levels(api_model) or api_model.startswith("gemini-2.5")
            )
        ):
            cfg["thinking_config"] = types.ThinkingConfig(include_thoughts=True)

        config = types.GenerateContentConfig(**cfg) if cfg else None
        denial = begin()
        if denial is not None:
            return denial
        completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
        created = int(time.time())

        bridge_enabled = flag("SERVER_TOOL_BRIDGE", True)
        try:
            bridge_rounds = int(os.getenv("BRIDGE_MAX_ROUNDS", "3") or 3)
        except ValueError:
            bridge_rounds = 3

        try:
            client = get_aistudio_client() if backend == "aistudio" else get_client()
        except Exception as exc:
            observation.finish(False, "config_error:" + type(exc).__name__)
            return error_response(str(exc), 500, "config_error")

        # ---------------- 非流式 ----------------
        if not stream:
            try:
                # 必须丢线程池：这是同步阻塞调用，直接在 async 路由里跑会把事件循环
                # 锁死 —— 一个慢请求就能让 /healthz、其他请求全部无响应
                resp = await run_in_threadpool(
                    generate_with_bridge,
                    client,
                    api_model,
                    contents,
                    config,
                    bridge_enabled,
                    bridge_rounds,
                    backend,
                    observation,
                )
                text = san.restore(resp.text or "") or ""
                tool_calls = extract_tool_calls(resp, backend, observation)
                if (
                    not tool_calls
                    and body.get("tools")
                    and looks_like_text_toolcall(text)
                ):
                    log.warning(
                        "[降级] %s 把工具调用写成了文本，客户端不会执行：%r",
                        model,
                        text[:120],
                    )
                for tc in tool_calls:
                    tc["function"]["arguments"] = san.restore(
                        tc["function"]["arguments"]
                    )

                message: Dict[str, Any] = {"role": "assistant", "content": text or None}
                if tool_calls:
                    message["tool_calls"] = tool_calls
                    message["content"] = text or None

                payload = {
                    "id": completion_id,
                    "object": "chat.completion",
                    "created": created,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": (
                                "tool_calls" if tool_calls else _finish_reason(resp)
                            ),
                        }
                    ],
                    "usage": _usage(resp),
                }
                if (
                    observation.bridge_usage is not None
                    and not observation.snapshot.usage_present
                ):
                    payload.pop("usage")
                if observation.scope != "single_upstream" and flag(
                    "PROXY_USAGE_ENABLED", True
                ):
                    payload["proxy_usage"] = observation.proxy_usage()
                log.info(
                    "POST stream=False model=%s chars=%d tool_calls=%d tools_in=%d names=%s",
                    model,
                    len(text),
                    len(tool_calls),
                    len(body.get("tools") or []),
                    [c["function"]["name"] for c in tool_calls],
                )
                u = observation.snapshot.openai()
                log.info(
                    "用量 in=%d cache=%d out=%d thoughts=%d",
                    u["prompt_tokens"],
                    u["cached_tokens"],
                    u["completion_tokens"],
                    u["thoughts_token_count"],
                )
                observation.tools = len(tool_calls)
                observation.finish(True)
                return JSONResponse(payload)
            except Exception as exc:
                log.warning("非流式调用失败: %s", type(exc).__name__)
                observation.finish(False, "upstream_error:" + type(exc).__name__)
                return error_response(_upstream_msg(exc, model), 502, "upstream_error")

        # ---------------- 流式 SSE ----------------
        def sse(obj: Any) -> str:
            return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

        def chunk(
            delta: Dict[str, Any], finish: Optional[str] = None
        ) -> Dict[str, Any]:
            return {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }

        # 先建立上游流（含限流重试）：这样 429/400 能在 SSE 开始前以正常 HTTP 错误返回，
        # 客户端才能显示具体原因，而不是笼统的 reason=unknown
        try:
            stream_iter, stream_first = await run_in_threadpool(
                _open_stream, client, api_model, contents, config, observation
            )
        except Exception as exc:
            log.warning("流式建流失败: %s", type(exc).__name__)
            observation.finish(False, "upstream_error:" + type(exc).__name__)
            return error_response(_upstream_msg(exc, model), 502, "upstream_error")

        observation.snapshot.merge(getattr(stream_first, "usage_metadata", None))

        def event_stream():
            restorer = StreamRestorer(san)
            reasoning_restorer = StreamRestorer(san) if pi_thoughts else None
            pending_calls: List[Dict[str, Any]] = []
            native_parts: List[types.Part] = []
            acc_text: List[str] = []  # 只用于判断"模型是否把工具调用写成了文本"
            try:
                # 首帧先给 role，兼容严格模式客户端
                yield sse(chunk({"role": "assistant", "content": ""}))
                pieces = (
                    itertools.chain([stream_first], stream_iter)
                    if stream_first is not None
                    else stream_iter
                )
                for piece in pieces:
                    observation.snapshot.merge(getattr(piece, "usage_metadata", None))

                    # 先把本帧里的 functionCall 收集起来（Gemini 一般整块下发）
                    try:
                        parts = piece.candidates[0].content.parts or []
                    except Exception:
                        parts = []
                    # 原样保留 part（含 thought_signature），回灌时缺了它 4-argon 会 400
                    native_parts.extend(parts)
                    for part in parts:
                        if reasoning_restorer is not None and getattr(
                            part, "thought", False
                        ):
                            thought = reasoning_restorer.feed(
                                getattr(part, "text", "") or ""
                            )
                            if thought:
                                yield sse(chunk({"reasoning_content": thought}))
                        fc = getattr(part, "function_call", None)
                        if not fc or not getattr(fc, "name", None):
                            continue
                        args = getattr(fc, "args", None) or {}
                        if (
                            pending_calls
                            and pending_calls[-1]["function"]["name"] == fc.name
                            and getattr(fc, "will_continue", False)
                        ):
                            pending_calls[-1]["_args"].update(args)
                        else:
                            pending_calls.append(
                                {
                                    "id": "call_" + uuid.uuid4().hex[:24],
                                    "type": "function",
                                    "function": {"name": fc.name, "arguments": "{}"},
                                    "_args": dict(args),
                                    "_part": part,
                                }
                            )

                    try:
                        text = piece.text or ""
                    except Exception:
                        text = ""
                    text = restorer.feed(text) if text else ""
                    if text:
                        acc_text.append(text)
                        yield sse(chunk({"content": text}))

                tail = restorer.flush()
                if tail:
                    yield sse(chunk({"content": tail}))
                if reasoning_restorer is not None and (
                    thought := reasoning_restorer.flush()
                ):
                    yield sse(chunk({"reasoning_content": thought}))

                # 模型调用了服务端内置工具：本机代执行后继续，不把调用交给前端
                if (
                    pending_calls
                    and bridge_enabled
                    and all(
                        server_tool_kind(c["function"]["name"]) for c in pending_calls
                    )
                ):
                    observation.begin_bridge()
                    work = list(contents)
                    call_parts: List[types.Part] = []
                    fn_parts: List[types.Part] = []
                    for c in pending_calls:
                        fn = c["function"]
                        try:
                            args = json.loads(fn.get("arguments") or "{}")
                        except Exception:
                            args = {}
                        call_parts.append(
                            types.Part(
                                function_call=types.FunctionCall(
                                    name=fn["name"], args=args
                                )
                            )
                        )
                        kind = server_tool_kind(fn["name"]) or "search"
                        result = run_server_tool(
                            client, api_model, kind, args, observation
                        )
                        log.info(
                            "服务端代执行(流式) %s -> %d 字符", fn["name"], len(result)
                        )
                        fn_parts.append(
                            types.Part(
                                function_response=types.FunctionResponse(
                                    name=fn["name"], response={"result": result}
                                )
                            )
                        )
                    # 优先用原始 part（带 thought_signature），拿不到才退回重建
                    work.append(
                        types.Content(role="model", parts=native_parts or call_parts)
                    )
                    work.append(types.Content(role="user", parts=fn_parts))

                    resp2 = generate_with_bridge(
                        client,
                        api_model,
                        work,
                        config,
                        bridge_enabled,
                        bridge_rounds,
                        backend,
                        observation,
                    )
                    text2 = san.restore(resp2.text or "") or ""
                    if text2:
                        acc_text.append(text2)
                        yield sse(chunk({"content": text2}))
                    pending_calls = extract_tool_calls(resp2, backend, observation)

                if (
                    not pending_calls
                    and body.get("tools")
                    and looks_like_text_toolcall("".join(acc_text))
                ):
                    log.warning(
                        "[降级] %s 把工具调用写成了文本，客户端不会执行：%r",
                        model,
                        "".join(acc_text)[:120],
                    )

                if pending_calls:
                    deltas = []
                    for i, tc in enumerate(pending_calls):
                        _remember_part(
                            tc["id"], tc.pop("_part", None), backend, observation
                        )
                        raw_args = tc.pop("_args", None)
                        if raw_args is not None:
                            tc["function"]["arguments"] = san.restore(
                                json.dumps(raw_args, ensure_ascii=False)
                            )
                        else:
                            tc["function"]["arguments"] = san.restore(
                                tc["function"]["arguments"]
                            )
                        tc["index"] = i
                        deltas.append(tc)
                    yield sse(chunk({"tool_calls": deltas}))
                    finish = "tool_calls"
                else:
                    finish = "stop"

                final = chunk({}, finish)
                if (body.get("stream_options") or {}).get(
                    "include_usage"
                ) and observation.snapshot.usage_present:
                    final["usage"] = observation.snapshot.openai()
                if observation.scope != "single_upstream" and flag(
                    "PROXY_USAGE_ENABLED", True
                ):
                    final["proxy_usage"] = observation.proxy_usage()
                yield sse(final)
                yield "data: [DONE]\n\n"
                log.info(
                    "POST stream=True model=%s tool_calls=%d tools_in=%d names=%s",
                    model,
                    len(pending_calls),
                    len(body.get("tools") or []),
                    [c["function"]["name"] for c in pending_calls],
                )
                observation.tools = len(pending_calls)
                observation.finish(True)
            except Exception as exc:
                log.warning("流式调用失败: %s", type(exc).__name__)
                observation.finish(False, "upstream_error:" + type(exc).__name__)
                yield sse(
                    {
                        "error": {
                            "message": _upstream_msg(exc, model),
                            "type": "upstream_error",
                        }
                    }
                )
                yield "data: [DONE]\n\n"
            finally:
                observation.finish(False, "cancelled_or_disconnected")

        return _ObservedStreamingResponse(
            event_stream(),
            observation,
            stream_iter,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    except BaseException as exc:
        # Covers cancellation while awaiting non-stream responses or opening
        # streams, before the response object can own finalization.
        if admitted:
            observation.finish(
                False,
                (
                    "cancelled_or_aborted"
                    if not isinstance(exc, Exception)
                    else "request_error:" + type(exc).__name__
                ),
            )
        raise


def _services() -> GatewayServices:
    return GatewayServices(
        settings=GATEWAY_SETTINGS,
        sessions=SESSIONS,
        usage=USAGE,
        switches=PROVIDER_SWITCHES,
        web_root=WEB_ROOT,
        models=MODELS,
        image_input=_pi_image_input,
        configured_chat_model=_configured_chat_model,
        can_clear_gateway_key=_can_clear_gateway_key,
    )


def create_app() -> FastAPI:
    return gateway_bootstrap.build_application(
        _services,
        _CORS_ORIGINS,
        (
            catalog_router,
            console_routes.stats_router,
            agent_routes.router,
            console_routes.pages_router,
            settings_routes.router,
            inference_router,
        ),
        {
            ProviderStateError: _provider_state_error,
            RequestValidationError: _validation_error,
        },
    )


app = create_app()


if __name__ == "__main__":
    import uvicorn

    try:
        validate_bind(HOST, GATEWAY_SETTINGS.current_key())
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    log.info("Base URL: http://%s:%d/v1", HOST, PORT)
    log.info(
        "日志文件: %s（单个上限 %s MB，保留 %s 份）",
        LOG_FILE or "<仅控制台>",
        os.getenv("LOG_MAX_MB", "5"),
        os.getenv("LOG_BACKUPS", "5"),
    )
    # log_config=None：不再让 uvicorn 覆盖 handler，访问日志统一走根 logger（含文件轮转）
    uvicorn.run(app, host=HOST, port=PORT, log_level="info", log_config=None)
