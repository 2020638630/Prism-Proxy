"""Assemble and smoke-test a pinned Prism desktop runtime."""

from __future__ import annotations

import argparse
from hashlib import file_digest
from html.parser import HTMLParser
import json
import os
import platform
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import subprocess
import tarfile
from tempfile import TemporaryDirectory, gettempdir
import time
from urllib.parse import quote
from urllib.request import ProxyHandler, build_opener, urlopen

REPO = Path(__file__).resolve().parents[1]
OUTPUT = REPO / "src-tauri" / "runtime-bundle"
PYTHON_VERSION = "3.12.16"
RELEASE_TAG = "20261026"
TARGET = "x86_64-pc-windows-msvc"
ARCHIVE = (
    f"cpython-{PYTHON_VERSION}+{RELEASE_TAG}-{TARGET}-install_only_stripped.tar.gz"
)
SOURCE = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/"
    f"{RELEASE_TAG}/{quote(ARCHIVE)}"
)
SHA256 = "1f2ab53880fc67ea323398c6388e05af28addc99a8e389209f08a51fdff4b149"

# Windows x64, CPython 3.12. All wheels (including transitive dependencies)
# were resolved from requirements.txt against PyPI and checked by pip check.
WHEEL_LOCK = """annotated-types==0.8.0 --hash=sha256:f072f4d804ea359e4eaf198b1af7a8b0943881a87f31bb764f8bf219bb9419e0
anthropic[vertex]==1.15.0 --hash=sha256:10189a7993c5c71a0a2d4bb80020ca6a2fd27679f51e627405da37251d15ff49
anyio==4.16.0 --hash=sha256:c66ae634e0b8228396b801741beb3294326d4b6102f7bba4041c0dfb58c29026
certifi==2026.11.20 --hash=sha256:7422df25243767b9877031a2248cb14d09ddac9beee846f4cef3d5c9191d488f
cffi==2.1.1 --hash=sha256:f53e442b08449d42821fa4a4fba000095af9f62742a500f978a9f557ec44339a
charset-normalizer==3.5.3 --hash=sha256:40b2ba91f0851aa864994b3c7022e4d96d09026717e6a72e44410d6fb3a74a13
click==8.5.1 --hash=sha256:8bb5376d2006950386f8c6427613334a2acadc5f559cb80e638d00b4df957e37
cryptography==51.0.1 --hash=sha256:4cff43c6fde29acf0466adca952a9be5832e08fc4486d2e2bc500578b15c4854
distro==1.9.0 --hash=sha256:7bffd925d65168f85027d8da9af6bddab658135b840670a223589bc0c8ef02b2
docstring-parser==0.18.0 --hash=sha256:b3fcbed555c47d8479be0796ef7e19c2670d428d72e96da63f3a40122860374b
fastapi==0.115.0 --hash=sha256:17ea427674467486e997206a5ab25760f6b09e069f099b96f5b55a32fb6f1631
google-auth==2.63.3 --hash=sha256:20de3285321a509e1497a5bc7e75f35f0bce0fe47f751345b1d2a929d79ea6f0
google-genai==2.31.0 --hash=sha256:c87b9d495a24b09dedb29b852a201bea69ecd0b3f6c2561dc68f4055451b1b90
h11==0.16.0 --hash=sha256:63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86
httpcore2==2.18.1 --hash=sha256:7efa2a2bb6ee1c499859276252e65083b7ac434f9781a96c9a6d7178b9eec252
httpcore==1.0.9 --hash=sha256:2d400746a40668fc9dec9810239072b40b4484b640a8c38fd654a024c7a1bf55
httpx2==2.18.1 --hash=sha256:72412b3d2491b60287ed0d261b197e3b1b884212a2054925cc486a8f3d878372
httpx==0.28.1 --hash=sha256:d909fcccc110f8c7faf814ca82a9a4d816bc5a6dbfea25d6591d6985b8ba59ad
idna==3.21 --hash=sha256:387ab0bbea1ee7a196ea5b24eb007bad0242cc3127fe96713939942bc9e720d7
jiter==0.19.0 --hash=sha256:f64154096d9aa5462ef3c4f48d624492602d0073d54d30c20c08793387f67e42
opentelemetry-api==1.46.1 --hash=sha256:d1250d198381c8e55dc42239e073a9c413cd4149281419971ab766f9e8e2e4b5
pyasn1-modules==0.4.2 --hash=sha256:29253a9207ce32b64c3ac6600edc75368f98473906e8fd1043bd6b5b1de2c14a
pyasn1==0.6.5 --hash=sha256:4017b0fce125096b8573b39c989fdb1a4b19cf761e683398184550fea0e66587
pycparser==3.12 --hash=sha256:a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e
pydantic-core==2.46.4 --hash=sha256:e9c26f834c65f5752f3f06cb08cb86a913ceb7274d0db6e267808a708b46bc89
pydantic==2.13.4 --hash=sha256:45a282cde31d808236fd7ea9d919b128653c8b38b393d1c4ab335c62924d9aba
python-dotenv==1.2.2 --hash=sha256:1d8214789a24de455a8b8bd8ae6fe3c6b69a5e3d64aa8a8e5d68e694bbcb285a
requests==2.34.2 --hash=sha256:2a0d60c172f83ac6ab31e4554906c0f3b3588d37b5cb939b1c061f4907e278e0
sniffio==1.3.1 --hash=sha256:2f6da418d1f1e0fddd844478f41680e794e6051915791a034ff65e5f100525a2
starlette==0.38.6 --hash=sha256:4517a1409e2e73ee4951214ba012052b9e16f60e90d73cfb06192c19203bbb05
tenacity==9.1.4 --hash=sha256:6095a360c919085f28c6527de529e76a06ad89b23659fa881ae0649b867a9d55
truststore==0.10.5 --hash=sha256:9aaaedaefaf06d8b206278cf8b5012bc897f485a874503501e12d776df78951c
typing-extensions==4.16.0 --hash=sha256:481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8
typing-inspection==0.4.5 --hash=sha256:bc210535442b39e1bf2805e0c7a17dfd6a4ace760c84c7f7d16245d23a6b1c39
urllib3==2.8.0 --hash=sha256:0cf3cae568d36aa9576b28dfb35f11328f1cb974ca7647d9475ebb86c75ac6e3
uvicorn==0.52.3 --hash=sha256:116af2710dbf47c80f463cd20ee4884b6662f4c9f227d797ddc7279d2fcc2c7c
websockets==16.1.1 --hash=sha256:b436f6ec4fc3a6b4237c84d3f83170ed2b40bb584222f0ac47a0c8a5921980c7"""

MAC_ARM = "aarch64-apple-darwin"
MAC_INTEL = "x86_64-apple-darwin"
MAC_ARCHIVE_SHA256 = {
    MAC_ARM: "353d5f1b4fd2715e7053f12f068435d5bbad16b91e057006b5d01e0925709a7e",
    MAC_INTEL: "37c38fda76fec1fbf310adcbafb7f0d96af13b5511bf8ea954c3aa8eec185734",
}
# Replace only platform wheels. Intel uses the last verified compatible universal
# cryptography wheel; newer releases in the Windows/arm64 lock are arm64-only on macOS.
MAC_WHEELS = {
    MAC_ARM: {
        "cffi": (
            "2.1.1",
            "f81b3b8f3d4e343550fa4baa0e479bba9f2d29ce9c2e9b51d1ce1718d7442fcf",
        ),
        "charset-normalizer": (
            "3.5.3",
            "92bf85ecec3ad6374ae50d870bd1deb34de12bc1158b5fd09036d4c435c6f58c",
        ),
        "cryptography": (
            "51.0.1",
            "bd30acaa76c9f3a0037cb2a9250558bf207b98b9fc97dc1322654986f8a789c2",
        ),
        "jiter": (
            "0.19.0",
            "730b0387fbea21b71b86b6975e20da7a364b04c4428eba0d15e6f0a7b20aa59b",
        ),
        "pydantic-core": (
            "2.46.4",
            "962ccbab7b642487b1d8b7df90ef677e03134cf1fd8880bf698649b22a69371f",
        ),
        "websockets": (
            "16.1.1",
            "01fbdcbac298efe19360b94bc0039c8f746f0220ba570f327577bfee81059175",
        ),
    },
    MAC_INTEL: {
        "cffi": (
            "2.1.1",
            "c8c69575568085ba0b1b10c0249d779a214aea6f6522e949a0fc9fb0fcb449d0",
        ),
        "charset-normalizer": (
            "3.5.3",
            "92bf85ecec3ad6374ae50d870bd1deb34de12bc1158b5fd09036d4c435c6f58c",
        ),
        "cryptography": (
            "48.0.1",
            "3e4a1a3232eef2e6c732827d5722db29a0cc8b27af2a4d865b094cf954be9ca1",
        ),
        "jiter": (
            "0.19.0",
            "0282eae10bbccfabcb6001ced6a20abc5e05e26c6316e7729c8fc1510bd3b8e1",
        ),
        "pydantic-core": (
            "2.46.4",
            "3245406455a5d98187ec35530fd772b1d799b26667980872c8d4614991e2c4a2",
        ),
        "websockets": (
            "16.1.1",
            "e047dc87ef7ca50f4d309bf775ad4a71711c58556d75d7bd0604b2317f43e94b",
        ),
    },
}


def native_target() -> str | None:
    machine = platform.machine().lower()
    system = platform.system()
    if system == "Windows" and machine in {"amd64", "x86_64"}:
        return TARGET
    if system == "Darwin":
        return {"arm64": MAC_ARM, "x86_64": MAC_INTEL}.get(machine)
    return None


def archive_info(target: str) -> tuple[str, str, str]:
    if target == TARGET:
        return ARCHIVE, SOURCE, SHA256
    name = (
        f"cpython-{PYTHON_VERSION}+{RELEASE_TAG}-{target}-install_only_stripped.tar.gz"
    )
    return (
        name,
        SOURCE.rsplit("/", 1)[0] + "/" + quote(name),
        MAC_ARCHIVE_SHA256[target],
    )


def wheel_lock(target: str) -> str:
    if target == TARGET:
        return WHEEL_LOCK
    replacements = MAC_WHEELS[target]
    entries = []
    for line in WHEEL_LOCK.splitlines():
        name = line.split("==", 1)[0]
        if name in replacements:
            version, digest = replacements[name]
            line = f"{name}=={version} --hash=sha256:{digest}"
        entries.append(line)
    return "\n".join(entries)


def interpreter(runtime: Path, target: str) -> Path:
    return runtime / ("python.exe" if target == TARGET else "bin/python3.12")


APP_MODULES = """
agent_events agent_registry agent_routes agent_sessions agent_tools anthropic_inbound
app_paths cache_metrics claude_adapter console_routes gateway_bootstrap gateway_http
gateway_models local_paths
local_settings mcp_client openai_compat pi_edits pi_orchestrator pi_recycle pi_runtime
prism_gateway provider_control proxy_access sanitizer session_admission settings_routes
tool_recovery usage usage_observation usage_stats
""".split()

APP_FILES = [
    *(f"{name}.py" for name in APP_MODULES),
    "providers.json",
    "prices.json",
    "LICENSE",
]
REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


def file_size(directory: Path) -> int:
    return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())


def plain(path: Path, *, directory=False):
    info = path.lstat()
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if not check(info.st_mode) or getattr(info, "st_file_attributes", 0) & REPARSE:
        raise ValueError(
            f"Not a plain {'directory' if directory else 'file'}: {path.name}"
        )
    return info


def checked_archive(cache: Path, target: str = TARGET) -> Path:
    name, source, digest = archive_info(target)
    cache.mkdir(parents=True, exist_ok=True)
    cached = cache / name

    def verify(path):
        plain(path)
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"SHA-256 mismatch for {name}")

    if cached.exists() or cached.is_symlink():
        verify(cached)
        return cached

    with TemporaryDirectory(prefix="prism-download-", dir=cache) as scratch:
        pending = Path(scratch) / name
        with urlopen(source, timeout=30) as response, pending.open("xb") as stream:
            shutil.copyfileobj(response, stream)
        verify(pending)
        pending.replace(cached)
    return cached


def runtime_members(package: tarfile.TarFile, *, allow_links: bool):
    entries = {}
    for member in package.getmembers():
        path = PurePosixPath(member.name)
        if (
            not path.parts
            or path.parts[0] != "python"
            or any(part in (".", "..") for part in member.name.rstrip("/").split("/"))
            or any(char in member.name for char in ("\\\\", ":", "\\x00"))
            or path in entries
            or not (
                member.isdir() or member.isfile() or (allow_links and member.issym())
            )
        ):
            raise ValueError("Invalid entry in the pinned Python archive")
        entries[path] = member

    for path, member in entries.items():
        if any(
            parent in entries and not entries[parent].isdir() for parent in path.parents
        ):
            raise ValueError("Archive entry has a non-directory parent")
        if not member.issym():
            continue
        link = member.linkname
        if (
            not link
            or link.startswith("/")
            or any(char in link for char in ("\\\\", ":", "\\x00"))
        ):
            raise ValueError("Invalid relative link in the pinned Python archive")
        # Process raw components to reject chains through another symlink even
        # when a later ".." would hide it from a lexical normalization.
        destination = path.parent
        components = link.split("/")
        for offset, component in enumerate(components):
            if component == "..":
                destination = destination.parent
            elif component not in ("", "."):
                destination /= component
            if not destination.parts or destination.parts[0] != "python":
                raise ValueError("Archive link escapes the runtime")
            entry = entries.get(destination)
            if entry is not None and (
                entry.issym() or (offset + 1 < len(components) and not entry.isdir())
            ):
                raise ValueError(
                    "Archive link traverses a non-directory or another link"
                )
        if destination not in entries:
            raise ValueError("Archive link target is absent from the runtime")
    return list(entries.values())


def unpack_runtime(archive: Path, destination: Path, target: str = TARGET) -> None:
    with tarfile.open(archive, "r:gz") as package:
        members = runtime_members(package, allow_links=target != TARGET)
        # Package symlinks are validated above and extracted after their targets.
        ordered = sorted(members, key=lambda member: member.issym())
        package.extractall(destination, members=ordered, filter="data")
    runtime = destination / "python"
    entry = plain(interpreter(runtime, target))
    if target != TARGET and not entry.st_mode & stat.S_IXUSR:
        raise ValueError("Packaged Python entry is not executable")
    runtime.rename(destination / "runtime")


class EntryHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.root = False
        self.entries = set()

    def handle_starttag(self, tag, attributes):
        values = dict(attributes)
        self.root |= values.get("id") == "root"
        if tag == "base":
            raise ValueError("SPA documents cannot override the asset base")
        attr = None
        suffix = None
        if tag == "script" and values.get("src"):
            attr, suffix = "src", ".js"
        if tag == "link" and values.get("rel", "").lower() == "stylesheet":
            attr, suffix = "href", ".css"
        if attr:
            asset = values.get(attr, "")
            if not re.fullmatch(
                r"/assets/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+", asset
            ) or not asset.endswith(suffix):
                raise ValueError("SPA entry file is outside the local assets directory")
            self.entries.add(asset)


def entry_assets(document: str) -> list[str]:
    parser = EntryHTML()
    parser.feed(document)
    if not parser.root or not any(path.endswith(".js") for path in parser.entries):
        raise ValueError("SPA HTML must specify a root and a JavaScript entry")
    if not any(path.endswith(".css") for path in parser.entries):
        raise ValueError("SPA HTML must specify a stylesheet entry")
    return sorted(parser.entries)


def stage_app(source_dist: Path, app: Path) -> list[str]:
    plain(source_dist, directory=True)
    index = source_dist / "index.html"
    plain(index)
    entries = entry_assets(index.read_text(encoding="utf-8"))
    for entry in entries:
        asset = source_dist / entry.lstrip("/")
        if not plain(asset).st_size:
            raise ValueError(f"Empty SPA asset: {entry}")
    app.mkdir()
    for file in APP_FILES:
        plain(REPO / file)
        shutil.copyfile(REPO / file, app / file)
    web = app / "web" / "dist"
    for directory, subdirs, names in os.walk(source_dist):
        base = Path(directory)
        plain(base, directory=True)
        if any(name.startswith(".") for name in (*subdirs, *names)):
            raise ValueError("Hidden files do not belong in the frontend build")
        for name in subdirs:
            plain(base / name, directory=True)
        target = web / base.relative_to(source_dist)
        target.mkdir(parents=True, exist_ok=True)
        for name in names:
            plain(base / name)
            shutil.copyfile(base / name, target / name)
    return entries


def clean_environment() -> dict[str, str]:
    allowed = {
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "SYSTEMDRIVE",
        "HOMEDRIVE",
        "HOMEPATH",
        "PROGRAMDATA",
        "COMPUTERNAME",
        "HOME",
        "TMPDIR",
    }
    env = {
        key.upper(): value
        for key, value in os.environ.items()
        if key.upper() in allowed
    }
    if os.name == "nt":
        env["PATH"] = str(Path(env["SYSTEMROOT"]) / "System32")
    else:
        env["PATH"] = "/usr/bin:/bin"
    return env


def install_requirements(
    python: Path, staging: Path, cache: Path, wheelhouse: Path | None, target: str
) -> None:
    direct = {
        line.split("#", 1)[0].strip()
        for line in (REPO / "requirements.txt").read_text(encoding="utf-8").splitlines()
    } - {""}
    lock = wheel_lock(target)
    locked = {line.split()[0] for line in lock.splitlines() if line.strip()}
    if missing := direct - locked:
        raise ValueError(
            "requirements.txt changed; refresh the wheel lock: "
            + ", ".join(sorted(missing))
        )
    lock_file = staging / "requirements-lock.txt"
    lock_file.write_text(lock.strip() + "\n", encoding="utf-8")
    env = clean_environment()
    # Neither host pip configuration nor interpreter state can change the lock.
    env["PIP_CONFIG_FILE"] = os.devnull
    env.update(
        {
            key: os.environ[key]
            for key in ("HTTPS_PROXY", "NO_PROXY")
            if key in os.environ
        }
    )
    pip = [str(python), "-I", "-B", "-m", "pip", "--isolated"]
    if wheelhouse is not None:
        plain(wheelhouse, directory=True)
        sources = ["--no-index", "--find-links", str(wheelhouse)]
    else:
        sources = ["--index-url", "https://pypi.org/simple"]
    subprocess.run(
        [
            *pip,
            "install",
            *sources,
            "--only-binary=:all:",
            "--require-hashes",
            "--no-compile",
            "--disable-pip-version-check",
            "--cache-dir",
            str(cache / "pip"),
            "-r",
            str(lock_file),
        ],
        cwd=staging,
        env=env,
        check=True,
        timeout=300,
    )
    subprocess.run([*pip, "check"], cwd=staging, env=env, check=True, timeout=30)


def trim_runtime(runtime: Path, target: str = TARGET) -> None:
    library = runtime / ("Lib" if target == TARGET else "lib/python3.12")
    site = library / "site-packages"
    for path in (
        runtime / "include",
        runtime / "libs",
        runtime / "Scripts",
        runtime / "tcl",
        *(
            runtime / "DLLs" / name
            for name in ("_tkinter.pyd", "tcl86t.dll", "tk86t.dll", "_ctypes_test.pyd")
        ),
        *((runtime / "DLLs").glob("_test*.pyd")),
        *(
            library / piece
            for piece in (
                "ensurepip",
                "idlelib",
                "tkinter",
                "test",
                "unittest",
                "turtledemo",
            )
        ),
        *(library.glob("turtle*.py")),
        *((library / "lib-dynload").glob("_test*.so")),
        *((library / "lib-dynload").glob("_tkinter*.so")),
        *((runtime / "bin").glob("pip*")),
        *((runtime / "bin").glob("idle*")),
        *((runtime / "bin").glob("pydoc*")),
        *(site.glob("pip-*")),
        *(site.glob("setuptools-*")),
        *(site.glob("wheel-*")),
        *(
            site / name
            for name in (
                "pip",
                "setuptools",
                "wheel",
                "_distutils_hack",
                "pkg_resources",
            )
        ),
        site / "distutils-precedence.pth",
    ):
        if path.is_symlink():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)
        elif path.is_file():
            path.unlink()
    for current, dirs, files in os.walk(runtime):
        base = Path(current)
        if "__pycache__" in dirs:
            dirs.remove("__pycache__")
            shutil.rmtree(base / "__pycache__")
        for file in files:
            if Path(file).suffix.lower() in {".lib", ".a", ".pyc"}:
                (base / file).unlink()


def smoke_test(bundle: Path, entries: list[str], scratch: Path, target: str) -> None:
    runtime = bundle / "runtime"
    app = bundle / "app"
    python = interpreter(runtime, target)
    env = clean_environment()
    data = scratch / "probe-data"
    env.update(
        PRISM_APP_DIR=str(app),
        PRISM_DATA_DIR=str(data),
        PROXY_HOST="127.0.0.1",
        PREFLIGHT="0",
    )
    imports = (
        "import sys; from pathlib import Path; "
        "assert sys.flags.isolated and sys.dont_write_bytecode; "
        f"assert sys.version.split()[0] == {PYTHON_VERSION!r}; "
        "sys.path.insert(0, sys.argv[1]); "
        "import fastapi, uvicorn, httpx, pydantic, dotenv, google.genai, anthropic, prism_gateway; "
        "assert Path(prism_gateway.__file__).parent == Path(sys.argv[1]); "
        "print('Isolated CPython and Prism imports: OK')"
    )
    subprocess.run(
        [str(python), "-I", "-B", "-c", imports, str(app)],
        cwd=app,
        env=env,
        check=True,
        timeout=45,
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env["PROXY_PORT"] = str(port)
    launch = "import runpy, sys; sys.path.insert(0, sys.argv[1]); runpy.run_path(sys.argv[1] + '/prism_gateway.py', run_name='__main__')"
    opener = build_opener(ProxyHandler({}))
    with (scratch / "smoke.log").open("w+b") as log:
        child = subprocess.Popen(
            [str(python), "-I", "-B", "-u", "-c", launch, str(app)],
            cwd=app,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:

            def read(path):
                with opener.open(
                    f"http://127.0.0.1:{port}{path}", timeout=2
                ) as response:
                    return response.read()

            deadline = time.monotonic() + 35
            while child.poll() is None and time.monotonic() < deadline:
                try:
                    health = json.loads(read("/healthz"))
                except (OSError, ValueError):
                    time.sleep(0.2)
                    continue
                if health.get("ok") is True and "limit_mode" in health:
                    break
                time.sleep(0.2)
            else:
                log.seek(0)
                raise RuntimeError(
                    "Packaged gateway did not start:\n"
                    + log.read().decode("utf-8", "replace")
                )
            if json.loads(read("/openapi.json"))["info"]["title"] != "Prism":
                raise RuntimeError("Unexpected service identity")
            if entry_assets(read("/dashboard").decode("utf-8")) != entries:
                raise RuntimeError("Packaged dashboard returned unexpected assets")
            for asset in entries:
                if not read(asset):
                    raise RuntimeError(f"Empty served asset: {asset}")
            plain(data / "logs" / "proxy.log")
            plain(data / "providers.json")
            plain(data / "prices.json")
            # A cold gateway has no model calls, so it writes only a usage heartbeat.
            if not list((data / "data" / "usage").glob("*.alive")):
                raise RuntimeError(
                    "Packaged gateway did not initialize its data directory"
                )
            if any(
                (app / name).exists()
                for name in ("logs", "data", ".env", "__pycache__")
            ):
                raise RuntimeError("Gateway wrote state in the program directory")
            print(
                f"Isolated loopback startup: /healthz, /openapi.json, /dashboard and {len(entries)} assets OK"
            )
        finally:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)


def assemble(web_dist: Path, cache: Path, wheelhouse: Path | None, target: str) -> None:
    archive = checked_archive(cache, target)
    source_name, source, digest = archive_info(target)
    with TemporaryDirectory(prefix="runtime-bundle-", dir=OUTPUT.parent) as workspace:
        scratch = Path(workspace).resolve()
        bundle = scratch / "bundle"
        bundle.mkdir()
        unpack_runtime(archive, bundle, target)
        runtime = bundle / "runtime"
        install_requirements(
            interpreter(runtime, target), scratch, cache, wheelhouse, target
        )
        before = file_size(runtime)
        trim_runtime(runtime, target)
        after = file_size(runtime)
        entries = stage_app(web_dist, bundle / "app")
        smoke_test(bundle, entries, scratch, target)
        manifest = {
            "python": PYTHON_VERSION,
            "release_tag": RELEASE_TAG,
            "target": target,
            "source_archive": source_name,
            "source": source,
            "source_sha256": digest,
            "runtime_before_trim_bytes": before,
            "runtime_bytes": after,
            "app_bytes": file_size(bundle / "app"),
            "frontend_entries": entries,
            "symlinks": {
                path.relative_to(bundle).as_posix(): os.readlink(path)
                for path in sorted(runtime.rglob("*"))
                if path.is_symlink()
            },
            "files": sorted(
                path.relative_to(bundle).as_posix()
                for path in bundle.rglob("*")
                if path.is_file() and not path.is_symlink()
            ),
        }
        (bundle / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        backup = scratch / "previous"
        if OUTPUT.exists() or OUTPUT.is_symlink():
            plain(OUTPUT, directory=True)
            OUTPUT.rename(backup)
        try:
            bundle.rename(OUTPUT)
        except OSError:
            if backup.exists():
                backup.rename(OUTPUT)
            raise
        print(
            f"Runtime before trim: {before:,} bytes; after: {after:,} bytes; app: {manifest['app_bytes']:,} bytes"
        )
        print(f"Bundle ready: {OUTPUT}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-dist", type=Path, default=REPO / "web" / "dist")
    parser.add_argument(
        "--cache-dir", type=Path, default=Path(gettempdir()) / "prism-runtime-cache"
    )
    parser.add_argument(
        "--wheelhouse",
        type=Path,
        help="Install solely from a directory of locked wheels",
    )
    target = native_target()
    parser.add_argument(
        "--target", choices=(TARGET, *MAC_ARCHIVE_SHA256), default=target
    )
    args = parser.parse_args()
    if target is None or args.target != target:
        parser.error(
            "The runtime must be built and smoke-tested on its target OS and architecture"
        )
    assemble(
        args.web_dist.absolute(),
        args.cache_dir.absolute(),
        args.wheelhouse.absolute() if args.wheelhouse else None,
        args.target,
    )


if __name__ == "__main__":
    main()
