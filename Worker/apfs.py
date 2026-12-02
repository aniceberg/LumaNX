"""APFS space accounting. Kept out of core.py: core and build are build-pipeline
inputs, and storage helpers must never change a build's identity."""
import ctypes
import os
from pathlib import Path
import sys


class _AttrList(ctypes.Structure):
    _fields_ = [('bitmapcount', ctypes.c_ushort), ('reserved', ctypes.c_uint16), ('commonattr', ctypes.c_uint32),
                ('volattr', ctypes.c_uint32), ('dirattr', ctypes.c_uint32), ('fileattr', ctypes.c_uint32),
                ('forkattr', ctypes.c_uint32)]


ATTR_CMNEXT_PRIVATESIZE = 0x8
ATTR_CMNEXT_CLONEID = 0x100
FSOPT_NOFOLLOW = 0x1
FSOPT_ATTR_CMN_EXTENDED = 0x20


def clone_info(path):
    """(private bytes, clone family id) on APFS, else None. Never follows links."""
    if sys.platform != 'darwin': return None
    attrs = _AttrList(5, 0, 0, 0, 0, 0, ATTR_CMNEXT_PRIVATESIZE | ATTR_CMNEXT_CLONEID)
    buffer = ctypes.create_string_buffer(32)
    if ctypes.CDLL(None, use_errno=True).getattrlist(
            os.fsencode(path), ctypes.byref(attrs), buffer, 32, FSOPT_ATTR_CMN_EXTENDED | FSOPT_NOFOLLOW) != 0:
        return None
    return int.from_bytes(buffer.raw[4:12], 'little', signed=True), int.from_bytes(buffer.raw[12:20], 'little')


def private_bytes(path):
    """Bytes only this file holds, i.e. what deleting it frees; file length off APFS."""
    info = clone_info(path)
    return info[0] if info else Path(path).lstat().st_size
