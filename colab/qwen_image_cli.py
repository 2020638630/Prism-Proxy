"""Windows/WSL2 controller for Prism's named Colab image runtime."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

WORK_DIR = Path(__file__).resolve().parent
REMOTE_ROOT = "/root/.colab-playground"
RESULT = "__CPG_RESULT__ "
SESSION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
# pip/uv install the official `colab` launcher with the tool environment's Python
# in its shebang. Use that interpreter so the guard patches the actual client.
GUARDED_LAUNCHER = (
    'set -eu; entry=$(command -v -- "$1"); shift; IFS= read -r launcher < "$entry"; '
    """case "$launcher" in '#!/'*) interpreter=${launcher:2};; """
    "*) echo 'Colab CLI requires a Python console-script launcher.' >&2; exit 1;; esac; "
    """case "$interpreter" in '/usr/bin/env python3') interpreter=$(command -v python3);; """
    """*' '*) echo 'Unsupported Colab CLI launcher shebang.' >&2; exit 1;; esac; """
    'exec "$interpreter" -I "$@"'
)


def _bin():
    return os.getenv("COLAB_BIN", "").strip() or "/root/.local/bin/colab"


def win_to_wsl_path(path: Path) -> str:
    resolved = path.resolve()
    if not resolved.drive:
        return resolved.as_posix()
    drive = resolved.drive.rstrip(":").lower()
    if len(drive) != 1:
        raise ValueError("Colab CLI files must be on a drive accessible from WSL.")
    return "/mnt/" + drive + resolved.as_posix()[2:]


def run_wsl(*args, input=None, capture=True, timeout=None):
    distro = os.getenv("COLAB_WSL_DISTRO", "").strip() or "Ubuntu-22.04"
    return subprocess.run(
        ["wsl.exe", "-d", distro, "--exec", *args],
        input=input,
        capture_output=capture,
        timeout=timeout,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _guard_args(*args):
    return (
        "bash",
        "-c",
        GUARDED_LAUNCHER,
        "prism-colab-guard",
        _bin(),
        win_to_wsl_path(WORK_DIR / "assets" / "proxy_guard.py"),
        *args,
    )


def _checked(result, operation):
    if result.returncode:
        raise RuntimeError(f"Colab CLI operation failed: {operation}")
    return result


def _result(result):
    _checked(result, "structured command")
    markers = [
        line[len(RESULT) :]
        for line in (result.stdout or "").splitlines()
        if line.startswith(RESULT)
    ]
    if len(markers) != 1:
        raise ValueError("Colab CLI did not return exactly one result marker.")
    data = json.loads(markers[0])
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise ValueError("Colab did not confirm the operation.")
    return data


def _exec(session, code, timeout=12):
    return _result(
        run_wsl(
            *_guard_args("exec", "-s", session, "--timeout", str(timeout)),
            input=code,
            timeout=timeout,
        )
    )


def _inventory():
    data = _result(run_wsl(*_guard_args("inventory"), timeout=12))
    named, active = data["named"], data["active"]
    if (
        not isinstance(named, dict)
        or not isinstance(active, list)
        or not all(isinstance(value, str) and value for value in active)
        or not all(isinstance(value, str) and value for value in named.values())
    ):
        raise ValueError("Invalid Colab assignment inventory.")
    return named, set(active)


def _release_owned(session, endpoint):
    # Stop by local session name first, then verify release against the exact
    # backend endpoint even if the CLI deletes its local name.
    try:
        run_wsl(_bin(), "stop", "-s", session, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass  # A timed-out command might already have released the runtime.
    named, active = _inventory()
    if endpoint in active:
        if any(name != session and value == endpoint for name, value in named.items()):
            raise RuntimeError(
                "The original endpoint belongs to a different named session."
            )
        try:
            run_wsl(*_guard_args("release-endpoint", endpoint), timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            pass
        _, active = _inventory()
    if endpoint in active:
        raise RuntimeError("Colab still reports the runtime as active after release.")


def _arm_code(args):
    files = {
        filename: base64.b64encode((WORK_DIR / filename).read_bytes()).decode("ascii")
        for filename in (
            "assets/watchdog.py",
            "qwen_image_server.py",
            "remote_qwen_image.py",
        )
    }
    return f"""
import base64, json, runpy
from pathlib import Path
root = Path({REMOTE_ROOT!r})
root.mkdir(mode=0o700, parents=True, exist_ok=True)
root.chmod(0o700)
workspace = Path('/content/workspace')
workspace.mkdir(parents=True, exist_ok=True)
workspace.chmod(0o700)
sources = {files!r}
script = root / 'watchdog.py'
if not script.exists():
    script.write_bytes(base64.b64decode(sources['assets/watchdog.py']))
lease = runpy.run_path(str(script))
lease['arm'](root, {args.deadline_s!r}, {args.idle_s!r}, {args.grace_s!r})
snapshot = lease['status'](root)
if not snapshot['alive'] or snapshot.get('remaining_s', 0) <= 0 or not snapshot['runtime_addr_resolved']:
    raise RuntimeError('The watchdog could not arm a live runtime lease')
for name in ('qwen_image_server.py', 'remote_qwen_image.py'):
    lease['write_atomic'](workspace / name, base64.b64decode(sources[name]))
print({RESULT!r} + json.dumps({{"ok": True}}))
"""


SERVER_BOOT = r"""
import json, os, runpy, subprocess, sys, time
from pathlib import Path
root = Path('/root/.colab-playground')
lease = runpy.run_path(str(root / 'watchdog.py'))
lease['_live_config'](root, time.time())
env = os.environ.copy()
env['LD_LIBRARY_PATH'] = env.get('LD_LIBRARY_PATH', '') + ':/usr/lib64-nvidia'
env['PORT'] = '8000'
env['QWEN_IMAGE_REQUIRE_CUDA'] = '1'
key_file = Path('/content/workspace/.prism-server-key')
if key_file.is_file():
    key_file.chmod(0o600)
    env['QWEN_IMAGE_API_KEY'] = key_file.read_text(encoding='utf-8').strip()
subprocess.run(
    ['bash', '-c', 'export LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}:/usr/lib64-nvidia"; exec "$@"',
     'prism-cuda', sys.executable, '-c',
     "import torch; torch.empty(1, device='cuda:0')"],
    check=True, timeout=25, capture_output=True,
)
lease['record_cuda'](root)
if subprocess.run(
    [sys.executable, '-c', 'import fastapi, uvicorn'],
    capture_output=True, check=False,
).returncode:
    subprocess.run(
        [sys.executable, '-m', 'pip', 'install', '-q', 'fastapi', 'uvicorn', 'pydantic'],
        check=True, timeout=65, capture_output=True,
    )
lease['_live_config'](root, time.time())
workspace = Path('/content/workspace')
server = workspace / 'qwen_image_server.py'
pid_file = root / 'image-server.pid'
try:
    pid = int(pid_file.read_text())
    running = pid > 1 and os.fsencode(server) in (Path('/proc') / str(pid) / 'cmdline').read_bytes().split(b'\0')
except (OSError, ValueError):
    running = False
if not running:
    with open('/content/qwen_server.log', 'ab') as output:
        child = subprocess.Popen(
            [sys.executable, '-u', str(server)],
            cwd=workspace, env=env, stdin=subprocess.DEVNULL, stdout=output,
            stderr=subprocess.STDOUT, start_new_session=True, close_fds=True,
        )
    lease['write_atomic'](pid_file, str(child.pid).encode('ascii'))
    time.sleep(0.2)
    if child.poll() is not None:
        raise RuntimeError('The image server exited during startup')
print('__CPG_RESULT__ ' + json.dumps({'ok': True, 'port': 8000, 'cuda_ok': True}))
"""


def cmd_auth(_args):
    _checked(run_wsl(_bin(), "usage", capture=False), "auth")


def cmd_start(args):
    named, active = _inventory()
    endpoint = named.get(args.session)
    created = endpoint not in active
    try:
        if created:
            if active.difference(named.values()):
                raise RuntimeError(
                    "Unowned Colab assignments exist. Resolve them before requesting a new GPU."
                )
            # Allocate only from this explicit start command.
            endpoint = None
            _checked(
                run_wsl(
                    _bin(), "new", "-s", args.session, "--gpu", args.gpu, timeout=75
                ),
                "allocate",
            )
            named, active = _inventory()
            endpoint = named.get(args.session)
            if endpoint not in active:
                raise RuntimeError("The new Colab assignment could not be identified.")
        _exec(args.session, _arm_code(args), timeout=35)
        if args.mount_drive:
            try:
                result = run_wsl(
                    _bin(),
                    "drivemount",
                    "-s",
                    args.session,
                    "/content/drive",
                    timeout=25,
                )
                if result.returncode:
                    print(
                        "Drive mount unavailable. The model may use the Hub cache.",
                        file=sys.stderr,
                    )
            except subprocess.TimeoutExpired:
                print(
                    "Drive mount timed out. Continuing with the Hub cache.",
                    file=sys.stderr,
                )
        if args.api_key:
            # Upload separately: `colab exec` records submitted source in history.
            with tempfile.TemporaryDirectory(prefix="prism-colab-") as scratch:
                key = Path(scratch) / "server-key"
                key.write_text(args.api_key, encoding="utf-8")
                _checked(
                    run_wsl(
                        _bin(),
                        "upload",
                        "-s",
                        args.session,
                        win_to_wsl_path(key),
                        "/content/workspace/.prism-server-key",
                        timeout=20,
                    ),
                    "upload image service key",
                )
        boot = _exec(args.session, SERVER_BOOT, timeout=100)
        if boot.get("port") != 8000 or boot.get("cuda_ok") is not True:
            raise ValueError("Colab did not confirm CUDA0 and port 8000.")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        if created and endpoint:
            try:
                _release_owned(args.session, endpoint)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                print(
                    "Automatic release could not be confirmed. Check the Colab session.",
                    file=sys.stderr,
                )
        elif created and endpoint is None:
            print(
                "No owned endpoint was confirmed. Check Colab before retrying allocation.",
                file=sys.stderr,
            )
        raise
    print("Colab image service launched with watchdog protection on port 8000.")


def cmd_tunnel(args):
    key = os.getenv("COLAB_SSH_KEY", "").strip()
    identity = ["-i", key] if key else []
    proxy = shlex.join(
        _guard_args("ssh", "--proxy-mode", "-s", args.session, *identity)
    ).replace("%", "%%")
    _checked(
        run_wsl(
            "ssh",
            "-N",
            "-L",
            f"127.0.0.1:{args.port}:127.0.0.1:8000",
            "-o",
            f"ProxyCommand={proxy}",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ServerAliveInterval=30",
            *identity,
            "root@colab",
            capture=False,
        ),
        "tunnel",
    )


def cmd_logs(args):
    code = f"""
from pathlib import Path
log = Path('/content/qwen_server.log')
if log.is_file():
    print(chr(10).join(log.read_text(encoding='utf-8', errors='replace').splitlines()[-{args.lines}:]))
"""
    _checked(
        run_wsl(
            *_guard_args("exec", "-s", args.session),
            input=code,
            timeout=8,
            capture=False,
        ),
        "logs",
    )


def cmd_usage(_args):
    output = _checked(run_wsl(_bin(), "usage", timeout=12), "usage").stdout
    fields = {
        key: pattern.search(output)
        for key, pattern in (
            ("balance", re.compile(r"Current balance:\s*([0-9.]+)")),
            ("rate_per_hour", re.compile(r"Usage rate:\s*([0-9.]+)")),
            ("active_assignments", re.compile(r"Active assignments:\s*(\d+)")),
        )
    }
    balance, rate, active = (
        fields[key] for key in ("balance", "rate_per_hour", "active_assignments")
    )
    balance = float(balance[1]) if balance else None
    rate = float(rate[1]) if rate else None
    print(
        json.dumps(
            {
                "balance": balance,
                "rate_per_hour": rate,
                "active_assignments": int(active[1]) if active else 0,
                "estimated_hours_left": (
                    round(balance / rate, 1) if balance is not None and rate else None
                ),
            }
        )
    )


def cmd_stop(args):
    named, active = _inventory()
    endpoint = named.get(args.session)
    if endpoint in active:
        _release_owned(args.session, endpoint)
    elif active.difference(named.values()):
        raise RuntimeError("Cannot confirm release: Colab reports unowned assignments.")
    print("Colab confirmed the named runtime is no longer active.")


def _watchdog(args):
    command, *options = {
        "watchdog-status": ("status",),
        "watchdog-extend": ("extend", getattr(args, "minutes", None)),
        "heartbeat": ("heartbeat",),
    }[args.command]
    code = f"""
import json, runpy
from pathlib import Path
root = Path({REMOTE_ROOT!r})
script = root / 'watchdog.py'
if not script.is_file() and {command!r} == 'status':
    payload = {{'alive': False}}
else:
    lease = runpy.run_path(str(script))
    payload = lease[{command!r}](root, *{options!r})
print({RESULT!r} + json.dumps({{'ok': True, 'payload': payload}}, allow_nan=False))
"""
    try:
        payload = _exec(args.session, code)["payload"]
        if not isinstance(payload, dict):
            raise ValueError("Invalid watchdog response.")
        if command == "heartbeat":
            if payload != {"ok": True}:
                raise ValueError("Heartbeat was not confirmed.")
        elif type(payload.get("alive")) is not bool:
            raise ValueError("Missing watchdog alive status.")
        print(json.dumps(payload, ensure_ascii=True, allow_nan=False))
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        print(json.dumps({"ok": False} if command == "heartbeat" else {"alive": False}))
        return 0 if command == "status" else 1
    return 0


def _bounded(minimum, maximum):
    def parse(value):
        number = int(value)
        if not minimum <= number <= maximum:
            raise argparse.ArgumentTypeError(f"must be in {minimum}..{maximum}")
        return number

    return parse


def _session(value):
    if not SESSION_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("invalid named session")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("auth").set_defaults(func=cmd_auth)
    commands.add_parser("usage").set_defaults(func=cmd_usage)
    handlers = {
        "start": cmd_start,
        "tunnel": cmd_tunnel,
        "logs": cmd_logs,
        "stop": cmd_stop,
        "watchdog-status": _watchdog,
        "watchdog-extend": _watchdog,
        "heartbeat": _watchdog,
    }
    parsers = {}
    for name, handler in handlers.items():
        command = commands.add_parser(name)
        command.add_argument("--session", type=_session, default="qwen-img")
        command.set_defaults(func=handler)
        parsers[name] = command
    start = parsers["start"]
    start.add_argument("--gpu", default="L4")
    start.add_argument("--port", type=int, choices=(8000,), default=8000)
    start.add_argument("--api-key", default="")
    start.add_argument("--mount-drive", action="store_true")
    start.add_argument("--deadline-s", type=_bounded(1, 21600), default=7200)
    start.add_argument("--idle-s", type=_bounded(1, 21600), default=1800)
    start.add_argument("--grace-s", type=_bounded(1, 3600), default=300)
    parsers["tunnel"].add_argument("--port", type=_bounded(1, 65535), default=8000)
    parsers["logs"].add_argument("-n", "--lines", type=_bounded(1, 500), default=40)
    parsers["watchdog-extend"].add_argument(
        "--minutes", type=_bounded(1, 120), required=True
    )
    args = parser.parse_args(argv)
    try:
        return args.func(args) or 0
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
    ) as exc:
        print(
            f"Colab operation failed ({type(exc).__name__}). {exc if isinstance(exc, RuntimeError) else ''}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
