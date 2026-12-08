# -*- coding: utf-8 -*-
"""
openai_compat.py
================
通用 OpenAI 兼容通道：一个实现覆盖

    DeepSeek / 智谱 GLM / OpenAI / Ollama / 自定义通道

只做三件事：路由、转发、把 usage 字段归一（各家命名不同）。
不重写协议 —— 上游本来就吐 OpenAI 格式，原样透传，只在文本上做脱敏还原。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx
from app_paths import env_file, legacy_env_file, providers_file
from local_settings import provider_environment, write_json_atomic

log = logging.getLogger("openai-compat")

CONFIG_FILE = str(providers_file())
ENV_FILE = str(env_file())
_PROVIDER_WRITE_LOCK = threading.Lock()

# 透传给上游的字段白名单（其余字段丢弃，避免上游报 unknown field）
_PASS_FIELDS = (
    "messages",
    "tools",
    "tool_choice",
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "stop",
    "presence_penalty",
    "frequency_penalty",
    "seed",
    "response_format",
    "parallel_tool_calls",
    "user",
)

_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0")
_IMAGE_FIELDS = ("prompt", "size", "n", "steps", "seed", "response_format")


# --------------------------------------------------------------------------
# 配置与路由
# --------------------------------------------------------------------------
def load_providers(path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    p = path or CONFIG_FILE
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f) or {}
    except (OSError, ValueError):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for name, cfg in raw.items():
        if name.startswith("_") or not isinstance(cfg, dict):
            continue
        # Keep the new catalog separate so an older running proxy cannot pick
        # up these names as compatible-channel short names during a hot reload.
        if name == "aistudio" and isinstance(cfg.get("native_chat_models"), list):
            cfg = {**cfg, "models": cfg["native_chat_models"]}
        out[name] = cfg
    return out


def _usable(cfg: Dict[str, Any]) -> bool:
    return bool((cfg.get("base_url") or "").strip())


def set_provider_models(name: str, models: list[str]) -> None:
    """Edit only the configured model list, preserving endpoints and credentials."""
    with _PROVIDER_WRITE_LOCK:
        path = Path(CONFIG_FILE)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Invalid providers file")
        if name.startswith("_") or not isinstance(raw.get(name), dict):
            raise KeyError(name)
        field = (
            "native_chat_models"
            if name == "aistudio" and "native_chat_models" in raw[name]
            else "models"
        )
        raw[name][field] = list(dict.fromkeys(models))
        write_json_atomic(path, raw)


def resolve(
    model: str, providers: Optional[Dict[str, Dict[str, Any]]] = None
) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """混合路由：先看 `provider/model` 前缀，再查各 provider 的 models 列表。

    返回 (provider_name, upstream_model, cfg)；不匹配返回 None（交给 Gemini 通道）。
    """
    model = (model or "").strip()
    if not model:
        return None
    providers = load_providers() if providers is None else providers
    if not providers:
        return None

    if "/" in model:
        name, rest = model.split("/", 1)
        cfg = providers.get(name)
        if cfg is not None and rest:
            if _usable(cfg):
                return name, rest, cfg
            log.warning("provider %s 未配置 base_url，跳过", name)
            return None

    for name, cfg in providers.items():
        # AI Studio requires the explicit prefix and its native Gemini adapter.
        if name == "aistudio" or not _usable(cfg):
            continue
        if model in (cfg.get("models") or []):
            return name, model, cfg
    return None


# --------------------------------------------------------------------------
# 请求构造
# --------------------------------------------------------------------------
_ENV_CACHE: Dict[str, Any] = {"stamp": None, "values": {}}


def _env_file_values() -> Dict[str, str]:
    """按 mtime 缓存读取 .env：改了 key 不用重启服务。

    不能直接用 load_dotenv(override=True) —— 它会把整个 .env 灌进 os.environ，
    测试和子进程会跟着被污染。这里只取值，不改进程环境。
    """
    path = Path(ENV_FILE).absolute()
    source = path
    try:
        try:
            info = source.stat()
        except FileNotFoundError:
            source = legacy_env_file(path)
            info = source.stat()
        stamp = (source, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
        if _ENV_CACHE["stamp"] != stamp:
            values = provider_environment(path)
            _ENV_CACHE.update(
                stamp=stamp, values={k: (v or "") for k, v in values.items()}
            )
        return _ENV_CACHE["values"]
    except (OSError, ValueError):
        return {}


def _api_key(cfg: Dict[str, Any]) -> str:
    """key 优先取 .env（支持热更新），其次进程环境变量，最后配置里的内联值。"""
    env_name = (cfg.get("api_key_env") or "").strip()
    if env_name:
        values = _env_file_values()
        if env_name in values:
            return values[env_name].strip()
        if env_name in os.environ:
            return os.environ[env_name].strip()
    return (cfg.get("api_key") or "").strip()


def _env_value(name: str) -> str:
    values = _env_file_values()
    return (values[name] if name in values else os.getenv(name, "")).strip()


def _headers(cfg: Dict[str, Any]) -> Dict[str, str]:
    key = _api_key(cfg)
    headers = {"Content-Type": "application/json"}
    if key:
        header = cfg.get("api_key_header") or "Authorization"
        headers[header] = "Bearer " + key if header.lower() == "authorization" else key
    for k, v in (cfg.get("headers") or {}).items():
        headers[str(k)] = str(v).replace("{key}", key)
    return headers


def without_function_tool(body: Dict[str, Any], excluded: str) -> Dict[str, Any]:
    """Remove one advertised function and keep all message history intact."""

    def matches(tool):
        if not isinstance(tool, dict) or tool.get("type", "function") != "function":
            return False
        function = tool.get("function")
        return isinstance(function, dict) and function.get("name") == excluded

    choice = body.get("tool_choice")
    if matches(choice):
        raise ValueError(f"当前模型别名禁用了 {excluded}。")
    subset = (
        choice.get("allowed_tools")
        if isinstance(choice, dict) and choice.get("type") == "allowed_tools"
        else None
    )
    requires_tool = (
        choice == "required"
        or (isinstance(choice, dict) and choice.get("type") == "function")
        or (isinstance(subset, dict) and subset.get("mode") == "required")
    )

    filtered = dict(body)
    tools = body.get("tools")
    if isinstance(tools, list):
        remaining = [tool for tool in tools if not matches(tool)]
        if len(remaining) != len(tools):
            if remaining:
                filtered["tools"] = remaining
            else:
                if requires_tool:
                    raise ValueError(f"移除 {excluded} 后没有可用的必选工具。")
                filtered.pop("tools")
                filtered.pop("tool_choice", None)
                filtered.pop("parallel_tool_calls", None)

    if isinstance(subset, dict) and isinstance(subset.get("tools"), list):
        allowed = subset["tools"]
        remaining = [tool for tool in allowed if not matches(tool)]
        if len(remaining) != len(allowed):
            if not remaining and requires_tool:
                raise ValueError(f"移除 {excluded} 后没有可用的必选工具。")
            if filtered.get("tools"):
                filtered["tool_choice"] = (
                    {**choice, "allowed_tools": {**subset, "tools": remaining}}
                    if remaining
                    else "none"
                )
    return filtered


def reasoning_levels(provider: str, model: str) -> tuple[str, ...]:
    if provider == "deepseek" and model in ("deepseek-flash", "deepseek-v4-pro"):
        return ("low", "high", "max")
    if provider == "groq" and model in (
        "openai/gpt-oss-20b",
        "openai/gpt-oss-120b",
        "qwen/qwen3.8-27b",
    ):
        return ("low", "medium", "high")
    return ()


def build_payload(
    body: Dict[str, Any], upstream_model: str, *, provider: str = ""
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {}
    for key in _PASS_FIELDS:
        if body.get(key) is not None:
            payload[key] = body[key]
    payload["model"] = upstream_model
    effort = body.get("reasoning_effort")
    if effort in reasoning_levels(provider, upstream_model):
        payload["reasoning_effort"] = effort

    # 有些客户端同时发 max_tokens 和 max_completion_tokens，Gemini 等上游会直接 400
    # （"max_tokens and max_completion_tokens cannot both be set"）。统一只保留一个。
    if provider == "openai":
        legacy_limit = payload.pop("max_tokens", None)
        if legacy_limit is not None:
            payload.setdefault("max_completion_tokens", legacy_limit)
    elif payload.get("max_completion_tokens") is not None:
        if payload.get("max_tokens") is None:
            payload["max_tokens"] = payload["max_completion_tokens"]
        payload.pop("max_completion_tokens", None)

    if body.get("stream"):
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
    return payload


def map_usage(usage: Any) -> Dict[str, int]:
    """各家 usage 字段归一：OpenAI / DeepSeek / Anthropic 风格都认。"""
    from usage_observation import UsageSnapshot

    snapshot = UsageSnapshot("compat")
    if isinstance(usage, dict):
        snapshot.merge(usage)
    value = snapshot.values
    return {key: value[key] for key in ("in", "out", "cached")}


def _url(cfg: Dict[str, Any]) -> str:
    base = (cfg.get("base_url") or "").rstrip("/")
    if "{project}" in base:
        project_env = cfg.get("project_env") or "GOOGLE_CLOUD_PROJECT"
        project = _env_value(project_env)
        if not project:
            raise ValueError("Vertex MaaS 需要配置 %s" % project_env)
        base = base.replace("{project}", quote(project, safe=""))
    return base + "/chat/completions"


def _proxy_for(url: str, cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """决定这条请求走不走代理。

    优先级：
      1. provider 配置里的 proxy：false = 强制直连（国内站点免绕道）、字符串 = 指定代理；
      2. 未显式指定代理的本地服务（Ollama 等）直连；
      3. 其余走 .env 里的 UPSTREAM_PROXY / HTTPS_PROXY。
    """
    explicit = (cfg or {}).get("proxy")
    if explicit is False:
        return None
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()

    host = (urlparse(url).hostname or "").lower()
    if host in _LOCAL_HOSTS:
        return None
    return (
        os.getenv("UPSTREAM_PROXY") or os.getenv("HTTPS_PROXY") or ""
    ).strip() or None


def _timeout() -> float:
    try:
        return float(os.getenv("COMPAT_TIMEOUT", "600") or 600)
    except ValueError:
        return 600.0


def _client(
    url: str,
    cfg: Optional[Dict[str, Any]] = None,
    *,
    timeout: Optional[httpx.Timeout] = None,
) -> httpx.Client:
    proxy = _proxy_for(url, cfg)
    kwargs: Dict[str, Any] = {
        "timeout": _timeout() if timeout is None else timeout,
        "trust_env": False,
    }
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.Client(**kwargs)


# --------------------------------------------------------------------------
# 调用
# --------------------------------------------------------------------------
def _check(r: Any) -> None:
    """把上游错误体带出来：默认的 raise_for_status 只有状态码，排查时看不到原因。"""
    if r.status_code < 400:
        return
    detail = ""
    try:
        # 流式响应必须先 read()，直接取 .text 会是空串
        raw = r.read()
        detail = (
            raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        )[:500]
    except Exception:
        try:
            detail = r.text[:500]
        except Exception:
            detail = "(无法读取响应体)"
    raise httpx.HTTPStatusError(
        "HTTP %d: %s" % (r.status_code, detail), request=r.request, response=r
    )


def post_json(cfg: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    url = _url(cfg)
    with _client(url, cfg) as c:
        r = c.post(url, json=payload, headers=_headers(cfg))
    _check(r)
    return r.json()


def forward_images_generations(
    body: Dict[str, Any], upstream_model: str, cfg: Dict[str, Any]
) -> Tuple[int, Dict[str, Any]]:
    """Forward an already scrubbed prompt and keep upstream errors free of content."""
    url = cfg["base_url"].strip().rstrip("/") + "/images/generations"
    payload = {key: body[key] for key in _IMAGE_FIELDS if key in body}
    payload["model"] = upstream_model

    def error(status: int, message: str) -> Tuple[int, Dict[str, Any]]:
        return status, {
            "error": {"message": message, "type": "upstream_error", "code": status}
        }

    try:
        with _client(
            url, cfg, timeout=httpx.Timeout(30.0, connect=5.0, read=300.0)
        ) as c:
            response = c.post(url, json=payload, headers=_headers(cfg))
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return error(503, "无法连接生图服务，请检查 Colab 服务和本地端口转发。")
    except httpx.TimeoutException:
        return error(
            502, "等待生图服务响应超时，请检查 Colab 服务、队列和本地端口转发。"
        )
    except (httpx.HTTPError, httpx.InvalidURL):
        return error(502, "生图服务通信失败，请检查上游服务和本地端口转发。")

    status = response.status_code
    if 400 <= status <= 599:
        return error(status, f"生图服务返回 HTTP {status}，详情请查看上游服务日志。")
    if response.is_success:
        try:
            data = response.json()
        except ValueError:
            pass
        else:
            if isinstance(data, dict):
                return status, data
    return error(502, "生图服务返回了无效的 JSON 响应。")


def iter_chunks(
    cfg: Dict[str, Any], payload: Dict[str, Any]
) -> Iterator[Dict[str, Any]]:
    """逐条吐出上游的 SSE 数据（已解析成 dict），遇到 [DONE] 结束。"""
    url = _url(cfg)
    with _client(url, cfg) as c:
        with c.stream("POST", url, json=payload, headers=_headers(cfg)) as r:
            _check(r)
            for line in r.iter_lines():
                line = (line or "").strip()
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                try:
                    yield json.loads(data)
                except ValueError:
                    continue
