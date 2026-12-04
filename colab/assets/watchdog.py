"""Independent Colab VM lease, executed with the Python standard library."""

import csv
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_REMAINING_S = 21600
log = logging.getLogger(__name__)


def write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(data)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def lease_lock(root):
    # The VM is Linux. Windows support here is for the offline unit tests.
    if os.name == "posix":
        import fcntl

        with (root / "watchdog.lock").open("ab") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
    else:
        yield


def read_config(root):
    config = json.loads((root / "watchdog.json").read_bytes())
    for key in ("deadline_epoch", "idle_timeout_s", "grace_s", "poll_s"):
        value = config.get(key)
        if type(value) not in (int, float) or not 0 < value < 2**53:
            raise ValueError(f"Invalid watchdog setting: {key}")
    return config


def _valid_address(value):
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        return None
    try:
        url = urlsplit("http://" + value)
        port = url.port
        if (
            url.hostname
            and (port is None or 1 <= port <= 65535)
            and url.username is None
            and not (url.path or url.query or url.fragment)
        ):
            return value
    except ValueError:
        pass
    return None


def runtime_address(config, proc_root=Path("/proc")):
    for value in (config.get("runtime_addr"), os.getenv("TBE_RUNTIME_ADDR")):
        if address := _valid_address(value):
            return address
    for process in proc_root.iterdir() if proc_root.is_dir() else ():
        if not process.name.isdecimal():
            continue
        try:
            entries = (process / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        for entry in entries:
            key, _, value = entry.partition(b"=")
            if key == b"TBE_RUNTIME_ADDR":
                if address := _valid_address(value.decode("utf-8", errors="replace")):
                    return address
    return None


def _gpu_query(fields):
    result = subprocess.run(
        ["nvidia-smi", "--query-gpu=" + fields, "--format=csv,noheader,nounits"],
        capture_output=True,
        text=True,
        check=True,
        timeout=3,
    )
    return list(csv.reader(result.stdout.splitlines(), skipinitialspace=True))


def gpu_is_idle():
    try:
        rows = _gpu_query("utilization.gpu")
        samples = [int(row[0]) for row in rows]
        return bool(samples) and all(0 <= utilization < 5 for utilization in samples)
    except FileNotFoundError:
        return True
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return False


def gpu_status():
    try:
        rows = _gpu_query("utilization.gpu,name,memory.total,memory.used")
        devices = [
            (int(util), name.strip(), int(total), int(used))
            for util, name, total, used in rows
        ]
        if not devices or any(
            not 0 <= u <= 100 or not 0 <= used <= total for u, _, total, used in devices
        ):
            return {}
        _, name, total, used = devices[0]
        return {
            "gpu_util_pct": max(row[0] for row in devices),
            "gpu_name": name,
            "vram_total_mib": total,
            "vram_used_mib": used,
        }
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post_unassign(address):
    req = Request(f"http://{address}/unassign", data=b"", method="POST")
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=2):
        pass


def release_runtime(config):
    for attempt in range(1, 4):
        try:
            address = runtime_address(config)
            if not address:
                raise OSError("runtime address unavailable")
            post_unassign(address)
            log.info("Runtime release confirmed on attempt %d", attempt)
            return True
        except (OSError, ValueError):
            log.warning("Runtime release failed on attempt %d/3", attempt)
            if attempt < 3:
                time.sleep(attempt)
    return False


def _pid(root):
    try:
        pid = int((root / "watchdog.pid").read_text())
        argv = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
        if pid > 1 and os.fsencode(root / "watchdog.py") in argv:
            return pid
    except (OSError, ValueError):
        pass
    return None


def _idle_elapsed(root, now):
    try:
        last = (root / "heartbeat").stat().st_mtime
    except FileNotFoundError:
        last = (root / "watchdog.json").stat().st_mtime
    return max(0, int(now - last))


def status(root):
    try:
        config = read_config(root)
        now = time.time()
        remaining = max(0, int(config["deadline_epoch"] - now))
        idle = _idle_elapsed(root, now)
    except (OSError, ValueError, TypeError, AttributeError):
        return {"alive": False}
    pid = _pid(root)
    return {
        "alive": pid is not None,
        "pid": pid,
        "deadline_epoch": config["deadline_epoch"],
        "remaining_s": remaining,
        "idle_timeout_s": config["idle_timeout_s"],
        "idle_elapsed_s": idle,
        "idle_remaining_s": max(0, config["idle_timeout_s"] - idle),
        "grace_s": config["grace_s"],
        "in_grace": remaining <= config["grace_s"],
        "gpu_util_pct": None,
        "gpu_name": None,
        "vram_total_mib": None,
        "vram_used_mib": None,
        "cuda_ok": config.get("cuda_ok") is True,
        "runtime_addr_resolved": runtime_address(config) is not None,
        **gpu_status(),
    }


def arm(root, deadline_s, idle_s, grace_s):
    with lease_lock(root):
        if (root / "releasing").exists():
            raise ValueError("The watchdog is already releasing this runtime")
        if (root / "watchdog.json").exists():
            # Restarting the image server never grants a new lease.
            read_config(root)
        else:
            config = {
                "deadline_epoch": time.time() + deadline_s,
                "idle_timeout_s": idle_s,
                "grace_s": grace_s,
                "poll_s": 15,
            }
            write_atomic(root / "watchdog.json", json.dumps(config).encode("utf-8"))
            (root / "heartbeat").touch()
        if not _pid(root):
            with (root / "watchdog.log").open("ab") as output:
                child = subprocess.Popen(
                    [sys.executable, "-u", str(root / "watchdog.py")],
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    close_fds=True,
                )
            write_atomic(root / "watchdog.pid", str(child.pid).encode("ascii"))


def record_cuda(root):
    with lease_lock(root):
        config = read_config(root)
        config["cuda_ok"] = True
        write_atomic(root / "watchdog.json", json.dumps(config).encode("utf-8"))


def _live_config(root, now):
    config = read_config(root)
    if (
        not _pid(root)
        or (root / "releasing").exists()
        or now >= config["deadline_epoch"]
    ):
        raise ValueError("The watchdog has no renewable lease")
    return config


def heartbeat(root):
    with lease_lock(root):
        _live_config(root, time.time())
        (root / "heartbeat").touch()
    return {"ok": True}


def extend(root, minutes):
    if type(minutes) is not int or not 1 <= minutes <= 120:
        raise ValueError("minutes must be between 1 and 120")
    with lease_lock(root):
        now = time.time()
        config = _live_config(root, now)
        config["deadline_epoch"] = min(
            config["deadline_epoch"] + minutes * 60, now + MAX_REMAINING_S
        )
        write_atomic(root / "watchdog.json", json.dumps(config).encode("utf-8"))
        (root / "heartbeat").touch()
    return status(root)


def _grace(root, config):
    marker = root / "in_grace"
    deadline = str(config["deadline_epoch"])
    if marker.is_file() and marker.read_text() == deadline:
        return
    write_atomic(marker, deadline.encode("ascii"))
    log.warning("Runtime has entered the grace period")
    command = config.get("grace_cmd")
    if (
        isinstance(command, list)
        and command
        and all(isinstance(arg, str) for arg in command)
    ):
        try:
            subprocess.run(
                command, cwd=root, stdin=subprocess.DEVNULL, timeout=5, check=True
            )
        except (OSError, subprocess.SubprocessError):
            log.warning("Grace hook failed")


def release_reason(root, config, now):
    deadline = config["deadline_epoch"]
    if now >= deadline:
        return "deadline"
    if now >= deadline - config["grace_s"]:
        _grace(root, config)
    else:
        (root / "in_grace").unlink(missing_ok=True)
    if _idle_elapsed(root, now) >= config["idle_timeout_s"] and gpu_is_idle():
        return "idle"
    return None


def run(root):
    config = read_config(root)
    while True:
        with lease_lock(root):
            try:
                config = read_config(root)
            except (OSError, ValueError, TypeError, AttributeError):
                log.warning("Invalid lease update; keeping last valid settings")
            if reason := release_reason(root, config, time.time()):
                (root / "releasing").touch()
                log.warning("Releasing runtime: %s", reason)
                return 0 if release_runtime(config) else 1
        time.sleep(config["poll_s"])


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    sys.exit(run(Path(__file__).resolve().parent))
