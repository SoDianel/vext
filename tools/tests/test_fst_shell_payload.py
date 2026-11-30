"""Exercise the Windows shell file-drop object used by drag's native backend.

This test creates no window, moves no pointer, and uses only a temporary .fst.
It checks the actual CF_HDROP data, rather than mocking a Tauri command.
"""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import uuid

import pytest


@pytest.mark.skipif(os.name != 'nt', reason='Windows OLE file-drop format')
def test_shell_data_object_contains_exact_fst_path(tmp_path):
    path = tmp_path / 'Preset ñ - test.fst'
    path.write_bytes(b'disposable FL preset fixture')

    class GUID(ctypes.Structure):
        _fields_ = [('data1', wintypes.DWORD), ('data2', wintypes.WORD),
                    ('data3', wintypes.WORD), ('data4', ctypes.c_ubyte * 8)]

        @classmethod
        def from_string(cls, value):
            return cls.from_buffer_copy(uuid.UUID(value).bytes_le)

    class FORMATETC(ctypes.Structure):
        _fields_ = [('cfFormat', wintypes.WORD), ('ptd', ctypes.c_void_p),
                    ('dwAspect', wintypes.DWORD), ('lindex', wintypes.LONG),
                    ('tymed', wintypes.DWORD)]

    class STGMEDIUM_UNION(ctypes.Union):
        _fields_ = [('hGlobal', ctypes.c_void_p), ('pointer', ctypes.c_void_p)]

    class STGMEDIUM(ctypes.Structure):
        _fields_ = [('tymed', wintypes.DWORD), ('u', STGMEDIUM_UNION),
                    ('pUnkForRelease', ctypes.c_void_p)]

    shell = ctypes.WinDLL('shell32')
    ole = ctypes.WinDLL('ole32')
    shell.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
    shell.ILCreateFromPathW.restype = ctypes.c_void_p
    shell.ILFree.argtypes = [ctypes.c_void_p]
    shell.SHCreateShellItemArrayFromIDLists.argtypes = [wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p)]
    shell.SHCreateShellItemArrayFromIDLists.restype = wintypes.LONG
    shell.DragQueryFileW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    shell.DragQueryFileW.restype = wintypes.UINT
    ole.OleInitialize.argtypes = [ctypes.c_void_p]
    ole.OleInitialize.restype = wintypes.LONG
    ole.ReleaseStgMedium.argtypes = [ctypes.POINTER(STGMEDIUM)]

    def method(interface, index, result, *types):
        table = ctypes.cast(interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *types)(table[index])

    initialized = ole.OleInitialize(None)
    assert initialized >= 0, f'OleInitialize failed: {initialized:#x}'
    pidl = array = data = None
    medium = STGMEDIUM()
    obtained = False
    try:
        # These are the same shell APIs used by drag 2.1.1's Windows file path.
        pidl = shell.ILCreateFromPathW(str(path))
        assert pidl, 'Windows could not create a shell item for the .fst'
        ids = (ctypes.c_void_p * 1)(pidl)
        array = ctypes.c_void_p()
        assert shell.SHCreateShellItemArrayFromIDLists(1, ids, ctypes.byref(array)) >= 0
        bhid = GUID.from_string('b8c0bd9f-ed24-455c-83e6-d5390c4fe8c4')
        iid = GUID.from_string('0000010e-0000-0000-c000-000000000046')
        data = ctypes.c_void_p()
        bind = method(array, 3, wintypes.LONG, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
        assert bind(array, None, ctypes.byref(bhid), ctypes.byref(iid), ctypes.byref(data)) >= 0
        fmt = FORMATETC(15, None, 1, -1, 1)  # CF_HDROP, DVASPECT_CONTENT, TYMED_HGLOBAL
        get_data = method(data, 3, wintypes.LONG, ctypes.POINTER(FORMATETC), ctypes.POINTER(STGMEDIUM))
        assert get_data(data, ctypes.byref(fmt), ctypes.byref(medium)) >= 0
        obtained = True
        assert shell.DragQueryFileW(medium.u.hGlobal, 0xFFFFFFFF, None, 0) == 1
        length = shell.DragQueryFileW(medium.u.hGlobal, 0, None, 0)
        text = ctypes.create_unicode_buffer(length + 1)
        assert shell.DragQueryFileW(medium.u.hGlobal, 0, text, len(text)) == length
        assert Path(text.value) == path
    finally:
        if obtained:
            ole.ReleaseStgMedium(ctypes.byref(medium))
        if data:
            method(data, 2, wintypes.ULONG)(data)
        if array:
            method(array, 2, wintypes.ULONG)(array)
        if pidl:
            shell.ILFree(pidl)
        ole.OleUninitialize()
