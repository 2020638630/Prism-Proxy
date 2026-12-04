"""Move a single local file to the Windows Recycle Bin via the Shell API."""

import os
from uuid import UUID


def supported():
    return os.name == "nt"


def recycle_file(path):
    if not supported():
        raise ValueError("当前平台未提供工作区回收站操作。")

    import ctypes as ct
    from ctypes import wintypes as wt

    def guid(value):
        return (ct.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)

    def checked(status):
        if status < 0:
            raise OSError(
                f"Windows Recycle Bin operation failed (0x{status & 0xFFFFFFFF:08X})"
            )

    def method(interface, slot, result, *params):
        vtable = ct.cast(interface, ct.POINTER(ct.POINTER(ct.c_void_p)))[0]
        return ct.WINFUNCTYPE(result, ct.c_void_p, *params)(vtable[slot])

    ole = ct.WinDLL("ole32")
    shell = ct.WinDLL("shell32")
    ole.CoInitializeEx.argtypes = (ct.c_void_p, wt.DWORD)
    ole.CoInitializeEx.restype = ct.HRESULT
    ole.CoCreateInstance.argtypes = (
        ct.c_void_p,
        ct.c_void_p,
        wt.DWORD,
        ct.c_void_p,
        ct.POINTER(ct.c_void_p),
    )
    ole.CoCreateInstance.restype = ct.HRESULT
    shell.SHCreateItemFromParsingName.argtypes = (
        wt.LPCWSTR,
        ct.c_void_p,
        ct.c_void_p,
        ct.POINTER(ct.c_void_p),
    )
    shell.SHCreateItemFromParsingName.restype = ct.HRESULT

    operation, item = ct.c_void_p(), ct.c_void_p()
    checked(ole.CoInitializeEx(None, 2))  # COINIT_APARTMENTTHREADED
    try:
        checked(
            ole.CoCreateInstance(
                guid("3ad05575-8857-4850-9277-11b85bdb8e09"),
                None,
                1,
                guid("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8"),
                ct.byref(operation),
            )
        )
        checked(
            shell.SHCreateItemFromParsingName(
                str(path),
                None,
                guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"),
                ct.byref(item),
            )
        )
        recycle_on_delete = 0x00080000  # FOFX_RECYCLEONDELETE
        early_failure = 0x00100000  # FOFX_EARLYFAILURE
        no_error_ui = 0x0400  # FOF_NOERRORUI
        silent = 0x0004  # FOF_SILENT
        no_confirmation = 0x0010  # FOF_NOCONFIRMATION
        checked(
            method(operation, 5, ct.HRESULT, wt.DWORD)(  # SetOperationFlags
                operation,
                recycle_on_delete
                | early_failure
                | no_error_ui
                | silent
                | no_confirmation,
            )
        )
        checked(
            method(operation, 18, ct.HRESULT, ct.c_void_p, ct.c_void_p)(
                operation, item, None
            )
        )  # DeleteItem
        checked(method(operation, 21, ct.HRESULT)(operation))  # PerformOperations
        aborted = wt.BOOL()
        checked(
            method(operation, 22, ct.HRESULT, ct.POINTER(wt.BOOL))(
                operation, ct.byref(aborted)
            )
        )
        if aborted.value or path.exists():
            raise OSError("Windows did not move the file to the Recycle Bin")
    finally:
        for interface in (item, operation):
            if interface:
                method(interface, 2, wt.ULONG)(interface)  # IUnknown.Release
        ole.CoUninitialize()
