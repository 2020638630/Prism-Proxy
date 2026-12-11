"""Review and commit Pi's proposed workspace changes."""

import base64
from contextlib import ExitStack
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
    _read_bytes,
    check_text_extension,
    decode_text,
    resolve_path,
    text_bytes,
)
import pi_recycle
from local_paths import pin_directory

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
        content,
    )


def stage_delete(root, session, name):
    if not pi_recycle.supported():
        raise ValueError("当前平台未提供工作区回收站操作。")
    target, snapshot, content = _delete_snapshot(root, name)
    proposal = _stage(
        root, session, name, target, snapshot, None, "", delete_size=len(content)
    )
    try:
        if b"\x00" not in content:
            proposal["removed_lines"] = len(content.decode("utf-8").splitlines())
    except UnicodeDecodeError:
        pass
    return proposal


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


def decide(
    identifier, session, approve, *, record_undo=None, checkpoint=None, on_change=None
):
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
            current, snapshot, original = _delete_snapshot(root, name)
            if current != target or snapshot != original_hash:
                raise ValueError("文件在审批前发生了变化，请重新发起删除审批。")
            try:
                pi_recycle.recycle_file(current)
            except OSError as error:
                raise ValueError(
                    "无法将文件移到回收站，请检查系统回收站和文件权限。"
                ) from error
            if on_change:
                on_change(current.relative_to(root).as_posix(), original, None, None)
            return "recycled"
        create = original_hash is None
        current = _target(root, name, create=create, make_parents=make_parents)
        original = None if create else _read(current)
        if current != target or (
            original is not None and hashlib.sha256(original).digest() != original_hash
        ):
            raise ValueError("文件在审批前发生了变化，请重新生成修改。")
        if checkpoint is not None:
            with ExitStack() as stack:
                path, folder = _checkpoint_target(
                    root, name, stack, create_parents=create and make_parents
                )
                _publish_checkpoint_file(folder, path.name, original, replacement)
                try:
                    undo_id = checkpoint(
                        {
                            "path": path.relative_to(root).as_posix(),
                            "original_b64": (
                                None
                                if original is None
                                else base64.b64encode(original).decode("ascii")
                            ),
                            "after_sha256": hashlib.sha256(replacement).hexdigest(),
                        }
                    )
                except (OSError, ValueError):
                    _publish_checkpoint_file(folder, path.name, replacement, original)
                    raise
            if on_change:
                on_change(
                    path.relative_to(root).as_posix(), original, replacement, undo_id
                )
            return "applied"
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


class RollbackConflict(ValueError):
    def __init__(self, paths):
        self.paths = tuple(dict.fromkeys(paths))
        super().__init__("文件已发生变化，无法回滚：" + "、".join(self.paths))


def _checkpoint_target(root, name, stack, *, create_parents=False):
    path = resolve_path(root, name, allow_missing=True, write=True)
    check_text_extension(path)
    folder = stack.enter_context(pin_directory(root))
    for part in path.parent.relative_to(root).parts:
        try:
            folder = stack.enter_context(folder.child(part))
        except FileNotFoundError:
            if not create_parents:
                raise
            folder.mkdir(part)
            folder = stack.enter_context(folder.child(part))
    return path, folder


def _checkpoint_bytes(folder, name):
    try:
        content = _read_bytes(folder.path / name, _max_file, directory=folder)
    except FileNotFoundError:
        return None
    decode_text(content)
    return content


def _publish_relative(folder, temporary, name, *, replace):
    if os.name != "nt":
        if replace:
            os.replace(temporary, name, src_dir_fd=folder._fd, dst_dir_fd=folder._fd)
        else:
            os.link(
                temporary,
                name,
                src_dir_fd=folder._fd,
                dst_dir_fd=folder._fd,
                follow_symlinks=False,
            )
        return
    # Same handle-relative Windows rename primitive as local_paths, with an
    # explicit replacement flag. The destination is a single checked leaf.
    import local_paths as native

    encoded = name.encode("utf-16-le", errors="surrogatepass")
    offset = native._RenameHeader.name.offset
    buffer = native.ctypes.create_string_buffer(
        max(native.ctypes.sizeof(native._RenameHeader), offset + len(encoded) + 2)
    )
    header = native._RenameHeader.from_buffer(buffer)
    header.replace = replace
    # A leaf-only name and NULL root address the opened file's own directory.
    header.root_directory = None
    header.name_length = len(encoded)
    native.ctypes.memmove(
        native.ctypes.addressof(buffer) + offset, encoded, len(encoded)
    )
    fd = native._win_fd(folder._handle, temporary, native._DELETE, directory=False)
    try:
        status = native._nt_set_information(
            native.msvcrt.get_osfhandle(fd),
            native.ctypes.byref(native._IoStatus()),
            native.ctypes.byref(buffer),
            native.ctypes.sizeof(buffer),
            10,  # FileRenameInformation
        )
        if status < 0:
            raise native.ctypes.WinError(native._status_error(status))
    finally:
        os.close(fd)


def _publish_checkpoint_file(folder, name, expected, replacement):
    if _checkpoint_bytes(folder, name) != expected:
        raise RollbackConflict([name])
    if replacement is None:
        if expected is not None:
            info = folder.stat(name)
            if _checkpoint_bytes(folder, name) != expected:
                raise RollbackConflict([name])
            folder.unlink(name, expected=info)
        return

    temporary = ".pi-edit-" + uuid4().hex
    fd = folder.open_write(temporary, exclusive=True)
    try:
        with os.fdopen(fd, "wb") as file:
            if expected is not None and os.name != "nt":
                os.fchmod(file.fileno(), S_IMODE(folder.stat(name).st_mode))
            file.write(replacement)
            file.flush()
            os.fsync(file.fileno())
        if _checkpoint_bytes(folder, name) != expected:
            raise RollbackConflict([name])
        _publish_relative(folder, temporary, name, replace=expected is not None)
    finally:
        try:
            info = folder.stat(temporary)
        except FileNotFoundError:
            pass
        else:
            folder.unlink(temporary, expected=info)


def rollback_checkpoint(root, records, commit):
    """Preflight all leaves, then publish each net restoration atomically."""
    with _lock, ExitStack() as stack:
        plans = {}
        conflicts = []
        for record in reversed(records):
            name = record["path"]
            try:
                path, folder = _checkpoint_target(root, name, stack)
                key = os.path.normcase(str(path))
                current = (
                    plans[key][3]
                    if key in plans
                    else _checkpoint_bytes(folder, path.name)
                )
                if (
                    current is None
                    or hashlib.sha256(current).hexdigest() != record["after_sha256"]
                ):
                    conflicts.append(name)
                    continue
                original = record["original_b64"]
                restored = (
                    None
                    if original is None
                    else base64.b64decode(original, validate=True)
                )
                if restored is not None:
                    if len(restored) > _max_file:
                        raise ValueError("回滚快照超过 256 KiB。")
                    decode_text(restored)
                initial = plans[key][2] if key in plans else current
                plans[key] = (path, folder, initial, restored)
            except (OSError, ValueError, RuntimeError):
                conflicts.append(name)
        if conflicts:
            raise RollbackConflict(conflicts)

        applied = []
        for path, folder, initial, _ in plans.values():
            try:
                if _checkpoint_bytes(folder, path.name) != initial:
                    conflicts.append(path.relative_to(root).as_posix())
            except (OSError, ValueError):
                conflicts.append(path.relative_to(root).as_posix())
        if conflicts:
            raise RollbackConflict(conflicts)
        try:
            for path, folder, initial, restored in plans.values():
                try:
                    _publish_checkpoint_file(folder, path.name, initial, restored)
                except RollbackConflict as error:
                    raise RollbackConflict(
                        [path.relative_to(root).as_posix()]
                    ) from error
                applied.append((path, folder, initial, restored))
            commit()
        except (OSError, ValueError):
            failed = []
            for path, folder, initial, restored in reversed(applied):
                try:
                    _publish_checkpoint_file(folder, path.name, restored, initial)
                except (OSError, ValueError):
                    failed.append(path.relative_to(root).as_posix())
            if failed:
                raise ValueError(
                    "无法恢复回滚前的状态，请检查：" + "、".join(failed)
                ) from None
            raise

    return [path.relative_to(root).as_posix() for path, _, _, _ in plans.values()]
