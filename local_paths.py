"""Pin local directories while inspecting or modifying their entries."""

from contextlib import ExitStack, contextmanager
import errno
import os
from pathlib import Path
import stat
from uuid import uuid4


def is_reparse_point(info):
    return bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def is_plain_file(info):
    return stat.S_ISREG(info.st_mode) and not is_reparse_point(info)


def is_plain_directory(info):
    return stat.S_ISDIR(info.st_mode) and not is_reparse_point(info)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt
    from types import SimpleNamespace

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _create_volume = _kernel.CreateFileW
    _create_volume.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _create_volume.restype = wintypes.HANDLE
    _get_information = _kernel.GetFileInformationByHandleEx
    _get_information.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _get_information.restype = wintypes.BOOL
    _set_information = _kernel.SetFileInformationByHandle
    _set_information.argtypes = _get_information.argtypes
    _set_information.restype = wintypes.BOOL
    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes = [wintypes.HANDLE]
    _close_handle.restype = wintypes.BOOL
    _status_error = _ntdll.RtlNtStatusToDosError
    _status_error.argtypes = [wintypes.LONG]
    _status_error.restype = wintypes.ULONG

    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _OPEN_EXISTING = 3
    _FILE_READ_ATTRIBUTES = 0x80
    _FILE_LIST_DIRECTORY = 1
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _DELETE = 0x10000
    _SYNCHRONIZE = 0x100000
    _SHARE_READ = 1
    _SHARE_READ_WRITE = 3
    _BACKUP_SEMANTICS = 0x02000000
    _OPEN_REPARSE_POINT = 0x00200000
    _ATTRIBUTE_TAG_INFO = 9
    _FULL_DIRECTORY_INFO = 14
    _FULL_DIRECTORY_RESTART_INFO = 15
    _DISPOSITION_INFO = 4

    class _AttributeTag(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]

    class _UnicodeString(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.USHORT),
            ("capacity", wintypes.USHORT),
            ("buffer", wintypes.LPWSTR),
        ]

    class _ObjectAttributes(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.ULONG),
            ("parent", wintypes.HANDLE),
            ("name", ctypes.POINTER(_UnicodeString)),
            ("attributes", wintypes.ULONG),
            ("security", wintypes.LPVOID),
            ("quality_of_service", wintypes.LPVOID),
        ]

    class _IoStatus(ctypes.Structure):
        _fields_ = [
            ("status_or_pointer", wintypes.LPVOID),
            ("information", ctypes.c_size_t),
        ]

    class _RenameHeader(ctypes.Structure):
        _fields_ = [
            ("replace", wintypes.BOOLEAN),
            ("root_directory", wintypes.HANDLE),
            ("name_length", wintypes.DWORD),
            ("name", wintypes.WCHAR),
        ]

    class _DirectoryHeader(ctypes.Structure):
        _fields_ = [
            ("next", wintypes.ULONG),
            ("index", wintypes.ULONG),
            ("creation_time", ctypes.c_longlong),
            ("access_time", ctypes.c_longlong),
            ("write_time", ctypes.c_longlong),
            ("change_time", ctypes.c_longlong),
            ("end_of_file", ctypes.c_longlong),
            ("allocation_size", ctypes.c_longlong),
            ("attributes", wintypes.ULONG),
            ("name_length", wintypes.ULONG),
            ("ea_size", wintypes.ULONG),
            ("name", wintypes.WCHAR),
        ]

    _create_child = _ntdll.NtCreateFile
    _create_child.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        ctypes.POINTER(_ObjectAttributes),
        ctypes.POINTER(_IoStatus),
        wintypes.LPVOID,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.LPVOID,
        wintypes.ULONG,
    ]
    _create_child.restype = wintypes.LONG
    _nt_set_information = _ntdll.NtSetInformationFile
    _nt_set_information.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_IoStatus),
        wintypes.LPVOID,
        wintypes.ULONG,
        ctypes.c_int,
    ]
    _nt_set_information.restype = wintypes.LONG

    def _check_windows_handle(handle, directory):
        attrs = _AttributeTag()
        if not _get_information(
            handle, _ATTRIBUTE_TAG_INFO, ctypes.byref(attrs), ctypes.sizeof(attrs)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if attrs.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("路径不允许使用符号链接、联接或其他重解析点。")
        if (
            directory is not None
            and bool(attrs.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory
        ):
            raise ValueError("路径类型与要求不符。")

    def _win_volume(path):
        handle = _create_volume(
            "\\\\?\\" + str(path),
            _FILE_LIST_DIRECTORY | _FILE_READ_ATTRIBUTES,
            _SHARE_READ_WRITE,
            None,
            _OPEN_EXISTING,
            _BACKUP_SEMANTICS | _OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            _check_windows_handle(handle, True)
            return handle
        except BaseException:
            _close_handle(handle)
            raise

    def _win_open(
        parent, name, access, *, directory=None, create=False, exclusive=False
    ):
        # Native relative opens do not re-interpret the spelling of any parent
        # once we hold its handle. OBJ_DONT_REPARSE rejects redirection, and
        # FILE_OPEN_REPARSE_POINT never follows a redirected final component.
        encoded = name.encode("utf-16-le", errors="surrogatepass")
        buffer = ctypes.create_string_buffer(encoded + b"\0\0")
        string = _UnicodeString(
            len(encoded), len(encoded) + 2, ctypes.cast(buffer, wintypes.LPWSTR)
        )
        attrs = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes),
            parent,
            ctypes.pointer(string),
            0x1040,  # OBJ_DONT_REPARSE | OBJ_CASE_INSENSITIVE
        )
        handle = wintypes.HANDLE()
        status = _create_child(
            ctypes.byref(handle),
            access
            | _SYNCHRONIZE
            | _FILE_READ_ATTRIBUTES
            | (_FILE_LIST_DIRECTORY if directory else 0),
            ctypes.byref(attrs),
            ctypes.byref(_IoStatus()),
            None,
            0,
            _SHARE_READ if access & _DELETE else _SHARE_READ_WRITE,
            (
                2 if exclusive else 3 if create else 1
            ),  # FILE_CREATE, FILE_OPEN_IF, FILE_OPEN
            _OPEN_REPARSE_POINT | 0x20 | (1 if directory else 0),
            None,
            0,
        )
        if status < 0:
            raise ctypes.WinError(_status_error(status))
        try:
            _check_windows_handle(handle, directory)
            return handle
        except BaseException:
            _close_handle(handle)
            raise

    def _win_fd(parent, name, access, *, directory=None, exclusive=False):
        handle = _win_open(
            parent, name, access, directory=directory, exclusive=exclusive
        )
        try:
            mode = os.O_WRONLY if access & _GENERIC_WRITE else os.O_RDONLY
            return msvcrt.open_osfhandle(handle.value, mode | os.O_BINARY)
        except BaseException:
            _close_handle(handle)
            raise

    def _win_move(fd, target, name):
        encoded = name.encode("utf-16-le", errors="surrogatepass")
        offset = _RenameHeader.name.offset
        value = ctypes.create_string_buffer(
            max(ctypes.sizeof(_RenameHeader), offset + len(encoded) + 2)
        )
        header = _RenameHeader.from_buffer(value)
        header.name_length = len(encoded)
        header.root_directory = target
        ctypes.memmove(ctypes.addressof(value) + offset, encoded, len(encoded))
        status = _nt_set_information(
            msvcrt.get_osfhandle(fd),
            ctypes.byref(_IoStatus()),
            ctypes.byref(value),
            ctypes.sizeof(value),
            10,  # FileRenameInformation
        )
        if status < 0:
            raise ctypes.WinError(_status_error(status))

    def _win_unlink(fd):
        value = ctypes.c_ubyte(1)
        if not _set_information(
            msvcrt.get_osfhandle(fd),
            _DISPOSITION_INFO,
            ctypes.byref(value),
            ctypes.sizeof(value),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    class _WindowsEntry:
        def __init__(self, name, attributes):
            self.name = name
            self.attributes = attributes

        def stat(self, *, follow_symlinks=False):
            if follow_symlinks:
                raise ValueError("目录枚举不跟随链接。")
            mode = (
                stat.S_IFDIR
                if self.attributes & stat.FILE_ATTRIBUTE_DIRECTORY
                else stat.S_IFREG
            )
            return SimpleNamespace(st_mode=mode, st_file_attributes=self.attributes)

    def _win_entries(handle):
        buffer = ctypes.create_string_buffer(64 * 1024)
        kind = _FULL_DIRECTORY_RESTART_INFO
        while _get_information(
            handle, kind, ctypes.byref(buffer), ctypes.sizeof(buffer)
        ):
            kind = _FULL_DIRECTORY_INFO
            offset = 0
            while True:
                record = _DirectoryHeader.from_buffer(buffer, offset)
                name = ctypes.wstring_at(
                    ctypes.addressof(buffer) + offset + _DirectoryHeader.name.offset,
                    record.name_length // 2,
                )
                if name not in (".", ".."):
                    yield _WindowsEntry(name, record.attributes)
                if not record.next:
                    break
                offset += record.next
        code = ctypes.get_last_error()
        if code != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(code)


def _same_file(expected, actual, *, allow_ctime_change=False):
    return (
        os.path.samestat(expected, actual)
        and is_plain_file(actual)
        and (expected.st_mode, expected.st_size, expected.st_mtime_ns)
        == (actual.st_mode, actual.st_size, actual.st_mtime_ns)
        and (allow_ctime_change or expected.st_ctime_ns == actual.st_ctime_ns)
    )


class PinnedDirectory:
    def __init__(self, path, fd=None, handle=None):
        self.path = path
        self._fd = fd
        self._handle = handle

    @contextmanager
    def child(self, name):
        path = self.path / name
        if self._handle is not None:
            handle = _win_open(self._handle, name, 0, directory=True)
            try:
                yield PinnedDirectory(path, handle=handle)
            finally:
                _close_handle(handle)
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            try:
                fd = os.open(name, flags, dir_fd=self._fd)
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("请选择不含链接的目录路径。") from error
                raise
            try:
                yield PinnedDirectory(path, fd=fd)
            finally:
                os.close(fd)

    @contextmanager
    def scandir(self):
        if self._handle is not None:
            yield _win_entries(self._handle)
        else:
            with os.scandir(self._fd) as entries:
                yield entries

    def process_directory(self):
        """Refer to the pinned directory from an external read-only process."""
        if self._fd is None:
            return str(self.path), ()
        for descriptor_root in (Path("/proc/self/fd"), Path("/dev/fd")):
            candidate = descriptor_root / str(self._fd)
            if candidate.is_dir():
                return str(candidate), (self._fd,)
        raise ValueError("当前系统无法将固定目录交给子进程。")

    def iter_names(self):
        with self.scandir() as entries:
            return [entry.name for entry in entries]

    def stat(self, name):
        if self._handle is not None:
            fd = _win_fd(self._handle, name, 0)
            try:
                return os.fstat(fd)
            finally:
                os.close(fd)
        return os.stat(name, dir_fd=self._fd, follow_symlinks=False)

    def open_read(self, name):
        if self._handle is not None:
            return _win_fd(self._handle, name, _GENERIC_READ, directory=False)
        return os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self._fd
        )

    def open_write(self, name, *, exclusive):
        if self._handle is not None:
            return _win_fd(
                self._handle, name, _GENERIC_WRITE, directory=False, exclusive=exclusive
            )
        flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if exclusive:
            flags |= os.O_EXCL | os.O_CREAT
        return os.open(name, flags, mode=0o600, dir_fd=self._fd)

    def mkdir(self, name):
        if self._handle is not None:
            handle = _win_open(self._handle, name, 0, directory=True, create=True)
            _close_handle(handle)
            return
        try:
            os.mkdir(name, mode=0o700, dir_fd=self._fd)
        except FileExistsError:
            pass

    @contextmanager
    def _captured_file(self, name, expected):
        # A private directory on the same volume lets rename atomically claim
        # the leaf. Check the claimed file before deletion or publication.
        if not _same_file(expected, self.stat(name)):
            raise ValueError("会话记录已被替换。")
        pending = f".prism-archive-{uuid4().hex}"
        os.mkdir(pending, mode=0o700, dir_fd=self._fd)
        retained = False
        try:
            with self.child(pending) as staging:
                os.rename(name, name, src_dir_fd=self._fd, dst_dir_fd=staging._fd)
                try:
                    if not _same_file(
                        expected, staging.stat(name), allow_ctime_change=True
                    ):
                        raise ValueError("会话记录已被替换。")
                    yield staging
                except BaseException:
                    retained = True
                    try:
                        os.link(
                            name,
                            name,
                            src_dir_fd=staging._fd,
                            dst_dir_fd=self._fd,
                            follow_symlinks=False,
                        )
                    except OSError:
                        # Never replace an entry created during the operation.
                        # Retain the claimed record for recovery on a conflict.
                        pass
                    else:
                        retained = False
                    raise
                finally:
                    if not retained:
                        os.unlink(name, dir_fd=staging._fd)
        finally:
            if not retained:
                os.rmdir(pending, dir_fd=self._fd)

    def unlink(self, name, *, expected):
        if self._handle is not None:
            fd = _win_fd(self._handle, name, _DELETE, directory=False)
            try:
                if not _same_file(expected, os.fstat(fd)):
                    raise ValueError("会话记录已被替换。")
                _win_unlink(fd)
            finally:
                os.close(fd)
        else:
            with self._captured_file(name, expected):
                pass

    def move_file(self, name, target, *, expected):
        if self._handle is not None:
            fd = _win_fd(self._handle, name, _DELETE, directory=False)
            try:
                if not _same_file(expected, os.fstat(fd)):
                    raise ValueError("会话记录已被替换。")
                _win_move(fd, target._handle, name)
            finally:
                os.close(fd)
            return
        with self._captured_file(name, expected) as staging:
            os.link(
                name,
                name,
                src_dir_fd=staging._fd,
                dst_dir_fd=target._fd,
                follow_symlinks=False,
            )


@contextmanager
def pin_directory(path, *, create=False):
    """Open each component without following links and keep operations anchored."""
    path = Path(path)
    if (
        not path.is_absolute()
        or str(path).startswith(("\\\\", "//"))
        or ".." in path.parts
    ):
        raise ValueError("请输入本机绝对路径，路径不可包含上级目录跳转。")
    anchor = Path(path.anchor)
    with ExitStack() as stack:
        if os.name == "nt":
            handle = _win_volume(anchor)
            stack.callback(_close_handle, handle)
            current = PinnedDirectory(anchor, handle=handle)
        elif (
            hasattr(os, "O_NOFOLLOW")
            and hasattr(os, "O_DIRECTORY")
            and os.scandir in os.supports_fd
            and os.link in os.supports_follow_symlinks
            and {os.open, os.stat, os.unlink, os.link, os.mkdir, os.rmdir, os.rename}
            <= os.supports_dir_fd
        ):
            fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            current = PinnedDirectory(anchor, fd=fd)
        else:
            raise ValueError("当前系统无法安全访问工作区目录。")
        for component in path.parts[1:]:
            try:
                child = stack.enter_context(current.child(component))
            except FileNotFoundError:
                if not create:
                    raise
                current.mkdir(component)
                child = stack.enter_context(current.child(component))
            current = child
        yield current
