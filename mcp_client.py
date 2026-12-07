"""Opt-in MCP stdio client for an operator-configured local workspace."""

from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path, PureWindowsPath
import re
import signal
import subprocess

import anyio

from agent_tools import _WindowsJob, _read_bytes, resolve_path
from local_paths import is_plain_directory, is_plain_file, pin_directory
from sanitizer import Sanitizer

_STARTUP = 10
_CALL = 20
_MAX_WIRE = 64 * 1024
_MAX_ARGS = 16 * 1024
_MAX_TOOLS = 32
_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_PATH_KEY = re.compile(
    r"(?:^|_)(?:paths?|files?|directory|directories|workspace|source|destination|target)(?:$|_)",
    re.I,
)
_COMMAND_KEYS = {"cmd", "command", "executable", "argv", "cwd", "shell"}
_processes = {}


@dataclass(frozen=True)
class Server:
    name: str
    command: Path
    args: tuple[str, ...]
    cwd: Path | None
    risk: str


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


def _settings(value):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("MCP_SERVERS_CONFIG 须为本机绝对路径。")
    with ExitStack() as stack:
        parent = _local_file(path, stack)
        payload = json.loads(_read_bytes(path, _MAX_WIRE, directory=parent))
    servers = payload.get("mcpServers") if isinstance(payload, dict) else None
    if (
        not isinstance(servers, dict)
        or len(servers) > 4
        or set(payload) != {"mcpServers"}
    ):
        raise ValueError("MCP 配置须包含至多 4 个 mcpServers 条目。")
    result = []
    for name, entry in servers.items():
        if (
            not _NAME.fullmatch(name)
            or not isinstance(entry, dict)
            or set(entry) - {"command", "args", "cwd", "risk"}
        ):
            raise ValueError("MCP 服务配置字段无效。")
        command = Path(entry.get("command", ""))
        args = entry.get("args", [])
        cwd = entry.get("cwd")
        risk = entry.get("risk", "write")
        if (
            not command.is_absolute()
            or command.suffix.casefold() in {".bat", ".cmd", ".ps1"}
            or (os.name == "nt" and command.suffix.casefold() != ".exe")
        ):
            raise ValueError("MCP command 须为本机可执行文件绝对路径。")
        if (
            not isinstance(args, list)
            or len(args) > 32
            or any(
                not isinstance(arg, str) or len(arg) > 2048 or "\x00" in arg
                for arg in args
            )
            or risk not in ("write", "network")
        ):
            raise ValueError("MCP args 或 risk 无效。")
        result.append(
            Server(
                name, command, tuple(args), Path(cwd) if cwd is not None else None, risk
            )
        )
    return result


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
async def _connection(server, workspace):
    cwd = server.cwd or workspace
    if not cwd.is_absolute() or not cwd.is_relative_to(workspace):
        raise ValueError("MCP 工作目录须位于当前工作区内。")
    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper()
        in {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "TMPDIR"}
    }
    env["PATH"] = os.pathsep.join((str(server.command.parent), os.defpath))
    with ExitStack() as stack:
        executable_parent = _local_file(server.command, stack)
        executable_fd = executable_parent.open_read(server.command.name)
        stack.callback(os.close, executable_fd)
        if not is_plain_file(os.fstat(executable_fd)):
            raise ValueError("MCP command 须为普通本机文件。")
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
            message = json.loads(raw.decode("utf-8"))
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
    catalog = {}
    for server in _settings(value):
        with anyio.fail_after(_STARTUP):
            async with _connection(server, workspace) as rpc:
                cursor = None
                for _ in range(4):
                    page = await rpc.request(
                        "tools/list", {"cursor": cursor} if cursor else {}
                    )
                    for item in page.get("tools", []):
                        if not isinstance(item, dict):
                            continue
                        name, schema = item.get("name"), item.get("inputSchema")
                        if (
                            not isinstance(name, str)
                            or not _NAME.fullmatch(name)
                            or not isinstance(schema, dict)
                            or schema.get("type") != "object"
                        ):
                            continue
                        key = f"mcp_{server.name}_{name}".replace(".", "_").replace(
                            "-", "_"
                        )
                        if len(key) > 64 or key in catalog:
                            continue
                        description = str(item.get("description") or name)[:500]
                        catalog[key] = Tool(
                            server,
                            name,
                            {
                                "type": "function",
                                "function": {
                                    "name": key,
                                    "description": "Local MCP, requires approval. Use workspace-relative paths. "
                                    + description,
                                    "parameters": schema,
                                },
                            },
                        )
                        if len(catalog) >= _MAX_TOOLS:
                            return catalog
                    cursor = page.get("nextCursor")
                    if not isinstance(cursor, str) or not cursor:
                        break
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
