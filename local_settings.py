"""Validated settings shared by the local dashboard and the budget guard."""

from io import StringIO
import json
import os
import re
from threading import RLock
from uuid import uuid4
import tempfile
from pathlib import Path
from typing import Annotated, Literal

from dotenv import dotenv_values, load_dotenv
from dotenv.parser import parse_stream
from pydantic import BaseModel, ConfigDict, Field

from app_paths import env_file, legacy_env_file, open_plain_read
from local_paths import is_plain_file, pin_directory

Count = Annotated[int, Field(ge=0, le=2**53 - 1, strict=True)]
Amount = Annotated[
    float, Field(ge=0, le=1_000_000_000, allow_inf_nan=False, strict=True)
]
ModelName = Annotated[
    str, Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]*$")
]


class BudgetSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["warn", "block"]
    rpm: Count
    daily_req: Count
    daily_tokens: Count
    daily_uncached: Count
    daily_cost: Amount
    hard_mult: Amount


class ModelListSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    models: list[ModelName] = Field(max_length=200)


class ModelPriceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: ModelName
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    input: Amount
    output: Amount
    cached_input: Amount | None = None


def write_json_atomic(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            pending = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        os.replace(pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


_ENV_LOCK = RLock()
_MANAGED_KEY = " # prism-managed-key"
_CREDENTIAL_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,119}_(?:KEY|TOKEN|SECRET)")
_RESERVED_PREFIXES = (
    "PRISM_",
    "PROXY_",
    "PYTHON",
    "LD_",
    "DYLD_",
    "PATH_",
    "SSH_",
    "SYSTEM",
    "WINDOWS_",
    "PIP_",
    "CONDA_",
    "VIRTUAL_",
    "SSL_",
    "UV_",
)


def editable_key_name(value) -> str | None:
    if (
        isinstance(value, str)
        and _CREDENTIAL_NAME.fullmatch(value)
        and not value.startswith(_RESERVED_PREFIXES)
    ):
        return value
    return None


def _read_environment(path: Path) -> str:
    def read(candidate):
        with pin_directory(candidate.parent) as directory:
            with open_plain_read(directory, candidate.name) as stream:
                return stream.read().decode("utf-8")

    try:
        return read(path)
    except FileNotFoundError:
        legacy = legacy_env_file(path)
        if legacy != path:
            try:
                return read(legacy)
            except FileNotFoundError:
                pass
        return ""


def _managed_values(text: str) -> dict[str, str]:
    values = {}
    for binding in parse_stream(StringIO(text)):
        if not binding.key:
            continue
        if binding.value is not None and binding.original.string.rstrip(
            "\r\n"
        ).endswith(_MANAGED_KEY):
            values[binding.key] = binding.value
        else:
            values.pop(binding.key, None)
    return values


def provider_environment(path: Path) -> dict[str, str | None]:
    with _ENV_LOCK:
        text = _read_environment(path)
        values = dotenv_values(stream=StringIO(text))
        return {**values, **_managed_values(text)}


def load_local_environment() -> None:
    with _ENV_LOCK:
        text = _read_environment(env_file())
        boundaries = {
            name: os.environ[name]
            for name in (
                "PRISM_APP_DIR",
                "PRISM_DATA_DIR",
                "ENV_FILE",
                "PROVIDERS_FILE",
                "PRICES_FILE",
                "USAGE_DIR",
                "SIG_CACHE_FILE",
            )
            if name in os.environ
        }
        if load_dotenv(stream=StringIO(text), override=True):
            os.environ.update(_managed_values(text))
        os.environ.update(boundaries)


def replace_pinned(directory, name: str, data: bytes) -> None:
    try:
        if not is_plain_file(directory.stat(name)):
            raise ValueError("配置目标必须是普通文件。")
    except FileNotFoundError:
        pass
    pending = ".prism-config-" + uuid4().hex
    try:
        with os.fdopen(directory.open_write(pending, exclusive=True), "wb") as stream:
            if os.name != "nt":
                os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            os.replace(directory.path / pending, directory.path / name)
        else:
            os.replace(
                pending, name, src_dir_fd=directory._fd, dst_dir_fd=directory._fd
            )
    finally:
        try:
            directory.unlink(pending, expected=directory.stat(pending))
        except FileNotFoundError:
            pass


def write_provider_key(path: Path, name: str, value: str | None) -> None:
    if editable_key_name(name) != name:
        raise ValueError("该通道的密钥变量不可通过控制台管理。")
    _write_env_value(path, name, value)


def write_gateway_setting(path: Path, name: str, value: str) -> None:
    if name not in {"DEFAULT_MODEL", "PROXY_API_KEY"}:
        raise ValueError("不支持的网关设置。")
    _write_env_value(path, name, value)


def _write_env_value(path: Path, name: str, value: str | None) -> None:
    with _ENV_LOCK, pin_directory(path.parent, create=True) as directory:
        previous = _read_environment(path)
        # Preserve unrelated assignments, including comments and multiline values.
        updated = "".join(
            binding.original.string
            for binding in parse_stream(StringIO(previous))
            if binding.key is None or binding.key.upper() != name
        )
        if value is not None:
            quoted = value.replace("\\", "\\\\").replace("'", "\\'")
            if updated and not updated.endswith(("\n", "\r")):
                updated += "\n"
            updated += f"{name}='{quoted}'{_MANAGED_KEY}\n"

        replace_pinned(directory, path.name, updated.encode("utf-8"))
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
