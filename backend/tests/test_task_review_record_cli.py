"""卡 ad3bf3f7：CLI `task review --record` 两条路径的落库判据（同进程 ASGI，真实 CLI 入口）。

缺陷（2026-11-18 离线探针 `review-json-probe.json` 已定位）：`cmd_task_review` 的 `--json`
分支在 POST 之前 `return` ⇒ `task review --record ... --json` exit 0、输出 handoff JSON，
却**零写入**（`review_state` 仍 unchecked）；同参数不带 `--json` 会 POST。

本文件的判据全部落在**请求记账 + 库里回读的值**上（不看提示文字）：
① brief 路径（不带 `--record`；含 `--json` / `--out` 三形态）只发 `GET .../handoff`，
   activity_log 行数与卡的复核三列逐字不变（零写入）；
② `--record --json`：恰好一次 `POST /api/tasks/{id}/review`，stdout 是**单个可解析 JSON**
   （TaskResponse），回读 `checked_by` / `check_method` / `review_state=checked`；
③ `--record`（不带 `--json`）：同样一次 POST 并落库，stdout 先 brief 后回执行；
④ `--record --json` 被服务端 422（复核者 = 实现者）⇒ CLI 非零退出、卡上凭据不动
   （非 2xx 不被吞）。

装置：子进程 + 临时库；同步 CLI 的 httpx 请求经一个**桥接 transport** 转进同进程 ASGI app
（专用事件循环线程），不监听端口、不连任何真实服务；LOCALAPPDATA 指到临时目录，
不读真实 agent.json。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

SCRIPT = r'''
import asyncio, contextlib, io, json, os, sqlite3, sys, threading
sys.path.insert(0, r"@@BACKEND@@")
import app.models  # noqa: F401
from app.database import init_db, engine
import httpx

loop = asyncio.new_event_loop()
threading.Thread(target=loop.run_forever, daemon=True).start()


def run(coro, timeout=60):
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)


run(init_db())
from app.main import app
from app import cli as cli_module

ac = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
UA = {"User-Agent": "python-httpx/cli-bridge-test"}
CALLS = []


class Bridge(httpx.BaseTransport):
    """同步 CLI → 同进程 ASGI app；逐条记账 (method, path)。"""

    def handle_request(self, request):
        content = request.read()
        CALLS.append((request.method, request.url.path))
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() in ("content-type", "user-agent", "x-actor")}

        async def go():
            return await ac.request(request.method, request.url.path,
                                    params=request.url.params, content=content, headers=headers)

        r = run(go())
        return httpx.Response(r.status_code, content=r.content,
                              headers={"content-type": r.headers.get("content-type", "application/json")})


def cli(*argv):
    CALLS.clear()
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli_module.main(list(argv), transport=Bridge())
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue(), list(CALLS)


def db_row(tid):
    con = sqlite3.connect(os.environ["TRIDEA_DB_PATH"])
    try:
        return con.execute("SELECT checked_by, check_method, checked_at FROM tasks WHERE id=?",
                           (tid,)).fetchone()
    finally:
        con.close()


def activity_rows():
    con = sqlite3.connect(os.environ["TRIDEA_DB_PATH"])
    try:
        return con.execute("SELECT COUNT(*) FROM activity_log").fetchone()[0]
    finally:
        con.close()


async def mk_done(title):
    r = await ac.post("/api/tasks", json={"title": title, "source": "agent:creator"}, headers=UA)
    assert r.status_code == 201, r.text[:300]
    tid = r.json()["id"]
    r = await ac.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:impl"}, headers=UA)
    assert r.status_code == 200, r.text[:300]
    r = await ac.post(f"/api/tasks/{tid}/done", json={"note": "做完了", "by": "agent:impl"}, headers=UA)
    assert r.status_code == 200, r.text[:300]
    assert r.json()["review_state"] == "unchecked", r.json()["review_state"]
    return tid


async def card(tid):
    r = await ac.get(f"/api/tasks/{tid}", headers=UA)
    assert r.status_code == 200, r.text[:300]
    return r.json()


A = run(mk_done("brief 只读卡"))
B = run(mk_done("record+json 卡"))
C = run(mk_done("record 文本卡"))
D = run(mk_done("record+json 被 422 的卡"))
HANDOFF = lambda tid: ("GET", f"/api/tasks/{tid}/handoff")
REVIEW = lambda tid: ("POST", f"/api/tasks/{tid}/review")

# ── ① brief 路径（三形态）：只读、零写入 ─────────────────────────────────────
act0, rowA0 = activity_rows(), db_row(A)
out_file = os.path.join(os.environ["TEMP_BRIEF_DIR"], "brief.md")
for argv in (("task", "review", A), ("task", "review", A, "--json"),
             ("task", "review", A, "--out", out_file)):
    code, out, err, calls = cli(*argv)
    assert code == 0, (argv, code, err[-800:])
    assert calls == [HANDOFF(A)], ("brief 路径只许发 GET handoff", argv, calls)
assert os.path.exists(out_file), "--out 未写出 brief 文件"
assert activity_rows() == act0, ("brief 路径不得新增 activity", act0, activity_rows())
assert db_row(A) == rowA0 and rowA0 == (None, None, None), ("brief 路径不得改复核三列", db_row(A))
assert run(card(A))["review_state"] == "unchecked"

# ── ② --record --json：POST 且落库；stdout 是单个可解析 JSON ─────────────────
code, out, err, calls = cli("task", "review", B, "--record", "--record-note", "独立复核通过",
                            "--checked-by", "agent:rev-json", "--check-method", "test",
                            "--by", "agent:rev-json", "--json")
assert code == 0, (code, err[-800:])
assert calls.count(REVIEW(B)) == 1, ("--record --json 必须恰好 POST 一次 review（卡 ad3bf3f7）", calls)
assert calls == [HANDOFF(B), REVIEW(B)], calls
payload = json.loads(out)
assert payload["id"] == B and payload["checked_by"] == "agent:rev-json", payload
assert payload["review_state"] == "checked", payload["review_state"]
cb = run(card(B))
assert (cb["checked_by"], cb["check_method"], cb["review_state"]) == ("agent:rev-json", "test", "checked"), cb
assert db_row(B)[:2] == ("agent:rev-json", "test") and db_row(B)[2] is not None, db_row(B)

# ── ③ --record（不带 --json）：同样 POST 且落库 ─────────────────────────────
code, out, err, calls = cli("task", "review", C, "--record", "--record-note", "文本模式复核",
                            "--checked-by", "agent:rev-text", "--check-method", "probe",
                            "--by", "agent:rev-text")
assert code == 0, (code, err[-800:])
assert calls == [HANDOFF(C), REVIEW(C)], calls
assert out.startswith("# 复核工单"), out[:200]
assert f"review [{C[:8]}] done" in out, out[-400:]
cc = run(card(C))
assert (cc["checked_by"], cc["check_method"], cc["review_state"]) == ("agent:rev-text", "probe", "checked"), cc

# ── ④ --record --json 被服务端 422：非零退出、凭据不动 ─────────────────────────
act1 = activity_rows()
code, out, err, calls = cli("task", "review", D, "--record", "--record-note", "实现者自审",
                            "--checked-by", "agent:impl", "--check-method", "test",
                            "--by", "agent:impl", "--json")
assert code == 2, ("422 必须变成 CLI 非零退出（不得吞掉）", code, out[-400:], err[-400:])
assert calls == [HANDOFF(D), REVIEW(D)], calls
assert db_row(D) == (None, None, None), db_row(D)
assert run(card(D))["review_state"] == "unchecked"

run(ac.aclose())
run(engine.dispose())
loop.call_soon_threadsafe(loop.stop)
print("REVIEW-RECORD-CLI-OK")
print("@@SENTINEL@@")
'''


def test_review_record_paths_post_and_persist_brief_stays_read_only():
    tmp = Path(tempfile.mkdtemp(prefix="tridea-ad3bf3f7-"))
    (tmp / "local").mkdir()
    (tmp / "brief").mkdir()
    script = finalize(SCRIPT.replace("@@BACKEND@@", str(BACKEND_ROOT))
                      .replace("@@SENTINEL@@", SENTINEL))
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "review-cli.db")
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env["LOCALAPPDATA"] = str(tmp / "local")        # 不读真实 agent.json（含凭据）
    env["TRIDEA_BASE_URL"] = "http://cli-bridge.invalid"  # 桥接 transport 不走网络；兜底不指向 8010
    env["TEMP_BRIEF_DIR"] = str(tmp / "brief")
    for name in ("TRIDEA_TOKEN", "TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK"):
        env.pop(name, None)
    proc = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)
    assert_ok(proc, ctx="ad3bf3f7 review --record 两条路径")
