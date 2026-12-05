"""Bounded tools for the local Agent workspace."""

import base64
import codecs
from dataclasses import dataclass
from fnmatch import fnmatchcase
from itertools import islice
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import signal
import subprocess
import sys

import anyio

from local_paths import is_plain_directory, is_plain_file, pin_directory

MAX_TEXT_BYTES = 256 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024
_IGNORED_DIRECTORIES = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "target",
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    ".idea",
    ".vscode",
    ".gradle",
    ".mvn",
    ".next",
    ".nuxt",
    ".cache",
    ".turbo",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    "coverage",
    "logs",
    "out",
}
_IGNORED_DISCOVERY_FILES = {
    ".flattened-pom.xml",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
}
_IGNORED_DISCOVERY_SUFFIXES = {".log", ".min.js", ".min.css", ".map"}
_KEY_MANIFESTS = (
    "readme*",
    "agents.md",
    "claude.md",
    "pom.xml",
    "build.gradle*",
    "settings.gradle*",
    "package.json",
    "pyproject.toml",
    "go.mod",
    "cargo.toml",
    "dockerfile",
    "docker-compose*.yml",
    "docker-compose*.yaml",
    "application*.yml",
    "application*.yaml",
    "application*.properties",
)
_TREE_TRUNCATED = '结果已截断，请对具体子目录调用 tree(directory="...") 继续查看。'
_FIND_TRUNCATED = "结果已截断（建议改用 tree 查看目录结构，或缩小 directory/pattern）。"
_GREP_TRUNCATED = "结果已截断，请缩小搜索范围。"
_SEARCH_BUDGET = "搜索预算已用完，请缩小搜索范围。"
_PRIVATE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".ppk"}
_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}
_BINARY_EXTENSIONS = {".exe", ".dll", ".so", ".dylib", ".class", ".jar", ".bin"}
_DEVICES = re.compile(
    r"^(?:con|conin\$|conout\$|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])$", re.I
)
_COMMAND_ENV = {
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "WINDIR",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "JAVA_HOME",
    "MAVEN_HOME",
}
_VERSION_COMMANDS = {
    "git --version": "git",
    "node --version": "node",
    "python --version": "python",
}
_JOURNAL_ROOT = Path(__file__).resolve().parent / "data" / "agent_sessions"


@dataclass(frozen=True)
class WorkspaceImage:
    mime_type: str
    data: str
    filename: str


@dataclass(frozen=True)
class CommandResult:
    output: str
    returncode: int | None
    timed_out: bool


def _private(part):
    lower = part.casefold()
    return (
        lower == ".git"
        or lower.startswith(".pi-edit-")
        or (lower == ".env" or lower.startswith(".env."))
        and lower not in _ENV_TEMPLATES
        or lower.split(".", 1)[0] in {"id_rsa", "id_ed25519"}
        or Path(lower).suffix in _PRIVATE_SUFFIXES
    )


def _parts(name):
    if not isinstance(name, str) or not name or len(name) > 1024 or not name.strip():
        raise ValueError("请填写工作区内的相对路径。")
    parsed = PureWindowsPath(name)
    if parsed.anchor or any(
        part == ".."
        or part.endswith((".", " "))
        or _DEVICES.fullmatch(part.split(".", 1)[0].rstrip(" "))
        or any(ord(char) < 32 or char in ':*?"<>|' for char in part)
        for part in parsed.parts
    ):
        raise ValueError("请使用工作区内的相对路径。")
    if any(_private(part) for part in parsed.parts):
        raise ValueError("此路径受工作区保护。")
    return parsed.parts


def _journal_roots():
    return _JOURNAL_ROOT, _JOURNAL_ROOT.resolve(strict=False)


def resolve_path(root, name, *, directory=False, allow_missing=False, write=False):
    """Check both the requested path and its resolved target."""
    root = root.resolve(strict=True)
    parts = _parts(name)
    if not parts and not directory:
        raise ValueError("请选择单个普通文件。")
    requested = root.joinpath(*parts)
    journal_roots = _journal_roots()
    if any(requested.is_relative_to(journal) for journal in journal_roots):
        raise ValueError("此路径受工作区保护。")
    target = requested.resolve(strict=not allow_missing)
    if not target.is_relative_to(root):
        raise ValueError("文件路径超出工作区范围。")
    if any(_private(part) for part in target.relative_to(root).parts) or any(
        target.is_relative_to(journal) for journal in journal_roots
    ):
        raise ValueError("此路径受工作区保护。")
    if write and requested != target:
        raise ValueError("请选择工作区中的原始文件路径。")
    if directory and not target.is_dir():
        raise ValueError("请选择工作区中已有的目录。")
    return target


def _read_bytes(target, limit, *, prefix=False, directory=None):
    expected = directory.stat(target.name) if directory is not None else target.stat()
    if not is_plain_file(expected):
        raise ValueError("请选择普通文件。")
    if expected.st_size > limit and not prefix:
        raise ValueError(f"文件超过 {limit // 1024} KiB。")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = (
        directory.open_read(target.name)
        if directory is not None
        else os.open(target, flags)
    )
    with os.fdopen(fd, "rb") as stream:
        current = os.fstat(stream.fileno())
        if (
            not is_plain_file(current)
            or not os.path.samestat(expected, current)
            or (directory is None and target.resolve(strict=True) != target)
        ):
            raise ValueError("读取前文件发生变化，请重试。")
        content = stream.read(limit if prefix else limit + 1)
    if len(content) > limit:
        raise ValueError(f"文件超过 {limit // 1024} KiB。")
    return content


def check_text_extension(target):
    if target.suffix.casefold() in _BINARY_EXTENSIONS:
        raise ValueError("此扩展名不支持作为 UTF-8 文本处理。")


def decode_text(content):
    if b"\x00" in content:
        raise ValueError("文件含二进制内容，请提供 UTF-8 文本。")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("文件不是有效的 UTF-8 文本。") from error


def text_bytes(target):
    check_text_extension(target)
    return _read_bytes(target, MAX_TEXT_BYTES)


def read_file(root, path):
    return decode_text(text_bytes(resolve_path(root, path)))


def workspace_instructions(root, *, directory=None):
    limit = 16 * 1024
    for name in ("AGENTS.md", "CLAUDE.md"):
        try:
            target = root / name if directory is not None else resolve_path(root, name)
            content = _read_bytes(target, limit, prefix=True, directory=directory)
            if b"\x00" in content:
                continue
            value = codecs.getincrementaldecoder("utf-8")().decode(
                content, final=len(content) < limit
            )
        except (OSError, ValueError):
            continue
        return name, value
    return None


def read_image(root, path):
    target = resolve_path(root, path)
    content = _read_bytes(target, MAX_IMAGE_BYTES)
    mime = None
    if (
        len(content) >= 45
        and content.startswith(b"\x89PNG\r\n\x1a\n")
        and content[8:16] == b"\x00\x00\x00\x0dIHDR"
        and content[-8:-4] == b"IEND"
    ):
        mime = "image/png"
    elif (
        len(content) >= 12
        and content.startswith(b"\xff\xd8\xff")
        and content.endswith(b"\xff\xd9")
    ):
        mime = "image/jpeg"
    elif (
        len(content) >= 21
        and content[:4] == b"RIFF"
        and content[8:12] == b"WEBP"
        and content[12:16] in {b"VP8 ", b"VP8L", b"VP8X"}
        and int.from_bytes(content[4:8], "little") == len(content) - 8
    ):
        mime = "image/webp"
    elif (
        len(content) >= 14
        and content[:6] in {b"GIF87a", b"GIF89a"}
        and content.endswith(b";")
    ):
        mime = "image/gif"
    if mime is None:
        raise ValueError("文件不是有效的 PNG、JPEG、WebP 或 GIF 图片。")
    return WorkspaceImage(mime, base64.b64encode(content).decode("ascii"), target.name)


def _is_ignored_dir(rel_parts, name):
    lower = name.casefold()
    return lower in _IGNORED_DIRECTORIES or (
        lower == "log" and all(part.casefold() != "src" for part in rel_parts)
    )


def _is_discovery_noise_file(name, explicit_pattern=None):
    lower = name.casefold()
    pattern = explicit_pattern.casefold().rsplit("/", 1)[-1] if explicit_pattern else ""
    if lower in _IGNORED_DISCOVERY_FILES:
        return lower.rsplit(".", 1)[0] not in pattern
    return any(
        lower.endswith(suffix) and suffix not in pattern
        for suffix in _IGNORED_DISCOVERY_SUFFIXES
    )


def _directory(root, directory):
    requested = root
    for part in _parts(directory):
        requested /= part
        if requested.is_symlink() or requested.is_junction():
            raise ValueError("探索目录不允许使用符号链接或联接。")
    target = resolve_path(root, directory, directory=True)
    if requested != target:
        raise ValueError("请选择工作区中的原始目录路径。")
    return target


def _sort_key(path):
    return path.name.casefold(), path.name


class _Discovery:
    """Count all encountered nodes, including entries excluded from output."""

    def __init__(self, root, directory, node_limit, explicit_pattern=None):
        self.root = Path(root).absolute()
        try:
            with pin_directory(self.root):
                self.start = _directory(self.root, directory)
        except NotADirectoryError as error:
            raise ValueError("请选择工作区中的原始目录路径。") from error
        self.journals = _journal_roots()
        self.remaining = node_limit
        self.truncated = False
        self.explicit_pattern = explicit_pattern

    def scan(self, folder):
        directories, files = [], []
        parts = folder.relative_to(self.root).parts
        try:
            _directory(self.root, folder.relative_to(self.root).as_posix())
            with pin_directory(folder) as pinned, pinned.scandir() as entries:
                for entry in islice(entries, self.remaining):
                    self.remaining -= 1
                    path = folder / entry.name
                    try:
                        if (
                            not entry.name.isprintable()
                            or _private(entry.name)
                            or any(
                                path.is_relative_to(journal)
                                for journal in self.journals
                            )
                        ):
                            continue
                        info = entry.stat(follow_symlinks=False)
                        if is_plain_directory(info):
                            if not _is_ignored_dir(parts, entry.name):
                                directories.append(path)
                        elif is_plain_file(info) and not _is_discovery_noise_file(
                            entry.name, self.explicit_pattern
                        ):
                            files.append(path)
                    except OSError:
                        continue
        except (OSError, ValueError, RuntimeError):
            return [], []
        if not self.remaining:
            # A partial directory would depend on filesystem iteration order.
            self.truncated = True
            return [], []
        return sorted(directories, key=_sort_key), sorted(files, key=_sort_key)


def _entries(scan):
    pending = [scan.start]
    while pending:
        folders, files = scan.scan(pending.pop())
        for file in files:
            yield file.relative_to(scan.root).as_posix(), file.name
        if scan.truncated:
            break
        pending.extend(reversed(folders))


def _bounded_lines(lines, max_lines, byte_limit, notice, *, truncated=False):
    output = []
    size = 0
    available = byte_limit - len(notice.encode("utf-8"))
    for line in lines:
        if line is None:
            truncated = True
            break
        width = len(line.encode("utf-8", errors="replace")) + 1
        if len(output) >= max_lines or size + width > available:
            truncated = True
            break
        output.append(line)
        size += width
    if truncated:
        output.append(notice)
    return "\n".join(output)


def _layout(scan, depth):
    def walk(level, directories, files):
        prefix = "  " * level
        manifests, regular = [], []
        for file in files:
            if any(
                fnmatchcase(file.name.casefold(), pattern) for pattern in _KEY_MANIFESTS
            ):
                manifests.append(file)
            else:
                regular.append(file)
        for file in manifests:
            yield prefix + file.name
        for child in directories:
            nested, child_files = scan.scan(child)
            if scan.truncated:
                yield None
                return
            yield f"{prefix}{child.name}/ ({len(nested)} dirs, {len(child_files)} files)"
            if level + 1 < depth:
                yield from walk(level + 1, nested, child_files)
                if scan.truncated:
                    return
        for file in regular[:12]:
            yield prefix + file.name
        if len(regular) > 12:
            yield f"{prefix}… (+{len(regular) - 12} more files)"

    directories, files = scan.scan(scan.start)
    if scan.truncated:
        yield None
    else:
        yield from walk(0, directories, files)


def _tree(root, directory=".", max_depth=2, max_entries=160):
    if type(max_depth) is not int or not 1 <= max_depth <= 4:
        raise ValueError("max_depth 须在 1 至 4 之间。")
    if type(max_entries) is not int or not 20 <= max_entries <= 300:
        raise ValueError("max_entries 须在 20 至 300 之间。")
    scan = _Discovery(root, directory, 10_000)
    return (
        _bounded_lines(
            _layout(scan, max_depth), max_entries, 16 * 1024, _TREE_TRUNCATED
        )
        or "没有可显示的文件或目录。"
    )


def _manifest_path(root, name):
    target = resolve_path(root, name)
    if (
        target != root / name
        or target.is_symlink()
        or target.is_junction()
        or not target.is_file()
    ):
        raise ValueError("请选择工作区中的原始文件路径。")
    return target


def _manifest(root, name):
    try:
        target = _manifest_path(root, name)
        with pin_directory(target.parent) as folder:
            return decode_text(_read_bytes(target, 64 * 1024, directory=folder))
    except (OSError, ValueError, RuntimeError):
        return ""


def workspace_overview(root: Path) -> str:
    scan = _Discovery(root, ".", 3_000)
    pom = re.sub(r"<!--.*?(?:-->|\Z)", "", _manifest(scan.root, "pom.xml"), flags=re.S)
    opening = re.search(r"<modules\s*>", pom)
    modules = []
    if opening:
        closing = re.search(r"</modules\s*>", pom[opening.end() :])
        if closing:
            section = pom[opening.end() : opening.end() + closing.start()]
            modules = re.findall(r"<module\s*>([^<&]{1,256})</module\s*>", section)
    try:
        package = json.loads(_manifest(scan.root, "package.json") or "{}")
    except (ValueError, RecursionError):
        package = {}
    workspaces = package.get("workspaces") if isinstance(package, dict) else None
    if isinstance(workspaces, dict):
        workspaces = workspaces.get("packages")
    modules = sorted(
        {
            name.strip()
            for name in modules
            if name.strip() and name.strip().isprintable()
        }
    )
    workspaces = (
        sorted(
            {
                name.strip()
                for name in workspaces
                if isinstance(name, str) and name.strip().isprintable()
            }
        )
        if isinstance(workspaces, list)
        else []
    )

    notice = "... (overview truncated)"
    # One displayed level plus each child's direct counts visits two levels.
    layout = _bounded_lines(_layout(scan, 1), 3000, 2304, notice).splitlines()
    layout_truncated = bool(layout and layout[-1] == notice)
    if layout_truncated:
        layout.pop()

    def lines():
        yield "Workspace layout (depth <= 2):"
        yield from layout
        if modules:
            yield f"Maven modules ({len(modules)}):"
            yield from ("  " + name for name in modules)
        if workspaces:
            yield "NPM/Yarn workspaces:"
            yield from ("  " + name for name in workspaces)
        if not (modules or workspaces):
            candidates = (
                "settings.gradle",
                "settings.gradle.kts",
                "pyproject.toml",
                "Cargo.toml",
                "go.mod",
                "docker-compose.yml",
                "README.md",
            )
            present = []
            for name in candidates:
                try:
                    _manifest_path(scan.root, name)
                except (OSError, ValueError, RuntimeError):
                    continue
                present.append(name)
            if present:
                yield "Key entry files: " + ", ".join(present)

    return _bounded_lines(lines(), 3000, 4 * 1024, notice, truncated=layout_truncated)


def _pattern(value, *, empty=False):
    if not isinstance(value, str) or len(value) > 256 or not empty and not value:
        raise ValueError("搜索条件须为 1 至 256 个字符。")
    return value


def _glob(relative, name, pattern):
    return (
        fnmatchcase(relative.casefold(), pattern.casefold())
        or ("/" not in pattern and fnmatchcase(name.casefold(), pattern.casefold()))
        or (pattern.startswith("**/") and _glob(relative, name, pattern[3:]))
    )


def _find(root, pattern, directory="."):
    pattern = _pattern(pattern).replace("\\", "/")
    scan = _Discovery(root, directory, 40_000, pattern)
    matches = []
    matched_bytes = 0
    for scanned, (relative, name) in enumerate(_entries(scan)):
        if scanned >= 20_000:
            scan.truncated = True
            break
        if _glob(relative, name, pattern):
            matched_bytes += len(relative.encode("utf-8", errors="replace")) + 1
            matches.append(relative)
            if len(matches) > 150 or matched_bytes > 16 * 1024:
                break
    return (
        _bounded_lines(
            sorted(matches), 150, 16 * 1024, _FIND_TRUNCATED, truncated=scan.truncated
        )
        or "没有匹配的文件。"
    )


def _matcher(pattern, case_sensitive):
    # Permit useful simple patterns without backreferences, lookarounds, repeated
    # groups or multiple quantifiers that can explode on an untrusted long line.
    simple = re.sub(r"\\.|\[(?:\\.|[^\]\\])*\]", "", pattern)
    if (
        not re.search(r"\\[1-9]", pattern)
        and "(?" not in simple
        and not re.search(r"\)[*+?{]", simple)
    ):
        if len(re.findall(r"[*+?{]", simple)) <= 1 and not ("{" in simple):
            try:
                return re.compile(
                    pattern, 0 if case_sensitive else re.IGNORECASE
                ).search
            except re.error:
                pass
    match = pattern if case_sensitive else pattern.casefold()
    return lambda line: match in (line if case_sensitive else line.casefold())


def _grep(
    root, pattern, directory=".", file_glob=None, case_sensitive=False, files_only=False
):
    if not isinstance(case_sensitive, bool):
        raise ValueError("case_sensitive 须为布尔值。")
    if not isinstance(files_only, bool):
        raise ValueError("files_only 须为布尔值。")
    matches = []
    total = inspected = 0
    match = _matcher(_pattern(pattern), case_sensitive)
    glob = _pattern(file_glob).replace("\\", "/") if file_glob is not None else None
    scan = _Discovery(root, directory, 40_000, glob)
    for scanned, (relative, name) in enumerate(_entries(scan)):
        if scanned >= 20_000 or inspected >= 8 * 1024 * 1024:
            scan.truncated = True
            break
        if glob is not None and not _glob(relative, name, glob):
            continue
        try:
            target = resolve_path(scan.root, relative)
            if (
                target != scan.root / relative
                or target.is_symlink()
                or target.is_junction()
            ):
                continue
            check_text_extension(target)
            limit = min(MAX_TEXT_BYTES, 8 * 1024 * 1024 - inspected)
            with pin_directory(target.parent) as folder:
                if (
                    limit < MAX_TEXT_BYTES
                    and limit < folder.stat(target.name).st_size <= MAX_TEXT_BYTES
                ):
                    scan.truncated = True
                    break
                contents = _read_bytes(target, limit, directory=folder)
            inspected += len(contents)
            lines = decode_text(contents).splitlines()
        except (OSError, ValueError):
            continue
        if files_only:
            count = sum(bool(match(line[:4096])) for line in lines)
            if count:
                matches.append((-count, relative))
            continue
        for number, line in enumerate(lines, 1):
            if not match(line[:4096]):
                continue
            entry = f"{relative}:{number}: {line[:2048]}"
            total += len(entry.encode("utf-8")) + 1
            if total > 32 * 1024 - 80 or len(matches) == 100:
                return _bounded_lines(
                    matches, 100, 32 * 1024, _GREP_TRUNCATED, truncated=True
                )
            matches.append(entry)
    if files_only:
        lines = (
            f"{relative} ({-count} matches)" for count, relative in sorted(matches)
        )
        notice = _SEARCH_BUDGET if scan.truncated else _GREP_TRUNCATED
        output = _bounded_lines(lines, 100, 16 * 1024, notice, truncated=scan.truncated)
    else:
        output = _bounded_lines(
            matches, 100, 32 * 1024, _SEARCH_BUDGET, truncated=scan.truncated
        )
    return output or "没有匹配的文本。"


def _read_lines(root, file_path, offset=1, limit=200):
    if (
        type(offset) is not int
        or offset < 1
        or type(limit) is not int
        or not 1 <= limit <= 400
    ):
        raise ValueError("offset 须为正整数，limit 须在 1 至 400 之间。")
    lines = read_file(root, file_path).splitlines()
    results = []
    size = 0
    end = min(len(lines), offset - 1 + limit)
    for index in range(offset - 1, end):
        entry = f"{index + 1}: {lines[index]}"
        width = len(entry.encode("utf-8")) + 1
        if width > 60 * 1024 - 64:
            entry = (
                entry.encode("utf-8")[: 60 * 1024 - 96].decode("utf-8", "ignore")
                + " [该行已截断]"
            )
            width = len(entry.encode("utf-8")) + 1
        if size + width > 60 * 1024 - 64:
            end = index
            break
        results.append(entry)
        size += width
    content = "\n".join(results) or "此位置没有内容。"
    return (
        f"{content}\nContinue with offset {end + 1}." if end < len(lines) else content
    )


async def execute_read_tool(root, name, args):
    reads = {
        "tree": _tree,
        "find": _find,
        "grep": _grep,
        "read": _read_lines,
        "read_image": read_image,
    }
    if name not in reads:
        raise ValueError("未知的工作区读取工具。")
    try:
        return await anyio.to_thread.run_sync(
            lambda: reads[name](root, **args), abandon_on_cancel=True
        )
    except TypeError as error:
        raise ValueError("读取工具参数无效。") from error


def tool_definitions(permission, *, image_capable=False, recycle_available=False):
    path = {"type": "string", "minLength": 1, "maxLength": 1024}
    text = {"type": "string", "maxLength": MAX_TEXT_BYTES}
    search = {"type": "string", "minLength": 1, "maxLength": 256}
    positive = {"type": "integer", "minimum": 1}
    file_arg = {"file_path": path}

    def schema(name, description, properties, required):
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": properties,
                    "required": required,
                },
            },
        }

    tools = [
        schema(
            "tree",
            "Inspect a compact directory layout and key manifests before exploring a repository.",
            {
                "directory": path,
                "max_depth": {**positive, "maximum": 4},
                "max_entries": {"type": "integer", "minimum": 20, "maximum": 300},
            },
            [],
        ),
        schema(
            "find",
            "Recursively find workspace files by glob. Paths are relative to the workspace.",
            {"pattern": search, "directory": path},
            ["pattern"],
        ),
        schema(
            "grep",
            "Search UTF-8 workspace files using a simple regex or literal text. "
            "Use files_only to rank files by matching line count.",
            {
                "pattern": search,
                "directory": path,
                "file_glob": search,
                "case_sensitive": {"type": "boolean"},
                "files_only": {"type": "boolean"},
            },
            ["pattern"],
        ),
        schema(
            "read",
            "Read a UTF-8 workspace file. Offset and limit refer to line numbers.",
            {**file_arg, "offset": positive, "limit": {**positive, "maximum": 400}},
            ["file_path"],
        ),
    ]
    if image_capable:
        tools.append(
            schema(
                "read_image",
                "Read a PNG, JPEG, WebP or GIF workspace image.",
                file_arg,
                ["file_path"],
            )
        )
    if permission in {"ask", "auto_edit"}:
        tools.extend(
            [
                schema(
                    "edit",
                    "Replace one exact occurrence in a text file. Read it before editing.",
                    {**file_arg, "old_text": text, "new_text": text},
                    ["file_path", "old_text", "new_text"],
                ),
                schema(
                    "write",
                    "Create or replace a workspace UTF-8 text file.",
                    {**file_arg, "content": text},
                    ["file_path", "content"],
                ),
                schema(
                    "run_command",
                    "Run a command in the workspace after user authorization.",
                    {
                        "command": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 4096,
                        },
                        "timeout_sec": {"type": "number"},
                    },
                    ["command"],
                ),
            ]
        )
        if recycle_available:
            tools.append(
                schema(
                    "delete",
                    "Move an existing workspace file to the Recycle Bin only after user approval.",
                    file_arg,
                    ["file_path"],
                )
            )
    return tools


def validate_command(command, timeout_sec=90):
    if (
        not isinstance(command, str)
        or not command.strip()
        or len(command) > 4096
        or "\x00" in command
        or any(ord(char) < 32 and char not in "\t\r\n" for char in command)
    ):
        raise ValueError("请填写有效的命令，长度不超过 4096 字符。")
    if (
        type(timeout_sec) not in (int, float)
        or isinstance(timeout_sec, float)
        and not math.isfinite(timeout_sec)
    ):
        raise ValueError("命令超时必须是有限数值。")
    return max(5, min(180, timeout_sec))


def command_prefix(command):
    if not isinstance(command, str) or not re.fullmatch(
        r"[A-Za-z]+[ \t]+--version[ \t]*", command
    ):
        return None
    normalized = " ".join(command.split()).lower()
    return normalized if normalized in _VERSION_COMMANDS else None


def _version_executable(prefix, root):
    name = _VERSION_COMMANDS[prefix]
    workspace = root.resolve()
    if name == "python":
        candidate = Path(sys.executable).resolve()
        if candidate.is_file() and not candidate.is_relative_to(workspace):
            return candidate
        # This project may run the proxy's trusted interpreter from its own workspace.
        if candidate.is_file() and candidate.is_relative_to(
            Path(__file__).resolve().parent / ".venv"
        ):
            return candidate
    else:
        for entry in os.get_exec_path():
            folder = Path(entry)
            if not folder.is_absolute():
                continue
            target = folder / (f"{name}.exe" if os.name == "nt" else name)
            if target.is_file() and not target.resolve().is_relative_to(workspace):
                return target.resolve()
    raise ValueError("找不到可信的版本查询程序。")


def _windows_system_file(relative):
    system = (
        Path(os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows")
        / "System32"
    )
    return str(system / relative)


class _WindowsJob:
    """Kill every process in the job when its last handle is closed."""

    def __init__(self, pid):
        import ctypes as ct
        from ctypes import wintypes as wt

        class Limits(ct.Structure):
            _fields_ = [
                ("process_time", ct.c_int64),
                ("job_time", ct.c_int64),
                ("flags", wt.DWORD),
                ("minimum_ws", ct.c_size_t),
                ("maximum_ws", ct.c_size_t),
                ("count", wt.DWORD),
                ("affinity", ct.c_size_t),
                ("priority", wt.DWORD),
                ("scheduling", wt.DWORD),
            ]

        class ExtendedLimits(ct.Structure):
            _fields_ = [
                ("basic", Limits),
                ("io", ct.c_uint64 * 6),
                ("memory", ct.c_size_t * 4),
            ]

        kernel = ct.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = (ct.c_void_p, wt.LPCWSTR)
        kernel.CreateJobObjectW.restype = wt.HANDLE
        kernel.SetInformationJobObject.argtypes = (
            wt.HANDLE,
            ct.c_int,
            ct.c_void_p,
            wt.DWORD,
        )
        kernel.SetInformationJobObject.restype = wt.BOOL
        kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
        kernel.OpenProcess.restype = wt.HANDLE
        kernel.AssignProcessToJobObject.argtypes = (wt.HANDLE, wt.HANDLE)
        kernel.AssignProcessToJobObject.restype = wt.BOOL
        kernel.CloseHandle.argtypes = (wt.HANDLE,)
        kernel.CloseHandle.restype = wt.BOOL
        self._close = kernel.CloseHandle
        self._job = kernel.CreateJobObjectW(None, None)
        if not self._job:
            raise ct.WinError(ct.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        process = None
        try:
            if not kernel.SetInformationJobObject(
                self._job, 9, ct.byref(limits), ct.sizeof(limits)
            ):
                raise ct.WinError(ct.get_last_error())
            process = kernel.OpenProcess(
                0x101, False, pid
            )  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
            if not process or not kernel.AssignProcessToJobObject(self._job, process):
                raise ct.WinError(ct.get_last_error())
        except OSError:
            self.close()
            raise
        finally:
            if process:
                self._close(process)

    def close(self):
        if self._job:
            self._close(self._job)
            self._job = None


class _Output:
    def __init__(self):
        self.head = bytearray()
        self.tail = bytearray()
        self.size = 0

    def feed(self, chunk):
        self.size += len(chunk)
        room = max(0, 6 * 1024 - len(self.head))
        self.head.extend(chunk[:room])
        self.tail.extend(chunk[room:])
        if len(self.tail) > 12 * 1024:
            del self.tail[: -12 * 1024]

    def render(self):
        if self.size <= 18 * 1024:
            return (self.head + self.tail).decode("utf-8", "replace")
        return (
            self.head.decode("utf-8", "replace")
            + "\n… 输出已截断 …\n"
            + self.tail.decode("utf-8", "replace")
        )


async def run_command(root, command, timeout_sec=90, *, allowed_prefix=None):
    timeout = validate_command(command, timeout_sec)
    cwd = resolve_path(root, ".", directory=True)
    windows = os.name == "nt"
    manual_windows = windows and allowed_prefix is None
    if allowed_prefix is not None:
        if command_prefix(command) != allowed_prefix:
            raise ValueError("命令和已批准的会话规则不匹配。")
        executable = _version_executable(allowed_prefix, root)
        argv = [str(executable), "--version"]
        cwd = executable.parent
    elif manual_windows:
        # The shell waits at ReadLine until it has been assigned to the Windows job.
        starter = (
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
            "$OutputEncoding=[Console]::OutputEncoding; $ErrorActionPreference='Stop'; "
            "$ProgressPreference='SilentlyContinue'; "
            "$line=[Console]::ReadLine(); if (!$line) { exit 1 }; "
            "& ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line)))); "
            "if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }"
        )
        argv = [
            _windows_system_file(r"WindowsPowerShell\v1.0\powershell.exe"),
            "-NoProfile",
            "-NonInteractive",
            "-OutputFormat",
            "Text",
            "-EncodedCommand",
            base64.b64encode(starter.encode("utf-16-le")).decode("ascii"),
        ]
    else:
        argv = ["/bin/sh", "-c", command]
    env = {
        key: value for key, value in os.environ.items() if key.upper() in _COMMAND_ENV
    }
    process = await anyio.open_process(
        argv,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.PIPE if manual_windows else subprocess.DEVNULL,
        start_new_session=not windows,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    output = _Output()
    job = None
    timed_out = False
    try:
        with anyio.move_on_after(timeout) as deadline:
            if manual_windows:
                job = _WindowsJob(process.pid)
                await process.stdin.send(
                    base64.b64encode(command.encode("utf-8")) + b"\n"
                )
                await process.stdin.aclose()
            async for piece in process.stdout:
                output.feed(piece)
            await process.wait()
        timed_out = deadline.cancelled_caught
    finally:
        with anyio.CancelScope(shield=True):
            if job is not None:
                job.close()
            elif not windows:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.aclose()
    status = (
        f"命令超时（{timeout:g} 秒）" if timed_out else f"退出码 {process.returncode}"
    )
    return CommandResult(
        f"{status}\n{output.render()}",
        None if timed_out else process.returncode,
        timed_out,
    )
