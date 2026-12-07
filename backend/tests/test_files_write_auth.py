"""files 写端点令牌闸（卡 755e5202 方案 A · task-9）。

## 这套测试防的是什么

方案 A = 把现成的 `require_write_token`（`app/api/tasks_ext.py`）接到 `/api/files`
的**全部写端点**：未配 `TRIDEA_TOKEN` ⇒ 开放模式（行为与接闸前逐字一致）；
配了 ⇒ 缺/错 `X-Tridea-Token` 一律 401；**读端点永不 401**（读免 token 是铁律）。

失败模式（每条都配可失败断言）：
  · 漏挂某个写端点 → 该端点无 token 仍 200（匿名写闸门形同虚设）；
  · 误挂读端点     → 配了 token 后所有读操作 401（旧客户端全挂）；
  · 开放模式退化   → 不配 env 时写操作也开始 401（原生部署默认形态被改坏）；
  · 链路乙         → 无 token 伪造预批准批次 → agent delete（**第一跳必须 401**，
                     且不产生 work_item、文件 mtime 不变）。

## 装置口径

**子进程 + ASGITransport + 临时库**（照 `test_project_audit.py` 的 token 闸用例）：
`TRIDEA_DB_PATH` 指全新临时库、`TRIDEA_FILE_SCAN_BASE` 指临时扫描根
（照 `test_file_approval_batch.py`），不碰生产库、不碰 X:/Workspace/temp 与真实文件。
一个子进程跑完整张矩阵（避免每端点各起一次后端）；端点清单 `WRITE_ENDPOINTS` /
`READ_ENDPOINTS` 是单一维护源，矩阵与路由自省共用，漏记会被自省用例抓红。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

#: 写端点清单（单一维护源）：方法 / 路由模板（自省用）/ 探测路径（实打）/ 请求体。
#: `@BASE@` 由子进程替换成临时扫描根；探测路径用不存在的 id —— 目的是走到
#: 「鉴权已通过、业务前置条件再说话」那一层（断言只要求 ≠401）。
WRITE_ENDPOINTS = [
    ("POST", "/api/files/scan", "/api/files/scan", None),
    ("POST", "/api/files/index-paths", "/api/files/index-paths", {"paths": [], "by": "agent:gate-probe"}),
    ("POST", "/api/files/{location_id}/decide", "/api/files/no-such-location/decide",
     {"action": "keep", "by": "human"}),
    # ⚠️ `ids: []` 故意走 422 分支：只验「越过鉴权层」（≠401），不耦合在途的 207 返回分支
    # （那是工作树里另一批改动的事，本卡不碰；真路径用例由链路的既有测试覆盖）。
    ("POST", "/api/files/decide-batch", "/api/files/decide-batch",
     {"ids": [], "action": "keep", "by": "human"}),
    ("POST", "/api/files/path-rules", "/api/files/path-rules",
     {"name_pattern": "gate-probe", "verdict": "ask", "by": "human"}),
    ("POST", "/api/files/roots", "/api/files/roots", {"host_root": "@BASE@"}),
    ("PATCH", "/api/files/roots/{root_id}", "/api/files/roots/no-such-root",
     {"enabled": True, "by": "human"}),
    ("DELETE", "/api/files/roots/{root_id}", "/api/files/roots/no-such-root", None),
    ("POST", "/api/files/{location_id}/vision", "/api/files/no-such-location/vision",
     {"by": "human"}),
    ("POST", "/api/files/approval-batches", "/api/files/approval-batches",
     {"location_ids": ["no-such-location"], "note": "gate-probe", "by": "human"}),
    ("POST", "/api/files/approval-batches/{batch_id}/close",
     "/api/files/approval-batches/no-such-batch/close", {"by": "human"}),
]

#: 读端点清单（单一维护源）：方法 / 路由模板 / 探测路径。**只做 401 判据**，不查业务结果。
READ_ENDPOINTS = [
    ("GET", "/api/files/runs", "/api/files/runs"),
    ("GET", "/api/files", "/api/files"),
    ("GET", "/api/files/tree", "/api/files/tree"),
    ("GET", "/api/files/search", "/api/files/search?q=gate"),
    ("GET", "/api/files/queue", "/api/files/queue"),
    ("GET", "/api/files/repos", "/api/files/repos"),
    ("GET", "/api/files/path-rules", "/api/files/path-rules"),
    ("GET", "/api/files/roots", "/api/files/roots"),
    ("GET", "/api/files/dispose-queue", "/api/files/dispose-queue"),
    ("GET", "/api/files/approval-batches", "/api/files/approval-batches"),
    ("GET", "/api/files/{location_id}", "/api/files/no-such-location"),
    ("GET", "/api/files/{location_id}/preview", "/api/files/no-such-location/preview"),
    ("GET", "/api/files/{location_id}/raw", "/api/files/no-such-location/raw"),
    ("GET", "/api/files/approval-batches/{batch_id}/export",
     "/api/files/approval-batches/no-such-batch/export"),
]

WRITE_MATRIX = [(m, probe, payload) for m, _tmpl, probe, payload in WRITE_ENDPOINTS]
READ_MATRIX = [(m, probe) for m, _tmpl, probe in READ_ENDPOINTS]


def _ids(rows):
    return [f"{m} {tmpl}" for m, tmpl, *_ in rows]


PRELUDE = r'''
import asyncio, json, os, pathlib, sys, time
from datetime import datetime, timedelta
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa: F401
from app.database import init_db, async_session
from app.models.file_scan import (
    FileEntry, FileLocation, DisposeApprovalBatch, DisposeApprovalBatchItem, FileScanRun,
)
from app.models.work import WorkItem
from sqlalchemy import select
import httpx

BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])
SENTINEL = "__SUBPROC_OK__"
NOW = time.time()
RIGHT = {"X-Tridea-Token": "right-token"}
WRONG = {"X-Tridea-Token": "wrong-token"}

#: `/scan` 撞单飞锁时的**有界重试**参数（纯测试侧；产品代码一行不动）。
#: 产品侧 `run_scan_worker` 的顺序是「**先提交 status=complete，之后在仍持 `_scan_lock`
#: 时做 FTS rebuild**」⇒ `wait_run` 一看到 complete 就返回，紧接的第二次 `/scan` 可能
#: 合法地吃 409（detail.run_id=None）。这是**锁释放窗口**、不是时间不够，所以加长
#: `wait_run` 超时解决不了 —— 只对 scan 的 409 做有界重试，其它状态码/端点一律不重试。
SCAN_RETRY_MAX = 40          # 40 × 50ms = 最多等 2s 锁释放
SCAN_RETRY_DELAY = 0.05
#: 有界重试后**仍** 409 的记录（状态码 + detail）⇒ 交给用例给出可读断言失败。
SCAN_CONFLICTS = []


def make_client():
    from app.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def payload_out(obj):
    print("__PAYLOAD__" + json.dumps(obj, ensure_ascii=False))


async def wait_run(run_id, timeout=30.0):
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        async with async_session() as s:
            row = (await s.execute(
                select(FileScanRun).where(FileScanRun.id == run_id))).scalar_one_or_none()
        if row is not None and row.status != "running":
            return row
        await asyncio.sleep(0.05)
    raise AssertionError("run did not finish in time")


async def probe(c, method, path, payload, headers):
    """打一条请求；scan 若真起了 run 就等它跑完（避免子进程退出时后台任务被取消刷警告）。

    `/scan` 的 409 按 `SCAN_RETRY_MAX` 做**有界重试**（锁释放窗口，见上方注释）；
    其它状态码与其它端点**一律不重试** —— 不把真正的失败静默吞成"等一下就好了"。
    """
    r = await c.request(method, path, json=payload, headers=headers)
    if path != "/api/files/scan":
        return r.status_code
    for _ in range(SCAN_RETRY_MAX):
        if r.status_code != 409:
            break
        await asyncio.sleep(SCAN_RETRY_DELAY)
        r = await c.request(method, path, json=payload, headers=headers)
    if r.status_code == 409:
        try:
            detail = r.json().get("detail")
        except Exception:  # noqa: BLE001 —— 响应体不是 JSON 也要把状态码记下来
            detail = r.text[:200]
        SCAN_CONFLICTS.append({"status": r.status_code, "detail": detail})
    if r.status_code == 200:
        await wait_run(r.json()["run_id"])
    return r.status_code


async def seed(session, *, rel, status="indexed", mtime=None, content=None,
               ext=".txt", origin_kind="user_file", matched_rule_id=None):
    """造一条可处置的 location + 真实物理文件（照 test_file_approval_batch.py 夹具口径）。"""
    text = content if content is not None else f"seed:{rel}"
    raw = text.encode("utf-8")
    import hashlib as _h
    sha = _h.sha256(raw).hexdigest()
    p = BASE / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    entry = FileEntry(sha256=sha, size=len(raw), ext=ext, category="文档",
                      content_text=text, content_bytes=len(raw), truncated=False, is_text=True)
    session.add(entry)
    await session.flush()
    loc = FileLocation(
        file_entry_id=entry.id, host_path=str(p), rel_path=rel,
        size=entry.size, mtime=NOW - 60 if mtime is None else mtime,
        first_seen=datetime.utcnow() - timedelta(days=1),
        last_seen=datetime.utcnow(), status=status,
        origin_kind=origin_kind, matched_rule_id=matched_rule_id,
    )
    session.add(loc)
    await session.flush()
    return loc
'''.replace("@@BACKEND@@", str(BACKEND_ROOT))

#: 启用态矩阵：同一批写端点 × {无头, 错头, 对头} 三态（一个子进程跑完）。
MATRIX_BODY = r'''
async with make_client() as c:
    out = {}
    for method, path, payload in WRITE_MATRIX:
        if isinstance(payload, dict):
            payload = {k: (str(BASE) if v == "@BASE@" else v) for k, v in payload.items()}
        row = {}
        for label, headers in (("none", None), ("wrong", WRONG), ("right", RIGHT)):
            row[label] = await probe(c, method, path, payload, headers)
        out[method + " " + path] = row
    payload_out(out)
print(SENTINEL)
'''

#: 开放模式矩阵：不配 TRIDEA_TOKEN ⇒ 同一批写端点 × {无头, 错头} 都必须 ≠401，
#: 且 `/scan` 真的建出 run（"行为与接闸前一致"不止是状态码）。
OPEN_BODY = r'''
async with make_client() as c:
    out = {}
    scan_started = 0
    for method, path, payload in WRITE_MATRIX:
        if isinstance(payload, dict):
            payload = {k: (str(BASE) if v == "@BASE@" else v) for k, v in payload.items()}
        row = {}
        for label, headers in (("none", None), ("wrong", WRONG)):
            st = await probe(c, method, path, payload, headers)
            row[label] = st
            if path == "/api/files/scan" and st == 200:
                scan_started += 1
        out[method + " " + path] = row
    async with async_session() as s:
        n_runs = len((await s.execute(select(FileScanRun))).scalars().all())
    out["_meta"] = {"scan_started": scan_started, "scan_runs": n_runs,
                    "scan_conflicts_after_retry": SCAN_CONFLICTS}
    payload_out(out)
print(SENTINEL)
'''

#: 读端点矩阵：启用态下带/不带 token 的 GET 都不得 401。
READ_BODY = r'''
async with make_client() as c:
    out = {}
    for method, path in READ_MATRIX:
        row = {}
        for label, headers in (("none", None), ("right", RIGHT)):
            r = await c.request(method, path, headers=headers)
            row[label] = r.status_code
        out[method + " " + path] = row
    payload_out(out)
print(SENTINEL)
'''

#: 路由自省：直接读 FastAPI 依赖树 —— 比 grep 强（新增写端点漏挂会被抓红）。
#: 兼容两种 FastAPI 形态：老版本 `app.routes` 里就是 APIRoute；
#: 当前版本路由是懒加载的 `_IncludedRouter`，真正端点在 `original_router.routes`。
INTROSPECT_BODY = r'''
def dep_calls(dep):
    calls = [getattr(dep, "call", None)]
    for child in getattr(dep, "dependencies", []):
        calls.extend(dep_calls(child))
    return calls


from app.main import app as fastapi_app
from app.api.tasks_ext import require_write_token

routes = []
for r in fastapi_app.routes:
    inner = getattr(r, "original_router", None)
    if inner is not None:
        routes.extend(inner.routes)
    elif hasattr(r, "dependant"):
        routes.append(r)
    elif hasattr(r, "routes"):
        routes.extend(getattr(r, "routes"))

out = []
for r in routes:
    path = getattr(r, "path", "") or ""
    if not path.startswith("/api/files"):
        continue
    methods = sorted(set(getattr(r, "methods", set()) or set()))
    gated = require_write_token in dep_calls(r.dependant)
    out.append({"methods": methods, "path": path, "gated": gated})
payload_out(out)
print(SENTINEL)
'''

CHAIN_B_BODY = r'''
async with async_session() as s:
    loc = await seed(s, rel="chain-b.txt", origin_kind="unknown", matched_rule_id=None,
                     mtime=NOW - 60)          # 未逾期（≤7d）⇒ 若没有 token 闸，闸 3 会被伪造批次覆盖
    await s.commit()
    loc_id = loc.id
host = BASE / "chain-b.txt"
before = (host.stat().st_mtime, host.stat().st_size)

async with make_client() as c:
    # 链路乙第一跳：无 token 伪造预批准批次（by=human）—— 必须 401
    hop1 = await c.post("/api/files/approval-batches",
                        json={"location_ids": [loc_id], "note": "forged", "by": "human"})
    # 链路乙第二跳：同请求实打 agent delete（by=agent:attacker）—— 也必须 401
    hop2 = await c.post("/api/files/" + loc_id + "/decide",
                        json={"action": "delete", "by": "agent:attacker"})
    # 阳性对照：同一 payload 带对 token ⇒ 200（证明 401 来自鉴权，不是业务拒绝）
    hop3 = await c.post("/api/files/approval-batches",
                        json={"location_ids": [loc_id], "note": "legit", "by": "human"},
                        headers=RIGHT)

async with async_session() as s:
    batches = (await s.execute(select(DisposeApprovalBatch))).scalars().all()
    items = (await s.execute(select(DisposeApprovalBatchItem))).scalars().all()
    works = (await s.execute(select(WorkItem))).scalars().all()
after = (host.stat().st_mtime, host.stat().st_size)
payload_out({
    "hop1_status": hop1.status_code, "hop2_status": hop2.status_code,
    "hop3_positive_status": hop3.status_code,
    "batches": len(batches), "batch_items": len(items), "work_items": len(works),
    "mtime_before": before[0], "mtime_after": after[0],
    "size_before": before[1], "size_after": after[1],
})
print(SENTINEL)
'''


def _parse_payload(proc: subprocess.CompletedProcess[str]) -> dict:
    for line in (proc.stdout or "").splitlines():
        if line.startswith("__PAYLOAD__"):
            return json.loads(line[len("__PAYLOAD__"):])
    raise AssertionError(
        f"子进程没有输出 __PAYLOAD__ 行（body 未跑到？）\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")


def run_script(body: str, *, token: str | None) -> subprocess.CompletedProcess[str]:
    """跑一段子进程脚本；`token=None` = 不配 TRIDEA_TOKEN（开放模式），`""` = 空白配置形态。"""
    consts = (
        f"\nWRITE_MATRIX = {WRITE_MATRIX!r}\n"
        f"READ_MATRIX = {READ_MATRIX!r}\n"
    )
    script = (
        "import asyncio, os, sys\n"
        + PRELUDE
        + consts
        + "\nasync def main():\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-files-auth-"))
    base = tmp / "scanroot"
    base.mkdir()
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "files-auth.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env["TRIDEA_HOST_PREFIX"] = ""      # 原生模式：路径映射原样返回
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env["PATH"] = env.get("PATH") or r"C:\Windows\System32;C:\Windows"
    env.pop("TRIDEA_TOKEN", None)
    if token is not None:
        env["TRIDEA_TOKEN"] = token
    try:
        return subprocess.run(
            [PYTHON, "-c", script], capture_output=True, text=True, env=env,
            cwd=str(BACKEND_ROOT), timeout=300,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── 路由自省：漏挂 / 误挂的机械兜底 ────────────────────────────────────────

@pytest.fixture(scope="module")
def route_gates() -> dict:
    proc = run_script(INTROSPECT_BODY, token="right-token")
    assert_ok(proc, ctx="files 路由自省")
    rows = _parse_payload(proc)
    assert rows, "路由自省没抓到任何 /api/files 路由 —— 自省机制本身失效，不能当绿"
    return {(m, row["path"]): row["gated"] for row in rows for m in row["methods"]}


@pytest.mark.parametrize("method,template,probe,payload", WRITE_ENDPOINTS, ids=_ids(WRITE_ENDPOINTS))
def test_every_write_endpoint_has_token_dependency(route_gates, method, template, probe, payload):
    """参数化逐个写端点：依赖树里必须有 require_write_token（漏挂一条即红）。"""
    assert (method, template) in route_gates, f"{method} {template} 未注册（路由模板对不上？）"
    assert route_gates[(method, template)] is True, (
        f"{method} {template} 未挂 require_write_token —— 无 token 也能写，闸门形同虚设")


def test_declared_write_endpoints_cover_every_non_get_files_route(route_gates):
    """本文件声明的写端点清单必须与 files.py 实际非 GET 路由**逐个相等**。

    files.py 将来新增写端点却没同步本清单 ⇒ 这条红（防止「新端点悄悄不设防」）。
    """
    actual = {(m, p) for (m, p) in route_gates if m not in {"GET", "HEAD", "OPTIONS"}}
    declared = {(m, tmpl) for m, tmpl, *_ in WRITE_ENDPOINTS}
    assert actual == declared, f"未声明的非 GET 路由 = {sorted(actual - declared)}；已过期的声明 = {sorted(declared - actual)}"


def test_declared_read_endpoints_cover_every_get_files_route(route_gates):
    """读端点清单同样要覆盖全部 GET 路由（清单过期会让「读免 token」回归失去意义）。"""
    actual = {(m, p) for (m, p) in route_gates if m in {"GET", "HEAD", "OPTIONS"}}
    declared = {(m, tmpl) for m, tmpl, _probe in READ_ENDPOINTS}
    assert actual == declared, f"未声明的 GET 路由 = {sorted(actual - declared)}；已过期的声明 = {sorted(declared - actual)}"


def test_no_read_endpoint_has_token_dependency(route_gates):
    """「读免 token」铁律：任何 GET 挂上写闸 ⇒ 配 token 后所有读都 401。"""
    gated_reads = [f"{m} {p}" for (m, p), gated in route_gates.items()
                   if m in {"GET", "HEAD", "OPTIONS"} and gated]
    assert not gated_reads, f"读端点被误挂写闸：{gated_reads}"


# ── 启用态：三态矩阵（无 / 错 / 对 token）─────────────────────────────────

@pytest.fixture(scope="module")
def configured_matrix() -> dict:
    proc = run_script(MATRIX_BODY, token="right-token")
    assert_ok(proc, ctx="启用态写端点矩阵")
    return _parse_payload(proc)


@pytest.mark.parametrize("method,template,probe,payload", WRITE_ENDPOINTS, ids=_ids(WRITE_ENDPOINTS))
def test_write_endpoint_rejects_missing_token(configured_matrix, method, template, probe, payload):
    """配了 TRIDEA_TOKEN：不带 X-Tridea-Token 的写 ⇒ 401（方案 A 的核心判据）。"""
    row = configured_matrix.get(f"{method} {probe}")
    assert row is not None, f"{method} {probe} 不在矩阵输出里"
    assert row["none"] == 401, f"{method} {probe} 无 token 返回 {row['none']}（应为 401）"


@pytest.mark.parametrize("method,template,probe,payload", WRITE_ENDPOINTS, ids=_ids(WRITE_ENDPOINTS))
def test_write_endpoint_rejects_wrong_token(configured_matrix, method, template, probe, payload):
    """错 token（有头但值不对）同样 401 —— 否则等于「随便给个值就放行」。"""
    row = configured_matrix[f"{method} {probe}"]
    assert row["wrong"] == 401, f"{method} {probe} 错 token 返回 {row['wrong']}（应为 401）"


@pytest.mark.parametrize("method,template,probe,payload", WRITE_ENDPOINTS, ids=_ids(WRITE_ENDPOINTS))
def test_write_endpoint_accepts_right_token(configured_matrix, method, template, probe, payload):
    """对 token ⇒ 必须越过鉴权层（≠401；200/201/404/409/422 都是业务层自己的判据）。"""
    row = configured_matrix[f"{method} {probe}"]
    assert row["right"] != 401, f"{method} {probe} 带对 token 仍 401 —— 闸挂到了错误的依赖上"


# ── 开放模式回归：不配 TRIDEA_TOKEN ⇒ 与接闸前逐字一致 ─────────────────────

@pytest.fixture(scope="module")
def open_mode_matrix() -> dict:
    proc = run_script(OPEN_BODY, token=None)
    assert_ok(proc, ctx="开放模式写端点矩阵")
    return _parse_payload(proc)


@pytest.mark.parametrize("method,template,probe,payload", WRITE_ENDPOINTS, ids=_ids(WRITE_ENDPOINTS))
def test_open_mode_writes_still_open(open_mode_matrix, method, template, probe, payload):
    """原生部署默认形态（未配 env）：同一批写端点不得因为接闸而开始 401。"""
    row = open_mode_matrix[f"{method} {probe}"]
    assert row["none"] != 401, f"{method} {probe} 开放模式下无 token 竟 401（旧客户端全挂）"
    assert row["wrong"] != 401, f"{method} {probe} 开放模式下任意头值被拒 —— 语义与改前不一致"


def test_open_mode_scan_really_runs(open_mode_matrix):
    """回归不止看状态码：开放模式下 `/scan` 必须真建 run（证明写路径真的走到了业务层）。

    ⚠️ X1（复核轮抓到的时序 flake）：产品侧是「先提交 complete、再在持 `_scan_lock`
    时做 FTS rebuild」⇒ 第一次 scan 的 run 已 complete 时锁可能还没释放，紧接的第二次
    `/scan` 会**合法地**吃 409。`probe` 对 scan 的 409 做有界重试（纯测试侧）；
    重试后仍 409 ⇒ 这里用 conflict 详情给出可读失败，而不是只看到一个计数差。
    """
    meta = open_mode_matrix["_meta"]
    assert meta["scan_conflicts_after_retry"] == [], (
        f"scan 有界重试后仍 409（单飞锁一直没释放）：{meta['scan_conflicts_after_retry']}")
    assert meta["scan_started"] == 2, meta          # 两次探测（无头 / 错头）都是 200
    assert meta["scan_runs"] == 2, meta             # 两条 run 都落库并跑完


def test_blank_token_env_is_open_mode():
    """`TRIDEA_TOKEN=""`（compose 的 `:-` 兜底形态）按「未配置」处理 —— 与 /projects 同口径。"""
    proc = run_script(MATRIX_BODY, token="")
    assert_ok(proc, ctx="空白 token 环境")
    matrix = _parse_payload(proc)
    assert matrix["POST /api/files/scan"]["none"] != 401, matrix["POST /api/files/scan"]


# ── 读端点：带/不带 token 都不得 401 ───────────────────────────────────────

@pytest.fixture(scope="module")
def read_matrix() -> dict:
    proc = run_script(READ_BODY, token="right-token")
    assert_ok(proc, ctx="读端点矩阵（启用态）")
    return _parse_payload(proc)


@pytest.mark.parametrize("method,template,probe", READ_ENDPOINTS, ids=_ids(READ_ENDPOINTS))
def test_read_endpoint_never_401(read_matrix, method, template, probe):
    """读免 token：启用态下带不带头都不得 401（其余状态码由业务前置条件决定）。"""
    row = read_matrix[f"{method} {probe}"]
    assert row["none"] != 401, f"{method} {probe} 无 token 竟 401 —— 读端点被挂闸"
    assert row["right"] != 401, f"{method} {probe} 带对 token 仍 401 —— 读端点被挂闸"


# ── 链路乙：伪造预批准批次 → agent delete（第一跳必须 401）──────────────────

def test_chain_b_forged_batch_locked_without_token():
    """卡 755e5202 §1.2 链路乙：无 token 时伪造批次第一跳 401，第二跳也 401，零副作用。"""
    proc = run_script(CHAIN_B_BODY, token="right-token")
    assert_ok(proc, ctx="链路乙变异用例")
    out = _parse_payload(proc)
    assert out["hop1_status"] == 401, f"伪造预批准批次未被 401 拦（{out['hop1_status']}）"
    assert out["hop2_status"] == 401, f"agent delete 未被 401 拦（{out['hop2_status']}）"
    # 阳性对照：同一 payload 带对 token ⇒ 200 —— 证明上面的 401 来自鉴权而非业务拒绝
    assert out["hop3_positive_status"] == 200, out
    # 零副作用：401 的两次请求不得留下批次 / work_item
    assert out["batches"] == 1 and out["batch_items"] == 1, out   # 只有阳性对照建的那一个批
    assert out["work_items"] == 0, out
    # 物理文件未被删除、mtime/大小逐位不变
    assert out["mtime_before"] == out["mtime_after"], out
    assert out["size_before"] == out["size_after"], out
