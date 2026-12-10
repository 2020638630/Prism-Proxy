"""Program resources and writable Prism state."""

from contextlib import contextmanager
import os
from pathlib import Path
import shutil
from uuid import uuid4

from local_paths import is_plain_file, pin_directory


def _path(variable: str, default: Path) -> Path:
    value = os.getenv(variable)
    return Path(value).absolute() if value else default


def app_dir() -> Path:
    return _path("PRISM_APP_DIR", Path(__file__).resolve().parent)


def data_dir() -> Path:
    return _path("PRISM_DATA_DIR", app_dir())


def env_file() -> Path:
    return _path("ENV_FILE", data_dir() / ".env")


def providers_file() -> Path:
    return _path("PROVIDERS_FILE", data_dir() / "providers.json")


def prices_file() -> Path:
    return _path("PRICES_FILE", data_dir() / "prices.json")


def logs_dir() -> Path:
    return data_dir() / "logs"


def usage_dir() -> Path:
    return _path("USAGE_DIR", data_dir() / "data" / "usage")


def mcp_servers_file() -> Path:
    return data_dir() / "mcp_servers.json"


def sessions_dir() -> Path:
    return data_dir() / "data" / "agent_sessions"


def budget_settings_file() -> Path:
    return data_dir() / "data" / "budget-settings.json"


def provider_switches_file() -> Path:
    return data_dir() / "data" / "provider-switches.json"


def sig_cache_file() -> Path:
    return _path("SIG_CACHE_FILE", data_dir() / "data" / "sig-cache.jsonl")


def default_workspace_dir() -> Path:
    return Path.home() if data_dir() != app_dir() else app_dir().parent


def legacy_env_file(path: Path) -> Path:
    if not os.getenv("ENV_FILE") and path == data_dir() / ".env":
        return app_dir() / ".env"
    return path


@contextmanager
def open_plain_read(directory, name: str):
    if not is_plain_file(directory.stat(name)):
        raise ValueError("配置文件必须是普通文件。")
    with os.fdopen(directory.open_read(name), "rb") as stream:
        if not is_plain_file(os.fstat(stream.fileno())):
            raise ValueError("配置文件必须是普通文件。")
        yield stream


def ensure_user_files() -> None:
    """Publish complete template copies once, relative to pinned directories."""
    source, target = app_dir(), data_dir()
    if source == target:
        return
    templates = [
        name
        for variable, name in (
            ("PROVIDERS_FILE", "providers.json"),
            ("PRICES_FILE", "prices.json"),
        )
        if not os.getenv(variable)
    ]
    if not templates:
        return
    with pin_directory(source) as original, pin_directory(target, create=True) as user:
        for name in templates:
            try:
                existing = user.stat(name)
            except FileNotFoundError:
                pass
            else:
                if not is_plain_file(existing):
                    raise ValueError("用户配置文件必须是普通文件。")
                continue
            pending = ".prism-template-" + uuid4().hex
            with open_plain_read(original, name) as template:
                user.mkdir(pending)
                try:
                    with user.child(pending) as staging:
                        try:
                            with os.fdopen(
                                staging.open_write(name, exclusive=True), "wb"
                            ) as stream:
                                shutil.copyfileobj(template, stream)
                                stream.flush()
                                os.fsync(stream.fileno())
                            try:
                                staging.move_file(
                                    name, user, expected=staging.stat(name)
                                )
                            except OSError:
                                # Another initializer may have won the atomic publish.
                                if not is_plain_file(user.stat(name)):
                                    raise
                        finally:
                            try:
                                staging.unlink(name, expected=staging.stat(name))
                            except FileNotFoundError:
                                pass
                finally:
                    if os.name == "nt":
                        (user.path / pending).rmdir()
                    else:
                        os.rmdir(pending, dir_fd=user._fd)
