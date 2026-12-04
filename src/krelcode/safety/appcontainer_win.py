"""Windows AppContainer launcher (experimental, fail-closed).

Why a launcher process: CPython's ``subprocess``/``asyncio`` on Windows can pass
``STARTUPINFO`` but **not** ``PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES``.
AppContainer therefore needs a real ``CreateProcessW`` with an attribute list.
The launcher is a normal Python process (outside the container) that:

1. creates/derives a stable AppContainer profile for the workspace;
2. grants the AppContainer SID access to the workspace, cwd and temp;
3. creates the child with the AppContainer security capabilities;
4. waits and forwards the exit code, so existing sandbox callers stay unchanged.

Failure is always fail-closed: any Win32 error raises before the child starts or
returns exit code 126. ``auto`` never selects this backend; callers must ask for
``--sandbox-backend appcontainer`` explicitly.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

# ``ctypes.wintypes`` is Windows-only in practice; keep non-Windows imports
# working so the refusal path and the builder can be tested on mac/Linux.
wintypes: Any
if sys.platform == "win32":
    from ctypes import wintypes as _wintypes
    wintypes = _wintypes
else:
    class _FallbackWinTypes:
        DWORD = ctypes.c_ulong
        WORD = ctypes.c_ushort
        BOOL = ctypes.c_int
        HANDLE = ctypes.c_void_p
        LPWSTR = ctypes.c_wchar_p
        LPCWSTR = ctypes.c_wchar_p
        HLOCAL = ctypes.c_void_p

    wintypes = _FallbackWinTypes

__all__ = ["available", "launcher_argv", "run_in_appcontainer"]

PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
STARTF_USESTDHANDLES = 0x00000100
STD_INPUT_HANDLE = -10
STD_OUTPUT_HANDLE = -11
STD_ERROR_HANDLE = -12
INFINITE = 0xFFFFFFFF
WAIT_OBJECT_0 = 0x00000000
SE_FILE_OBJECT = 1
DACL_SECURITY_INFORMATION = 0x00000004
GRANT_ACCESS = 1
SUB_CONTAINERS_AND_OBJECTS_INHERIT = 0x3
TRUSTEE_IS_SID = 0
TRUSTEE_IS_UNKNOWN = 0
FILE_ALL_ACCESS = 0x001F01FF
FILE_GENERIC_READ_EXECUTE = 0x001200A9


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.POINTER(_SID_AND_ATTRIBUTES)),
        ("CapabilityCount", wintypes.DWORD),
        ("Reserved", wintypes.DWORD),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _TRUSTEE_W(ctypes.Structure):
    _fields_ = [
        ("pMultipleTrustee", ctypes.c_void_p),
        ("MultipleTrusteeOperation", ctypes.c_int),
        ("TrusteeForm", ctypes.c_int),
        ("TrusteeType", ctypes.c_int),
        ("ptstrName", ctypes.c_void_p),
    ]


class _EXPLICIT_ACCESS_W(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", wintypes.DWORD),
        ("grfAccessMode", ctypes.c_int),
        ("grfInheritance", wintypes.DWORD),
        ("Trustee", _TRUSTEE_W),
    ]


_CONFIGURED = False


def _configure(kernel32: object, userenv: object, advapi32: object) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    kernel32.InitializeProcThreadAttributeList.argtypes = [  # type: ignore[attr-defined]
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t)]
    kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL  # type: ignore[attr-defined]
    kernel32.UpdateProcThreadAttribute.argtypes = [  # type: ignore[attr-defined]
        ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
    kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL  # type: ignore[attr-defined]
    kernel32.CreateProcessW.argtypes = [  # type: ignore[attr-defined]
        wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOEXW),
        ctypes.POINTER(_PROCESS_INFORMATION)]
    kernel32.CreateProcessW.restype = wintypes.BOOL  # type: ignore[attr-defined]
    kernel32.WaitForSingleObject.argtypes = [  # type: ignore[attr-defined]
        wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD  # type: ignore[attr-defined]
    kernel32.GetExitCodeProcess.argtypes = [  # type: ignore[attr-defined]
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL  # type: ignore[attr-defined]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]  # type: ignore[attr-defined]
    kernel32.CloseHandle.restype = wintypes.BOOL  # type: ignore[attr-defined]
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]  # type: ignore[attr-defined]
    kernel32.GetStdHandle.restype = wintypes.HANDLE  # type: ignore[attr-defined]
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]  # type: ignore[attr-defined]
    kernel32.LocalFree.restype = wintypes.HLOCAL  # type: ignore[attr-defined]
    userenv.CreateAppContainerProfile.argtypes = [  # type: ignore[attr-defined]
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    userenv.CreateAppContainerProfile.restype = ctypes.c_long  # type: ignore[attr-defined]
    userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [  # type: ignore[attr-defined]
        wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long  # type: ignore[attr-defined]
    advapi32.SetEntriesInAclW.argtypes = [  # type: ignore[attr-defined]
        ctypes.c_ulong, ctypes.POINTER(_EXPLICIT_ACCESS_W),
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.SetEntriesInAclW.restype = wintypes.DWORD  # type: ignore[attr-defined]
    advapi32.GetNamedSecurityInfoW.argtypes = [  # type: ignore[attr-defined]
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD  # type: ignore[attr-defined]
    advapi32.SetNamedSecurityInfoW.argtypes = [  # type: ignore[attr-defined]
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD  # type: ignore[attr-defined]
    _CONFIGURED = True


def _win_dll(name: str) -> Any:
    return getattr(ctypes, "WinDLL")(name, use_last_error=True)


def _win_error(code: int = 0) -> OSError:
    error = getattr(ctypes, "WinError")(code)
    if not isinstance(error, OSError):
        raise AssertionError("ctypes.WinError 必须返回 OSError")
    return error


def _last_error() -> int:
    return int(getattr(ctypes, "get_last_error")())


def _kernels() -> tuple[object, object, object]:
    kernel32 = _win_dll("kernel32")
    userenv = _win_dll("userenv")
    advapi32 = _win_dll("advapi32")
    _configure(kernel32, userenv, advapi32)
    return kernel32, userenv, advapi32


def available() -> bool:
    """True only on Windows with the required DLL entry points present."""
    if sys.platform != "win32":
        return False
    try:
        kernel32, userenv, advapi32 = _kernels()
        for module, name in (
            (kernel32, "InitializeProcThreadAttributeList"),
            (kernel32, "UpdateProcThreadAttribute"),
            (kernel32, "CreateProcessW"),
            (userenv, "CreateAppContainerProfile"),
            (userenv, "DeriveAppContainerSidFromAppContainerName"),
            (advapi32, "SetNamedSecurityInfoW"),
            (advapi32, "SetEntriesInAclW"),
        ):
            if not hasattr(module, name):
                return False
    except OSError:
        return False
    return True


def _profile_name(workspace: Path) -> str:
    import hashlib

    digest = hashlib.sha256(str(workspace).encode("utf-8")).hexdigest()[:20]
    return f"krelcode-{digest}"


def _appcontainer_sid(userenv: object, name: str) -> int:
    sid = ctypes.c_void_p()
    hr = userenv.CreateAppContainerProfile(  # type: ignore[attr-defined]
        name, name, "Krelcode sandbox", None, 0, ctypes.byref(sid))
    if hr != 0:
        # ERROR_ALREADY_EXISTS as HRESULT
        if (int(hr) & 0xFFFFFFFF) != 0x800700B7:
            raise OSError(f"CreateAppContainerProfile failed: 0x{int(hr) & 0xFFFFFFFF:08x}")
        derived = ctypes.c_void_p()
        hr = userenv.DeriveAppContainerSidFromAppContainerName(  # type: ignore[attr-defined]
            name, ctypes.byref(derived))
        if hr != 0:
            raise OSError(
                f"DeriveAppContainerSidFromAppContainerName failed: "
                f"0x{int(hr) & 0xFFFFFFFF:08x}")
        sid = derived
    if not sid.value:
        raise OSError("AppContainer SID 为空")
    return int(sid.value)


def _grant(advapi32: object, sid: int, path: Path, mask: int) -> None:
    if not path.exists():
        return
    access = _EXPLICIT_ACCESS_W()
    access.grfAccessPermissions = mask
    access.grfAccessMode = GRANT_ACCESS
    access.grfInheritance = (
        SUB_CONTAINERS_AND_OBJECTS_INHERIT if path.is_dir() else 0)
    access.Trustee.TrusteeForm = TRUSTEE_IS_SID
    access.Trustee.TrusteeType = TRUSTEE_IS_UNKNOWN
    access.Trustee.ptstrName = ctypes.c_void_p(sid)

    old_dacl = ctypes.c_void_p()
    security_descriptor = ctypes.c_void_p()
    result = advapi32.GetNamedSecurityInfoW(  # type: ignore[attr-defined]
        str(path), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
        None, None, ctypes.byref(old_dacl), None,
        ctypes.byref(security_descriptor))
    if result != 0:
        raise OSError(f"GetNamedSecurityInfoW failed: {result} ({path})")
    acl = ctypes.c_void_p()
    kernel32, _userenv, _advapi32 = _kernels()
    try:
        # Merge with the existing DACL: replacing it would lock the user out
        # of their own workspace.
        result = advapi32.SetEntriesInAclW(  # type: ignore[attr-defined]
            1, ctypes.byref(access), old_dacl, ctypes.byref(acl))
        if result != 0:
            raise OSError(f"SetEntriesInAclW failed: {result}")
        result = advapi32.SetNamedSecurityInfoW(  # type: ignore[attr-defined]
            str(path), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
            None, None, acl, None)
        if result != 0:
            raise OSError(f"SetNamedSecurityInfoW failed: {result} ({path})")
    finally:
        if acl.value:
            kernel32.LocalFree(acl)  # type: ignore[attr-defined]
        if security_descriptor.value:
            kernel32.LocalFree(security_descriptor)  # type: ignore[attr-defined]


def _prepare_process(
    kernel32: object,
    sid: int,
    argv: Sequence[str],
    cwd: Path,
) -> _PROCESS_INFORMATION:
    size = ctypes.c_size_t(0)
    kernel32.InitializeProcThreadAttributeList(  # type: ignore[attr-defined]
        None, 1, 0, ctypes.byref(size))
    if size.value == 0:
        raise OSError("InitializeProcThreadAttributeList 未返回尺寸")
    buffer = ctypes.create_string_buffer(size.value)
    attributes = ctypes.cast(buffer, ctypes.c_void_p)
    if not kernel32.InitializeProcThreadAttributeList(  # type: ignore[attr-defined]
            attributes, 1, 0, ctypes.byref(size)):
        raise _win_error(_last_error())
    capabilities = _SECURITY_CAPABILITIES()
    capabilities.AppContainerSid = ctypes.c_void_p(sid)
    capabilities.Capabilities = ctypes.POINTER(_SID_AND_ATTRIBUTES)()
    capabilities.CapabilityCount = 0
    if not kernel32.UpdateProcThreadAttribute(  # type: ignore[attr-defined]
        attributes, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
        ctypes.byref(capabilities), ctypes.sizeof(capabilities), None, None,
    ):
        raise _win_error(_last_error())

    startup = _STARTUPINFOEXW()
    startup.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES
    startup.StartupInfo.hStdInput = kernel32.GetStdHandle(STD_INPUT_HANDLE)  # type: ignore[attr-defined]
    startup.StartupInfo.hStdOutput = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)  # type: ignore[attr-defined]
    startup.StartupInfo.hStdError = kernel32.GetStdHandle(STD_ERROR_HANDLE)  # type: ignore[attr-defined]
    startup.lpAttributeList = attributes

    process = _PROCESS_INFORMATION()
    command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(list(argv)))
    created = kernel32.CreateProcessW(  # type: ignore[attr-defined]
        None,
        command_line,
        None,
        None,
        True,
        EXTENDED_STARTUPINFO_PRESENT,
        None,
        str(cwd),
        ctypes.byref(startup),
        ctypes.byref(process),
    )
    if not created:
        raise _win_error(_last_error())
    return process


def run_in_appcontainer(
    argv: Sequence[str],
    *,
    workspace: Path,
    cwd: Path,
) -> int:
    """Run argv inside AppContainer; return its exit code. Fail-closed on setup."""
    if not available():
        raise OSError("AppContainer 不可用（需要 Windows 10+ 与 userenv.dll）")
    kernel32, userenv, advapi32 = _kernels()
    sid = _appcontainer_sid(userenv, _profile_name(workspace))
    workspace = Path(workspace).resolve()
    cwd = Path(cwd).resolve()
    for path, mask in (
        (workspace, FILE_ALL_ACCESS),
        (cwd, FILE_ALL_ACCESS),
        (Path(tempfile.gettempdir()), FILE_ALL_ACCESS),
        (Path(sys.prefix), FILE_GENERIC_READ_EXECUTE),
        (Path(sys.executable).parent, FILE_GENERIC_READ_EXECUTE),
    ):
        _grant(advapi32, sid, path, mask)

    process = _prepare_process(kernel32, sid, argv, cwd)
    try:
        waited = kernel32.WaitForSingleObject(process.hProcess, INFINITE)  # type: ignore[attr-defined]
        if waited != WAIT_OBJECT_0:
            raise OSError(f"WaitForSingleObject failed: {waited}")
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(  # type: ignore[attr-defined]
                process.hProcess, ctypes.byref(code)):
            raise _win_error(_last_error())
        return int(code.value)
    finally:
        kernel32.CloseHandle(process.hThread)  # type: ignore[attr-defined]
        kernel32.CloseHandle(process.hProcess)  # type: ignore[attr-defined]


def launcher_argv(
    argv: Sequence[str],
    *,
    workspace: Path,
    cwd: Path,
) -> list[str]:
    """Return the argv that runs ``argv`` through the AppContainer launcher."""
    return [
        sys.executable,
        "-m",
        "krelcode.safety.appcontainer_launcher",
        "--workspace",
        str(workspace),
        "--cwd",
        str(cwd),
        "--",
        *argv,
    ]


def _main(argv: Sequence[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--" not in raw:
        print("appcontainer launcher: missing -- <command>", file=sys.stderr)
        return 126
    split = raw.index("--")
    head, command = raw[:split], raw[split + 1:]
    if not command:
        print("appcontainer launcher: empty command", file=sys.stderr)
        return 126
    workspace = Path(".")
    cwd = Path(".")
    index = 0
    while index < len(head):
        if head[index] == "--workspace" and index + 1 < len(head):
            workspace = Path(head[index + 1])
            index += 2
            continue
        if head[index] == "--cwd" and index + 1 < len(head):
            cwd = Path(head[index + 1])
            index += 2
            continue
        print(f"appcontainer launcher: 未知参数 {head[index]}", file=sys.stderr)
        return 126
    try:
        return run_in_appcontainer(command, workspace=workspace, cwd=cwd)
    except Exception as exc:  # noqa: BLE001 - fail closed with a clear message
        print(f"appcontainer launcher: {exc}", file=sys.stderr)
        return 126


if __name__ == "__main__":
    raise SystemExit(_main())
