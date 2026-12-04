import json
import os
import queue
import re
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import provider_control as control
import prism_gateway as vp
from conftest import local_test_client

BASE = "http://127.0.0.1:4000"
ORIGIN = {"Origin": BASE}
HEALTH, START, STOP, LOGS = (
    "/local/colab-" + name for name in ("health", "start", "stop", "logs")
)
WATCHDOG = "/local/colab-watchdog"
EXTEND = f"{WATCHDOG}/extend"


class Tunnel:
    pid = 1234

    def __init__(self, calls):
        self.calls = calls
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.calls.append("terminate")
        self.returncode = 0

    def wait(self, timeout):
        self.calls.append("wait")
        return self.returncode


def test_optional_colab_scripts(tmp_path):
    script = tmp_path / "external helper.py"
    script.touch()
    assert control.configured_script(" ", tmp_path) is None
    assert control.configured_script(script.name, tmp_path) == script
    assert control.configured_script(str(script), tmp_path / "other") == script
    assert control.ColabRuntime(script).available() is (os.name == "nt")
    assert control.StudioShareRuntime(script).available() is (os.name == "nt")
    assert not control.ColabRuntime(script.with_name("missing.py")).available()
    assert not control.StudioShareRuntime(None).available()
    health = control.ColabRuntime(None).health({"status": "ok"})
    assert health["status"] == "ok"
    assert not health["colab_control_available"]


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    runtime = control.ColabRuntime(tmp_path / "qwen_image_cli.py")
    monkeypatch.setattr(runtime, "available", lambda: True)
    monkeypatch.setattr(vp, "COLAB_RUNTIME", runtime)
    return runtime


def test_watchdog_status_redacts_extra_fields_and_measures_vram(runtime, monkeypatch):
    def run(*args, **kwargs):
        assert args == ("watchdog-status", "--session", "qwen-img")
        assert kwargs == {"timeout": 15, "capture": True}
        data = {
            "alive": True,
            "remaining_s": 600,
            "vram_total_mib": 81920,
            "vram_used_mib": 69800,
            "runtime_addr": "internal-address",
            "agent_guardrail_locked": False,
        }
        return SimpleNamespace(returncode=0, stdout=json.dumps(data).encode())

    monkeypatch.setattr(runtime, "_run", run)
    with local_test_client(vp.app) as client:
        response = client.get(WATCHDOG)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    data = response.json()
    assert data["alive"] and data["remaining_s"] == 600
    assert data["agent_guardrail_locked"] is True
    assert "runtime_addr" not in data
    assert data["vram_budget"] == {
        "total_mib": 81920,
        "usable_mib": 79462,
        "reserved_mib": 2458,
        "used_mib": 69800,
        "headroom_mib": 9662,
        "fits": True,
        "driver_mib": None,
        "fixed_mib": None,
        "weights_mib": None,
        "kv_cache_mib": None,
        "kv_dtype": None,
    }


@pytest.mark.parametrize("route", [WATCHDOG, EXTEND])
def test_watchdog_requires_local_origin(runtime, monkeypatch, route):
    def unexpected(*args, **kwargs):
        pytest.fail("Rejected request reached the CLI")

    monkeypatch.setattr(runtime, "_run", unexpected)
    method = "GET" if route == WATCHDOG else "POST"
    for peer, origin in (("192.0.2.10", BASE), ("127.0.0.1", "https://example.test")):
        with local_test_client(vp.app, peer=peer) as client:
            response = client.request(method, route, headers={"Origin": origin})
            assert response.status_code == 403
            assert response.headers["Cache-Control"] == "no-store"
    if method == "POST":
        with local_test_client(vp.app) as client:
            assert client.post(route).status_code == 403


@pytest.mark.parametrize("route", [WATCHDOG, EXTEND])
@pytest.mark.parametrize(
    "failure, expected",
    [
        (FileNotFoundError(), 503),
        (subprocess.TimeoutExpired("private CLI path", 15), 504),
        (RuntimeError("private CLI path"), 502),
    ],
)
def test_watchdog_cli_errors_are_mapped(runtime, monkeypatch, route, failure, expected):
    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(runtime, "_run", fail)
    with local_test_client(vp.app) as client:
        method = "GET" if route == WATCHDOG else "POST"
        response = client.request(method, route, headers=ORIGIN)
    assert response.status_code == expected
    assert response.headers["Cache-Control"] == "no-store"
    assert "private CLI path" not in response.text


@pytest.mark.parametrize(
    "output",
    [b'warning\n{"alive":true}', b'{"alive":1}', b'{"alive":true,"remaining_s":NaN}'],
)
def test_watchdog_rejects_invalid_cli_output(runtime, monkeypatch, output):
    monkeypatch.setattr(
        runtime, "_run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=output)
    )
    with local_test_client(vp.app) as client:
        assert client.get(WATCHDOG).status_code == 502


def test_watchdog_extend_only_accepts_bounded_integer_minutes(runtime, monkeypatch):
    calls = []

    def run(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(
            returncode=0, stdout=b'{"alive":true,"remaining_s":3600}'
        )

    monkeypatch.setattr(runtime, "_run", run)
    with local_test_client(vp.app) as client:
        for body in (
            {"minutes": 0},
            {"minutes": 61},
            {"minutes": True},
            {"minutes": "30"},
            {"cancelled": True},
            [],
        ):
            assert client.post(EXTEND, json=body, headers=ORIGIN).status_code == 400
        assert client.post(EXTEND, content="{", headers=ORIGIN).status_code == 400
        assert (
            client.post(EXTEND, content=" " * 1025, headers=ORIGIN).status_code == 400
        )
        assert not calls
        response = client.post(EXTEND, headers=ORIGIN)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {
            "alive": True,
            "remaining_s": 3600,
            "agent_guardrail_locked": True,
        }
        assert (
            client.post(EXTEND, json={"minutes": 60}, headers=ORIGIN).status_code == 200
        )
    assert calls == [
        (
            ("watchdog-extend", "--session", "qwen-img", "--minutes", value),
            {"timeout": 15, "capture": True},
        )
        for value in ("30", "60")
    ]


def test_heartbeat_runs_in_background_and_throttles_failures(runtime, monkeypatch):
    clock = [0.0]
    calls = queue.Queue()
    release = threading.Event()
    main_thread = threading.current_thread()

    def run(*args, **kwargs):
        assert threading.current_thread() is not main_thread
        calls.put((args, kwargs))
        assert release.wait(5)
        raise subprocess.TimeoutExpired("heartbeat", 15)

    monkeypatch.setattr(control, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(runtime, "_run", run)
    try:
        runtime.touch_heartbeat()
        expected = (
            ("heartbeat", "--session", "qwen-img"),
            {"timeout": 15, "capture": True},
        )
        assert calls.get(timeout=2) == expected
        clock[0] = 59.9
        runtime.touch_heartbeat()
        clock[0] = 60.0
        runtime.touch_heartbeat()
        assert calls.get(timeout=2) == expected
        assert calls.empty()
    finally:
        release.set()


def test_async_start_conflicts_until_ready_and_stop_cleans_tunnel(runtime, monkeypatch):
    can_launch = threading.Event()
    probing = threading.Event()
    can_finish = threading.Event()
    finished = threading.Event()
    calls = []
    tunnel = Tunnel(calls)
    worker = runtime._start_worker

    def start_worker(cancel):
        try:
            worker(cancel)
        finally:
            finished.set()

    def fake_run(command, **kwargs):
        if "/T" in command:
            assert command[-4:] == ["/PID", str(tunnel.pid), "/T", "/F"]
            tunnel.terminate()
        elif command[3] == "start":
            assert kwargs["timeout"] == 360
            assert can_launch.wait(5)
        else:
            assert command[3:] == ["stop", "--session", "qwen-img"]
            assert tunnel.poll() == 0
            assert runtime.health({"status": "unreachable"})["phase"] == "stopping"
            calls.append("remote-stop")
        return SimpleNamespace(returncode=0)

    def fake_popen(command, **kwargs):
        assert command[3:] == ["tunnel", "--port", "8000"]
        return tunnel

    def model_health():
        probing.set()
        assert can_finish.wait(5)
        return {"status": "ok", "gpu": "NVIDIA L4", "model": "qwen-image-2.1"}

    monkeypatch.setattr(control.subprocess, "run", fake_run)
    monkeypatch.setattr(control.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(runtime, "_start_worker", start_worker)
    monkeypatch.setattr(control, "colab_health", model_health)
    monkeypatch.setattr(vp, "colab_health", lambda: {"status": "unreachable"})
    with local_test_client(vp.app) as client:
        response = client.post(START, headers=ORIGIN)
        assert response.status_code == 202
        assert response.json()["phase"] == "starting"
        assert response.json()["started_at"]
        assert client.post(START, headers=ORIGIN).status_code == 409
        assert client.post(STOP, headers=ORIGIN).status_code == 409
        can_launch.set()
        assert probing.wait(5)
        assert client.get(HEALTH).json()["phase"] == "loading_model"
        assert client.get(HEALTH).json()["tunnel_running"] is True
        can_finish.set()
        assert finished.wait(5)
        response = client.post(START, headers=ORIGIN)
        assert response.status_code == 200
        assert response.json()["phase"] == "ready"
        assert client.post(STOP, headers=ORIGIN).json() == {"status": "stopped"}
        state = client.get(HEALTH).json()
        assert state["phase"] == "idle"
        assert not state["tunnel_running"] and state["started_at"] is None
    assert calls == ["terminate", "wait", "remote-stop"]


@pytest.mark.parametrize("failure", ["start_timeout", "load_timeout", "tunnel_exit"])
def test_start_failures_record_error_and_clean_tunnel(runtime, monkeypatch, failure):
    calls = []
    tunnel = Tunnel(calls)
    if failure == "tunnel_exit":
        tunnel.returncode = 1

    def run(command, **kwargs):
        if "/T" in command:
            tunnel.terminate()
        elif failure == "start_timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(control.subprocess, "run", run)
    monkeypatch.setattr(control.subprocess, "Popen", lambda *args, **kw: tunnel)
    monkeypatch.setattr(control, "colab_health", lambda: {"status": "loading"})
    if failure == "load_timeout":
        monkeypatch.setattr(runtime, "LOAD_TIMEOUT", 0)
    runtime._start_worker(runtime._cancel)
    state = runtime.health({"status": "unreachable"})
    assert state["phase"] == "error"
    assert state["last_error"]
    assert not state["tunnel_running"]
    if failure == "load_timeout":
        assert calls == ["terminate", "wait"]


def test_lifespan_closes_tunnel_without_releasing_gpu(runtime, monkeypatch):
    calls = []
    tunnel = Tunnel(calls)
    runtime._tunnel = tunnel

    def fake_run(command, **kwargs):
        assert "/T" in command
        tunnel.terminate()

    monkeypatch.setattr(control.subprocess, "run", fake_run)
    with local_test_client(vp.app):
        assert tunnel.poll() is None
    assert tunnel.poll() == 0
    assert runtime._tunnel is None
    assert calls == ["terminate", "wait"]


def test_logs_and_same_origin_protection(runtime, monkeypatch):
    def fake_run(command, **kwargs):
        assert command[3:] == ["logs", "-n", "30"]
        assert kwargs["timeout"] == 10
        return SimpleNamespace(returncode=0, stdout="模型加载中".encode(), stderr=b"")

    monkeypatch.setattr(control.subprocess, "run", fake_run)
    with local_test_client(vp.app) as client:
        assert client.post(START).status_code == 403
        assert (
            client.post(START, headers={"Origin": "https://other.invalid"}).status_code
            == 403
        )
        assert (
            client.get(LOGS, headers={"Origin": "https://other.invalid"}).status_code
            == 403
        )
        assert client.get(LOGS).json() == {"logs": "模型加载中"}
    with local_test_client(vp.app, peer="192.0.2.4") as client:
        assert client.get(LOGS).status_code == 403
        assert client.get(HEALTH).status_code == 403
        assert client.post(START, headers=ORIGIN).status_code == 403


def test_console_routes_share_index_and_serve_assets(monkeypatch, tmp_path):
    web = Path(vp.__file__).with_name("web")
    dist = web / "dist"
    with local_test_client(vp.app) as client:
        if (dist / "index.html").is_file():
            index = (dist / "index.html").read_bytes()
            for path in (
                "/dashboard",
                "/studio",
                "/model-settings",
                "/settings?tab=pricing",
            ):
                assert client.get(path).content == index
            for asset in re.findall(
                r'["\'](/assets/[^"\']+)["\']', index.decode("utf-8")
            ):
                assert client.get(asset).status_code == 200
        monkeypatch.setattr(vp, "WEB_ROOT", tmp_path)
        for name in ("dashboard.html", "model-settings.html"):
            (tmp_path / name).write_text(name, encoding="utf-8")
        assert client.get("/dashboard").text == "dashboard.html"
        assert client.get("/model-settings").text == "model-settings.html"
        assert client.get("/studio").status_code == 503
