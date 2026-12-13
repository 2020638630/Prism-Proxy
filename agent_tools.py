"""Bounded tools for the local Agent workspace."""

import ast
import base64
from bisect import bisect_left, bisect_right
import codecs
from contextlib import ExitStack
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
from tempfile import TemporaryDirectory, TemporaryFile
from time import monotonic

import anyio

from agent_registry import Policy, Tool, ToolRegistry
from app_paths import app_dir, sessions_dir
from local_paths import is_plain_directory, is_plain_file, pin_directory
from sanitizer import Sanitizer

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
_JOURNAL_ROOT = sessions_dir()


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


_GIT_OUTPUT_LIMIT = 16 * 1024
_GIT_PATH_LIMIT = 64 * 1024
_GIT_METADATA_LIMIT = 8 * 1024 * 1024
_GIT_FILE_LIMIT = 4 * 1024 * 1024
_GIT_SNAPSHOT_LIMIT = 16 * 1024 * 1024
_GIT_TRUNCATED = "\n[Git 输出已截断，请缩小路径或提交数量。]"
_GIT_SENSITIVE = (
    ".env*",
    ".git",
    ".ssh",
    ".pi-edit-*",
    "id_rsa*",
    "id_ed25519*",
    "id_dsa*",
    "application_default_credentials.json",
    "*service-account*.json",
    "*-sa.json",
    *(f"*{suffix}" for suffix in sorted(_PRIVATE_SUFFIXES)),
)
_GIT_EXCLUDES = (
    *(
        f":(top,exclude,icase,glob)**/{pattern}{suffix}"
        for pattern in _GIT_SENSITIVE
        for suffix in ("", "/**")
    ),
    ":(top,exclude,icase,glob)**/data/agent_sessions/**",
    ":(top,exclude,icase,glob)**/data/agent_sessions",
)
_GIT_SECRET_START = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")


def _public_git_path(parts):
    lower = tuple(part.casefold() for part in parts)
    return not any(
        _private(part) or any(fnmatchcase(part, pattern) for pattern in _GIT_SENSITIVE)
        for part in lower
    ) and not any(
        lower[index : index + 2] == ("data", "agent_sessions")
        for index in range(len(lower))
    )


def _pinned_parent(directory, parts, stack, *, missing=False):
    parent = directory
    for part in parts:
        try:
            parent = stack.enter_context(parent.child(part))
        except FileNotFoundError:
            if missing:
                return None
            raise
    return parent


def _checked_git_path(workspace, value):
    parts = _parts(value)
    if parts and parts[0].startswith("-"):
        raise ValueError("Git 路径不能以选项前缀开头。")
    if not _public_git_path(parts):
        raise ValueError("此路径受工作区保护。")
    resolve_path(
        workspace.path, value, directory=not parts, allow_missing=True, write=True
    )
    if parts:
        with ExitStack() as stack:
            parent = _pinned_parent(workspace, parts[:-1], stack, missing=True)
            if parent is not None:
                try:
                    info = parent.stat(parts[-1])
                except FileNotFoundError:
                    pass
                else:
                    if not (is_plain_file(info) or is_plain_directory(info)):
                        raise ValueError("Git 路径必须是原始文件或目录。")
    return parts


def _git_bytes(directory, name, limit):
    try:
        return _read_bytes(directory.path / name, limit, directory=directory)
    except FileNotFoundError:
        return None


def _git_object_store(objects, stack, deadline):
    # Git should only see the repository's own objects, never alternate stores.
    count = 0
    with objects.scandir() as entries:
        for entry in entries:
            name = entry.name
            if name not in ("info", "pack") and not re.fullmatch(r"[a-f0-9]{2}", name):
                continue
            directory = stack.enter_context(objects.child(name))
            with directory.scandir() as contents:
                for item in contents:
                    count += 1
                    if count % 256 == 0 and monotonic() >= deadline:
                        raise ValueError("Git 只读操作已超时（10 秒）。")
                    if count > 250_000:
                        raise ValueError("Git 对象目录过大，请先整理仓库对象。")
                    if item.name in (
                        "alternates",
                        "http-alternates",
                    ) or not is_plain_file(item.stat(follow_symlinks=False)):
                        raise ValueError("Git 对象目录包含链接或外部对象存储。")


def _git_copy_refs(metadata, view):
    head = _git_bytes(metadata, "HEAD", 4096)
    if head is None:
        raise ValueError("Git 仓库缺少 HEAD。")
    (view / "HEAD").write_bytes(head)
    (view / "refs").mkdir()
    ref = head
    for _ in range(5):
        if re.fullmatch(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})\r?\n?", ref):
            return
        match = re.fullmatch(rb"ref: (refs/[^\r\n]+)\r?\n?", ref)
        if not match:
            raise ValueError("Git 引用格式不受支持。")
        parts = _parts(match[1].decode("utf-8"))
        with ExitStack() as stack:
            parent = _pinned_parent(metadata, parts[:-1], stack, missing=True)
            ref = _git_bytes(parent, parts[-1], 4096) if parent else None
        if ref is None:
            return  # Packed ref or an unborn branch.
        target = view.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(ref)
    raise ValueError("Git 符号引用层级过深。")


def _git_copy_metadata(metadata, view):
    _git_copy_refs(metadata, view)
    for name, limit in (
        ("index", 64 * 1024 * 1024),
        ("packed-refs", _GIT_METADATA_LIMIT),
        ("shallow", _GIT_METADATA_LIMIT),
    ):
        data = _git_bytes(metadata, name, limit)
        if data is not None:
            (view / name).write_bytes(data)
    with ExitStack() as stack:
        info = _pinned_parent(metadata, ("info",), stack, missing=True)
        if info is not None:
            exclude = _git_bytes(info, "exclude", 256 * 1024)
            if exclude is not None:
                (view / "info").mkdir()
                (view / "info" / "exclude").write_bytes(exclude)
    # Never load the repository config, includes, hooks, filters, or diff drivers.
    # A few plain conversion flags may affect how Git compares text on this host.
    original = (_git_bytes(metadata, "config", 256 * 1024) or b"").decode(
        "utf-8", "replace"
    )
    core = re.search(r"(?im)^[ \t]*\[core\][ \t]*\r?\n([^[]*)", original)
    settings = {"filemode": "false"} if os.name == "nt" else {}
    if core:
        for key, value in re.findall(
            r"(?im)^[ \t]*(filemode|ignorecase|autocrlf|eol)[ \t]*=[ \t]*(true|false|input|lf|crlf|native)[ \t]*\r?$",
            core[1],
        ):
            settings[key.lower()] = value.lower()
    sha256_repo = bool(
        re.search(
            r"(?im)^[ \t]*\[extensions\][ \t]*\r?\n[^[]*?^[ \t]*objectformat[ \t]*=[ \t]*sha256[ \t]*\r?$",
            original,
        )
    )
    config = ["[core]", f"repositoryformatversion = {int(sha256_repo)}", "bare = false"]
    config.extend(f"{key} = {value}" for key, value in settings.items())
    if sha256_repo:
        config.extend(("[extensions]", "objectformat = sha256"))
    (view / "config").write_text("\n".join(config) + "\n", encoding="utf-8")


def _git_run(base, args, options, deadline, *, limit=_GIT_PATH_LIMIT):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise ValueError("Git 只读操作已超时（10 秒）。")
    with TemporaryFile() as output:
        try:
            result = subprocess.run(
                [*base, *args],
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=remaining,
                **options,
            )
        except subprocess.TimeoutExpired:
            raise ValueError("Git 只读操作已超时（10 秒）。") from None
        output.seek(0)
        data = output.read(limit + 1)
    return result.returncode, data[:limit], len(data) > limit


def _git_summary(data, truncated):
    text = data.decode("utf-8", "replace").rstrip()
    # Avoid revealing an incomplete PEM when the subprocess output was capped.
    markers = list(_GIT_SECRET_START.finditer(text))
    if markers:
        last_marker = markers[-1]
        if "-----END " not in text[last_marker.end() :]:
            text = text[: last_marker.start()] + "[私钥已过滤]"
    scrubbed = Sanitizer(pii=False, restore=False).scrub(text) or ""
    encoded = scrubbed.encode("utf-8")
    if truncated or len(encoded) > _GIT_OUTPUT_LIMIT:
        available = _GIT_OUTPUT_LIMIT - len(_GIT_TRUNCATED.encode("utf-8"))
        return encoded[:available].decode("utf-8", "ignore").rstrip() + _GIT_TRUNCATED
    return scrubbed


def _git_paths(data, truncated):
    entries = data.split(b"\0")
    if truncated or entries[-1] == b"":
        entries.pop()
    for raw in entries:
        try:
            yield raw.decode("utf-8")
        except UnicodeDecodeError:
            continue


def _git_preview_file(workspace, parts, snapshot, limit):
    # Copy only verified regular files. Git's patch pass never reads the live
    # project file by a path that may have changed after checking it.
    with ExitStack() as stack:
        parent = _pinned_parent(workspace, parts[:-1], stack, missing=True)
        if parent is None:
            return 0
        data = _git_bytes(parent, parts[-1], limit)
        if data is None:
            return 0
        mode = parent.stat(parts[-1]).st_mode
        target = snapshot.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode & 0o777)
        return len(data)


def _git_diff_output(workspace, base, options, staged, pathspec, scratch, deadline):
    flags = [
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--ignore-submodules=all",
        "--no-color",
        "--no-relative",
    ]
    if staged:
        flags.append("--cached")
    status, raw, truncated = _git_run(
        base, [*flags, "--name-only", "-z", "--", *pathspec], options, deadline
    )
    if status:
        return status, "", False
    selected = []
    budget = 12_000
    snapshot_left = _GIT_SNAPSHOT_LIMIT
    snapshot = scratch / "worktree"
    snapshot.mkdir()
    skipped_size = False
    for name in _git_paths(raw, truncated):
        try:
            parts = _checked_git_path(workspace, name)
            if not parts:
                continue
            selector = ":(top,literal)" + "/".join(parts)
            if len(selector) + 3 > budget or len(selected) >= 80:
                truncated = True
                break
            if not staged:
                snapshot_left -= _git_preview_file(
                    workspace, parts, snapshot, min(snapshot_left, _GIT_FILE_LIMIT)
                )
            selected.append(selector)
            budget -= len(selector) + 3
        except (OSError, ValueError, RuntimeError):
            skipped_size = True
    if not selected:
        return 0, "没有可显示的改动。", truncated or skipped_size
    if not staged:
        base = [*base, f"--work-tree={snapshot}"]
    status, raw, clipped = _git_run(
        base, [*flags, "--patch", "--", *selected], options, deadline
    )
    return status, _git_summary(raw, truncated or clipped or skipped_size), False


def _git_operation(root, operation, *, path=None, staged=False, limit=10):
    root = Path(root).absolute()
    deadline = monotonic() + 10
    with pin_directory(root) as workspace, ExitStack() as stack:
        selected = _checked_git_path(workspace, path) if path is not None else ()
        try:
            metadata = stack.enter_context(workspace.child(".git"))
        except FileNotFoundError:
            return "当前工作区根目录不是 Git 仓库。"
        except (OSError, ValueError) as error:
            raise ValueError("仅支持工作区内的普通 Git 元数据目录。") from error
        if _git_bytes(metadata, "commondir", 4096) is not None:
            raise ValueError("暂不支持共享元数据的 Git 工作区。")
        objects = stack.enter_context(metadata.child("objects"))
        _git_object_store(objects, stack, deadline)
        exe = _version_executable("git --version", root)
        if exe.suffix.lower() != ".exe" and os.name == "nt":
            raise ValueError("找不到可信的 Git 可执行文件。")
        scratch = Path(stack.enter_context(TemporaryDirectory(prefix="prism-git-")))
        view = scratch / "git"
        view.mkdir()
        _git_copy_metadata(metadata, view)
        cwd, cwd_fds = workspace.process_directory()
        object_dir, object_fds = objects.process_directory()
        env = {
            key: value
            for key, value in os.environ.items()
            if key.upper()
            in {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP", "TMPDIR"}
        }
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_OPTIONAL_LOCKS="0",
            GIT_TERMINAL_PROMPT="0",
            GIT_ATTR_NOSYSTEM="1",
            GIT_NO_LAZY_FETCH="1",
            GIT_OBJECT_DIRECTORY=object_dir,
            LC_ALL="C",
        )
        options = {
            "cwd": cwd,
            "env": env,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        }
        if cwd_fds or object_fds:
            options["pass_fds"] = (*cwd_fds, *object_fds)
        base = [
            str(exe),
            "-c",
            "core.fsmonitor=false",
            "-c",
            f"core.attributesFile={os.devnull}",
            "--no-pager",
            "--no-replace-objects",
            f"--git-dir={view}",
            "--work-tree=.",
        ]
        pathspec = [
            *((":(top,literal)" + "/".join(selected),) if selected else ()),
            *_GIT_EXCLUDES,
        ]
        if operation == "diff":
            status, value, truncated = _git_diff_output(
                workspace, base, options, staged, pathspec, scratch, deadline
            )
            if status:
                raise ValueError("无法读取 Git 差异。")
            return value + (_GIT_TRUNCATED if truncated else "")
        if operation == "status":
            status, data, truncated = _git_run(
                base,
                [
                    "status",
                    "--porcelain=v1",
                    "-z",
                    "--untracked-files=all",
                    "--ignore-submodules=all",
                    "--no-renames",
                    "--",
                    *pathspec,
                ],
                options,
                deadline,
            )
            if status:
                raise ValueError("无法读取 Git 工作区状态。")
            entries = []
            for entry in _git_paths(data, truncated):
                if len(entry) < 4 or entry[2] != " ":
                    continue
                try:
                    _checked_git_path(workspace, entry[3:])
                except (OSError, ValueError, RuntimeError):
                    continue
                entries.append(entry)
            return (
                _git_summary("\n".join(entries).encode("utf-8"), truncated)
                or "工作区没有可见改动。"
            )
        status, data, truncated = _git_run(
            base,
            [
                "log",
                f"-{limit}",
                "--no-color",
                "--no-notes",
                "--format=%h %cs %s",
                "--",
                *pathspec,
            ],
            options,
            deadline,
        )
        if status:
            return "当前分支没有可读取的提交记录。"
        return _git_summary(data, truncated) or "没有匹配的提交记录。"


def _git_status(root):
    return _git_operation(root, "status")


def _git_diff(root, *, staged=False, path=None):
    if type(staged) is not bool:
        raise ValueError("staged 须为布尔值。")
    return _git_operation(root, "diff", staged=staged, path=path)


def _git_log(root, *, limit=10, path=None):
    if type(limit) is not int or not 1 <= limit <= 30:
        raise ValueError("limit 须为 1 至 30 的整数。")
    return _git_operation(root, "log", limit=limit, path=path)


_OUTLINE_TYPES = {
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".java",
}
_CODE_WORD = r"[$A-Za-z_][$\w]*"
_CODE_MODIFIERS = r"(?:(?:export|default|declare|abstract|public|protected|private|final|static|sealed|non-sealed|async|readonly|override|native|synchronized)[ \t]+)*"
_CODE_DECLARATION = re.compile(
    r"(?m)^[ \t]*(?P<mods>" + _CODE_MODIFIERS + r")"
    r"(?:\b(?P<kind>class|interface|record|enum|namespace|type|function|const|let|var)"
    r"[ \t]+\*?[ \t]*(?P<name>" + _CODE_WORD + r")"
    r"|\b(?P<export>export[ \t]*(?:\{|[*]))"
    r"|\b(?P<anonymous>function|class)[ \t]*(?:\(|\{))"
)
_CODE_METHOD = re.compile(
    r"(?m)(?:^|(?<=[;{}]))[ \t]*(?:@[ \t]*"
    + _CODE_WORD
    + r"[ \t]+)*"
    + _CODE_MODIFIERS
    + r"(?:(?:get|set)[ \t]+)?"
    + r"(?:(?:<[^{}\r\n;]{1,80}>[ \t]+)?"
    r"[\w$][\w$.\[\]<>?, \t]{0,140}[ \t]+)?"
    r"(?P<name>[#$A-Za-z_][$\w]*)\??[ \t]*(?:<[^{}\r\n;]{1,80}>)?[ \t]*\("
)
_CODE_NON_SOURCE = re.compile(
    r"""//[^\r\n]*|/\*.*?(?:\*/|\Z)|\"\"\".*?(?:\"\"\"|\Z)|"""
    r"""'(?:\\.|[^'\\\r\n])*'|"(?:\\.|[^"\\\r\n])*"|\x60(?:\\.|[^\x60\\])*\x60""",
    re.S,
)
_CODE_MARKS = re.compile(r"[(){}\[\];\n]")


def _outline_python(text):
    def annotation(node):
        return ": " + ast.unparse(node) if node is not None else ""

    def parameter(arg, prefix="", default=None):
        return (
            prefix + arg.arg + annotation(arg.annotation) + (" = …" if default else "")
        )

    def signature(node):
        args = node.args
        positional = args.posonlyargs + args.args
        first_default = len(positional) - len(args.defaults)
        params = []
        for index, arg in enumerate(positional):
            default = (
                args.defaults[index - first_default] if index >= first_default else None
            )
            params.append(parameter(arg, default=default))
            if index + 1 == len(args.posonlyargs):
                params.append("/")
        if args.vararg:
            params.append(parameter(args.vararg, "*"))
        elif args.kwonlyargs:
            params.append("*")
        params.extend(
            parameter(arg, default=default)
            for arg, default in zip(args.kwonlyargs, args.kw_defaults)
        )
        if args.kwarg:
            params.append(parameter(args.kwarg, "**"))
        result = " -> " + ast.unparse(node.returns) if node.returns is not None else ""
        start = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
        return start + node.name + "(" + ", ".join(params) + ")" + result

    def entry(node, label):
        start = min([node.lineno, *(item.lineno for item in node.decorator_list)])
        return start, node.end_lineno, label

    try:
        parsed = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        raise ValueError("Python 源码无法解析。") from None
    definitions = (ast.FunctionDef, ast.AsyncFunctionDef)
    for node in parsed.body:
        if isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(base) for base in node.bases)
            yield entry(node, "class " + node.name + (f"({bases})" if bases else ""))
            for child in node.body:
                if isinstance(child, definitions):
                    yield entry(child, node.name + "." + signature(child))
        elif isinstance(node, definitions):
            yield entry(node, signature(node))


def _outline_braced(text, *, java=False):
    # Mask literals and comments while retaining source offsets and line breaks.
    code = _CODE_NON_SOURCE.sub(lambda match: re.sub(r"[^\r\n]", " ", match[0]), text)
    lines = [0, *(match.end() for match in re.finditer("\n", code))]
    brace_offsets, depths, stack = [], [], []
    pairs = {}
    depth = 0
    opening = {"{": "}", "(": ")", "[": "]"}
    for mark in re.finditer(r"[{}()[\]]", code):
        char = mark[0]
        offset = mark.start()
        if char in opening:
            stack.append((char, offset))
        elif stack and opening[stack[-1][0]] == char:
            _, start = stack.pop()
            pairs[start] = offset + 1
        if char in "{}":
            depth = depth + 1 if char == "{" else max(0, depth - 1)
            brace_offsets.append(offset)
            depths.append(depth)

    def level(offset):
        idx = bisect_left(brace_offsets, offset)
        return depths[idx - 1] if idx else 0

    def bounds(start, stop, kind):
        cursor = start
        while mark := _CODE_MARKS.search(code, cursor, stop):
            pos = mark.start()
            char = mark[0]
            cursor = pos + 1
            if char in "([" and pos in pairs:
                cursor = pairs[pos]
            elif char == "{" and pos in pairs:
                end = pairs[pos]
                # TypeScript can put an object return type before a real body.
                if kind in ("function", "method") and re.match(
                    r"\s*\{", code[end : min(stop, end + 256)]
                ):
                    cursor = end
                    continue
                return end, pos
            elif char == ";":
                return pos + 1, None
            elif char == "\n" and kind in ("const", "let", "var", "type", "export"):
                previous = code[max(start, pos - 256) : pos].rstrip()
                if previous and not previous.endswith(("=", "=>", "|", "&", ",")):
                    return pos, None
        line_end = code.find("\n", start, stop)
        return stop if line_end == -1 else line_end, None

    def item(start, end, label):
        return (
            bisect_right(lines, start),
            bisect_right(lines, max(start, end - 1)),
            label,
        )

    for match in _CODE_DECLARATION.finditer(code):
        start = match.start() + len(match[0]) - len(match[0].lstrip())
        if level(start):
            continue
        kind = match["kind"] or match["anonymous"] or "export"
        name = match["name"] or ("{…}" if match["export"] else "(default)")
        if java and kind not in ("class", "interface", "record", "enum"):
            continue
        cursor = (
            match.end() - 1 if match["export"] or match["anonymous"] else match.end()
        )
        end, body = bounds(cursor, len(code), kind)
        header_end = body if body is not None and kind != "export" else end
        head = " ".join(code[start : min(start + 600, header_end)].split())
        yield item(start, end, head or f"{kind} {name}")
        if body is None or kind not in ("class", "interface", "record", "enum"):
            continue
        for member in _CODE_METHOD.finditer(code, body + 1, end - 1):
            if level(member.start()) != 1:
                continue
            member_end, member_body = bounds(member.end() - 1, end - 1, "method")
            label_end = min(
                member.start() + 600,
                member_body if member_body is not None else member_end,
            )
            label = " ".join(code[member.start() : label_end].split())
            yield item(member.start(), member_end, name + "." + label)


def _outline(root, *, path):
    with pin_directory(Path(root).absolute()) as workspace, ExitStack() as stack:
        parts = _parts(path)
        target = resolve_path(workspace.path, path, write=True)
        check_text_extension(target)
        suffix = target.suffix.casefold()
        if suffix not in _OUTLINE_TYPES and suffix not in (".py", ".pyi"):
            raise ValueError(
                "仅支持 Python、TypeScript、JavaScript 和 Java 源码的大纲。"
            )
        parent = _pinned_parent(workspace, parts[:-1], stack)
        text = decode_text(_read_bytes(target, MAX_TEXT_BYTES, directory=parent))
    symbols = (
        _outline_python(text)
        if suffix in (".py", ".pyi")
        else _outline_braced(text, java=suffix == ".java")
    )
    scrubber = Sanitizer(pii=False, restore=False)

    def lines():
        for start, end, signature in symbols:
            yield f"{start}-{end}: {scrubber.scrub(signature[:500])}"

    try:
        return (
            _bounded_lines(
                lines(), 160, 16 * 1024, "[大纲已截断，请按行读取所需定义。]"
            )
            or "未找到可识别的顶层符号。"
        )
    except RecursionError:
        raise ValueError("源码符号嵌套过深，请使用 read 定位。") from None


async def execute_read_tool(root, tool: Tool | str, args):
    # Direct callers may still supply a built-in name. Agent turns use their
    # already-authorized entry and never re-resolve a model-provided name.
    if isinstance(tool, str):
        tool = tool_registry("read_only", image_capable=True).get(tool)
    if tool is None or tool.policy is not Policy.READ:
        raise ValueError("未知的工作区读取工具。")
    try:
        return await anyio.to_thread.run_sync(
            lambda: tool.reader(root, **args), abandon_on_cancel=True
        )
    except TypeError as error:
        raise ValueError("读取工具参数无效。") from error


def tool_definitions(permission, *, image_capable=False, recycle_available=False):
    return tool_registry(
        permission, image_capable=image_capable, recycle_available=recycle_available
    ).definitions()


def tool_registry(
    permission, *, image_capable=False, recycle_available=False
) -> ToolRegistry:
    path = {"type": "string", "minLength": 1, "maxLength": 1024}
    text = {"type": "string", "maxLength": MAX_TEXT_BYTES}
    search = {"type": "string", "minLength": 1, "maxLength": 256}
    positive = {"type": "integer", "minimum": 1}
    file_arg = {"file_path": path}

    def schema(
        name, description, properties, required, *, policy=Policy.READ, reader=None
    ):
        definition = {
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

        return Tool(definition, policy, reader=reader)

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
            reader=_tree,
        ),
        schema(
            "find",
            "Recursively find workspace files by glob. Paths are relative to the workspace.",
            {"pattern": search, "directory": path},
            ["pattern"],
            reader=_find,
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
            reader=_grep,
        ),
        schema(
            "read",
            "Read a UTF-8 workspace file. Offset and limit refer to line numbers.",
            {**file_arg, "offset": positive, "limit": {**positive, "maximum": 400}},
            ["file_path"],
            reader=_read_lines,
        ),
        schema(
            "git_status",
            "Inspect read-only Git status in the workspace repository root.",
            {},
            [],
            reader=_git_status,
        ),
        schema(
            "git_diff",
            "Inspect unstaged changes or use staged=true for the staged diff. Optionally scope to a workspace-relative path.",
            {"staged": {"type": "boolean"}, "path": path},
            [],
            reader=_git_diff,
        ),
        schema(
            "git_log",
            "Read recent commits from the current branch. Optionally scope to a workspace-relative path.",
            {"limit": {**positive, "maximum": 30}, "path": path},
            [],
            reader=_git_log,
        ),
        schema(
            "outline",
            "Locate top-level symbols and methods in Python, TypeScript, JavaScript or Java. Use the returned line ranges with read.",
            {"path": path},
            ["path"],
            reader=_outline,
        ),
    ]
    if image_capable:
        tools.append(
            schema(
                "read_image",
                "Read a PNG, JPEG, WebP or GIF workspace image.",
                file_arg,
                ["file_path"],
                reader=read_image,
            )
        )
    if permission in {"ask", "auto_edit"}:
        edit_policy = Policy.AUTO_EDIT if permission == "auto_edit" else Policy.ASK_FILE
        tools.extend(
            [
                schema(
                    "edit",
                    "Replace one exact occurrence in a text file. Read it before editing.",
                    {**file_arg, "old_text": text, "new_text": text},
                    ["file_path", "old_text", "new_text"],
                    policy=edit_policy,
                ),
                schema(
                    "write",
                    "Create or replace a workspace UTF-8 text file.",
                    {**file_arg, "content": text},
                    ["file_path", "content"],
                    policy=edit_policy,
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
                    policy=Policy.SESSION_COMMAND,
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
                    policy=Policy.ASK_FILE,
                )
            )
    return ToolRegistry(tools)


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
        if candidate.is_file() and candidate.is_relative_to(app_dir() / ".venv"):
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
