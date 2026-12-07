"""无写入健康探针：请求只读快照，完整性检查由 lifespan 的单个线程共享。

/ready 的证据是初始化之后最近一次成功的 sqlite_schema 读取；完整性扫描
尚在运行不会阻塞就绪，已知损坏会阻止就绪。诊断快照过期或文件变化即 unknown。
SQLite VM 的进度回调用单调时钟中断长查询；超时不会丢弃线程并另起一条。
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def integrity_online_enabled() -> bool:
    """在线全库完整性检查开关；默认开启以保持既有契约，大库可显式关闭。

    关闭理由（2026-11-22 实测，非推测）：1.75 GB 库上 `PRAGMA quick_check` 每个周期
    跑满 10s 预算后被中断（diagnostics 报 duration_ms=10328.99、why=interrupted），
    全程持 SHARED 读锁；回滚日志模式下写事务的 COMMIT 需要 EXCLUSIVE ⇒ 每个周期都有
    写请求撞锁（同一日志窗口实测 7 次 503），而检查结果仍是 unknown —— 既无效又伤可用性。
    关闭后 diagnostics 明确报 quick_check=disabled，绝不用「ok」冒充已校验。
    """
    flag = (os.environ.get("TRIDEA_INTEGRITY_CHECK") or "").strip().lower()
    return flag not in ("0", "false", "no", "off", "disabled")


def metadata(path: Path) -> tuple:
    stat = path.stat()
    return (str(path), stat.st_ino, stat.st_dev, stat.st_size, stat.st_mtime_ns)


def base_db_state(path: Path, platform: str) -> dict:
    return {
        "state": "unknown", "why": "尚无完整性快照", "platform": platform,
        "capability": {"linux": "fd-inode-proof", "win32": "no-fd-proof"}.get(platform, "unknown"),
        "path": path.as_posix(), "size_bytes": None, "quick_check": None,
        "checked_at": None, "duration_ms": None, "cache_age_seconds": None,
        "stale": True, "integrity_in_progress": False,
    }


def _is_corruption(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", 0) or 0
    return (code & 0xFF) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def sql_probe(path: Path, stop: threading.Event, *, integrity: bool, timeout: float) -> tuple[str, str, float]:
    """只读真实 SQL；锁等待与 VM 执行共用一个期限，连接始终由原线程收掉。"""
    started = time.monotonic()
    deadline = started + timeout
    connection = None
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=min(0.2, timeout))
        connection.set_progress_handler(lambda: int(stop.is_set() or time.monotonic() >= deadline), 1000)
        connection.execute("PRAGMA query_only=ON")
        remaining_ms = max(1, min(200, int((deadline - time.monotonic()) * 1000)))
        connection.execute(f"PRAGMA busy_timeout={remaining_ms}")
        if stop.is_set() or time.monotonic() >= deadline:
            return "unknown", "SQL 探测已取消或超时", (time.monotonic() - started) * 1000
        if integrity:
            rows = connection.execute("PRAGMA quick_check").fetchmany(3)
            ok = len(rows) == 1 and rows[0][0] == "ok"
            state, detail = ("ok", "ok") if ok else ("degraded", "; ".join(str(r[0])[:120] for r in rows) or "quick_check returned no rows")
        else:
            # SELECT 1 不需要读数据库页；读取 sqlite_schema 并要求实际行才能证明库可读。
            schema_row = connection.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchone()
            if schema_row is None:
                state, detail = "unknown", "数据库没有可读的 schema 记录"
            else:
                state, detail = "ok", "ok"
        if stop.is_set() or time.monotonic() >= deadline:
            state, detail = "unknown", "SQL 探测已取消或超时"
        return state, detail, (time.monotonic() - started) * 1000
    except sqlite3.Error as exc:
        state = "degraded" if _is_corruption(exc) else "unknown"
        return state, f"{type(exc).__name__}: {str(exc)[:120]}", (time.monotonic() - started) * 1000
    finally:
        if connection is not None:
            connection.close()


class HealthProbe:
    READ_TTL_SECONDS = 15.0
    INTEGRITY_TTL_SECONDS = 60.0
    READ_TIMEOUT_SECONDS = 0.2
    INTEGRITY_TIMEOUT_SECONDS = 10.0
    POLL_SECONDS = 2.0
    INTEGRITY_RETRY_SECONDS = 5.0
    WAKE_THROTTLE_SECONDS = 0.5

    def __init__(self, path: Callable[[], Path]):
        self.path = path
        self._integrity_enabled = integrity_online_enabled()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._initialized = False
        self._read: dict = {}
        self._integrity: dict = {}
        self._known_corrupt = False
        self._checking = False
        self._integrity_retry_at = 0.0
        self._last_wake_at: float | None = None

    def start(self) -> bool:
        with self._lock:
            # 停机时未退出的线程仍占有唯一名额，绝不因重入启动叠线程。
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            self._wake.clear()
            self._read = {}
            self._integrity = {}
            self._known_corrupt = False
            self._last_wake_at = None
            self._initialized = True
            self._thread = threading.Thread(target=self._run, name="tridea-health-checker", daemon=True)
            self._thread.start()
            return True

    def stop(self, timeout: float | None = None) -> bool:
        with self._lock:
            self._initialized = False
            self._stop.set()
            self._wake.set()
            thread = self._thread
        if thread is not None:
            thread.join(self.INTEGRITY_TIMEOUT_SECONDS + 1.0 if timeout is None else timeout)
        return thread is None or not thread.is_alive()

    def _run(self) -> None:
        while not self._stop.is_set():
            self.refresh()
            self._wake.wait(self.POLL_SECONDS)
            self._wake.clear()

    def _record(self, state: str, why: str, duration: float, meta: tuple | None) -> dict:
        return {"state": state, "why": why, "duration_ms": duration, "meta": meta,
                "checked_at": utcnow().isoformat(), "monotonic": time.monotonic()}

    def _wake_checker(self) -> None:
        now = time.monotonic()
        with self._lock:
            if self._checking:
                return
            last_wake = self._last_wake_at
            if last_wake is not None and now < last_wake:
                # Monotonic-clock regression: clear stale deadlines instead of starving refresh.
                self._last_wake_at = None
                self._integrity_retry_at = 0.0
                last_wake = None
            if last_wake is not None and now - last_wake < self.WAKE_THROTTLE_SECONDS:
                return
            self._last_wake_at = now
            self._wake.set()

    def refresh(self) -> None:
        """由唯一 checker 顺序调用；测试可在隔离夹具中显式推进一次。"""
        try:
            path = self.path()
            before = metadata(path)
            state, detail, duration = sql_probe(path, self._stop, integrity=False, timeout=self.READ_TIMEOUT_SECONDS)
            after = metadata(path)
            if before[:3] != after[:3]:
                state, detail = "unknown", "SQL 读取期间库文件身份变化"
            with self._lock:
                self._read = self._record(state, detail, duration, after)
                if state == "degraded":
                    self._known_corrupt = True
                cached = dict(self._integrity)
                retry_at = self._integrity_retry_at
            if not self._integrity_enabled:
                # 显式关闭：只保留廉价只读探测，绝不发起全库 quick_check。
                with self._lock:
                    self._integrity = self._record(
                        "disabled",
                        "在线完整性检查已关闭（大库 quick_check 会长时间持读锁并阻塞写提交）",
                        0.0, after)
                return
            if state != "ok" or self._stop.is_set():
                return
            age = time.monotonic() - cached.get("monotonic", float("-inf"))
            if cached.get("meta") == after and 0 <= age <= self.INTEGRITY_TTL_SECONDS:
                return
            if time.monotonic() < retry_at:
                return
            if cached.get("state") == "unknown" and 0 <= age < self.INTEGRITY_RETRY_SECONDS:
                return
            with self._lock:
                self._checking = True
            try:
                state, detail, duration = sql_probe(path, self._stop, integrity=True, timeout=self.INTEGRITY_TIMEOUT_SECONDS)
                final = metadata(path)
                if final != after:
                    state, detail = "unknown", "完整性检查期间库文件元数据变化"
                with self._lock:
                    self._integrity = self._record(state, detail, duration, final)
                    self._integrity_retry_at = time.monotonic() + self.INTEGRITY_RETRY_SECONDS
                    if state == "degraded":
                        self._known_corrupt = True
                    elif state == "ok":
                        self._known_corrupt = False
            finally:
                with self._lock:
                    self._checking = False
        except Exception as exc:  # 文件消失/不可读：清除就绪，下一轮仍可恢复。
            with self._lock:
                self._read = self._record("unknown", f"{type(exc).__name__}: {str(exc)[:120]}", 0.0, None)

    def _snapshot(self, path: Path) -> tuple[dict, dict, bool, bool, tuple | None]:
        with self._lock:
            read, integrity = dict(self._read), dict(self._integrity)
            initialized, corrupt = self._initialized, self._known_corrupt
        try:
            current = metadata(path)
        except OSError:
            current = None
        return read, integrity, initialized, corrupt, current

    def diagnostics(self, path: Path, platform: str, linux_state: dict | None = None) -> dict:
        result = dict(linux_state) if linux_state is not None else base_db_state(path, platform)
        read, cached, _, _, current = self._snapshot(path)
        with self._lock:
            result["integrity_in_progress"] = self._checking
        age = time.monotonic() - cached["monotonic"] if cached else None
        fresh = bool(cached and current == cached["meta"] and age is not None and 0 <= age <= self.INTEGRITY_TTL_SECONDS)
        if self._integrity_enabled:
            result.update(
                checked_at=cached.get("checked_at"), duration_ms=cached.get("duration_ms"),
                cache_age_seconds=age, stale=not fresh,
                quick_check={"ok": "ok", "degraded": "failed", "unknown": "unknown"}.get(cached.get("state")),
            )
        else:
            read_age = time.monotonic() - read["monotonic"] if read else None
            fresh = bool(read and current == read.get("meta") and read_age is not None
                         and 0 <= read_age <= self.READ_TTL_SECONDS)
            result.update(
                checked_at=read.get("checked_at"), duration_ms=read.get("duration_ms"),
                cache_age_seconds=read_age, stale=not fresh,
                quick_check="disabled", integrity_check="disabled",
            )
        if current is None:
            result.update(state="unknown", why="库文件不存在或不可读")
        elif current[3] == 0:
            result.update(state="truncated", why="库文件是 0 字节（被原地截断）—— 写入必然失败", size_bytes=0)
        elif linux_state is not None and linux_state["state"] != "ok":
            return result
        else:
            result["size_bytes"] = current[3]
            if read.get("state") == "degraded" and read.get("meta", ())[:3] == current[:3]:
                result.update(state="degraded", why=read["why"])
            elif not fresh:
                result.update(state="unknown", why=(
                    "在线完整性检查已关闭，且近期没有针对当前库身份的只读读取"
                    if not self._integrity_enabled
                    else "完整性快照缺失、过期或库文件元数据已变化"))
                self._wake_checker()
            elif not self._integrity_enabled:
                result.update(state="ok", why="在线完整性检查已关闭；就绪依据近期只读 SQL 成功（未做全库校验）")
            else:
                state = cached["state"]
                why = cached["why"] if state != "ok" else (
                    "win32 无法做 fd/inode 比对；替换检测依赖元数据变化 + quick_check" if platform == "win32" else "ok")
                result.update(state=state, why=why)
        return result

    def readiness(self, path: Path, platform: str, linux_state: dict | None = None) -> dict:
        read, _, initialized, corrupt, current = self._snapshot(path)
        result = base_db_state(path, platform)
        age = time.monotonic() - read["monotonic"] if read else None
        result.update(checked_at=read.get("checked_at"), cache_age_seconds=age)
        if not initialized:
            result["why"] = "数据库尚未初始化或服务正在关闭"
        elif current is None:
            result["why"] = "库文件不存在或不可读"
        elif current[3] == 0:
            result.update(state="truncated", why="库文件已被截断", size_bytes=0)
        elif linux_state is not None and linux_state["state"] != "ok":
            result.update(state=linux_state["state"], why=linux_state["why"])
        elif corrupt:
            result.update(state="degraded", why="已知数据库损坏，等待成功的完整性检查")
        elif not read or read.get("meta", ())[:3] != current[:3] or age is None or not 0 <= age <= self.READ_TTL_SECONDS:
            result["why"] = "没有针对当前库身份的近期成功 SQL 读取"
            self._wake_checker()
        elif read["state"] != "ok":
            result.update(state=read["state"], why=read["why"])
        else:
            result.update(state="ok", why="初始化后近期只读 SQL 成功", stale=False, size_bytes=current[3])
        return result
