"""分批提交的「时间上限」判据（2026-11-22 生产实测的补丁）。

事故形态：只按条数分批（默认 500）时，本轮若只有少量变更（实测 16 个），写事务会
从第一个变更一直开到整轮走完（约 90 秒），其他写者 p95 8 秒、4 次 503。
所以加一条时间判据：距上次提交超过 N 秒就提交、让出 SQLite 写锁。

本文件钉两条：
1) `commit_due` 纯函数的三种情形（没变更 / 条数满 / 时间到）；
2) 真扫描里把条数阈值调得极大、时间阈值调得极小 ⇒ 仍然发生中途提交；
   反之时间阈值调得极大 ⇒ 不发生（证明时间判据真的在起作用，不是恒真）。
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.services.file_scan import commit_due  # noqa: E402


def test_commit_due_requires_pending():
    assert commit_due(0, 500, 100.0, 100.0, 2.0) is False
    assert commit_due(0, 0, 100.0, 999.0, 0.0) is False


def test_commit_due_by_count():
    assert commit_due(500, 500, 100.0, 100.1, 3600.0) is True
    assert commit_due(499, 500, 100.0, 100.1, 3600.0) is False


def test_commit_due_by_interval():
    assert commit_due(1, 500, 100.0, 102.0, 2.0) is True
    assert commit_due(1, 500, 100.0, 101.9, 2.0) is False


_SCAN_BODY = r'''
import asyncio, os, sys, json
sys.path.insert(0, r"@@BACKEND@@")
import app.models  # noqa: F401
from app.database import init_db, async_session
from app.models.file_scan import ScanRoot
from app.services import file_scan as fs

async def main():
    await init_db()
    base = os.environ["TRIDEA_FILE_SCAN_BASE"]
    async with async_session() as s:
        root = ScanRoot(host_root=base, include_glob="**/*", enabled=True)
        s.add(root); await s.commit(); await s.refresh(root)
        first = await fs.scan_root(s, root)
        # 造出「第二次扫描有 1 个更新」的最小场景：改已有文件内容（size/mtime 都变）
        p = os.path.join(base, "f000.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("second pass content changed")
        second = await fs.scan_root(s, root)
    print(json.dumps({"first_commits": first.commits, "second_commits": second.commits,
                      "second_updated": second.updated, "second_unchanged": second.unchanged}))

asyncio.run(main())
'''


def _run_scan(tmp_path: Path, env_extra: dict) -> dict:
    base = tmp_path / "scanroot"
    base.mkdir()
    for i in range(60):
        (base / f"f{i:03d}.txt").write_text(f"content {i}", encoding="utf-8")
    script = _SCAN_BODY.replace("@@BACKEND@@", str(BACKEND))
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(tmp_path / "scan.db"),
        "TRIDEA_FILE_SCAN_BASE": str(base),
        "PYTHONPATH": str(BACKEND),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.pop("TRIDEA_TOKEN", None)
    env.update(env_extra)
    proc = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True,
                          text=True, cwd=str(BACKEND), env=env, timeout=120)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_scan_commits_midway_when_interval_is_tiny(tmp_path):
    """条数阈值极大 + 时间阈值极小 ⇒ 仍然中途提交（时间判据生效）。"""
    out = _run_scan(tmp_path, {
        "TRIDEA_FILE_SCAN_COMMIT_BATCH": "1000000",
        "TRIDEA_FILE_SCAN_COMMIT_SECONDS": "0.001",
    })
    assert out["second_updated"] == 1, out
    assert out["second_commits"] >= 1, out


def test_scan_does_not_commit_when_interval_is_huge(tmp_path):
    """条数阈值极大 + 时间阈值极大 ⇒ 不中途提交（判据不是恒真）。"""
    out = _run_scan(tmp_path, {
        "TRIDEA_FILE_SCAN_COMMIT_BATCH": "1000000",
        "TRIDEA_FILE_SCAN_COMMIT_SECONDS": "3600",
    })
    assert out["second_updated"] == 1, out
    assert out["second_commits"] == 0, out