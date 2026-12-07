"""Windows directory identity pins for the file executor's stage operation."""

from __future__ import annotations

import ctypes
import errno
import ntpath
import os
from dataclasses import dataclass


def _canonical(path: str) -> str:
    value = path.replace("/", "\\")
    if value.startswith("\\\\?\\UNC\\"):
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    normalized = ntpath.normcase(ntpath.normpath(value))
    drive, tail = ntpath.splitdrive(normalized)
    if (drive.startswith("\\\\")
            and not drive.startswith(("\\\\.\\", "\\\\?\\"))
            and tail in ("", "\\")):
        return drive
    return normalized


def _native_path(path: str) -> str:
    value = ntpath.abspath(path)
    return "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value


@dataclass
class _PinnedDirectory:
    expected_path: str
    handle: int
    volume: int
    file_id: int


class DirectoryChain:
    """Pin directory identities and resolve every child relative to those handles.

    Read/write sharing permits the filesystem's rename-target open; DELETE sharing
    is withheld to prevent ancestor replacement. Handle-relative child operations
    cannot be redirected by a parent-path lookup. Reparse attributes, final names
    and identities are checked before source disposition. Unsupported APIs fail.
    """

    FILE_READ_ATTRIBUTES = 0x80
    FILE_LIST_DIRECTORY = 0x1
    FILE_SHARE_READ = 0x1
    FILE_SHARE_WRITE = 0x2
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_ATTRIBUTE_DIRECTORY = 0x10
    FILE_ATTRIBUTE_REPARSE_POINT = 0x400

    class _Info(ctypes.Structure):
        _fields_ = [
            ("attributes", ctypes.c_uint32), ("creation_low", ctypes.c_uint32),
            ("creation_high", ctypes.c_uint32), ("access_low", ctypes.c_uint32),
            ("access_high", ctypes.c_uint32), ("write_low", ctypes.c_uint32),
            ("write_high", ctypes.c_uint32), ("volume", ctypes.c_uint32),
            ("size_high", ctypes.c_uint32), ("size_low", ctypes.c_uint32),
            ("links", ctypes.c_uint32), ("index_high", ctypes.c_uint32),
            ("index_low", ctypes.c_uint32),
        ]

    class _IoStatus(ctypes.Structure):
        _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]

    class _UnicodeString(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint16), ("maximum", ctypes.c_uint16),
                    ("buffer", ctypes.c_void_p)]

    class _ObjectAttributes(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("root", ctypes.c_void_p),
                    ("name", ctypes.c_void_p), ("attributes", ctypes.c_uint32),
                    ("security", ctypes.c_void_p), ("quality", ctypes.c_void_p)]

    def __init__(self, paths: list[str]):
        if os.name != "nt":
            raise OSError(errno.ENOTSUP, "directory identity pins are Windows-only")
        self._api = ctypes.WinDLL("kernel32", use_last_error=True)
        self._api.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                          ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                          ctypes.c_void_p]
        self._api.CreateFileW.restype = ctypes.c_void_p
        self._api.GetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.POINTER(self._Info)]
        self._api.GetFileInformationByHandle.restype = ctypes.c_int
        self._api.GetFinalPathNameByHandleW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                                        ctypes.c_uint32, ctypes.c_uint32]
        self._api.GetFinalPathNameByHandleW.restype = ctypes.c_uint32
        self._api.CloseHandle.argtypes = [ctypes.c_void_p]
        self._api.CloseHandle.restype = ctypes.c_int
        self._nt = ctypes.WinDLL("ntdll")
        self._nt.NtCreateFile.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32,
            ctypes.POINTER(self._ObjectAttributes), ctypes.POINTER(self._IoStatus),
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32]
        self._nt.NtCreateFile.restype = ctypes.c_int32
        self._nt.NtSetInformationFile.argtypes = [ctypes.c_void_p, ctypes.POINTER(self._IoStatus),
                                                  ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int]
        self._nt.NtSetInformationFile.restype = ctypes.c_int32
        self._nt.RtlNtStatusToDosError.argtypes = [ctypes.c_int32]
        self._nt.RtlNtStatusToDosError.restype = ctypes.c_uint32
        self._handles: list[_PinnedDirectory] = []
        try:
            wanted: dict[str, str] = {}
            for path in paths:
                for ancestor in self._directory_chain(path):
                    wanted.setdefault(_canonical(ancestor), ancestor)
            for key, ancestor in wanted.items():
                self._open(ancestor, key)
            self.verify()
        except Exception as exc:
            try:
                self.close()
            except OSError as close_error:
                exc.add_note(f"Directory initialization cleanup: {close_error}")
            raise

    @staticmethod
    def _directory_chain(path: str) -> list[str]:
        absolute = ntpath.abspath(path)
        drive, tail = ntpath.splitdrive(absolute)
        if not drive:
            raise OSError(errno.EINVAL, "cannot bind a relative Windows directory", path)
        if drive.startswith("\\\\"):
            root = drive.rstrip("\\")
        else:
            root = drive + "\\"
        parts = [part for part in tail.split("\\") if part]
        current = root
        result = [current]
        for part in parts:
            current = ntpath.join(current, part)
            result.append(current)
        return result

    def _error(self, path: str) -> OSError:
        error = ctypes.WinError(ctypes.get_last_error())
        error.filename = path
        return error

    def _relative_open(self, path: str, access: int, disposition: int, *, directory: bool) -> int:
        parent = self._pinned(ntpath.dirname(path))
        leaf = ntpath.basename(path)
        raw = leaf.encode("utf-16-le")
        if not leaf or len(raw) > 65532 or leaf in (".", "..") or ":" in leaf:
            raise OSError(errno.EINVAL, "invalid handle-relative leaf", path)
        text = ctypes.create_unicode_buffer(leaf)
        name = self._UnicodeString(len(raw), len(raw) + 2, ctypes.cast(text, ctypes.c_void_p))
        attrs = self._ObjectAttributes(ctypes.sizeof(self._ObjectAttributes), parent.handle,
            ctypes.cast(ctypes.pointer(name), ctypes.c_void_p), 0x40 | 0x1000, None, None)
        result, status = ctypes.c_void_p(), self._IoStatus()
        code = self._nt.NtCreateFile(ctypes.byref(result), access | 0x00100000,
            ctypes.byref(attrs), ctypes.byref(status), None, self.FILE_ATTRIBUTE_NORMAL,
            self.FILE_SHARE_READ | self.FILE_SHARE_WRITE if directory else 0,
            disposition, 0x00200000 | 0x20 | (1 if directory else 0x40), None, 0)
        if code < 0:
            error = ctypes.WinError(self._nt.RtlNtStatusToDosError(code))
            error.filename = path
            raise error
        return result.value

    def _open(self, path: str, key: str, *, create: bool = False) -> None:
        if ntpath.dirname(path).rstrip("\\") == path.rstrip("\\"):
            handle = self._api.CreateFileW(
                _native_path(path), self.FILE_READ_ATTRIBUTES | self.FILE_LIST_DIRECTORY,
                self.FILE_SHARE_READ | self.FILE_SHARE_WRITE, None, self.OPEN_EXISTING,
                self.FILE_ATTRIBUTE_NORMAL | self.FILE_FLAG_BACKUP_SEMANTICS | self.FILE_FLAG_OPEN_REPARSE_POINT,
                None)
            if handle == ctypes.c_void_p(-1).value:
                raise self._error(path)
        else:
            handle = self._relative_open(path, self.FILE_READ_ATTRIBUTES | self.FILE_LIST_DIRECTORY,
                                         3 if create else 1, directory=True)
        try:
            info = self._Info()
            if not self._api.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise self._error(path)
            if not info.attributes & self.FILE_ATTRIBUTE_DIRECTORY:
                raise OSError(errno.ENOTDIR, "path component is not a directory", path)
            if info.attributes & self.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError(errno.ELOOP, "directory reparse points are not allowed", path)
            buf = ctypes.create_unicode_buffer(32768)
            count = self._api.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
            if not count or count >= len(buf):
                raise self._error(path)
            final = buf.value
            if _canonical(final) != key:
                raise OSError(errno.ESTALE, "directory handle does not resolve to requested path", path)
            self._handles.append(_PinnedDirectory(
                expected_path=path, handle=handle, volume=info.volume,
                file_id=(info.index_high << 32) | info.index_low,
            ))
        except Exception:
            self._api.CloseHandle(handle)
            raise

    def ensure_directory(self, path: str) -> None:
        """Create missing components only while the complete existing parent is pinned."""
        for directory in self._directory_chain(path):
            key = _canonical(directory)
            if any(_canonical(item.expected_path) == key for item in self._handles):
                continue
            # The parent must already be owned; never mkdir through an unchecked path.
            self._pinned(ntpath.dirname(directory))
            self.verify()
            try:
                self._open(directory, key)
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (2, 3):
                    raise
                self._open(directory, key, create=True)
        self.verify()

    def open_file(self, path: str, *, create_new: bool, writable: bool) -> int:
        self.verify()
        return self._relative_open(path, 0x80000000 | 0x10000 | (0x40000000 if writable else 0),
                                   2 if create_new else 1, directory=False)

    def rename_file(self, handle: int, destination: str) -> None:
        self.verify()
        parent = self._pinned(ntpath.dirname(destination))
        leaf = ntpath.basename(destination)
        raw = leaf.encode("utf-16-le")
        class RenameInfo(ctypes.Structure):
            _fields_ = [("replace", ctypes.c_ubyte), ("root", ctypes.c_void_p),
                        ("length", ctypes.c_uint32), ("name", ctypes.c_wchar * (len(raw) // 2 + 1))]
        info = RenameInfo()
        info.replace, info.root, info.length, info.name = 0, parent.handle, len(raw), leaf
        status = self._IoStatus()
        code = self._nt.NtSetInformationFile(handle, ctypes.byref(status), ctypes.byref(info),
                                             ctypes.sizeof(info), 10)
        if code < 0:
            error = ctypes.WinError(self._nt.RtlNtStatusToDosError(code))
            error.filename = destination
            raise error

    def _pinned(self, path: str) -> _PinnedDirectory:
        key = _canonical(path)
        for pinned in reversed(self._handles):
            if _canonical(pinned.expected_path) == key:
                return pinned
        raise OSError(errno.ENOENT, "requested directory was not pinned", path)

    def verify_file(self, handle: int, path: str) -> None:
        """Prove the held file's final name and volume belong to the pinned parent."""
        self.verify()
        parent = self._pinned(ntpath.dirname(path))
        info = self._Info()
        if not self._api.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise self._error(path)
        buf = ctypes.create_unicode_buffer(32768)
        count = self._api.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
        if (not count or count >= len(buf) or _canonical(buf.value) != _canonical(path)
                or info.volume != parent.volume or info.links != 1
                or info.attributes & (self.FILE_ATTRIBUTE_DIRECTORY | self.FILE_ATTRIBUTE_REPARSE_POINT)):
            raise OSError(errno.ESTALE, "file handle does not belong to its pinned destination", path)

    def verify(self) -> None:
        for pinned in self._handles:
            info = self._Info()
            if not self._api.GetFileInformationByHandle(pinned.handle, ctypes.byref(info)):
                raise self._error(pinned.expected_path)
            if (info.volume != pinned.volume
                    or ((info.index_high << 32) | info.index_low) != pinned.file_id
                    or info.attributes & self.FILE_ATTRIBUTE_REPARSE_POINT
                    or not info.attributes & self.FILE_ATTRIBUTE_DIRECTORY):
                raise OSError(errno.ESTALE, "pinned directory identity changed", pinned.expected_path)
            buf = ctypes.create_unicode_buffer(32768)
            count = self._api.GetFinalPathNameByHandleW(pinned.handle, buf, len(buf), 0)
            if not count or count >= len(buf) or _canonical(buf.value) != _canonical(pinned.expected_path):
                raise OSError(errno.ESTALE, "pinned directory final path changed", pinned.expected_path)

    def close(self) -> None:
        errors, failed = [], []
        for pinned in reversed(self._handles):
            if not self._api.CloseHandle(pinned.handle):
                errors.append(self._error(pinned.expected_path))
                failed.append(pinned)
        self._handles = list(reversed(failed))
        if errors:
            raise errors[0]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
