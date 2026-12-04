"""Exercise the bundled Colab control plane without WSL or a GPU lease."""

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

import prism_gateway as vp
from colab import qwen_image_cli as cli
from colab.assets import proxy_guard, watchdog
from colab.vram_budget import calculate_vram_budget


def fake_result(payload=None, *, output="", code=0):
    if payload is not None:
        output += "\n" + cli.RESULT + json.dumps(payload) + "\n"
    return subprocess.CompletedProcess([], code, stdout=output, stderr="")


def test_runtime_address_priority_and_proc_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("TBE_RUNTIME_ADDR", "env.local:8080")
    process = tmp_path / "42"
    process.mkdir()
    (process / "environ").write_bytes(b"OTHER=x\0TBE_RUNTIME_ADDR=proc.local:9876\0")
    assert (
        watchdog.runtime_address({"runtime_addr": "config.local:1234"}, tmp_path)
        == "config.local:1234"
    )
    assert watchdog.runtime_address({}, tmp_path) == "env.local:8080"
    monkeypatch.delenv("TBE_RUNTIME_ADDR")
    assert (
        watchdog.runtime_address({"runtime_addr": "invalid/path"}, tmp_path)
        == "proc.local:9876"
    )


@pytest.fixture
def lease(tmp_path):
    config = {
        "deadline_epoch": 9000,
        "idle_timeout_s": 1800,
        "grace_s": 300,
        "poll_s": 15,
    }
    (tmp_path / "watchdog.json").write_text(json.dumps(config))
    mark = tmp_path / "heartbeat"
    mark.touch()
    os.utime(mark, (1000, 1000))
    return tmp_path, config


def test_release_tracks_and_grace_hook_only_once(lease, monkeypatch):
    root, config = lease
    hook = []
    config["grace_cmd"] = ["hook", "argument"]
    monkeypatch.setattr(watchdog, "gpu_is_idle", lambda: False)
    monkeypatch.setattr(
        watchdog.subprocess, "run", lambda *args, **kwargs: hook.append(args)
    )
    assert watchdog.release_reason(root, config, 8699) is None
    assert not (root / "in_grace").exists()
    assert watchdog.release_reason(root, config, 8700) is None
    assert watchdog.release_reason(root, config, 8800) is None
    assert (root / "in_grace").read_text() == "9000"
    assert hook == [(["hook", "argument"],)]
    assert watchdog.release_reason(root, config, 9000) == "deadline"
    monkeypatch.setattr(watchdog, "gpu_is_idle", lambda: True)
    assert watchdog.release_reason(root, config, 2799) is None
    assert watchdog.release_reason(root, config, 2800) == "idle"
    assert not (root / "in_grace").exists()


def test_gpu_idle_requires_all_samples_or_absent_nvidia_smi(monkeypatch):
    monkeypatch.setattr(watchdog, "_gpu_query", lambda fields: [["4"], ["5"]])
    assert not watchdog.gpu_is_idle()
    monkeypatch.setattr(watchdog, "_gpu_query", lambda fields: [["4"], ["0"]])
    assert watchdog.gpu_is_idle()

    def unavailable(fields):
        raise FileNotFoundError

    monkeypatch.setattr(watchdog, "_gpu_query", unavailable)
    assert watchdog.gpu_is_idle()

    def failed(fields):
        raise subprocess.CalledProcessError(1, "nvidia-smi")

    monkeypatch.setattr(watchdog, "_gpu_query", failed)
    assert not watchdog.gpu_is_idle()


def test_watchdog_hot_reloads_and_posts_at_most_three_times(lease, monkeypatch):
    root, config = lease
    attempts = []
    waits = []
    monkeypatch.setattr(watchdog, "runtime_address", lambda cfg: "runtime:1234")

    def post(address):
        attempts.append(address)
        raise OSError("mock transport failure")

    def sleep(seconds):
        waits.append(seconds)
        if seconds == 15:
            config["deadline_epoch"] = 1500
            watchdog.write_atomic(root / "watchdog.json", json.dumps(config).encode())

    monkeypatch.setattr(watchdog, "post_unassign", post)
    monkeypatch.setattr(
        watchdog, "time", SimpleNamespace(time=lambda: 1500, sleep=sleep)
    )
    assert watchdog.run(root) == 1
    assert attempts == ["runtime:1234"] * 3
    assert waits == [15, 1, 2]
    assert (root / "releasing").exists()


def test_unassign_is_post_to_runtime_not_via_environment_proxy(monkeypatch):
    class Reply:
        def __enter__(self):
            pass

        def __exit__(self, *exc):
            pass

    def open_request(request, timeout):
        assert request.full_url == "http://runtime:1234/unassign"
        assert request.get_method() == "POST"
        assert timeout == 2
        return Reply()

    def opener(proxy, redirect):
        assert proxy.proxies == {}
        assert isinstance(redirect, watchdog.NoRedirect)
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(watchdog, "build_opener", opener)
    watchdog.post_unassign("runtime:1234")


def test_watchdog_renewal_caps_remaining_time_and_cannot_revive_lease(
    lease, monkeypatch
):
    root, config = lease
    config["deadline_epoch"] = 21000
    watchdog.write_atomic(root / "watchdog.json", json.dumps(config).encode())
    monkeypatch.setattr(watchdog, "_pid", lambda root: 123)
    monkeypatch.setattr(watchdog, "gpu_status", lambda: {})
    monkeypatch.setattr(watchdog, "runtime_address", lambda config: None)
    monkeypatch.setattr(watchdog, "time", SimpleNamespace(time=lambda: 1500))
    status = watchdog.extend(root, 120)
    assert status["deadline_epoch"] == 23100
    assert status["remaining_s"] == 21600
    assert (root / "heartbeat").stat().st_mtime > 1000
    assert watchdog.heartbeat(root) == {"ok": True}
    for minutes in (0, 121, True):
        with pytest.raises(ValueError):
            watchdog.extend(root, minutes)
    (root / "releasing").touch()
    with pytest.raises(ValueError):
        watchdog.extend(root, 10)


def test_arm_uses_vm_clock_and_detaches_without_resetting_existing_deadline(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(watchdog, "_pid", lambda root: None)
    now = [10000]
    monkeypatch.setattr(watchdog, "time", SimpleNamespace(time=lambda: now[0]))
    starts = []

    def launch(args, **kwargs):
        starts.append((args, kwargs))
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(watchdog.subprocess, "Popen", launch)
    watchdog.arm(tmp_path, 7200, 1800, 300)
    assert watchdog.read_config(tmp_path)["deadline_epoch"] == 17200
    now[0] = 13000
    watchdog.arm(tmp_path, 7200, 1800, 300)
    assert watchdog.read_config(tmp_path)["deadline_epoch"] == 17200
    assert (tmp_path / "watchdog.pid").read_text() == "123"
    assert all(
        options["start_new_session"] and options["close_fds"] for _, options in starts
    )


def test_allocation_entry_points_are_blocked_and_read_operations_survive():
    class Client:
        def assign(self):
            pytest.fail("implicit allocation happened")

        def _post_assignment(self):
            pytest.fail("implicit allocation happened")

        def list_assignments(self):
            return ["named"]

    proxy_guard.block_allocations(Client)
    for action in (Client().assign, Client()._post_assignment):
        with pytest.raises(proxy_guard.ImplicitAllocationDenied):
            action()
    assert Client().list_assignments() == ["named"]
    with pytest.raises(RuntimeError):
        proxy_guard.block_allocations(object)


def test_tunnel_uses_guard_and_only_explicit_identity(monkeypatch):
    captured = []

    def run(*args, **kwargs):
        captured.append(args)
        return fake_result()

    monkeypatch.setattr(cli, "run_wsl", run)
    monkeypatch.delenv("COLAB_SSH_KEY", raising=False)
    assert cli.main(["tunnel"]) == 0
    assert "-i" not in captured[-1]
    assert "127.0.0.1:8000:127.0.0.1:8000" in captured[-1]
    command = next(arg for arg in captured[-1] if arg.startswith("ProxyCommand="))
    assert "proxy_guard.py" in command and "ssh --proxy-mode -s qwen-img" in command
    monkeypatch.setenv("COLAB_SSH_KEY", "/home/demo/key name")
    assert cli.main(["tunnel"]) == 0
    assert captured[-1][-3:] == ("-i", "/home/demo/key name", "root@colab")
    assert "/home/demo/key name" in next(
        arg for arg in captured[-1] if arg.startswith("ProxyCommand=")
    )


@pytest.mark.parametrize(
    "result",
    [
        fake_result(output="Exited successfully without a marker"),
        fake_result({"ok": False}),
        fake_result({"ok": True}, code=1),
        fake_result({"ok": True}, output=cli.RESULT + '{"ok":true}'),
    ],
)
def test_remote_command_requires_exactly_one_success_marker(result):
    with pytest.raises((ValueError, RuntimeError)):
        cli._result(result)


@pytest.mark.parametrize(
    ("arguments", "payload"),
    [
        (
            ["watchdog-status"],
            {"alive": True, "remaining_s": 60, "vram_total_mib": 24000},
        ),
        (
            ["watchdog-extend", "--minutes", "120"],
            {"alive": True, "remaining_s": 21600},
        ),
        (["heartbeat"], {"ok": True}),
    ],
)
def test_cli_prints_only_one_json_line(monkeypatch, capsys, arguments, payload):
    def run(*command, input, timeout):
        assert command[-5:] == ("exec", "-s", "qwen-img", "--timeout", "12")
        assert "proxy_guard.py" in command[-6]
        assert timeout == 12
        compile(input, "<remote watchdog>", "exec")
        return fake_result({"ok": True, "payload": payload}, output="CLI progress")

    monkeypatch.setattr(cli, "run_wsl", run)
    assert cli.main(arguments) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == payload


def test_failed_status_stays_json_and_failed_heartbeat_is_not_acknowledged(
    monkeypatch, capsys
):
    monkeypatch.setattr(cli, "run_wsl", lambda *a, **kw: fake_result(code=1))
    assert cli.main(["watchdog-status"]) == 0
    assert json.loads(capsys.readouterr().out) == {"alive": False}
    assert cli.main(["heartbeat"]) == 1
    assert json.loads(capsys.readouterr().out) == {"ok": False}


def test_stop_verifies_original_endpoint_even_after_name_is_deleted(
    monkeypatch, capsys
):
    snapshots = iter(
        [
            ({"qwen-img": "owned", "other": "unrelated"}, {"owned", "unrelated"}),
            ({"other": "unrelated"}, {"owned", "unrelated"}),
            ({"other": "unrelated"}, {"owned", "unrelated"}),
        ]
    )
    monkeypatch.setattr(cli, "_inventory", lambda: next(snapshots))
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        return fake_result()

    monkeypatch.setattr(cli, "run_wsl", run)
    assert cli.main(["stop"]) == 1
    assert calls[0][-3:] == ("stop", "-s", "qwen-img")
    assert calls[1][-2:] == ("release-endpoint", "owned")
    assert "confirmed" not in capsys.readouterr().out


def test_stop_timeout_still_verifies_release(monkeypatch):
    snapshots = iter([({"qwen-img": "owned"}, {"owned"}), ({}, set())])
    monkeypatch.setattr(cli, "_inventory", lambda: next(snapshots))

    def run(*args, **kwargs):
        assert args[-3:] == ("stop", "-s", "qwen-img")
        raise subprocess.TimeoutExpired("stop", 10)

    monkeypatch.setattr(cli, "run_wsl", run)
    assert cli.main(["stop"]) == 0


def test_exec_forwards_timeout_to_colab_exec(monkeypatch):
    calls = []

    def run(*command, input, timeout):
        calls.append((command, input, timeout))
        return fake_result({"ok": True, "done": True})

    monkeypatch.setattr(cli, "run_wsl", run)
    assert cli._exec("qwen-img", "print(1)", timeout=100) == {"ok": True, "done": True}
    assert len(calls) == 1
    command, code, timeout = calls[0]
    assert command[-5:] == ("exec", "-s", "qwen-img", "--timeout", "100")
    assert code == "print(1)"
    assert timeout == 100


def test_proxy_guard_release_endpoint_prunes_stale_store_entries(monkeypatch):
    class Client:
        def assign(self):
            pass

    entries = {
        "qwen-img": SimpleNamespace(endpoint="ep-1"),
        "stale-copy": SimpleNamespace(endpoint="ep-1"),
        "other": SimpleNamespace(endpoint="ep-2"),
    }
    unassigned = []
    removed = []

    fake_store = SimpleNamespace(
        list=lambda: dict(entries),
        remove=lambda name: (removed.append(name), entries.pop(name, None)),
    )
    fake_state = SimpleNamespace(
        client=SimpleNamespace(unassign=lambda ep: unassigned.append(ep)),
        store=fake_store,
    )
    monkeypatch.setitem(sys.modules, "colab_cli", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "colab_cli.client", SimpleNamespace(Client=Client))
    monkeypatch.setitem(
        sys.modules, "colab_cli.common", SimpleNamespace(state=fake_state)
    )
    proxy_guard.main(["release-endpoint", "ep-1"])
    assert unassigned == ["ep-1"]
    assert sorted(removed) == ["qwen-img", "stale-copy"]
    assert list(entries.keys()) == ["other"]


def test_failed_boot_releases_only_new_owned_runtime(monkeypatch):
    snapshots = iter([({}, set()), ({"qwen-img": "owned"}, {"owned"})])
    monkeypatch.setattr(cli, "_inventory", lambda: next(snapshots))
    monkeypatch.setattr(cli, "run_wsl", lambda *a, **kw: fake_result())
    released = []
    monkeypatch.setattr(cli, "_release_owned", lambda *args: released.append(args))
    sources = []

    def execute(session, code, timeout):
        compile(code, "<remote boot>", "exec")
        sources.append(code)
        return {"ok": True}  # Remote boot failed to confirm CUDA0 and port.

    monkeypatch.setattr(cli, "_exec", execute)
    assert cli.main(["start"]) == 1
    assert len(sources) == 2 and "lease['arm'](root, 7200, 1800, 300)" in sources[0]
    assert "device='cuda:0'" in sources[1]
    assert released == [("qwen-img", "owned")]


def test_vram_budget_uses_97_percent_and_downgrades_to_q8():
    fits = calculate_vram_budget(24000, 18000)
    assert fits["usable_mib"] == 23280
    assert fits["weight_overhead_mib"] == 900
    assert fits["kv_dtype"] == "f16" and fits["fits"]
    tight = calculate_vram_budget(24000, 20000)
    assert tight["kv_dtype"] == "q8_0" and tight["fits"]
    assert tight["kv_cache_mib"] == 544
    assert not calculate_vram_budget(24000, 23000)["fits"]


@pytest.mark.parametrize(
    ("variable", "filename"),
    [
        ("COLAB_CLI_PATH", "qwen_image_cli.py"),
        ("STUDIO_SHARE_SCRIPT_PATH", "share_studio.py"),
    ],
)
def test_bundled_paths_are_default_and_explicit_blank_disables(
    monkeypatch, variable, filename
):
    monkeypatch.delenv(variable, raising=False)
    assert (
        vp._bundled_colab_script(variable, filename)
        == vp.WEB_ROOT.parent / "colab" / filename
    )
    assert vp._bundled_colab_script(variable, filename).is_file()
    monkeypatch.setenv(variable, " ")
    assert vp._bundled_colab_script(variable, filename) is None
    monkeypatch.setenv(variable, "custom/helper.py")
    assert (
        vp._bundled_colab_script(variable, filename)
        == vp.WEB_ROOT.parent / "custom" / "helper.py"
    )


def test_colab_child_receives_only_its_own_settings(monkeypatch):
    monkeypatch.setenv("COLAB_SSH_KEY", "/home/demo/key")
    monkeypatch.setenv("COLAB_BIN", "/home/demo/bin/colab")
    monkeypatch.setenv("PROXY_API_KEY", "test-only")
    monkeypatch.setenv("COLAB_IMAGE_API_KEY", "test-only")
    runtime = vp.ColabRuntime(vp.WEB_ROOT.parent / "colab" / "qwen_image_cli.py")
    assert runtime._command("watchdog-status")[:2] == [sys.executable, "-I"]
    env = runtime._options()["env"]
    assert env["COLAB_SSH_KEY"] == "/home/demo/key"
    assert env["COLAB_BIN"] == "/home/demo/bin/colab"
    assert "PROXY_API_KEY" not in env and "COLAB_IMAGE_API_KEY" not in env
