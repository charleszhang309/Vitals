"""Create a new host-secret file with a protected DACL before writing any bytes."""

import ctypes as ct
from ctypes import wintypes as wt
from contextlib import ExitStack
import msvcrt
import os


class SecurityAttributes(ct.Structure):
    _fields_ = [("length", wt.DWORD), ("descriptor", ct.c_void_p), ("inherit_handle", wt.BOOL)]


def create_private_file(path):
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    security = ct.WinDLL("advapi32", use_last_error=True)
    ptr = ct.c_void_p
    kernel.LocalFree.argtypes = [ptr]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    security.GetTokenInformation.argtypes = [wt.HANDLE, ct.c_int, ptr, wt.DWORD, ct.POINTER(wt.DWORD)]
    security.ConvertSidToStringSidW.argtypes = [ptr, ct.POINTER(wt.LPWSTR)]
    security.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wt.LPCWSTR, wt.DWORD, ct.POINTER(ptr), ct.POINTER(wt.DWORD),
    ]
    kernel.CreateFileW.argtypes = [
        wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.POINTER(SecurityAttributes), wt.DWORD, wt.DWORD, wt.HANDLE,
    ]
    kernel.CreateFileW.restype = wt.HANDLE

    # Check the containing volume, including volumes mounted beneath an NTFS
    # directory. FAT/exFAT can accept a security descriptor without enforcing it.
    parent = str(path.parent.resolve())
    root = ct.create_unicode_buffer(32768)
    kernel.GetVolumePathNameW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.DWORD]
    if not kernel.GetVolumePathNameW(parent, root, len(root)):
        raise ct.WinError(ct.get_last_error())
    flags = wt.DWORD()
    kernel.GetVolumeInformationW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ct.POINTER(wt.DWORD),
                                            ct.POINTER(wt.DWORD), ct.POINTER(wt.DWORD), wt.LPWSTR, wt.DWORD]
    if not kernel.GetVolumeInformationW(root, None, 0, None, None, ct.byref(flags), None, 0):
        raise ct.WinError(ct.get_last_error())
    if not flags.value & 8:  # FILE_PERSISTENT_ACLS
        raise PermissionError("volume lacks persistent ACLs (FAT/exFAT)")

    # GetCurrentProcessToken() is the constant pseudo-handle -4. TOKEN_USER
    # starts with a pointer to the SID of the account actually running the hub.
    size = wt.DWORD()
    security.GetTokenInformation(-4, 1, None, 0, ct.byref(size))
    if ct.get_last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
        raise ct.WinError(ct.get_last_error())
    token_user = ct.create_string_buffer(size.value)
    if not security.GetTokenInformation(-4, 1, token_user, size, ct.byref(size)):
        raise ct.WinError(ct.get_last_error())

    with ExitStack() as cleanup:
        sid = wt.LPWSTR()
        if not security.ConvertSidToStringSidW(ptr.from_buffer(token_user), ct.byref(sid)):
            raise ct.WinError(ct.get_last_error())
        cleanup.callback(kernel.LocalFree, sid)
        descriptor = ptr()
        sddl = f"O:{sid.value}D:P(A;;FA;;;{sid.value})"
        if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ct.byref(descriptor), None):
            raise ct.WinError(ct.get_last_error())
        cleanup.callback(kernel.LocalFree, descriptor)
        attributes = SecurityAttributes(ct.sizeof(SecurityAttributes), descriptor, False)
        # GENERIC_WRITE, no sharing, CREATE_NEW, FILE_ATTRIBUTE_NORMAL.
        handle = kernel.CreateFileW(str(path), 0x40000000, 0, ct.byref(attributes), 1, 0x80, None)
        if handle == wt.HANDLE(-1).value:
            raise ct.WinError(ct.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    except OSError:
        kernel.CloseHandle(handle)
        path.unlink()
        raise
