"""Local routing switches and the Colab tunnel health probe."""

from collections import deque
import errno
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from local_settings import write_json_atomic

log = logging.getLogger(__name__)

_WATCHDOG_FIELDS = (
    "alive",
    "pid",
    "deadline_epoch",
    "remaining_s",
    "idle_timeout_s",
    "idle_elapsed_s",
    "idle_remaining_s",
    "grace_s",
    "in_grace",
    "gpu_util_pct",
    "gpu_name",
    "vram_total_mib",
    "vram_used_mib",
    "cuda_ok",
    "runtime_addr_resolved",
)


def configured_script(value: str, root: Path) -> Path | None:
    value = value.strip()
    return root / Path(value).expanduser() if value else None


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


class ColabRuntime:
    """Own the local tunnel for the fixed qwen-img session."""

    STARTING = frozenset({"starting", "tunneling", "loading_model"})
    BUSY = STARTING | {"stopping"}
    MODEL = "qwen-image-2.1"
    GPU = "NVIDIA L4"
    PORT = 8000
    START_TIMEOUT = 360
    LOAD_TIMEOUT = 420
    HEARTBEAT_INTERVAL = 60

    def __init__(self, cli: Path | None):
        self.cli = cli
        self._lock = threading.Lock()
        self._phase = "idle"
        self._tunnel: subprocess.Popen | None = None
        self._cancel = threading.Event()
        self._started_at: str | None = None
        self._last_error: str | None = None
        self._extension_lock = threading.Lock()
        self._heartbeat_lock = threading.Lock()
        self._last_heartbeat: float | None = None

    def available(self) -> bool:
        return os.name == "nt" and self.cli is not None and self.cli.is_file()

    def _command(self, *args: str) -> list[str]:
        return [sys.executable, "-I", str(self.cli), *args]

    def _options(self) -> dict:
        assert self.cli is not None
        # Only pass the environment used by Windows/WSL, without gateway keys.
        allowed = {
            "PATH",
            "PATHEXT",
            "SYSTEMROOT",
            "WINDIR",
            "USERPROFILE",
            "LOCALAPPDATA",
            "TEMP",
            "TMP",
            "COLAB_WSL_DISTRO",
            "COLAB_SSH_KEY",
            "COLAB_BIN",
        }
        return {
            "cwd": self.cli.parent,
            "env": {k: v for k, v in os.environ.items() if k.upper() in allowed},
            "stdin": subprocess.DEVNULL,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        }

    def _run(self, *args: str, timeout: int, capture: bool = False):
        return subprocess.run(
            self._command(*args),
            **self._options(),
            timeout=timeout,
            check=False,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
        )

    def _close_tunnel_locked(self) -> None:
        process = self._tunnel
        if process is None:
            return
        if process.poll() is None:
            # The CLI launches wsl.exe, so terminate its Windows process tree.
            if os.name == "nt":
                taskkill = (
                    Path(os.environ.get("SystemRoot", r"C:\Windows"))
                    / "System32"
                    / "taskkill.exe"
                )
                try:
                    subprocess.run(
                        [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if process.poll() is None:
                process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        self._tunnel = None

    def _check_tunnel_locked(self) -> bool:
        running = self._tunnel is not None and self._tunnel.poll() is None
        if self._phase == "ready" and not running:
            self._tunnel = None
            self._phase = "error"
            self._last_error = "Colab 隧道已退出，请查看日志后重试。"
        return running

    def _state_locked(self, probe: dict | None = None) -> dict:
        running = self._check_tunnel_locked()
        probe = probe or {}
        phase = self._phase
        # Continue to support a tunnel opened manually before the proxy starts.
        if phase == "idle":
            phase = {"ok": "ready", "loading": "loading_model"}.get(
                probe.get("status"), phase
            )
        return {
            "phase": phase,
            "tunnel_running": running,
            "gpu": probe.get("gpu") or (self.GPU if phase != "idle" else None),
            "model": probe.get("model") or self.MODEL,
            "started_at": self._started_at,
            "last_error": self._last_error,
            "colab_control_available": self.available(),
        }

    def health(self, probe: dict) -> dict:
        with self._lock:
            return {**probe, **self._state_locked(probe)}

    def start(self) -> tuple[str, dict]:
        with self._lock:
            state = self._state_locked()
            if self._phase in self.BUSY:
                return "busy", state
            if self._phase == "ready":
                return "ready", state
            if state["tunnel_running"]:
                return "busy", state
            if not state["colab_control_available"]:
                return "unavailable", state
            self._phase = "starting"
            self._last_error = None
            self._started_at = datetime.now(timezone.utc).isoformat()
            self._cancel = threading.Event()
            worker = threading.Thread(
                target=self._start_worker, args=(self._cancel,), daemon=True
            )
            try:
                worker.start()
            except RuntimeError:
                self._phase = "error"
                self._last_error = "无法启动 Colab 后台线程。"
                return "failed", self._state_locked()
            return "accepted", self._state_locked()

    def _start_worker(self, cancel: threading.Event) -> None:
        try:
            if cancel.is_set():
                return
            result = self._run("start", timeout=self.START_TIMEOUT)
            if result.returncode:
                raise RuntimeError(
                    f"Colab CLI 启动失败（退出码 {result.returncode}）。"
                )
            with self._lock:
                if cancel.is_set():
                    return
                self._phase = "tunneling"
            with self._lock:
                if cancel.is_set():
                    return
                process = self._tunnel = subprocess.Popen(
                    self._command("tunnel", "--port", str(self.PORT)),
                    **self._options(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._phase = "loading_model"
            deadline = time.monotonic() + self.LOAD_TIMEOUT
            while not cancel.is_set() and time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError("Colab 隧道在模型就绪前退出。")
                if colab_health()["status"] == "ok":
                    with self._lock:
                        if not cancel.is_set():
                            if process.poll() is not None:
                                raise RuntimeError("Colab 隧道已退出。")
                            self._phase = "ready"
                    return
                cancel.wait(min(2, max(0, deadline - time.monotonic())))
            if not cancel.is_set():
                raise RuntimeError(
                    f"等待 Colab 模型就绪超时（{self.LOAD_TIMEOUT} 秒）。"
                )
        except Exception as exc:
            with self._lock:
                if not cancel.is_set():
                    self._phase = "error"
                    if isinstance(exc, subprocess.TimeoutExpired):
                        self._last_error = (
                            f"Colab CLI 启动超时（{self.START_TIMEOUT} 秒）。"
                        )
                    elif isinstance(exc, RuntimeError):
                        self._last_error = str(exc)
                    else:
                        self._last_error = "无法启动 Colab CLI 或本地隧道。"
                    try:
                        self._close_tunnel_locked()
                    except (OSError, subprocess.TimeoutExpired):
                        self._last_error += " 本地隧道清理失败，请重试释放 GPU。"

    def stop(self) -> str:
        with self._lock:
            if self._phase in self.BUSY:
                return "busy"
            can_stop_remote = self.available()
            if not can_stop_remote and self._tunnel is None:
                return "unavailable"
            self._phase = "stopping"
            self._last_error = None
        try:
            with self._lock:
                self._close_tunnel_locked()
            if can_stop_remote:
                result = self._run("stop", "--session", "qwen-img", timeout=60)
                status = "stopped" if result.returncode == 0 else "failed"
            else:
                status = "unavailable"
        except subprocess.TimeoutExpired:
            status = "timeout"
        except OSError:
            status = "failed"
        with self._lock:
            if status == "stopped":
                self._phase = "idle"
                self._started_at = None
            else:
                self._phase = "error"
                self._last_error = {
                    "timeout": "Colab CLI 释放超时，请确认远端 GPU 状态。",
                    "failed": "Colab CLI 未确认释放 GPU。",
                    "unavailable": "已关闭本地隧道，但找不到用于释放 GPU 的 Colab CLI。",
                }[status]
        return status

    def logs(self) -> str:
        if not self.available():
            raise FileNotFoundError
        result = self._run("logs", "-n", "30", timeout=10, capture=True)
        if result.returncode:
            raise RuntimeError("Colab CLI 无法读取日志。")
        output = result.stdout or result.stderr or b""
        return "\n".join(output.decode("utf-8", errors="replace").splitlines()[-30:])[
            -24000:
        ]

    def usage(self) -> dict:
        if not self.available():
            raise FileNotFoundError
        result = self._run("usage", timeout=15, capture=True)
        if result.returncode:
            raise RuntimeError("Colab CLI 无法查询点数余额。")
        raw = (result.stdout or b"").decode("utf-8", errors="replace").strip()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise RuntimeError("Colab CLI 返回了无效的点数数据。")
        return data

    def _watchdog_command(self, command: str, *options: str) -> dict:
        if not self.available():
            raise FileNotFoundError
        result = self._run(
            command, "--session", "qwen-img", *options, timeout=15, capture=True
        )
        if result.returncode:
            raise RuntimeError("Colab CLI 未能完成看门狗操作。")
        lines = (result.stdout or b"").strip().splitlines()
        if len(lines) != 1:
            raise ValueError("Colab CLI 必须返回单行 JSON。")
        data = json.loads(lines[0])
        if not isinstance(data, dict):
            raise ValueError("Colab CLI 必须返回 JSON 对象。")
        return data

    def _watchdog_status(self, command: str, *options: str) -> dict:
        data = self._watchdog_command(command, *options)
        if type(data.get("alive")) is not bool:
            raise ValueError("看门狗状态缺少 alive 字段。")
        status = {key: data[key] for key in _WATCHDOG_FIELDS if key in data}
        for key, value in status.items():
            if value is None:
                continue
            if key == "gpu_name":
                valid = isinstance(value, str)
            elif key in {"alive", "in_grace", "cuda_ok", "runtime_addr_resolved"}:
                valid = type(value) is bool
            else:
                valid = type(value) in (int, float) and 0 <= value <= 2**53 - 1
            if not valid:
                raise ValueError(f"看门狗状态字段 {key} 无效。")
        return status

    def watchdog_status(self) -> dict:
        return self._watchdog_status("watchdog-status")

    def watchdog_extend(self, minutes: int) -> dict:
        if type(minutes) is not int or not 1 <= minutes <= 60:
            raise ValueError("续期分钟数须在 1 到 60 之间。")
        with self._extension_lock:
            return self._watchdog_status("watchdog-extend", "--minutes", str(minutes))

    def _send_heartbeat(self) -> None:
        try:
            if self._watchdog_command("heartbeat").get("ok") is not True:
                raise ValueError("Colab CLI 未确认心跳。")
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            log.debug("Colab 心跳未送达。")

    def touch_heartbeat(self) -> None:
        if self.cli is None:
            return
        with self._heartbeat_lock:
            now = time.monotonic()
            last = self._last_heartbeat
            if last is not None and now - last < self.HEARTBEAT_INTERVAL:
                return
            self._last_heartbeat = now
            threading.Thread(target=self._send_heartbeat, daemon=True).start()

    def shutdown(self) -> None:
        with self._lock:
            self._cancel.set()
            self._close_tunnel_locked()
            self._phase = "idle"
            self._started_at = None
            self._last_error = None


def colab_health() -> dict:
    # This operation cannot contact an address supplied by the browser or config.
    try:
        with httpx.Client(timeout=2.0, trust_env=False) as client:
            response = client.get("http://127.0.0.1:8000/health")
        response.raise_for_status()
        data = response.json()
    except (httpx.ConnectError, httpx.TimeoutException):
        return {"status": "unreachable"}
    except (httpx.HTTPError, ValueError):
        return {"status": "error"}
    if not isinstance(data, dict) or data.get("status") not in ("ok", "loading"):
        return {"status": "error"}
    return {
        "status": data["status"],
        **{
            key: data[key] for key in ("gpu", "model") if isinstance(data.get(key), str)
        },
    }


class StudioShareRuntime:
    """Manage temporary external /studio sharing via a configured local script."""

    def __init__(self, script: Path | None):
        self.script = script
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._info: dict = {}
        self._error: str | None = None

    def available(self) -> bool:
        return os.name == "nt" and self.script is not None and self.script.is_file()

    def _kill_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            if os.name == "nt":
                taskkill = (
                    Path(os.environ.get("SystemRoot", r"C:\Windows"))
                    / "System32"
                    / "taskkill.exe"
                )
                try:
                    subprocess.run(
                        [str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=5,
                        check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if proc.poll() is None:
                proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    def _state_locked(self) -> dict:
        running = self._proc is not None and self._proc.poll() is None
        if not running and self._proc is not None:
            self._proc = None
            self._info = {}
        return {
            "available": self.available(),
            "running": running,
            "url": self._info.get("url", "") if running else "",
            "username": self._info.get("username", "") if running else "",
            "password": self._info.get("password", "") if running else "",
            "max_images": self._info.get("max_images", 20) if running else 20,
            "error": self._error,
        }

    def status(self) -> dict:
        with self._lock:
            return self._state_locked()

    def start(
        self,
        upstream_port: int = 4000,
        max_images: int = 20,
        upstream_api_key: str = "",
    ) -> tuple[str, dict]:
        with self._lock:
            if not self.available():
                return "unavailable", self._state_locked()
            assert self.script is not None
            if self._proc is not None and self._proc.poll() is None:
                return "running", self._state_locked()
            self._error = None
            self._info = {}

            allowed = {
                "PATH",
                "PATHEXT",
                "SYSTEMROOT",
                "WINDIR",
                "USERPROFILE",
                "LOCALAPPDATA",
                "TEMP",
                "TMP",
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "NO_PROXY",
                "ALL_PROXY",
            }
            env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
            if upstream_api_key.strip():
                env["PROXY_API_KEY"] = upstream_api_key.strip()

            cmd = [
                sys.executable,
                "-u",
                "-I",
                str(self.script),
                "--upstream-port",
                str(upstream_port),
                "--max-images",
                str(max(1, min(int(max_images), 200))),
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=self.script.parent,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError:
                self._error = "无法启动分享代理进程。"
                return "failed", self._state_locked()
            self._proc = proc

        ready_event = threading.Event()
        parsed: list[dict] = []

        def _drain() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                if line.startswith("SHARE_READY_JSON:") and not parsed:
                    try:
                        parsed.append(
                            json.loads(line[len("SHARE_READY_JSON:") :].strip())
                        )
                    except ValueError:
                        pass
                    ready_event.set()
            ready_event.set()

        threading.Thread(target=_drain, daemon=True).start()
        ready_event.wait(timeout=28)

        with self._lock:
            if self._proc is not proc:
                return "stopped", self._state_locked()
            if proc.poll() is None and parsed and parsed[0].get("url"):
                self._info = parsed[0]
                self._error = None
                return "running", self._state_locked()
            self._kill_proc_locked()
            self._error = "未能获取到 Cloudflare 临时分享链接，请检查本机外网连接。"
            return "failed", self._state_locked()

    def stop(self) -> dict:
        with self._lock:
            self._kill_proc_locked()
            self._info = {}
            self._error = None
            return self._state_locked()

    def shutdown(self) -> None:
        self.stop()
