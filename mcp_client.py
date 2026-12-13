"""Opt-in MCP stdio client for an operator-configured local workspace."""

from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import re
import signal
import subprocess
from threading import RLock

import anyio

from app_paths import mcp_servers_file
from agent_tools import _WindowsJob, _read_bytes, resolve_path
from local_settings import replace_pinned
from local_paths import is_plain_directory, is_plain_file, pin_directory
from sanitizer import Sanitizer

_STARTUP = 10
_CALL = 20
_MAX_WIRE = 64 * 1024
_MAX_ARGS = 16 * 1024
_MAX_TOOLS = 32
_MAX_LIST_PAGES = 4
_MAX_SCHEMA_DEPTH = 16
_MAX_SCHEMA_NODES = 1024
_SCHEMA_TYPES = {"array", "boolean", "integer", "null", "number", "object", "string"}
_SCHEMA_MAPS = {
    "properties",
    "patternProperties",
    "$defs",
    "definitions",
    "dependentSchemas",
}
_SCHEMA_LISTS = {"allOf", "anyOf", "oneOf", "prefixItems"}
_SCHEMA_SINGLES = {
    "items",
    "additionalItems",
    "contains",
    "additionalProperties",
    "propertyNames",
    "unevaluatedItems",
    "unevaluatedProperties",
    "not",
    "if",
    "then",
    "else",
    "contentSchema",
}
_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_PATH_KEY = re.compile(
    r"(?:^|_)(?:paths?|files?|directory|directories|workspace|source|destination|target)(?:$|_)",
    re.I,
)
_COMMAND_KEYS = {"cmd", "command", "executable", "argv", "cwd", "shell"}
_processes = {}
_registry_lock = RLock()
_probe_slot = anyio.CapacityLimiter(1)


@dataclass(frozen=True)
class Server:
    name: str
    command: Path
    args: tuple[str, ...]
    cwd: Path | None
    risk: str
    enabled: bool = True


@dataclass(frozen=True)
class Tool:
    server: Server
    name: str
    definition: dict


def _local_file(path, stack):
    parent = stack.enter_context(pin_directory(path.parent))
    stat = parent.stat(path.name)
    if not is_plain_file(stat):
        raise ValueError("MCP 只接受普通本机文件。")
    return parent


def _external_config():
    return os.getenv("MCP_SERVERS_CONFIG", "").strip()


def _read_config(path, *, external=False, directory=None):
    if not path.is_absolute() or str(path).startswith(("//", chr(92) * 2)):
        raise ValueError("MCP 配置须为本机绝对路径。")
    try:
        with ExitStack() as stack:
            parent = directory if directory is not None else _local_file(path, stack)
            payload = json.loads(_read_bytes(path, _MAX_WIRE, directory=parent))
    except FileNotFoundError:
        if external:
            raise
        return {}
    servers = payload.get("mcpServers") if isinstance(payload, dict) else None
    if (
        not isinstance(servers, dict)
        or len(servers) > 4
        or set(payload) != {"mcpServers"}
    ):
        raise ValueError("MCP 配置须包含至多 4 个 mcpServers 条目。")
    return servers


def _server(name, entry, *, external=False):
    if (
        not _NAME.fullmatch(name)
        or not isinstance(entry, dict)
        or set(entry)
        - (
            {"command", "args", "cwd", "risk"}
            if external
            else {"command", "args", "cwd", "risk", "enabled"}
        )
    ):
        raise ValueError("MCP 服务配置字段无效。")
    command = _absolute_path(entry.get("command"))
    if command.suffix.casefold() in {".bat", ".cmd", ".ps1", ".sh", ".py", ".js"} or (
        os.name == "nt" and command.suffix.casefold() != ".exe"
    ):
        raise ValueError("MCP command 须为本机非脚本可执行文件。")
    args = entry.get("args", [])
    cwd = entry.get("cwd")
    risk = entry.get("risk", "write")
    enabled = entry.get("enabled", external)
    if (
        not isinstance(args, list)
        or len(args) > 32
        or any(
            not isinstance(arg, str) or len(arg) > 2048 or "\x00" in arg for arg in args
        )
        or risk not in ("write", "network")
        or type(enabled) is not bool
    ):
        raise ValueError("MCP args、risk 或 enabled 无效。")
    return Server(
        name,
        command,
        tuple(args),
        _absolute_path(cwd) if cwd is not None else None,
        risk,
        enabled,
    )


def _absolute_path(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or value.startswith(("//", chr(92) * 2))
    ):
        raise ValueError("MCP 命令和工作目录须为本机绝对路径。")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("MCP 命令和工作目录须为本机绝对路径。")
    return path


def _settings(value):
    return [
        _server(name, entry, external=True)
        for name, entry in _read_config(Path(value), external=True).items()
    ]


def _registry():
    external = _external_config()
    if external:
        return True, _settings(external)
    return False, [
        _server(name, entry) for name, entry in _read_config(mcp_servers_file()).items()
    ]


def registry_status():
    external, servers = _registry()
    return {
        "source": "environment" if external else "data",
        "read_only": external,
        "servers": [
            {"name": item.name, "risk": item.risk, "enabled": item.enabled}
            for item in servers
        ],
    }


def _named_server(name):
    _, servers = _registry()
    for server in servers:
        if server.name == name:
            return server
    raise KeyError(name)


def _launch_spec(server, cwd):
    return {
        "command": str(server.command),
        "args": list(server.args),
        "cwd": str(cwd) if cwd else None,
        "risk": server.risk,
    }


def server_details(name):
    server = _named_server(name)
    return {**_launch_spec(server, server.cwd), "enabled": server.enabled}


def save_server(name, entry):
    with _registry_lock:
        if _external_config():
            raise PermissionError("MCP_SERVERS_CONFIG 生效时，注册表为只读。")
        if not _NAME.fullmatch(name):
            raise ValueError("MCP 服务名称无效。")
        path = mcp_servers_file()
        with pin_directory(path.parent, create=entry is not None) as directory:
            servers = _read_config(path, directory=directory)
            if entry is None:
                del servers[name]
            else:
                if name not in servers:
                    entry = {**entry, "enabled": False}
                server = _server(name, entry)
                with ExitStack() as stack:
                    _pin_executable(server.command, stack)
                    if server.cwd:
                        stack.enter_context(pin_directory(server.cwd))
                servers[name] = {
                    **_launch_spec(server, server.cwd),
                    "enabled": server.enabled,
                }
            if len(servers) > 4:
                raise ValueError("最多配置 4 个 MCP 服务。")
            raw = (
                json.dumps(
                    {"mcpServers": servers}, ensure_ascii=False, indent=2
                ).encode("utf-8")
                + b"\n"
            )
            if len(raw) > _MAX_WIRE:
                raise ValueError("MCP 配置超过 64 KiB。")
            replace_pinned(directory, path.name, raw)


def _pin_executable(command, stack):
    parent = _local_file(command, stack)
    fd = parent.open_read(command.name)
    stack.callback(os.close, fd)
    stat = os.fstat(fd)
    if not is_plain_file(stat):
        raise ValueError("MCP command 须为普通本机文件。")
    if os.name != "nt" and (not stat.st_mode & 0o111 or os.read(fd, 2) == b"#!"):
        raise ValueError("MCP command 须为本机非脚本可执行文件。")
    return fd


def _workdir(server, workspace):
    cwd = server.cwd or workspace
    if not cwd.is_absolute() or not cwd.is_relative_to(workspace):
        raise ValueError("MCP 工作目录须位于当前工作区内。")
    return cwd


def _identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _probe_plan(name, workspace):
    server = _named_server(name)
    cwd = _workdir(server, workspace)
    with ExitStack() as stack:
        executable = os.fstat(_pin_executable(server.command, stack))
        stack.enter_context(pin_directory(cwd))
    launch = _launch_spec(server, cwd)
    identity = _identity(executable)
    revision = sha256(
        json.dumps([name, launch, identity], sort_keys=True).encode()
    ).hexdigest()
    return server, {**launch, "revision": revision}, identity


def probe_preview(name, workspace):
    _, plan, _ = _probe_plan(name, workspace)
    return plan


async def probe(name, workspace, revision):
    with anyio.fail_after(_STARTUP):
        async with _probe_slot:
            server, plan, identity = await anyio.to_thread.run_sync(
                _probe_plan, name, workspace
            )
            if revision != plan["revision"]:
                raise ValueError("启动配置已变更，请重新确认。")
            catalog = await _discover((server,), workspace, probe_identity=identity)
    return [tool.name for tool in catalog.values()]


async def discover_for_turn(workspace, selected):
    if selected == []:
        return {}
    if selected is None:
        # The original explicit-file integration predates per-session selection.
        external = _external_config()
        return await discover(external, workspace) if external else {}
    _, servers = _registry()
    enabled = {server.name: server for server in servers if server.enabled}
    if any(name not in enabled for name in selected):
        raise ValueError("选择的 MCP 服务不存在或已停用。")
    return await _discover(
        (enabled[name] for name in dict.fromkeys(selected)), workspace
    )


def _safe_args(workspace, args):
    encoded = json.dumps(args, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) > _MAX_ARGS:
        raise ValueError("MCP 工具参数超过 16 KiB。")

    def check(value, path_value=False, depth=0):
        if depth > 16:
            raise ValueError("MCP 工具参数层级过深。")
        if isinstance(value, dict):
            for name, child in value.items():
                if name.casefold() in _COMMAND_KEYS:
                    raise ValueError("MCP 工具参数不可指定命令或工作目录。")
                check(child, bool(_PATH_KEY.search(name)), depth + 1)
        elif isinstance(value, list):
            for child in value:
                check(child, path_value, depth + 1)
        elif isinstance(value, str):
            parsed = PureWindowsPath(value)
            if (
                "\x00" in value
                or parsed.anchor
                or ".." in parsed.parts
                or value.startswith("~")
            ):
                raise ValueError("MCP 工具只接受工作区内的相对路径。")
            if path_value:
                if value in ("", "."):
                    if value == ".":
                        return
                    raise ValueError("MCP 路径不能为空。")
                target = resolve_path(workspace, value, allow_missing=True, write=True)
                with ExitStack() as stack:
                    folder = stack.enter_context(pin_directory(workspace))
                    for part in target.parent.relative_to(workspace).parts:
                        try:
                            folder = stack.enter_context(folder.child(part))
                        except FileNotFoundError:
                            break
                    else:
                        try:
                            info = folder.stat(target.name)
                        except FileNotFoundError:
                            return
                        if not (is_plain_file(info) or is_plain_directory(info)):
                            raise ValueError("MCP 路径须指向普通文件或目录。")

    check(args)
    return args


async def _stop(process):
    active = _processes.pop(process.pid, None)
    if active is None:
        return
    _, job = active
    with anyio.CancelScope(shield=True):
        with anyio.move_on_after(0.5):
            with suppress(
                OSError, anyio.BrokenResourceError, anyio.ClosedResourceError
            ):
                await process.stdin.aclose()
                await process.wait()
        if job:
            job.close()
        if os.name != "nt":
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        with anyio.move_on_after(2):
            await process.aclose()


async def shutdown():
    for process, _ in tuple(_processes.values()):
        await _stop(process)


@asynccontextmanager
async def _connection(server, workspace, *, probe_identity=None):
    cwd = _workdir(server, workspace)
    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper()
        in {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "TMPDIR"}
    }
    env["PATH"] = os.pathsep.join((str(server.command.parent), os.defpath))
    with ExitStack() as stack:
        executable_fd = _pin_executable(server.command, stack)
        if (
            probe_identity is not None
            and _identity(os.fstat(executable_fd)) != probe_identity
        ):
            raise ValueError("启动程序已变更，请重新确认。")
        directory = stack.enter_context(pin_directory(cwd))
        workdir, fds = directory.process_directory()
        executable = str(server.command)
        if os.name != "nt":
            descriptor_root = Path(workdir).parent
            executable = str(descriptor_root / str(executable_fd))
            fds = (*fds, executable_fd)
        kwargs = {"pass_fds": fds} if fds else {}
        with anyio.CancelScope(shield=True):
            process = await anyio.open_process(
                [executable, *server.args],
                cwd=workdir,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                **kwargs,
            )
            _processes[process.pid] = (process, None)
        try:
            if os.name == "nt":
                _processes[process.pid] = (process, _WindowsJob(process.pid))
            rpc = _Rpc(process)
            with anyio.fail_after(_STARTUP):
                hello = await rpc.request(
                    "initialize",
                    {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "Prism", "version": "1"},
                    },
                )
                if hello.get("protocolVersion") not in _VERSIONS:
                    raise ValueError("MCP 协议版本不受支持。")
                await rpc.send({"method": "notifications/initialized"})
            yield rpc
        finally:
            await _stop(process)


def _reject_constant(value: str):
    raise ValueError("MCP 消息包含非标准 JSON 数值。")


class _Rpc:
    def __init__(self, process):
        self.process = process
        self.pending = bytearray()
        self.serial = 0

    async def send(self, value):
        raw = json.dumps(
            {"jsonrpc": "2.0", **value}, ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        if len(raw) > _MAX_WIRE:
            raise ValueError("MCP 消息超过 64 KiB。")
        await self.process.stdin.send(raw + b"\n")

    async def request(self, method, params):
        self.serial += 1
        identifier = self.serial
        await self.send({"id": identifier, "method": method, "params": params})
        used = 0
        while used <= _MAX_WIRE:
            newline = self.pending.find(b"\n")
            if newline < 0:
                if used + len(self.pending) > _MAX_WIRE:
                    break
                try:
                    self.pending.extend(await self.process.stdout.receive(4096))
                except anyio.EndOfStream as error:
                    raise ValueError("MCP 服务提前退出。") from error
                continue
            used += newline + 1
            if used > _MAX_WIRE:
                break
            raw = bytes(self.pending[:newline])
            del self.pending[: newline + 1]
            try:
                message = json.loads(
                    raw.decode("utf-8"), parse_constant=_reject_constant
                )
            except RecursionError as exc:
                raise ValueError("MCP 消息嵌套过深。") from exc
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise ValueError("MCP 服务返回无效消息。")
            if "method" in message:
                if "id" in message:
                    response = (
                        {"result": {}}
                        if message["method"] == "ping"
                        else {
                            "error": {
                                "code": -32601,
                                "message": "Unsupported client request",
                            }
                        }
                    )
                    await self.send({"id": message["id"], **response})
                continue
            if type(message.get("id")) is int and message["id"] == identifier:
                if "error" in message or not isinstance(message.get("result"), dict):
                    raise ValueError("MCP 服务未成功完成请求。")
                return message["result"]
        raise ValueError("MCP 服务输出超过 64 KiB。")


async def discover(value, workspace):
    return await _discover(_settings(value), workspace)


def _unique_strings(values: object) -> bool:
    return (
        isinstance(values, list)
        and all(isinstance(value, str) for value in values)
        and len(set(values)) == len(values)
    )


def _schema_children(node: dict):
    # Only schema-bearing keywords introduce subschemas. Never interpret
    # property names, defaults, examples or enum values as schema keywords.
    for keyword, value in node.items():
        if keyword == "type":
            types = [value] if isinstance(value, str) else value
            if (
                not types
                or not _unique_strings(types)
                or not _SCHEMA_TYPES.issuperset(types)
            ):
                raise ValueError("MCP 工具参数类型无效。")
        elif keyword == "required":
            if not _unique_strings(value):
                raise ValueError("MCP 工具必填字段无效。")
        elif keyword in _SCHEMA_MAPS:
            if not isinstance(value, dict):
                raise ValueError("MCP 工具参数定义映射无效。")
            yield from value.values()
        elif keyword in _SCHEMA_LISTS:
            if not isinstance(value, list) or not value:
                raise ValueError("MCP 工具参数定义列表无效。")
            yield from value
        elif keyword in _SCHEMA_SINGLES:
            yield value


def _validate_input_schema(schema: dict) -> None:
    """Bound structural validation per tool; never resolve references or fetch URLs."""
    pending = [(schema, 0)]
    nodes = 1
    while pending:
        node, depth = pending.pop()
        if isinstance(node, bool):
            continue
        if not isinstance(node, dict):
            raise ValueError("MCP 工具参数子定义无效。")
        for child in _schema_children(node):
            nodes += 1
            if depth >= _MAX_SCHEMA_DEPTH or nodes > _MAX_SCHEMA_NODES:
                raise ValueError("MCP 工具参数定义超出嵌套深度或节点上限。")
            pending.append((child, depth + 1))


def _listed_tool(server: Server, item: object) -> tuple[str, Tool]:
    """Validate the MCP fields we expose before converting to a function tool."""
    if not isinstance(item, dict):
        raise ValueError("MCP 工具条目无效。")
    name = item.get("name")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError("MCP 工具名称无效。")
    key = f"mcp_{server.name}_{name}".replace(".", "_").replace("-", "_")
    if len(key) > 64:
        raise ValueError("MCP 工具完整名称过长。")
    description = item.get("description", name)
    if not isinstance(description, str):
        raise ValueError("MCP 工具描述无效。")
    schema = item.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError("MCP 工具参数须为对象定义。")
    _validate_input_schema(schema)
    return key, Tool(
        server,
        name,
        {
            "type": "function",
            "function": {
                "name": key,
                "description": "Local MCP, requires approval. Use workspace-relative paths. "
                + (description or name)[:500],
                "parameters": schema,
            },
        },
    )


async def _discover(servers, workspace, *, probe_identity=None):
    # One batch spans every page of every selected server. A truncated list
    # could hide a normalized name collision, even after exactly 32 tools.
    catalog = {}
    for server in servers:
        with anyio.fail_after(_STARTUP):
            async with _connection(
                server, workspace, probe_identity=probe_identity
            ) as rpc:
                cursor = None
                seen = set()
                for _ in range(_MAX_LIST_PAGES):
                    page = await rpc.request(
                        "tools/list", {"cursor": cursor} if cursor else {}
                    )
                    items = page.get("tools")
                    if not isinstance(items, list):
                        raise ValueError("MCP 工具列表无效。")
                    if len(catalog) + len(items) > _MAX_TOOLS:
                        raise ValueError("MCP 工具数量超过上限。")
                    for item in items:
                        key, tool = _listed_tool(server, item)
                        if key in catalog:
                            raise ValueError("MCP 工具名称规范化后冲突。")
                        catalog[key] = tool
                    if "nextCursor" not in page:
                        break
                    cursor = page["nextCursor"]
                    if not isinstance(cursor, str) or not cursor or cursor in seen:
                        raise ValueError("MCP 工具列表分页标记无效。")
                    seen.add(cursor)
                else:
                    raise ValueError("MCP 工具列表分页超过上限。")
    return catalog


def prepare(workspace, args):
    try:
        return _safe_args(workspace, args)
    except (OSError, RuntimeError) as error:
        raise ValueError("MCP 工具参数包含无效的工作区路径。") from error


async def call(tool, workspace, args):
    args = prepare(workspace, args)
    async with _connection(tool.server, workspace) as rpc:
        with anyio.fail_after(_CALL):
            result = await rpc.request(
                "tools/call", {"name": tool.name, "arguments": args}
            )
    content = result.get("content")
    texts = (
        [
            item["text"]
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]
        if isinstance(content, list)
        else []
    )
    if not texts and "structuredContent" in result:
        texts = [json.dumps(result["structuredContent"], ensure_ascii=False)]
    output = (
        Sanitizer(restore=False).scrub("\n".join(texts))
        or "MCP 工具没有返回可显示的文本。"
    )
    raw = output.encode("utf-8")
    if len(raw) > 32 * 1024:
        output = raw[: 32 * 1024 - 80].decode("utf-8", "ignore") + "\n[MCP 输出已截断]"
    return not bool(result.get("isError")), output
