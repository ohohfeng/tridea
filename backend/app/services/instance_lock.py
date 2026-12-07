"""单实例锁：防止两个后端进程同时跑 scheduler / job worker / file executor。

## 为什么需要（2026-11-16 实证，卡 25984fb2 / 636dca28）

`.venv-p1\\Scripts\\python.exe` 是 **uv shim**，启动后会 fork uv 缓存的 cpython
作为**子进程**干活。于是：

    run-native.bat → shim(父) → cpython(子，真正持端口、真正干活)

`taskkill` 只杀父 ⇒ 子进程继续活着占 8010。下一轮启动时新实例 bind 失败
**但不退出**——它的 lifespan 已经执行，`scheduler_loop` / `job_worker_loop` /
`executor_loop` 三个后台循环全都在跑。结果：

    **两个实例同时抢 SQLite 的单写锁** ⇒ `database is locked` 每分钟 7-10 次
    ⇒ health degraded、/api/tasks/stats 等端点 500。

扫描不是元凶，它只是把既有的锁冲突放大到可见。

## 机制

对 `<数据目录>/.tridea-backend.lock` 加 **OS 级排他锁**：
- Windows: `msvcrt.locking(fd, LK_NBLCK, 1)`
- POSIX:   `fcntl.flock(fd, LOCK_EX | LOCK_NB)`

**进程退出（含崩溃、被 kill）时 OS 自动释放** —— 所以不需要手工清理 stale lock，
也不会出现「锁文件存在但没人持有」的假占用。锁文件本身可以永久存在，
判据是**能不能拿到锁**，不是文件在不在。

拿不到锁的进程：
- **不跑**三个后台循环（scheduler / job worker / executor）—— 这是关键，
  锁竞争只发生在写路径；
- **仍然服务 HTTP**（含读与写请求）—— 降级而不是罢工，前端和 CLI 不会突然全挂。

## 与「端口预检」的分工

`run-native.bat` 已加端口预检（8010 被占就 exit 1），挡住「通过 bat 重复启动」这条
主路径。本锁是**第二道防线**，挡的是「有人绕过 bat 直接 `python -m uvicorn`」——
那种情况下 uvicorn 会因端口占用而启动失败，但如果换了端口就绕过去了，
本锁不依赖端口，只依赖数据目录。
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import IO

logger = logging.getLogger("tridea.instance_lock")

#: 锁文件名（放在数据目录，与 tridea.db 同级 —— 同库必同锁域）
LOCK_FILENAME = ".tridea-backend.lock"

#: 模块级持有者：必须保持引用，否则文件句柄被 GC 关闭 ⇒ 锁提前释放。
_held_lock: IO[bytes] | None = None


def lock_path(data_dir: Path | str | None = None) -> Path:
    """锁文件路径。默认与数据库同目录（锁域 == 库域）。

    DB 路径的真源是 `app.database.DB_PATH`（它自己解析 TRIDEA_DB_PATH 或默认数据目录），
    这里**复用**它而不是另写一套解析 —— 否则测试里换了 DB 路径、锁却还锁在旧目录。
    """
    if data_dir is None:
        from app.database import DB_PATH  # 懒导入：避免模块循环（database 不 import 本模块）

        data_dir = DB_PATH.parent
    p = Path(data_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p / LOCK_FILENAME


def _try_lock(fh: IO[bytes]) -> bool:
    """尝试对已打开的句柄加非阻塞排他锁。成功 True，被别人持有 False。"""
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (OSError, IOError):
        return False


def acquire_instance_lock(data_dir: Path | str | None = None) -> IO[bytes] | None:
    """尝试成为唯一实例。

    Returns
    -------
    IO[bytes] | None
        拿到锁 ⇒ 返回**必须一直持有**的文件句柄（丢了锁就没了）；
        已被别的实例持有 ⇒ 返回 None（调用方应跳过后台循环）。
    """
    global _held_lock

    # 已持有 ⇒ 直接复用（**不是**再加一次锁）。
    # ⚠️ Windows 的 msvcrt.locking 对同一进程重复锁同一区域会 **PermissionError**，
    # 而 POSIX flock 可重入 —— 语义不一致。统一成「幂等」对调用方最安全：
    # 重复 acquire 视为「我就是持有者」，返回同一句柄。
    if _held_lock is not None:
        return _held_lock

    path = lock_path(data_dir)
    try:
        # a+b：不存在则建；已存在则打开（不截断 —— 里面写着上一个持有者的 pid）
        fh = open(path, "a+b")
    except OSError as exc:
        # 连锁文件都开不了（权限/磁盘）：**不敢**假装自己是唯一实例
        logger.error(
            "instance lock file unopenable (%s): %s —— 保守起见不启动后台循环",
            path, exc,
        )
        return None

    if not _try_lock(fh):
        fh.close()
        return None

    # 拿到锁：写入自己的 pid，方便人肉排查「谁占着」
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n".encode("ascii"))
        fh.flush()
    except OSError:
        pass  # 写 pid 只是辅助信息，失败不影响锁本身

    _held_lock = fh
    logger.info("instance lock acquired: %s (pid=%s)", path, os.getpid())
    return fh


def release_instance_lock() -> None:
    """释放锁（进程退出时 OS 也会自动释放；这是显式版本，便于测试与优雅停机）。"""
    global _held_lock
    fh = _held_lock
    if fh is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except (OSError, IOError):
        pass
    finally:
        try:
            fh.close()
        except OSError:
            pass
        _held_lock = None
