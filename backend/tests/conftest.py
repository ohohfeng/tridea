"""Establish isolated test databases and derived stores before application imports bind their engines. Explicit runner paths take precedence. Disable background and network-related lifecycle work for tests, and reject recognizable production database locations. Each test harness may further isolate its subprocess database."""

import os
import tempfile
from pathlib import Path

# Isolation is established before application imports, including the derived store.
# Respect explicit test paths; never use an external store or background network work.
os.environ.setdefault("TRIDEA_REQ_DERIVATION_SYNC", "0")
os.environ.setdefault("TRIDEA_BACKGROUND_TASKS", "0")
os.environ.setdefault("TRIDEA_ISSUE_INDEX_REFRESH", "0")
os.environ.setdefault("TRIDEA_FILE_EXECUTOR", "0")

# 会话级临时目录：pytest 进程退出后由 TemporaryDirectory 清理。
# ⚠️ Windows 上 `TemporaryDirectory` 的最终清理会**撞在 SQLite 仍持有文件句柄**上，
#   抛 `PermissionError: [WinError 32]`（实测：即使用例全绿，退出时也会打一坨栈）。
#   那不是测试失败，是**噪音** —— 会淹没真正的红。故显式 `ignore_cleanup_errors`。
_SESSION_TMP = tempfile.TemporaryDirectory(prefix="tridea-tests-", ignore_cleanup_errors=True)
os.environ.setdefault("TRIDEA_REQ_STORE_DIR", str(Path(_SESSION_TMP.name) / "derived"))
os.environ.setdefault("TRIDEA_ISSUE_INDEX", str(Path(_SESSION_TMP.name) / "issue-index.json"))
os.environ.setdefault("TRIDEA_SCAN_ROOT", str(Path(_SESSION_TMP.name) / "inbox"))
os.environ.setdefault("TRIDEA_ARCHIVE_ROOT", str(Path(_SESSION_TMP.name) / "archive"))
os.environ.setdefault("TRIDEA_PENDING_DELETE_DIR", str(Path(_SESSION_TMP.name) / "pending-delete"))

# 只在**没有显式指定**时才设：允许外部（开发者/CI）用 TRIDEA_DB_PATH 覆盖，便于调试。
if not os.environ.get("TRIDEA_DB_PATH"):
    os.environ["TRIDEA_DB_PATH"] = os.path.join(_SESSION_TMP.name, "conftest-session.db")

# 防误伤：若指向的是已知的真实库路径，**立刻报错**而不是继续跑。
# （宁可红得刺眼，也不要又写一次生产数据 —— 本仓对"看起来绿其实写错地方"零容忍）
_REAL_HINTS = ("AppData", "\\Tridea\\", "/data/tridea.db")
_cur = os.environ.get("TRIDEA_DB_PATH", "")
if any(h in _cur for h in _REAL_HINTS) and "tridea-tests-" not in _cur:
    raise RuntimeError(
        "TRIDEA_DB_PATH 看起来指向真实库，拒绝继续跑测试："
        f"{_cur!r}。测试必须用临时库（这是卡 e3441c9c 的机械守卫）。"
    )
