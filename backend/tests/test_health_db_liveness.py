"""P0 事故（2026-10-07）：**库被替换时，`/api/health` 必须不再说 ok**。

## 事故现场（实测）

`/data/tridea.db` 被外部进程替换成 **0 字节**文件（旧 inode 被 unlink），
进程还握着旧 inode ⇒ **读正常（280 张卡都能读）、写全废**（500 readonly database）。

⚠️ **而 `/api/health` 全程返回 `status: ok`** —— 它只查进程内状态（token 布尔），
**一次都不碰 DB**。于是事故从 05:31 潜伏到 13:36（**8 小时**），
期间**任何写入都失败**，而健康检查一直说"我很好"。

这正是本仓反复消灭的形态：**肯定句没有肯定证据**（"ok" ≠ "能用"）。

## 判据

比对「路径当前的 inode」与「本进程持有的 fd 的 inode」：
· 一致 ⇒ `ok`（库还是同一个文件）；
· **不一致 ⇒ `replaced`**（正是本次事故）；
· 读不到 ⇒ `unknown`（**不谎报 ok** —— 「判不了」与「没问题」必须可分）。

★ **成对**：
· **H1** 正常态 ⇒ `ok`；
· **H2** 替换后 ⇒ **`replaced`**（★ 修前 health 恒 `ok`，这条会红）；
· **H3** 还原后 ⇒ 回到 `ok`（证明不是"一旦坏就永远坏"的粘滞状态）。

## 为什么不用"写一次试试"

写探测**有副作用**（每次 health 都写库、污染 WAL、干扰并发）；
inode 比对是**纯读、零副作用、O(1)**。
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Run a disposable Linux fixture: no live container, network, published port or writable host mount.


_PROBE = r"""
import asyncio, json, os, sqlite3, sys, time
from pathlib import Path
sys.path.insert(0, '/probe')
import app.models
import app.main as main_mod
from app.database import DB_PATH, engine
from app.services import file_executor
import httpx


async def idle_writer():
    # Exercise the real lifespan/checker while keeping unrelated writers out of this fixture.
    await asyncio.Event().wait()


main_mod.scheduler_loop = idle_writer
main_mod.job_worker_loop = idle_writer
file_executor.executor_loop = idle_writer
app = main_mod.app


async def wait_healthy(client, label):
    deadline = time.monotonic() + 15.0
    last = None
    while time.monotonic() < deadline:
        diagnostic = await client.get('/api/health')
        ready = await client.get('/api/health/ready')
        body, readiness = diagnostic.json(), ready.json()
        last = {'diagnostic': body, 'ready_status': ready.status_code, 'ready': readiness}
        if (diagnostic.status_code == 200 and body['status'] == body['db']['state'] == 'ok'
                and body['db']['quick_check'] == 'ok' and body['db']['checked_at']
                and body['db']['stale'] is False and ready.status_code == 200
                and readiness['ready'] is True and readiness['db']['state'] == 'ok'):
            print(label, body['db']['state'], 'READY', ready.status_code, readiness['ready'], flush=True)
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f'{label} fixture failed to become healthy: {json.dumps(last)}')


async def assert_bad(client, label, expected):
    diagnostic = await client.get('/api/health')
    ready = await client.get('/api/health/ready')
    body, readiness = diagnostic.json(), ready.json()
    assert diagnostic.status_code == 200, body
    assert body['status'] == body['db']['state'] == expected, body
    assert ready.status_code == 503 and readiness['ready'] is False, readiness
    assert readiness['db']['state'] == expected, readiness
    print(label, body['db']['state'], 'READY', ready.status_code, readiness['ready'], flush=True)


async def main():
    Path(os.environ['TRIDEA_FILE_SCAN_BASE']).mkdir(parents=True)
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url='http://fixture') as client:
                await wait_healthy(client, 'H1')
                original = DB_PATH.stat()
                saved = DB_PATH.with_suffix('.original.db')
                DB_PATH.rename(saved)
                replacement = sqlite3.connect(DB_PATH)
                try:
                    replacement.execute('CREATE TABLE replacement(value TEXT)')
                    replacement.execute("INSERT INTO replacement VALUES ('synthetic')")
                    replacement.commit()
                    assert DB_PATH.stat().st_size > 0
                    assert DB_PATH.stat().st_ino != original.st_ino
                    # Keep a valid current-file fd open: it must not hide the old engine identity.
                    await assert_bad(client, 'H2', 'replaced')
                finally:
                    replacement.close()
                    DB_PATH.unlink()
                    saved.rename(DB_PATH)
                assert DB_PATH.stat().st_ino == original.st_ino
                await wait_healthy(client, 'H3')
                before_truncate = DB_PATH.stat()
                with DB_PATH.open('r+b') as handle:
                    handle.truncate(0)
                after_truncate = DB_PATH.stat()
                assert after_truncate.st_ino == before_truncate.st_ino
                assert after_truncate.st_dev == before_truncate.st_dev
                assert after_truncate.st_size == 0
                await assert_bad(client, 'H4', 'truncated')
    finally:
        await engine.dispose()
    print('LIFESPAN_STOPPED', not main_mod._health_probe._thread.is_alive(), flush=True)
    assert not main_mod._health_probe._thread.is_alive()


asyncio.run(main())
"""


def _run_in_container(tmp_path: Path) -> str:
    """Use only a local image, read-only synthetic mounts and fresh container tmpfs."""
    docker = shutil.which("docker")
    assert docker, "docker 不在 PATH"
    probe = tmp_path / "linux_health_probe.py"
    probe.write_text(_PROBE, encoding="utf-8")
    repo_app = (REPO_ROOT / "backend" / "app").resolve()
    fixture_root = "/tmp/tridea-health-fixture"
    command = [
        docker, "run", "--rm", "--pull", "never", "--network", "none", "--read-only",
        "--no-healthcheck", "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m",
        "--mount", f"type=bind,source={repo_app},target=/probe/app,readonly",
        "--mount", f"type=bind,source={probe.resolve()},target=/probe/probe.py,readonly",
        "-e", f"TRIDEA_DB_PATH={fixture_root}/tridea.db",
        "-e", f"TRIDEA_FILE_SCAN_BASE={fixture_root}/files",
        "-e", f"DOCS_OUTPUT_DIR={fixture_root}/generated",
        "-e", f"HOME={fixture_root}/home",
        "-e", "TRIDEA_FRONTEND_DIST=", "-e", "TRIDEA_TOKEN=", "-e", "GITHUB_TOKEN=",
        "-e", "GH_TOKEN=", "-e", "OPENAI_API_KEY=", "-e", "ANTHROPIC_API_KEY=",
        "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "PYTHONUNBUFFERED=1",
        "--entrypoint", "python", "tridea:latest", "-B", "/probe/probe.py",
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120)
    output = result.stdout + result.stderr
    assert result.returncode == 0, (f"isolated Linux fixture exited {result.returncode}", output[-6000:])
    return output


def test_health_reports_replaced_db(tmp_path):
    """Linux H1→H4: healthy, nonempty replacement, restore, true same-inode truncate."""
    out = _run_in_container(tmp_path)
    print(out)
    for expected in (
        "H1 ok READY 200 True",
        "H2 replaced READY 503 False",
        "H3 ok READY 200 True",
        "H4 truncated READY 503 False",
        "LIFESPAN_STOPPED True",
    ):
        assert expected in out, (expected, out[-6000:])
