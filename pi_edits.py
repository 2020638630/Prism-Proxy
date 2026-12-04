"""Review and commit Pi's proposed workspace changes."""

import base64
from difflib import unified_diff
import hashlib
import os
from pathlib import Path
from stat import S_IMODE
import tempfile
from threading import Lock
from time import monotonic
from uuid import uuid4

from agent_tools import (
    MAX_TEXT_BYTES,
    check_text_extension,
    decode_text,
    resolve_path,
    text_bytes,
)
import pi_recycle

_lock = Lock()
_pending = {}
_ttl = 15 * 60
_max_file = MAX_TEXT_BYTES


def _target(root, name, *, create=False, make_parents=False):
    target = resolve_path(root, name, allow_missing=create, write=True)
    check_text_extension(target)
    if create:
        if not make_parents and not target.parent.is_dir():
            raise ValueError("请指定已有的文件夹。")
        try:
            target.lstat()
        except FileNotFoundError:
            return target
        raise ValueError("目标文件已存在，请使用其他文件名。")
    if not target.is_file():
        raise ValueError("请选择现有的普通文件。")
    return target


def _read(target):
    content = text_bytes(target)
    decode_text(content)
    return content


def _replace(target, temporary):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
        replace.argtypes = (
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.LPVOID,
        )
        replace.restype = wintypes.BOOL
        if not replace(str(target), str(temporary), None, 0, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.chmod(temporary, S_IMODE(target.stat().st_mode))
        os.replace(temporary, target)


def stage(root, session, name, old, new):
    if (
        not isinstance(old, str)
        or not isinstance(new, str)
        or not old
        or old == new
        or len(old) > _max_file
        or len(new) > _max_file
        or "\x00" in new
    ):
        raise ValueError("请提供单个、确实发生改变的文本替换。")
    target = _target(root, name)
    original = _read(target)
    content = original.decode("utf-8")
    if "\r\n" in content:
        old = old.replace("\r\n", "\n").replace("\n", "\r\n")
        new = new.replace("\r\n", "\n").replace("\n", "\r\n")
    if old == new or content.count(old) != 1:
        raise ValueError("待修改的原文必须在文件里恰好出现一次。")
    changed = content.replace(old, new, 1)
    replacement = changed.encode("utf-8")
    if len(replacement) > _max_file:
        raise ValueError("修改后的文件超过 256 KiB。")
    diff = "\n".join(
        unified_diff(content.splitlines(), changed.splitlines(), lineterm="")
    )
    if not diff:
        diff = f"文件末尾换行\n- {content.endswith(chr(10))}\n+ {changed.endswith(chr(10))}"
    return _stage(
        root,
        session,
        name,
        target,
        hashlib.sha256(original).digest(),
        replacement,
        diff,
    )


def stage_create(root, session, name, content):
    if not isinstance(content, str) or "\x00" in content:
        raise ValueError("请提供有效的 UTF-8 文本。")
    replacement = content.encode("utf-8")
    if not replacement or len(replacement) > _max_file:
        raise ValueError("请提供非空文本内容，大小须在 256 KiB 以内。")
    target = _target(root, name, create=True)
    return _stage(root, session, name, target, None, replacement, content)


def stage_write(root, session, name, content):
    """Stage an exact full-file write, including optional new parent folders."""
    if not isinstance(content, str) or "\x00" in content or len(content) > _max_file:
        raise ValueError("请提供不超过 256 KiB 的 UTF-8 文本。")
    target = resolve_path(root, name, allow_missing=True, write=True)
    check_text_extension(target)
    try:
        original = _read(target)
    except FileNotFoundError:
        replacement = content.encode("utf-8")
        if len(replacement) > _max_file:
            raise ValueError("修改后的文件超过 256 KiB。")
        target = _target(root, name, create=True, make_parents=True)
        return _stage(
            root, session, name, target, None, replacement, content, make_parents=True
        )
    before = original.decode("utf-8")
    if "\r\n" in before:
        content = content.replace("\r\n", "\n").replace("\n", "\r\n")
    replacement = content.encode("utf-8")
    if len(replacement) > _max_file:
        raise ValueError("修改后的文件超过 256 KiB。")
    if original == replacement:
        raise ValueError("新内容和原文件相同。")
    diff = "\n".join(
        unified_diff(before.splitlines(), content.splitlines(), lineterm="")
    )
    if not diff:
        diff = (
            f"文件末尾换行\n- {before.endswith(chr(10))}\n+ {content.endswith(chr(10))}"
        )
    return _stage(
        root,
        session,
        name,
        target,
        hashlib.sha256(original).digest(),
        replacement,
        diff,
    )


def _delete_snapshot(root, name):
    target = _target(root, name)
    info = target.stat()
    content = _read(target)
    return (
        target,
        (info.st_dev, info.st_ino, info.st_mtime_ns, hashlib.sha256(content).digest()),
        len(content),
    )


def stage_delete(root, session, name):
    if not pi_recycle.supported():
        raise ValueError("当前平台未提供工作区回收站操作。")
    target, snapshot, size = _delete_snapshot(root, name)
    return _stage(root, session, name, target, snapshot, None, "", delete_size=size)


def _stage(
    root,
    session,
    name,
    target,
    original_hash,
    replacement,
    diff,
    *,
    delete_size=None,
    make_parents=False,
):
    identifier = str(uuid4())
    now = monotonic()
    with _lock:
        for expired in [key for key, value in _pending.items() if value[0] <= now]:
            del _pending[expired]
        if len(_pending) >= 64:
            raise ValueError("待审批的修改已满，请先处理已有提案。")
        _pending[identifier] = (
            now + _ttl,
            session,
            root,
            name,
            target,
            original_hash,
            replacement,
            make_parents,
        )
    if delete_size is not None:
        return {
            "id": identifier,
            "path": name,
            "workspace": str(root),
            "diff": "",
            "operation": "delete",
            "size": delete_size,
        }
    return {
        "id": identifier,
        "path": name,
        "workspace": str(root),
        "diff": diff,
        "operation": "create" if original_hash is None else "edit",
    }


def discard(identifier):
    with _lock:
        _pending.pop(identifier, None)


def _write_bytes(target, replacement, *, create=False):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".pi-edit-", delete=False
        ) as file:
            temporary = Path(file.name)
            file.write(replacement)
            file.flush()
            os.fsync(file.fileno())
        if not create:
            _replace(target, temporary)
        elif os.name == "nt":
            os.rename(temporary, target)
        else:
            os.link(temporary, target)
    except FileExistsError as error:
        raise ValueError("目标文件已存在，请使用其他文件名。") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def decide(identifier, session, approve, *, record_undo=None):
    with _lock:
        pending = _pending.get(identifier)
        if pending is None or pending[1] != session:
            raise ValueError("修改提案不存在、已处理或不属于本次会话。")
        expires, _, root, name, target, original_hash, replacement, make_parents = (
            _pending.pop(identifier)
        )
        if expires <= monotonic():
            raise ValueError("修改提案已过期，请重新生成。")
        if not approve:
            return "rejected"
        if replacement is None:
            current, snapshot, _ = _delete_snapshot(root, name)
            if current != target or snapshot != original_hash:
                raise ValueError("文件在审批前发生了变化，请重新发起删除审批。")
            try:
                pi_recycle.recycle_file(current)
            except OSError as error:
                raise ValueError(
                    "无法将文件移到回收站，请检查系统回收站和文件权限。"
                ) from error
            return "recycled"
        create = original_hash is None
        current = _target(root, name, create=create, make_parents=make_parents)
        original = None if create else _read(current)
        if current != target or (
            original is not None and hashlib.sha256(original).digest() != original_hash
        ):
            raise ValueError("文件在审批前发生了变化，请重新生成修改。")
        if record_undo is not None:
            record_undo(
                {
                    "path": name,
                    "original_b64": (
                        None
                        if original is None
                        else base64.b64encode(original).decode("ascii")
                    ),
                    "after_sha256": hashlib.sha256(replacement).hexdigest(),
                }
            )
        if create and make_parents:
            root = root.resolve(strict=True)
            for parent in reversed(current.parents):
                if parent != root and parent.is_relative_to(root):
                    resolved = resolve_path(
                        root,
                        parent.relative_to(root).as_posix(),
                        allow_missing=True,
                        write=True,
                    )
                    resolved.mkdir(exist_ok=True)
            current = _target(root, name, create=True)
        _write_bytes(current, replacement, create=create)
        return "applied"


def undo(root, name, original_b64, after_sha256):
    with _lock:
        target = _target(root, name)
        if hashlib.sha256(_read(target)).hexdigest() != after_sha256:
            raise ValueError("文件在修改后发生了变化，无法撤销。")
        if original_b64 is None:
            if pi_recycle.supported():
                pi_recycle.recycle_file(target)
            else:
                target.unlink()
        else:
            original = base64.b64decode(original_b64, validate=True)
            if len(original) > _max_file:
                raise ValueError("撤销快照超过 256 KiB。")
            decode_text(original)
            _write_bytes(target, original)
