"""卡 task-6 A：扫描走盘期间**不得持有写事务**（隔离复现 + 修复判据）。

## 这套测试防的是什么（生产实测，2026-11-22 08:20-08:22）

`scan_root` 入口就把 `root.first_scan_at/last_scan_at` 弄脏；`_sync_git_repos` 的查询
autoflush ⇒ **写事务在走盘开始前就打开**。而 `commit_due()` 要求 `pending > 0`，
零变更/稀疏变更时全程没有中途提交点，写事务一直开到 `scan_root` 末尾的 commit，
横跨 `_preload_location_states` 与整段 `os.walk`（生产约 35 秒）。
同期另一个写者的真实写请求 8s 客户端超时、日志 `database is locked`
（job worker 08:20:49 / 08:21:07 两条）。

## 判据（修前必须红）

1. **另一连接写 < 1s 成功**：零变更第二轮扫描的走盘进行中，用独立 sqlite3 连接
   （`busy_timeout=1000ms`）写一次；修前 1000ms 后 `database is locked`（红）。
2. 探测确实发生在走盘途中：`scan_task.done() is False` 且已走过 ≥1 个文件
   （防"走盘已结束所以写成功"的假绿）。
3. 场景确实是零变更：`updated=0 / unchanged=N`。
4. `res.commits` 口径不变：0 变更仍为 0（元数据让锁的 commit 不计入"分批让锁"次数）。

隔离：子进程 + `TRIDEA_DB_PATH` 临时库 + `TRIDEA_FILE_SCAN_BASE` 临时根；
不启动服务、不打 8010、不碰生产库。

证据：X:\\Workspace\\_audit\\tridea-caption-lock-window-20261122\\evidence.md
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

#: 夹具文件数（够长到"慢走"在探针完成时仍未结束；生产是 7.7 万）
N_FILES = 80

_SCAN_BODY = r'''
import asyncio, json, os, sqlite3, sys, time
sys.path.insert(0, r"@@BACKEND@@")
import app.models  # noqa: F401
from app.database import init_db, async_session
from app.models.file_scan import ScanRoot
from app.services import file_scan as fs
from sqlalchemy import select


async def probe_write(db_path, timeout_s=1.0):
    """独立 sqlite3 连接真实写一次（timeout 即 busy_timeout）。"""
    def _do():
        t0 = time.monotonic()
        code, err = 200, ""
        try:
            c = sqlite3.connect(db_path, timeout=timeout_s)
            try:
                c.execute("CREATE TABLE IF NOT EXISTS probe_t (id INTEGER PRIMARY KEY, v INTEGER)")
                c.execute("INSERT INTO probe_t(v) VALUES (1)")
                c.commit()
            finally:
                c.close()
        except sqlite3.Error as exc:
            code, err = -1, f"{type(exc).__name__}: {exc}"
        return {"ms": round((time.monotonic() - t0) * 1000, 1), "code": code, "err": err}
    return await asyncio.to_thread(_do)


async def main():
    await init_db()
    base = os.environ["TRIDEA_FILE_SCAN_BASE"]
    db = os.environ["TRIDEA_DB_PATH"]
    async with async_session() as s:
        root = ScanRoot(host_root=base, include_glob="**/*", enabled=True)
        s.add(root); await s.commit(); await s.refresh(root)
        first = await fs.scan_root(s, root)
        await s.commit()
        root_id = root.id

    # 第二轮：零变更。把 _upsert_location 包一层固定延迟（只改耗时、不改语义），
    # 让走盘期间有足够窗口从另一个连接探写。
    orig = fs._upsert_location
    walked = {"n": 0, "started": asyncio.Event()}

    async def slow_upsert(*a, **k):
        walked["n"] += 1
        walked["started"].set()
        await asyncio.sleep(0.02)
        return await orig(*a, **k)

    fs._upsert_location = slow_upsert
    try:
        async with async_session() as s2:
            root2 = await s2.get(ScanRoot, root_id)
            task = asyncio.create_task(fs.scan_root(s2, root2))
            await asyncio.wait_for(walked["started"].wait(), timeout=30)
            await asyncio.sleep(0.05)
            walked_at_probe = walked["n"]
            probe = await probe_write(db)
            done_during_probe = task.done()
            second = await task
            await s2.commit()
    finally:
        fs._upsert_location = orig

    after = await probe_write(db)
    print(json.dumps({
        "first": {"scanned": first.scanned, "new": first.new, "commits": first.commits},
        "second": {"scanned": second.scanned, "new": second.new, "updated": second.updated,
                   "unchanged": second.unchanged, "commits": second.commits},
        "probe": probe,
        "walked_at_probe": walked_at_probe,
        "scan_done_during_probe": done_during_probe,
        "probe_after_scan": after,
    }))


asyncio.run(main())
'''


def _run_scan_window(tmp_path: Path) -> dict:
    base = tmp_path / "scanroot"
    base.mkdir()
    for i in range(N_FILES):
        (base / f"f{i:03d}.txt").write_text(f"content {i}", encoding="utf-8")
    script = _SCAN_BODY.replace("@@BACKEND@@", str(BACKEND_ROOT))
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(tmp_path / "scan-window.db"),
        "TRIDEA_FILE_SCAN_BASE": str(base),
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TRIDEA_FILE_CAPTION_ENABLED": "0",   # 本卡只测扫描走盘；图注另有测试
    })
    env.pop("TRIDEA_TOKEN", None)
    proc = subprocess.run([PYTHON, "-B", "-c", script], capture_output=True,
                          text=True, cwd=str(BACKEND_ROOT), env=env, timeout=180)
    assert proc.returncode == 0, (
        "扫描窗口探针脚本失败\nstdout:\n" + (proc.stdout or "")[-3000:]
        + "\nstderr:\n" + (proc.stderr or "")[-3000:])
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_scan_walk_does_not_hold_write_transaction(tmp_path):
    """零变更走盘期间，另一连接的写必须 <1s 成功（修前红：1000ms 后 locked）。"""
    out = _run_scan_window(tmp_path)
    # 场景自证：第二轮确实是零变更
    assert out["second"]["updated"] == 0, out
    assert out["second"]["unchanged"] == N_FILES, out
    # 探测确实发生在走盘途中（不是走盘结束后补测 ⇒ 防假绿）
    assert out["walked_at_probe"] >= 1, out
    assert out["scan_done_during_probe"] is False, (
        "探针执行时走盘已结束 —— 这个用例测不到写锁窗，判据失效", out)
    # 核心判据：另一连接写要在 1s 内成功
    assert out["probe"]["code"] == 200, (
        f"走盘期间另一连接写失败（{out['probe']}）—— 写事务横跨走盘（卡 task-6 A）", out)
    assert out["probe"]["ms"] < 1000, (
        f"走盘期间另一连接写耗时 {out['probe']['ms']}ms ≥ 1s —— 写锁窗未被让出", out)
    # 走后（scan_root 返回）写必须快（对照：证明探针方法本身有效）
    assert out["probe_after_scan"]["code"] == 200 and out["probe_after_scan"]["ms"] < 1000, out
    # 仓库既有口径不变：0 变更 ⇒ 无「分批让锁」提交（元数据让锁不计入 result.commits）
    assert out["second"]["commits"] == 0, out