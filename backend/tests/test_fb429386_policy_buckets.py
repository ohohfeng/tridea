#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""A 卡配套：政策分桶的**机械守卫**测试。

## 为什么要有它
fb429386 的整个价值是「**post_policy 才是真缺口**」这个语义。如果将来有人：
- 把 `pre_policy`/`post_policy` 悄悄删掉（字段集漂移）⇒ 界面又回到假告警
- 把分界从「读迁移表」改成写死日期 ⇒ 重放/改期会漂
- 让 `pre + post != total`（少算/多算）⇒ 计数自相矛盾

这三条都必须机械拦住。守卫分两层：
1. **源码层**（不启服务，快）：`_completion_check_since` 必须查 `schema_migrations`，
   且版本号常量 == 338；`_CRITERION` 必须有 `unchecked_done_policy` 键
2. **端到端层**：起隔离实例，断言分桶自洽 + `policy_since` 与库内 338 一致 +
   负向路径（政策后 done 无凭据 ⇒ 计入 post_policy）
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
PY = Path(sys.executable)
PORT = 8028
DB = Path(os.environ["LOCALAPPDATA"]) / "hermes/cache/scratch" / "tridea-a-guard.db"
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ══════════════════ 层 1：源码层（无副作用、快） ══════════════════
def test_source_reads_migration_not_hardcoded_date():
    """分界必须**读迁移表**（数据驱动），且版本号常量 == 338。"""
    src = (BACKEND / "app/api/tasks.py").read_text(encoding="utf-8")
    assert "_COMPLETION_CHECK_MIGRATION = 338" in src, "完成凭据迁移版本号必须显式声明且为 338"
    assert "schema_migrations" in src, "分界必须来自 schema_migrations（数据驱动），不能写死日期"
    # 反向：不得出现写死的日期字面量作为分界
    import re
    assert not re.search(r"COMPLETION_CHECK_SINCE\s*=\s*[\"']20\d\d-", src), \
        "不得写死日期常量（重放/改期会漂）—— 必须读迁移表"


def test_criterion_documents_policy_bucket():
    """口径自述必须说明分桶语义（口径唯一源，不能只加字段不说口径）。"""
    src = (BACKEND / "app/api/tasks.py").read_text(encoding="utf-8")
    assert '"unchecked_done_policy"' in src, "criterion 必须有 unchecked_done_policy 键"
    for word in ("pre_policy", "post_policy", "schema_migrations"):
        assert word in src, f"criterion 文本应提到 {word}"


def test_frontend_and_backend_field_sets_agree():
    """前端类型必须含新字段（否则后端有真值、界面还报旧数）。"""
    api = (BACKEND.parent / "frontend/src/services/api.ts").read_text(encoding="utf-8")
    for f in ("pre_policy", "post_policy", "policy_since"):
        assert f in api, f"前端 TaskStats 类型缺 {f}"


# ══════════════════ 层 2：端到端（隔离实例，契约 §2） ══════════════════
def _free(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _req(method, path, body=None, timeout=25):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with op.open(r, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]


def test_policy_buckets_end_to_end():
    """端到端：分桶自洽 + 分界与库内 338 一致 + 负向路径计入 post_policy。"""
    assert _free(PORT), f"端口 {PORT} 被占"
    if DB.exists():
        DB.unlink()
    env = dict(os.environ)
    env.update({"TRIDEA_DB_PATH": str(DB), "PYTHONPATH": str(BACKEND),
                "no_proxy": "127.0.0.1,localhost", "NO_PROXY": "127.0.0.1,localhost"})
    env.pop("HTTP_PROXY", None)
    env.pop("HTTPS_PROXY", None)
    # ⚠️ 服务日志必须落文件，不能用无人读取的 stdout=PIPE：uvicorn 的日志写满
    #    Windows 管道缓冲区后**阻塞整个事件循环**，实例假死 → 后续请求 25s 超时
    #    （2026-11-14 实测：批次 1 给调度器/job worker 加了日志量后此测试稳定红；
    #      旁路探针证实假死期间 8028 对任何客户端都无响应）。stderr 并入同一文件。
    server_log = DB.parent / "tridea-a-guard.server.log"
    with open(server_log, "w", encoding="utf-8") as server_out:
        proc = subprocess.Popen(
            [str(PY), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
            cwd=str(BACKEND), env=env, stdout=server_out, stderr=subprocess.STDOUT, text=True)
    try:
        up = False
        for _ in range(60):
            try:
                if _req("GET", "/api/health", timeout=3)[0] == 200:
                    up = True
                    break
            except Exception:
                pass
            time.sleep(1)
        assert up, "隔离实例未起来"

        st, s1 = _req("GET", "/api/tasks/stats")
        assert st == 200, s1
        u = s1["unchecked_done"]
        # 分桶自洽
        assert u["pre_policy"] + u["post_policy"] == u["total"], u
        # 分界与库内 338 的 applied_at 一致（数据驱动，非写死）
        import sqlite3
        c = sqlite3.connect(str(DB))
        row = c.execute("SELECT applied_at FROM schema_migrations WHERE version=338").fetchone()
        c.close()
        assert row, "隔离库应有迁移 338"
        assert str(u["policy_since"])[:19] == str(row[0])[:19], (u["policy_since"], row[0])
        # criterion 说明新口径
        assert "unchecked_done_policy" in s1["criterion"]

        # 负向路径：政策后 done 且**无凭据** ⇒ 必须计入 post_policy
        st, projects = _req("GET", "/api/projects?size=200")
        rows = projects.get("items") if isinstance(projects, dict) else projects
        body = {"title": "守卫夹具：政策后 done 无凭据", "detail": "隔离实例", "priority": 1, "status": "doing"}
        if rows:
            body["project_id"] = rows[0].get("id")
        st, created = _req("POST", "/api/tasks", body)
        assert st == 201, created
        tid = created["id"]
        # done 唯一入口 = POST /{id}/done；故意不传 checked_by / check_method
        st, _ = _req("POST", f"/api/tasks/{tid}/done",
                     {"note": "守卫夹具：政策后完成、故意不写凭据", "by": "agent:guard"})
        assert st == 200, st
        st, s2 = _req("GET", "/api/tasks/stats")
        u2 = s2["unchecked_done"]
        assert u2["post_policy"] >= 1, ("政策后无凭据必须计入 post_policy（真缺口）", u2)
        assert u2["pre_policy"] + u2["post_policy"] == u2["total"], u2
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        time.sleep(1)
        for f in (DB, Path(str(DB) + "-wal"), Path(str(DB) + "-shm")):
            if f.exists():
                try:
                    f.unlink()
                except Exception:
                    pass


if __name__ == "__main__":
    # 允许直接跑（不经 pytest）
    fails = []
    for fn in (test_source_reads_migration_not_hardcoded_date,
               test_criterion_documents_policy_bucket,
               test_frontend_and_backend_field_sets_agree,
               test_policy_buckets_end_to_end):
        try:
            fn()
            print(f"  ✓ {fn.__name__}")
        except AssertionError as e:
            print(f"  ✗ {fn.__name__}: {e}")
            fails.append(fn.__name__)
        except Exception as e:
            print(f"  ✗ {fn.__name__}（异常）: {type(e).__name__}: {e}")
            fails.append(fn.__name__)
    print(f"\n{'全部通过 ✓' if not fails else '失败: ' + ', '.join(fails)}")
    sys.exit(1 if fails else 0)
