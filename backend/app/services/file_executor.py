"""处置执行器（P3 内移版，2026-11-05）：在后端进程内消费 work_items。

## 为什么从 host-executor.ps1 搬进来

用户原话：
> 「难道做成tridea软件的内置功能也需要Windows计划任务吗，我不太懂这种编程的事情，我只是提出疑问。」

他质疑得对。多角色裁决推翻了我之前的判断：

* design-c：「这条**推翻我前几轮**的『tridea 永不写盘』：那是 RW=false 限制逼出来的，
  **不是我判出来的架构**。」
* design-b：「所谓『必须宿主做』，本质是**进程必须在宿主**，不是**进程必须独立**。
  原生模式下后端本来就在宿主，os.remove 直接可用。」

所以：执行器 = 后端的一个 asyncio 后台任务。没有计划任务，没有外挂进程。

## 与 Docker 模式的关系

Docker 模式下 X:/Workspace 是 **RW=false**（实测写盘 Errno 30）⇒ 这个执行器会**每次预检失败**，
干净地报 `readonly_mount` 而不去动任何文件。所以同一份代码两种模式都安全：
- 原生：正常执行
- Docker：全部拒绝（等价于「执行器未启用」），不会造成半截操作

## 六道硬闸（原样继承 host-executor.ps1，一条不删）

  1. 链接/junction 一律拒（AGENTS 铁律：递归删除穿透 junction 是历史事故）
  2. 普通文件（S_ISREG）
  3. 现场 sha256 == 库记录（决策与执行可能隔几小时）
  4. 目标目录可写
  5. 目标文件不存在（不覆盖）
  6. delete 必须 human 签字，或带预批准批次授权（政策 A，req 台账 581）+
     两阶段（先落 _pending_delete 保留 7 天）：
     agent delete 的 payload 必须带 approval_batch_id 且成员关系成立 ——
     依据是人工预批准批次（人建批时逐个见过），不是 AI 自主；
     批次关闭/耗尽只拦**新决策**（decide 422），已批准在途的 work_item 照常执行。

## 磁盘动作与队列状态不是一个原子事务

`run_once` 在进程内选 pending item、先做磁盘动作、最后提交 ORM 状态。文件系统与 SQLite
不能组成同一个事务：若文件已移入暂存目录而 SQLite commit 前进程崩溃，WorkItem 仍可能 pending，
目标副本仍在但 location/receipt 未更新。暂存文件名含 work_item id，便于人工与待办对照；
本模块不宣称 lease/自动恢复，也不自动重试或清理这类残留。
"""

from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import json
import logging
import os
import stat
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import PureWindowsPath

from sqlalchemy import select

from app.config import default_data_dir, to_host_path
from app.database import async_session
from app.models.file_scan import FileEntry, FileLocation
from app.models.work import WorkItem
from app.services.file_dispose import (
    ACTION_ARCHIVE,
    ACTION_DELETE,
    ACTION_KEEP,
    ARCHIVE_ROOT,
    archive_target,
)
from app.services.file_staging_windows import DirectoryChain

logger = logging.getLogger("tridea.file_executor")

#: 扫描间隔（秒）。用户 2026-11-05：「可以让他在后台慢慢跑」——
#: 执行器不追求低延迟，5 分钟内的延迟完全可接受（这是人工批量批准的队列，不是实时操作）。
TICK_SECONDS = float(os.environ.get("TRIDEA_FILE_EXECUTOR_TICK", "60"))

#: 单轮最多执行几个（防止一次把所有任务跑完卡住事件循环）
MAX_PER_TICK = int(os.environ.get("TRIDEA_FILE_EXECUTOR_BATCH", "10"))

#: 总开关。默认开（原生模式）；Docker 模式下会自动全部拒绝，不需要额外关。
EXECUTOR_ENABLED = os.environ.get("TRIDEA_FILE_EXECUTOR", "0") == "1"

#: delete 暂存区（两阶段的第一阶段）。配置错误必须 fail-closed，不能搬去其它盘。
_DEFAULT_PENDING_DELETE_DIR = str(default_data_dir() / "pending-delete")
_PENDING_DELETE_ENV = "TRIDEA_PENDING_DELETE_DIR"


def _configured_pending_delete_dir(value: str) -> str:
    if (not isinstance(value, str) or not value or value != value.strip()
            or any(ord(char) < 32 for char in value)):
        raise ValueError(f"{_PENDING_DELETE_ENV} must be a non-blank absolute path")
    windows_value = value.replace("/", "\\")
    absolute = PureWindowsPath(value).is_absolute() if os.name == "nt" else os.path.isabs(value)
    if not absolute or windows_value.startswith(("\\\\?\\", "\\\\.\\")):
        raise ValueError(f"{_PENDING_DELETE_ENV} must be an absolute local or UNC path")
    return os.path.normpath(value)


def _pending_delete_configuration() -> str:
    """Read this exact key in Python so CMD cannot lose empty or Unicode values."""
    if _PENDING_DELETE_ENV in os.environ:
        return os.environ[_PENDING_DELETE_ENV]
    config_file = os.environ.get("TRIDEA_PENDING_DELETE_ENV_FILE")
    if config_file is None:
        return _DEFAULT_PENDING_DELETE_DIR
    if not os.path.isabs(config_file):
        return ""  # Invalid loader input disables delete, not keep/archive or startup.
    try:
        with open(config_file, encoding="utf-8-sig") as stream:
            for line in stream:
                key, separator, value = line.rstrip("\r\n").partition("=")
                if separator and key == _PENDING_DELETE_ENV:
                    return value
    except FileNotFoundError:
        return _DEFAULT_PENDING_DELETE_DIR
    except (OSError, UnicodeError):
        logger.warning("Pending-delete configuration is unreadable; delete will fail closed")
        return ""
    return _DEFAULT_PENDING_DELETE_DIR


PENDING_DELETE_DIR = _pending_delete_configuration()

#: delete 保留天数（第二阶段由人工执行）
DELETE_GRACE_DAYS = 7


class ExecOutcome:
    OK = "ok"
    REJECTED = "rejected"
    FAILED = "failed"


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_reparse_point(path: str) -> bool:
    """链接、junction 和其它 Windows reparse point 都拒绝。"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


def _path_has_reparse_component(path: str, *, include_leaf: bool = True) -> str | None:
    """检查已有路径分量；返回首个 reparse path，未知/断开的路径由调用方拒绝。"""
    absolute = os.path.abspath(path)
    leaf = absolute if include_leaf else os.path.dirname(absolute)
    current = leaf
    while current:
        if _is_reparse_point(current):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return None


def _same_file_identity(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino, left.st_size, left.st_mtime_ns) == (
        right.st_dev, right.st_ino, right.st_size, right.st_mtime_ns,
    )


def _is_cross_device_error(exc: OSError) -> bool:
    """Only EXDEV / ERROR_NOT_SAME_DEVICE (17) permit the copy path."""
    return exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17


def _is_name_collision(exc: OSError) -> bool:
    return exc.errno == errno.EEXIST or getattr(exc, "winerror", None) in (80, 183)


class _WindowsLockedFile:
    """One Windows file handle whose sharing mode denies write/delete while held."""

    FILE_DISPOSITION_INFO = 4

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

    class _StandardInfo(ctypes.Structure):
        _fields_ = [("allocation", ctypes.c_int64), ("size", ctypes.c_int64),
                    ("links", ctypes.c_uint32), ("delete_pending", ctypes.c_ubyte),
                    ("directory", ctypes.c_ubyte)]

    def __init__(self, path: str, *, create_new: bool = False, writable: bool = False,
                 directories: DirectoryChain):
        if os.name != "nt":
            raise OSError(errno.ENOTSUP, "safe file-handle staging is supported on Windows only", path)
        self.path = path
        self.handle = None
        self.directories = directories
        self._api = ctypes.WinDLL("kernel32", use_last_error=True)
        self._api.GetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.POINTER(self._Info)]
        self._api.GetFileInformationByHandle.restype = ctypes.c_int
        self._api.GetFileInformationByHandleEx.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                           ctypes.c_void_p, ctypes.c_uint32]
        self._api.GetFileInformationByHandleEx.restype = ctypes.c_int
        self._api.SetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                           ctypes.c_void_p, ctypes.c_uint32]
        self._api.SetFileInformationByHandle.restype = ctypes.c_int
        self._api.FlushFileBuffers.argtypes = [ctypes.c_void_p]
        self._api.FlushFileBuffers.restype = ctypes.c_int
        self._api.CloseHandle.argtypes = [ctypes.c_void_p]
        self._api.CloseHandle.restype = ctypes.c_int
        self._api.GetCurrentProcess.restype = ctypes.c_void_p
        self._api.DuplicateHandle.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                              ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                                              ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        self._api.DuplicateHandle.restype = ctypes.c_int
        # Exclusive source/target handles also reject existing readers. A marked source
        # therefore has no other read handle delaying deletion after our final close.
        handle = directories.open_file(path, create_new=create_new, writable=writable)
        self.handle = handle
        try:
            self.info = self._get_info()
            if self.info.attributes & 0x400:
                raise OSError(errno.ELOOP, "reparse file is not allowed", path)
            if self.info.attributes & 0x10:
                raise OSError(errno.EISDIR, "directory is not a regular file", path)
            if self.info.links != 1:
                raise OSError(errno.EMLINK, "hard-linked files cannot be staged", path)
        except Exception as exc:
            cleanup = {}
            if create_new:
                # CREATE_NEW succeeded: this exact handle, not a pathname lookup,
                # owns the unverified partial even if its metadata query failed.
                try:
                    self.mark_delete()
                    cleanup["partial_cleanup"] = "marked_for_delete_on_close"
                except OSError as cleanup_error:
                    cleanup["partial_cleanup_error"] = str(cleanup_error)[:240]
            try:
                self.close()
            except OSError as close_error:
                cleanup["initialization_close_error"] = str(close_error)[:240]
            exc.staging_cleanup = cleanup
            raise

    @staticmethod
    def _error(path: str) -> OSError:
        error = ctypes.WinError(ctypes.get_last_error())
        error.filename = path
        return error

    def _get_info(self):
        info = self._Info()
        if not self._api.GetFileInformationByHandle(self.handle, ctypes.byref(info)):
            raise self._error(self.path)
        return info

    def as_file(self, mode: str):
        import msvcrt
        duplicate = ctypes.c_void_p()
        process = self._api.GetCurrentProcess()
        if not self._api.DuplicateHandle(process, self.handle, process,
                                          ctypes.byref(duplicate), 0, False, 2):
            raise self._error(self.path)
        try:
            fd = msvcrt.open_osfhandle(int(duplicate.value), os.O_BINARY | (
                os.O_RDWR if "+" in mode else os.O_RDONLY))
        except Exception:
            self._api.CloseHandle(duplicate)
            raise
        return os.fdopen(fd, mode, buffering=0)

    def flush(self) -> None:
        if not self._api.FlushFileBuffers(self.handle):
            raise self._error(self.path)

    def rename_no_replace(self, destination: str) -> None:
        self.directories.rename_file(self.handle, destination)
        self.path = destination

    def mark_delete(self) -> None:
        payload = ctypes.c_ubyte(1)
        if not self._api.SetFileInformationByHandle(
            self.handle, self.FILE_DISPOSITION_INFO, ctypes.byref(payload), ctypes.sizeof(payload),
        ):
            raise self._error(self.path)

    def cancel_delete(self) -> None:
        payload = ctypes.c_ubyte(0)
        if not self._api.SetFileInformationByHandle(
            self.handle, self.FILE_DISPOSITION_INFO, ctypes.byref(payload), ctypes.sizeof(payload),
        ):
            raise self._error(self.path)

    def confirm_single_link(self) -> bool:
        info = self._StandardInfo()
        if not self._api.GetFileInformationByHandleEx(self.handle, 1, ctypes.byref(info), ctypes.sizeof(info)):
            raise self._error(self.path)
        return info.links == 1 and not info.directory and not info.delete_pending

    def close(self) -> None:
        if self.handle is None:
            return
        if not self._api.CloseHandle(self.handle):
            raise self._error(self.path)
        self.handle = None


def _stage_delete(payload: dict, detail: dict) -> tuple[bool, str, dict]:
    """Stage a regular file without clobbering an existing destination (Windows)."""
    real = detail["real"]
    source = None
    directories = None
    evidence = {"src": real, "source_removed": False}
    try:
        try:
            stage = _configured_pending_delete_dir(PENDING_DELETE_DIR)
        except ValueError as exc:
            evidence["error"] = str(exc)
            return False, "invalid_pending_delete_dir", evidence
        bad = _path_has_reparse_component(stage)
        if bad:
            return False, "target_is_reparse", {**evidence, "path": bad}
        existing = stage
        while not os.path.lexists(existing):
            parent = os.path.dirname(existing)
            if parent == existing:
                raise OSError(errno.ENOENT, "no existing staging ancestor", stage)
            existing = parent
        directories = DirectoryChain([os.path.dirname(real), existing])
        directories.ensure_directory(stage)
        source = _WindowsLockedFile(real, directories=directories)
        directories.verify_file(source.handle, real)
        with source.as_file("rb") as stream:
            before = os.fstat(stream.fileno())
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if not source.confirm_single_link():
            return False, "hardlink_shared", evidence
        expected_sha = payload.get("sha256")
        expected_size = payload.get("size")
        if expected_sha and actual != expected_sha:
            return False, "sha_mismatch", {**evidence, "expected": expected_sha, "actual": actual}
        if expected_size is not None and before.st_size != expected_size:
            return False, "size_mismatch", {**evidence, "expected": expected_size, "actual": before.st_size}
        if (_path_has_reparse_component(real) or before.st_nlink != 1
                or not stat.S_ISREG(before.st_mode)
                or not _same_file_identity(before, os.lstat(real))):
            return False, "source_changed", evidence
        evidence.update(sha256=actual, size=before.st_size)
        name = os.path.basename(real)
        stem, ext = os.path.splitext(name)
        # 每次尝试都绑定本次路径+内容，碰撞由原生 no-replace rename 决定。
        for attempt in range(16):
            work_id = str(detail.get("work_id") or "unknown")
            suffix = f"__{actual[:8]}__{work_id}__{uuid.uuid4().hex[:8]}"
            dest = os.path.join(stage, f"{stem[:80]}{suffix}{ext[:24]}")
            try:
                if _path_has_reparse_component(stage) or _path_has_reparse_component(real):
                    return False, "path_changed", evidence
                directories.verify()
                source.rename_no_replace(dest)
                evidence.update(dst=dest, method="atomic_rename", source_removed=True)
                directories.verify_file(source.handle, dest)
                break
            except OSError as exc:
                if _is_name_collision(exc):
                    continue
                if _is_cross_device_error(exc):
                    if _is_reparse_point(dest):
                        return False, "target_is_reparse", {**evidence, "dst": dest}
                    ok, reason, copied = _copy_delete_stage(source, before, actual, dest, directories)
                    evidence.update(copied)
                    if not ok:
                        return False, reason, evidence
                    source = None  # copy path closed the exact source handle after disposition.
                    break
                raise
        else:
            return False, "target_collision", evidence
        if source is not None:
            source.close()
            source = None
        directories.close()
        directories = None
        now = datetime.now(timezone.utc)
        evidence.update(
            action="delete_staged", grace_days=DELETE_GRACE_DAYS,
            staged_at=now.isoformat(),
            delete_not_before=(now + timedelta(days=DELETE_GRACE_DAYS)).isoformat(),
            note="第一阶段完成；真删需人工在 delete_not_before 之后执行，不使用文件旧 mtime",
        )
        return True, "", evidence
    except OSError as exc:
        evidence["error"] = str(exc)[:240]
        evidence["winerror"] = getattr(exc, "winerror", None)
        return False, "stage_failed", evidence
    finally:
        if source is not None:
            try:
                source.close()
            except OSError as exc:
                evidence["source_close_error"] = str(exc)[:240]
        if directories is not None:
            try:
                directories.close()
            except OSError as exc:
                evidence["directory_close_error"] = str(exc)[:240]


def _copy_delete_stage(source, before, sha256: str, destination: str, directories: DirectoryChain) -> tuple[bool, str, dict]:
    """Copy only after cross-device rename; retain both handles through source close."""
    target = None
    verified = False
    marked = False
    evidence = {"dst": destination, "source_removed": False, "method": "verified_copy"}
    phase = "copy_failed"
    try:
        directories.verify()
        target = _WindowsLockedFile(destination, create_new=True, writable=True, directories=directories)
        directories.verify_file(target.handle, destination)
        with source.as_file("rb") as reader, target.as_file("r+b") as writer:
            reader.seek(0)
            while chunk := reader.read(1024 * 1024):
                remaining = memoryview(chunk)
                while remaining:
                    written = writer.write(remaining)
                    if not written:
                        raise OSError(errno.EIO, "short write made no progress")
                    remaining = remaining[written:]
            writer.flush()
            target.flush()
        # Writer is closed before verification, but the original exclusive HANDLE
        # remains held so no other writer/rename can replace the verified bytes.
        phase = "copy_verify_failed"
        with target.as_file("rb") as verify:
            verify.seek(0)
            size = os.fstat(verify.fileno()).st_size
            copied_sha = hashlib.file_digest(verify, "sha256").hexdigest()
        if size != before.st_size or copied_sha != sha256:
            evidence.update(actual_size=size, actual_sha256=copied_sha)
            return False, phase, evidence
        phase = "source_changed"
        with source.as_file("rb") as verify:
            verify.seek(0)
            after = os.fstat(verify.fileno())
            final_sha = hashlib.file_digest(verify, "sha256").hexdigest()
        if (not _same_file_identity(before, after) or final_sha != sha256
                or not _same_file_identity(after, os.lstat(source.path))
                or after.st_nlink != 1 or not source.confirm_single_link()
                or _path_has_reparse_component(source.path)
                or _path_has_reparse_component(destination)):
            return False, phase, evidence
        directories.verify_file(source.handle, source.path)
        directories.verify_file(target.handle, destination)
        verified = True
        evidence["verified_copy"] = True
        phase = "source_remove_failed"
        source.mark_delete()
        marked = True
        source.close()  # Never close then delete by path; only this HANDLE is marked.
        # A failed/ambiguous close never claims disk space was released.
        phase = "source_removal_unconfirmed"
        try:
            os.lstat(source.path)
        except FileNotFoundError:
            evidence["source_removed"] = True
        else:
            return False, phase, evidence
        phase = "target_close_failed"
        target.close()
        target = None
        return True, "", evidence
    except OSError as exc:
        evidence.update(error=str(exc)[:240], winerror=getattr(exc, "winerror", None),
                        source_delete_marked=marked)
        evidence.update(getattr(exc, "staging_cleanup", {}))
        return False, phase, evidence
    finally:
        if marked and source.handle is not None:
            # If CloseHandle failed we cannot claim removal. Cancel the pending delete
            # where supported before releasing the verified target; never path-unlink.
            try:
                source.cancel_delete()
                evidence["source_delete_cancelled"] = True
            except OSError as exc:
                evidence["source_delete_cancel_error"] = str(exc)[:240]
            try:
                source.close()
            except OSError as exc:
                evidence["source_close_error"] = str(exc)[:240]
        if target is not None:
            # Only the exact handle created by CREATE_NEW can be cleaned. A verified
            # copy is retained on source-remove/close failure for manual recovery.
            if not verified:
                try:
                    target.mark_delete()
                    evidence["partial_cleanup"] = "marked_for_delete_on_close"
                except OSError as exc:
                    evidence["partial_cleanup_error"] = str(exc)[:240]
            try:
                target.close()
            except OSError as exc:
                evidence["target_close_error"] = str(exc)[:240]


def _is_readonly_mount(path: str) -> bool:
    """探测是否落在只读挂载（Docker 模式的 /host-ai）。

    判据：对父目录做 os.access(W_OK) 检查。注意 root 用户在容器里可能
    报告可写但实际写入返回 EROFS，所以真正写之前还要 try/except EROFS。
    """
    parent = os.path.dirname(path) or "."
    while parent and not os.path.isdir(parent):
        nxt = os.path.dirname(parent)
        if nxt == parent:
            break
        parent = nxt
    return not os.access(parent, os.W_OK)


def _precheck(
    item: WorkItem,
    loc: FileLocation,
    entry: FileEntry | None,
    *,
    agent_delete_batch_ok: bool = False,
) -> tuple[bool, str, dict]:
    """执行前六道闸。返回 (ok, reason, detail)。"""
    payload = item.payload or {}
    action = payload.get("action")
    host_path = payload.get("host_path")
    expect_sha = payload.get("sha256")
    target = payload.get("target_path")

    if action not in (ACTION_KEEP, ACTION_ARCHIVE, ACTION_DELETE):
        return False, "invalid_action", {"action": action}

    # 闸 1+2：链接 / 非普通文件
    real = to_host_path(host_path)
    try:
        st = os.lstat(real)
    except OSError as exc:
        # ⚠️ 诊断信息必须够：之前只回 "not_found"，看不出到底是
        #    路径算错、权限不足、还是父目录不存在。原生模式第一次跑就栽在这。
        import app.config as _cfg
        return False, "not_found", {
            "error": f"{type(exc).__name__}: {exc}",
            "real": real,
            "payload_host_path": host_path,
            "prefix": repr(getattr(_cfg.settings, "HOST_PREFIX", "<no attr>")),
            "prefix_env": repr(os.environ.get("TRIDEA_HOST_PREFIX", "<unset>")),
            "cwd": os.getcwd(),
            "parent_exists": os.path.isdir(os.path.dirname(real) or "."),
        }

    if stat.S_ISLNK(st.st_mode):
        return False, "is_symlink", {"real": real}
    # Windows junction 在 Python 里 isjunction 可判（容器内呈现为 symlink 已覆盖）
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None and isjunction(real):
        return False, "is_junction", {"real": real}
    if not stat.S_ISREG(st.st_mode):
        return False, "not_regular_file", {"mode": oct(st.st_mode)}
    if action == ACTION_DELETE:
        if loc.status in ("executed", "disposed", "missing"):
            return False, "terminal_state", {"status": loc.status}
        if os.path.normcase(os.path.abspath(real)) != os.path.normcase(os.path.abspath(to_host_path(loc.host_path))):
            return False, "source_location_mismatch", {"real": real}
        bad = _path_has_reparse_component(real)
        if bad:
            return False, "source_is_reparse", {"path": bad}
        if st.st_nlink != 1:
            return False, "hardlink_shared", {"links": st.st_nlink}
        if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_READONLY", 1):
            return False, "source_readonly", {"real": real}

    # Docker 模式：只读挂载直接拒（不试写，避免半截操作）
    if _is_readonly_mount(real):
        return False, "readonly_mount", {"real": real}

    # 闸 3：sha256
    if expect_sha:
        try:
            actual = _sha256_file(real)
        except OSError as exc:
            return False, "unreadable", {"error": str(exc)[:160]}
        if actual != expect_sha:
            return False, "sha_mismatch", {"expected": expect_sha, "actual": actual}

    # 闸 4+5：归档目标
    if action == ACTION_ARCHIVE:
        if not target:
            return False, "no_target", {}
        target_dir = os.path.dirname(target)
        if os.path.exists(target):
            return False, "target_exists", {"target": target}
        # 目标目录可写（不存在则检查最近的存在祖先）
        probe = target_dir
        while probe and not os.path.isdir(probe):
            nxt = os.path.dirname(probe)
            if nxt == probe:
                break
            probe = nxt
        if probe and not os.access(probe, os.W_OK):
            return False, "target_dir_unwritable", {"dir": probe}

    # 闸 6：delete 必须 human 签字，或有人工预批准批次授权（政策 A · req 台账 581）。
    # agent delete 的放行判据 = payload 带 approval_batch_id 且成员关系成立
    # （run_once 里经 file_dispose.work_item_batch_authorized 查库后传入）。
    # 依据是**人工预批准批次**，不是 AI 自主；无授权的 agent delete 一律拒。
    if action == ACTION_DELETE:
        by = (payload.get("by") or "")
        if by.startswith("agent:"):
            if not agent_delete_batch_ok:
                return False, "delete_requires_human", {
                    "by": by,
                    "message": "agent delete 必须有预批准批次授权（payload.approval_batch_id + 成员关系）",
                }
        elif by == "host-executor":
            return False, "delete_requires_human", {"by": by}

    return True, "", {"real": real, "target": target}


def _execute(action: str, payload: dict, detail: dict) -> tuple[bool, str, dict]:
    """真正动磁盘。返回 (ok, reason, evidence)。"""
    real = detail["real"]
    if action == ACTION_KEEP:
        return True, "", {"action": "keep", "note": "no disk action"}

    if action == ACTION_ARCHIVE:
        target = detail["target"]
        target_dir = os.path.dirname(target)
        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError as exc:
            return False, "mkdir_failed", {"error": str(exc)[:160], "dir": target_dir}
        if os.path.exists(target):
            return False, "target_exists", {"target": target}
        try:
            os.replace(real, target)   # 同盘 -> 原子 rename
        except OSError:
            # 跨盘 -> 复制 + 校验 + 删源
            try:
                import shutil
                shutil.copy2(real, target)
                if payload.get("sha256") and _sha256_file(target) != payload["sha256"]:
                    os.remove(target)
                    return False, "copy_verify_failed", {"target": target}
                os.remove(real)
            except OSError as exc2:
                return False, "move_failed", {"error": str(exc2)[:160]}
        return True, "", {"action": "archive", "src": real, "dst": target}

    if action == ACTION_DELETE:
        return _stage_delete(payload, detail)

    return False, "unknown_action", {}


async def run_once() -> dict:
    """跑一轮：领一个待办 -> 预检 -> 执行 -> 写回执。返回统计。"""
    stats = {"picked": 0, "ok": 0, "rejected": 0, "failed": 0, "reasons": []}

    async with async_session() as s:
        items = (await s.execute(
            select(WorkItem)
            .where(WorkItem.status == "pending")
            .where(WorkItem.work_type.like("file_%"))
            .order_by(WorkItem.created_at)
            .limit(MAX_PER_TICK)
        )).scalars().all()

        for item in items:
            stats["picked"] += 1
            loc = (await s.execute(
                select(FileLocation).where(FileLocation.id == item.target_id)
            )).scalar_one_or_none()
            if loc is None:
                item.status = "failed"
                item.result = "location_missing"
                stats["failed"] += 1
                continue
            entry = (await s.execute(
                select(FileEntry).where(FileEntry.id == loc.file_entry_id)
            )).scalar_one_or_none()

            # 闸 6 的批次授权（政策 A）：agent delete 须 payload 带批次引用且成员关系成立。
            # 查库一次，结果传给 _precheck（闸本体保持纯函数、可单测）。
            _by = (item.payload or {}).get("by") or ""
            agent_batch_ok = False
            payload = item.payload or {}
            needs_batch = (payload.get("action") == ACTION_DELETE or loc.decision == ACTION_DELETE) and (
                (loc.decided_by or "").startswith("agent:") or "external_review" in payload
                or _by.startswith("agent:"))
            if needs_batch:
                from app.services import file_dispose as _dispose
                agent_batch_ok = await _dispose.work_item_batch_authorized(s, item)

            protected_batch = ((loc.decided_by or "").startswith("agent:")
                               or "external_review" in payload)
            if needs_batch and protected_batch and not agent_batch_ok:
                ok, reason, detail = False, "invalid_batch_authorization", {}
            else:
                ok, reason, detail = _precheck(item, loc, entry, agent_delete_batch_ok=agent_batch_ok)
            if not ok:
                item.status = "failed"
                # ⚠️ 必须把 detail 一起写进去：只写 reason 的话，
                #    「not_found」这种笼统结论无法定位（是路径算错？权限？）
                import json as _json2
                item.result = _json2.dumps({"reason": reason, "detail": detail}, ensure_ascii=False)
                item.attempts = (item.attempts or 0) + 1
                stats["rejected"] += 1
                stats["reasons"].append(reason)
                logger.info("executor rejected %s: %s %s", item.id, reason, detail)
                continue

            if item.payload.get("action") == ACTION_DELETE and loc.hardlink_group:
                from sqlalchemy import func
                siblings = (await s.execute(
                    select(func.count()).select_from(FileLocation).where(
                        FileLocation.hardlink_group == loc.hardlink_group,
                        FileLocation.id != loc.id,
                        FileLocation.status.notin_(("disposed",)),
                    )
                )).scalar_one()
                if siblings:
                    item.status = "failed"
                    item.result = json.dumps({
                        "reason": "hardlink_group_shared",
                        "detail": {"hardlink_group": loc.hardlink_group, "siblings": siblings},
                    }, ensure_ascii=False)
                    item.attempts = (item.attempts or 0) + 1
                    stats["failed"] += 1
                    stats["reasons"].append("hardlink_group_shared")
                    continue

            detail["work_id"] = item.id

            done, reason2, evidence = _execute(item.payload["action"], item.payload, detail)
            if not done:
                item.status = "failed"
                import json as _json_failure
                item.result = _json_failure.dumps({"reason": reason2, "detail": evidence}, ensure_ascii=False)
                item.attempts = (item.attempts or 0) + 1
                stats["failed"] += 1
                stats["reasons"].append(reason2)
                logger.warning("executor failed %s: %s %s", item.id, reason2, evidence)
                continue

            import json as _json
            item.status = "done"
            item.result = _json.dumps(evidence, ensure_ascii=False)
            loc.status = "executed"
            loc.executed_at = datetime.utcnow()
            if evidence.get("action") == "delete_staged":
                loc.archived_to = evidence["dst"]
            stats["ok"] += 1
            logger.info("executor done %s: %s", item.id, evidence)

        await s.commit()

    return stats


async def executor_loop() -> None:
    """常驻循环。**无任务时立刻睡，不空转。**"""
    if not EXECUTOR_ENABLED:
        logger.info("file executor disabled (TRIDEA_FILE_EXECUTOR=0)")
        return
    logger.info("file executor started (tick=%.0fs, batch=%d)", TICK_SECONDS, MAX_PER_TICK)
    while True:
        try:
            stats = await run_once()
            if stats["picked"]:
                logger.info("executor tick: %s", stats)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("executor tick failed", exc_info=True)
        await asyncio.sleep(TICK_SECONDS)
