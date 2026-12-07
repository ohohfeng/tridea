"""显式文件的只读元数据索引：不扫描目录、不改旧决策、不创建任何授权。"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import ntpath
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.file_scan import FileEntry, FileLocation
from app.schemas.insight import is_valid_actor
from app.services.file_executor import _WindowsLockedFile
from app.services.file_scan import classify
from app.services.file_staging_windows import DirectoryChain

MAX_PATHS = 200


def canonical_path(value: str) -> str:
    """只做词法规范化；不 resolve/stat，不接受 Win32 设备名或路径别名歧义。"""
    if (not isinstance(value, str) or not value or value != value.strip()
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise HTTPException(422, detail={"error": "invalid_path"})
    path = value.replace("\\", "/")
    if path.startswith(("//?/", "//./", "/??/")) or not ntpath.isabs(path):
        raise HTTPException(422, detail={"error": "invalid_path"})
    drive, tail = ntpath.splitdrive(path)
    local = bool(re.fullmatch(r"[A-Za-z]:", drive))
    unc = drive.startswith("//") and len(drive[2:].split("/")) == 2
    if not (local or unc) or not tail.startswith("/") or tail.endswith("/"):
        raise HTTPException(422, detail={"error": "invalid_path"})
    for part in (drive[2:].split("/") if unc else []) + tail.split("/"):
        if not part or part in (".", ".."):
            continue
        if (any(c in part for c in '<>:"|?*') or part.endswith((" ", "."))
                or re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])",
                                part.split(".")[0].rstrip(" ."))):
            raise HTTPException(422, detail={"error": "invalid_path"})
    result = ntpath.normpath(path).replace("\\", "/")
    if not ntpath.basename(result) or result.endswith("/"):
        raise HTTPException(422, detail={"error": "invalid_path"})
    return result


def validated_paths(values) -> list[str]:
    if not isinstance(values, list) or not values:
        raise HTTPException(422, detail={"error": "paths_required"})
    if len(values) > MAX_PATHS:
        raise HTTPException(422, detail={"error": "too_many_paths", "max": MAX_PATHS})
    paths = [canonical_path(value) for value in values]
    if len({path_key(path) for path in paths}) != len(paths):
        raise HTTPException(422, detail={"error": "duplicate_paths"})
    return paths


def validate_body(body: dict) -> list[str]:
    if not isinstance(body, dict) or set(body) != {"paths", "by"}:
        raise HTTPException(422, detail={"error": "invalid_body"})
    actor = body["by"]
    if (not isinstance(actor, str) or not actor.startswith("agent:")
            or actor != actor.strip() or not is_valid_actor(actor)):
        raise HTTPException(422, detail={"error": "explicit_agent_required"})
    return validated_paths(body["paths"])


def path_key(path: str) -> str:
    """SQL 列值与请求使用同一 Unicode lower；SQLite 原生 lower 只覆盖 ASCII。"""
    return path.replace("\\", "/").lower()


async def prepare_path_lookup(db: AsyncSession) -> None:
    """只在当前 checkout 的连接注册纯函数；不建全局 listener、不写业务行/schema。"""
    connection = await db.connection()
    raw = await connection.get_raw_connection()
    await raw.driver_connection.create_function("tridea_exact_path_key", 1, path_key, deterministic=True)


def path_clause(column, paths: list[str]):
    """只比较完整路径的 slash/case 规范形式，不使用 LIKE 或前缀匹配。"""
    return func.tridea_exact_path_key(column).in_([path_key(path) for path in paths])


@dataclass(frozen=True)
class _Snapshot:
    path: str
    sha256: str
    st: os.stat_result


def _identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink)


def _read_one(path: str) -> _Snapshot:
    # 每个文件独立持有整条父链及 exclusive handle；全部 IO/哈希/close 在同一线程。
    # 不用关闭后的 path stat 冒充 held identity，也不做 mark_delete/rename。
    with DirectoryChain([ntpath.dirname(path)]) as directories:
        source = _WindowsLockedFile(path, directories=directories)
        try:
            directories.verify_file(source.handle, path)
            with source.as_file("rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise OSError(errno.EINVAL, "only single-link regular files are allowed")
                sha = hashlib.file_digest(stream, "sha256").hexdigest()
                after = os.fstat(stream.fileno())
            if _identity(before) != _identity(after) or not source.confirm_single_link():
                raise OSError(errno.ESTALE, "source metadata changed during read")
            directories.verify_file(source.handle, path)
            return _Snapshot(path, sha, after)
        finally:
            source.close()


def _collect(paths: list[str]) -> list[_Snapshot]:
    snapshots = []
    for index, path in enumerate(paths):
        try:
            snapshots.append(_read_one(path))
        except OSError as exc:
            # 不回显 OS 错误串/原路径；隐藏路径在调用此函数之前已整批拒绝。
            raise HTTPException(409, detail={"error": "source_unavailable_or_changed", "index": index}) from exc
    return snapshots


async def index_paths(db: AsyncSession, paths: list[str]) -> list[tuple[FileLocation, FileEntry]]:
    """先完成所有只读采集且关闭 handles，再短事务核对/插入；单失败整请求回滚。"""
    snapshots = await asyncio.to_thread(_collect, paths)
    try:
        # SQLite 无 canonical path 唯一键；先取得写锁，再查现有行避免本入口并发造重复。
        await db.execute(text("BEGIN IMMEDIATE"))
        await prepare_path_lookup(db)
        existing = (await db.execute(
            select(FileLocation).where(path_clause(FileLocation.host_path, paths))
        )).scalars().all()
        by_path = {}
        for loc in existing:
            key = path_key(loc.host_path)
            if key in by_path:
                raise HTTPException(409, detail={"error": "ambiguous_existing_path"})
            by_path[key] = loc
        entries = {entry.id: entry for entry in (await db.execute(
            select(FileEntry).where(FileEntry.id.in_([loc.file_entry_id for loc in existing]))
        )).scalars()}
        # 所有旧路径先核对，不能先刷新 entry 而让旧批准悄悄指向新内容。
        for snap in snapshots:
            loc = by_path.get(path_key(snap.path))
            if loc is not None:
                entry = entries.get(loc.file_entry_id)
                if entry is None or entry.sha256 != snap.sha256 or entry.size != snap.st.st_size:
                    raise HTTPException(409, detail={"error": "existing_content_conflict"})
        by_sha = {entry.sha256: entry for entry in (await db.execute(
            select(FileEntry).where(FileEntry.sha256.in_([snap.sha256 for snap in snapshots]))
        )).scalars()}
        for snap in snapshots:
            entry = by_sha.get(snap.sha256)
            if entry is not None and entry.size != snap.st.st_size:
                raise HTTPException(409, detail={"error": "existing_content_conflict"})
        now = datetime.utcnow()
        rows = []
        for snap in snapshots:
            loc = by_path.get(path_key(snap.path))
            if loc is not None:
                rows.append((loc, entries[loc.file_entry_id]))
                continue  # ID、状态、决策、root、时间与批次成员完全不动。
            entry = by_sha.get(snap.sha256)
            if entry is None:
                ext = ntpath.splitext(snap.path)[1].lower()
                entry = FileEntry(sha256=snap.sha256, size=snap.st.st_size, ext=ext,
                                  category=classify(ext, snap.path), content_text=None,
                                  content_bytes=0, is_text=None, truncated=False)
                db.add(entry)
                await db.flush()
                by_sha[snap.sha256] = entry
            loc = FileLocation(file_entry_id=entry.id, host_path=snap.path, rel_path=snap.path,
                               root_id=None, origin_kind="unknown", matched_rule_id=None,
                               size=snap.st.st_size, mtime=snap.st.st_mtime, ctime=snap.st.st_ctime,
                               st_dev=str(snap.st.st_dev), st_ino=str(snap.st.st_ino),
                               hardlink_group=f"{snap.st.st_dev}:{snap.st.st_ino}",
                               first_seen=now, last_seen=now, status="indexed")
            db.add(loc)
            rows.append((loc, entry))
        await db.flush()
        await db.commit()
        return rows
    except BaseException:
        await db.rollback()
        raise
