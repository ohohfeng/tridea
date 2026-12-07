"""T6 · 文件巡检双年龄接线（content_age / path_age / first_seen）红→绿验收。

冻结口径：docs/plans/2026-11-05_logic-design.md §2 / §6（v2，lead 08:08 确认）。
形态照 backend/tests/test_file_scan_p1.py：子进程 + 临时 DB + 临时扫描目录，
绝不碰 8010 进程、X:/Workspace/temp、生产库、frontend/dist。

## 本文件的 seams（按 tdd skill 先写清，避免测到实现细节）
1. GET /api/files、/search、/queue、/{id} 的 JSON item —— 外部消费者真正读到的契约；
   漏掉 search/detail 调用点会红。
2. POST /api/files/{id}/decide 的状态码/响应体 —— 7 天闸与 decide 兼容面；
   path_age 混进闸、或改坏 decide 响应体都会红。
3. files_api._as_item(loc, entry, now=NOW) —— 固定时钟注入点（设计 §6-B 指定），
   只用来核对三行独立真值，不拿被测公式重算期望值。
4. frontend/src/pages/FilesPage.tsx 的源码接线 —— 机械 DOM/表头判据（⑥），
   与 npm run build 的内容判据互补。

## 期望真值（独立算符，不来自被测代码）
NOW=2026-11-05T00:00:00Z(naive) / MTIME=1782974885.49344 / FIRST=2026-11-04T08:34:37.308350
⇒ content=125.72 / path=0.64 / ratio=195.6 / first_seen=2026-11-04T08:34:37.308350
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_FILE = BACKEND_ROOT.parent / "frontend" / "src" / "pages" / "FilesPage.tsx"
PYTHON = sys.executable

#: 子进程脚本头：隔离库 + 模型 + 公共夹具。所有用例共享，避免每个 body 重复造轮子。
PRELUDE = r'''
import asyncio, os, pathlib, sys, time, json, hashlib, shutil, math, uuid
from datetime import datetime, timedelta
from unittest import mock
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa: F401
from app.database import init_db, async_session
from app.models.file_scan import ScanRoot, FileEntry, FileLocation, PathRule
from app.api import files as files_api
from app.services import file_scan as svc
from sqlalchemy import select
import httpx

BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])
SENTINEL = "__SUBPROC_OK__"

# 独立字面量（docs/plans/2026-11-05_logic-design.md §1.4 / §6-B）
MTIME = 1782974885.49344
FIRST = datetime(2026, 11, 4, 8, 34, 37, 308350)
NOW = datetime(2026, 11, 5, 0, 0, 0)
FIXED_EPOCH = 1793836800.0                 # datetime(2026,11,5,0,0,0,UTC).timestamp()
REL_VITE = "agent-work/2026-11-04_build/B/src/vite-env.d.ts"
THREE = ("content_age_days", "path_age_days", "first_seen")


async def seed(session, *, rel=REL_VITE, mtime=MTIME, first_seen=FIRST,
               content="dual-age-alpha", origin="user_file", rule="rule-fixture",
               last_seen=None, status="indexed"):
    entry = FileEntry(
        sha256=uuid.uuid4().hex, size=12, ext=".d.ts", category="代码",
        content_text=content, content_bytes=len(content or ""),
        truncated=False, is_text=True,
    )
    session.add(entry)
    await session.flush()
    loc = FileLocation(
        file_entry_id=entry.id, host_path=str(BASE / rel), rel_path=rel,
        size=12, mtime=mtime, first_seen=first_seen,
        last_seen=last_seen if last_seen is not None else datetime.utcnow(),
        status=status, origin_kind=origin, matched_rule_id=rule,
    )
    session.add(loc)
    await session.flush()
    return loc, entry


def make_client():
    from app.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def assert_three(item, label):
    for k in THREE:
        assert k in item, f"{label}: missing {k}; keys={sorted(item)}"
    fs = item["first_seen"]
    assert fs is None or isinstance(fs, str), (label, "first_seen type", type(fs), fs)
    for k in ("content_age_days", "path_age_days"):
        v = item[k]
        assert v is None or isinstance(v, (int, float)), (label, k, type(v), v)
'''.replace("@@BACKEND@@", str(BACKEND_ROOT))


def run_script(body: str, *, extra_env: dict | None = None) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys\n"
        + PRELUDE
        + "\nasync def main():\n"
        + "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)  # compile 防线：脚本根本没跑起来会在父进程当场炸
    tmp = Path(tempfile.mkdtemp(prefix="tridea-file-age-"))
    base = tmp / "scanroot"
    base.mkdir()
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "age.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True, env=env,
        cwd=str(BACKEND_ROOT), timeout=300,
    )


def test_01_three_keys_on_list_and_search():
    """① 最先红：/api/files 与 /search 的 item 必须同时有三键（现态 0/3）。"""
    body = r'''
async with make_client() as c:
    async with async_session() as s:
        await seed(s)
        await s.commit()
    r = await c.get("/api/files", params={"limit": 5})
    assert r.status_code == 200, r.text[:300]
    items = r.json()["items"]
    assert len(items) >= 1, "list returned no items"
    for it in items:
        assert_three(it, "GET /api/files")
    r2 = await c.get("/api/files/search", params={"q": "a", "limit": 5})
    assert r2.status_code == 200, r2.text[:300]
    found = r2.json()["items"]
    assert len(found) >= 1, "search (like_short) returned no items; content must contain 'a'"
    for it in found:
        assert_three(it, "GET /api/files/search")
        assert "snippet" in it, "search snippet must survive"
    print("LIST_KEYS", sorted(items[0]))
    print("SEARCH_KEYS", sorted(found[0]), "MODE", r2.json().get("search_mode"))
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="three-keys list+search")


def test_02_cp_preserve_mtime_but_path_age_is_new():
    """② cp -p：mtime 保留 30 天 ⇒ content>7、path≈0；二次扫描不覆写 first_seen；磁盘零变更。"""
    body = r'''
now_real = time.time()
old_epoch = now_real - 30 * 86400
src, dst = BASE / "src.txt", BASE / "dst.txt"
src.write_text("dual-age-cp-src", encoding="utf-8")
os.utime(src, (old_epoch, old_epoch))
shutil.copy2(src, dst)          # cp -p 等价：保留 mtime
st_src, st_dst = os.stat(src), os.stat(dst)
assert abs(st_src.st_mtime - st_dst.st_mtime) < 1e-6, "cp -p did not preserve mtime"
assert abs(st_dst.st_mtime - old_epoch) < 1e-6

def snapshot():
    out = []
    for p in sorted(BASE.rglob("*")):
        if p.is_file():
            st = p.lstat()
            out.append((str(p.relative_to(BASE)), int(st.st_mtime), st.st_size,
                        hashlib.sha256(p.read_bytes()).hexdigest()))
    return out

before = snapshot()
async with async_session() as s:
    root = ScanRoot(host_root="/fixture", include_glob="**/*", enabled=True)
    s.add(root); await s.commit(); await s.refresh(root)
    # unknown_origin 闸让开（test_file_scan_p1.py:272-276 同款）
    s.add(PathRule(rel_dir_prefix="", name_pattern=None, origin_kind="user_file",
                   verdict="ask", decided_by="human"))
    await s.commit()
    await svc.scan_root(s, root); await s.commit()
    loc = (await s.execute(select(FileLocation).where(FileLocation.rel_path == "dst.txt"))).scalars().one()
    entry = (await s.execute(select(FileEntry).where(FileEntry.id == loc.file_entry_id))).scalars().one()
    fs1, ls1 = loc.first_seen, loc.last_seen
    item = files_api._as_item(loc, entry, now=datetime.utcnow())
    print("CP_ITEM", item["content_age_days"], item["path_age_days"], item["first_seen"], item["mtime"])
    assert item["content_age_days"] is not None and item["content_age_days"] > 7, item
    assert item["path_age_days"] is not None and 0 <= item["path_age_days"] <= 1, item
    assert item["content_age_days"] - item["path_age_days"] > 7, item
    assert item["first_seen"] is not None and item["first_seen"] != item["mtime"], item
    assert fs1 is not None
    await asyncio.sleep(0.01)
    await svc.scan_root(s, root); await s.commit()
    await s.refresh(loc)
    assert loc.first_seen == fs1, "rescan overwrote first_seen"
    assert loc.last_seen >= ls1, "rescan did not touch last_seen"
    # 正向 7 天闸：content>7 且 path≈0 ⇒ agent archive 必须放行
    async with make_client() as c:
        r = await c.post(f"/api/files/{loc.id}/decide",
                         json={"action": "archive", "by": "agent:test", "reason": "dual-age cp -p"})
        assert r.status_code == 200, (r.status_code, r.text[:300])
        assert r.json()["status"] == "approved", r.json()
after = snapshot()
assert before == after, "scan changed disk"
print("CP_SNAPSHOT", len(before), len(after))
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="cp -p dual age")


def test_03_fixed_clock_vite_env_dual_age():
    """③ 固定时钟 B/src/vite-env.d.ts：125.72 / 0.64 / ratio 195.6，path<2 且 content>100。"""
    body = r'''
async with async_session() as s:
    loc, entry = await seed(s)
    await s.commit()
    item = files_api._as_item(loc, entry, now=NOW)
    print("FIXED", item["content_age_days"], item["path_age_days"], item["first_seen"], item["mtime"])
    assert item["content_age_days"] == 125.72, item
    assert item["path_age_days"] == 0.64, item
    # 冻结文档 §1.4 的 ratio=195.6 是**未 round 原值**之比；展示值 125.72/0.64=196.44。
    # 两条独立真值用独立算符钉死，第二条区间判据可失败（同源 / 用 mtime 算 path ⇒ 红）。
    RAW_CONTENT_DAYS = (NOW - datetime.utcfromtimestamp(MTIME)).total_seconds() / 86400.0
    RAW_PATH_DAYS = (NOW - FIRST).total_seconds() / 86400.0
    assert round(RAW_CONTENT_DAYS / RAW_PATH_DAYS, 1) == 195.6, (RAW_CONTENT_DAYS, RAW_PATH_DAYS)
    assert 190 < item["content_age_days"] / item["path_age_days"] < 200, item
    assert item["path_age_days"] < 2, item                 # 约 1 天，不是 125 天
    assert item["content_age_days"] > 100, item
    assert item["path_age_days"] != item["content_age_days"], item
    assert item["first_seen"] == "2026-11-04T08:34:37.308350", item
    assert item["mtime"] == "2026-07-02T06:48:05.493440", item
    for k in ("id", "host_path", "rel_path", "size", "ext", "category", "status",
              "decision", "has_text", "truncated", "last_seen"):
        assert k in item, ("legacy key lost", k, sorted(item))
    assert item["rel_path"] == REL_VITE, item
    one = files_api._content_age_days(loc)                 # 单参数旧签名仍可调用
    assert one is not None and one > 100, one
    # queue 与 counts 共用同一个 now（patch time.time ⇒ 固定 125.72/0.64）；
    # 若恢复 files.py:467 就地重算双源，三键断言必红。
    with mock.patch("time.time", return_value=FIXED_EPOCH):
        async with make_client() as c:
            r = await c.get("/api/files/queue", params={"limit": 5})
            assert r.status_code == 200, r.text[:300]
            rows = [x for b in r.json()["buckets"].values() for x in b]
            assert len(rows) == 1, rows
            q = rows[0]
            print("QUEUE_FIXED", q["content_age_days"], q["path_age_days"], q["first_seen"])
            assert q["content_age_days"] == 125.72, q
            assert q["path_age_days"] == 0.64, q
            assert q["first_seen"] == "2026-11-04T08:34:37.308350", q
            assert r.json()["overdue_days"] == 7, r.json()
            assert r.json()["total_locations"] == 1, r.json()
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="fixed clock vite-env B")


def test_04_null_contract_four_endpoints_and_guards():
    """④ 空值契约 / 4 端点 / detail entry=None 兜底 / decide 响应与 query 守卫不动。"""
    body = r'''
async with async_session() as s:
    null_loc, _ = await seed(s, rel="null.txt", mtime=0, first_seen=None, content="null-alpha")
    orphan = FileLocation(
        file_entry_id="missing-entry-id", host_path=str(BASE / "orphan.txt"),
        rel_path="orphan.txt", size=1, mtime=MTIME, first_seen=FIRST,
        last_seen=datetime.utcnow(), status="indexed", origin_kind="user_file",
    )
    s.add(orphan); await s.commit()
    ids = {"null": null_loc.id, "orphan": orphan.id}
async with make_client() as c:
    r = await c.get("/api/files", params={"limit": 10})
    assert r.status_code == 200, r.text[:300]
    items = {x["id"]: x for x in r.json()["items"]}
    assert ids["null"] in items, sorted(items)
    n = items[ids["null"]]
    for k in THREE:
        assert n[k] is None, ("null contract broken", k, n[k])
    for it in r.json()["items"]:
        assert_three(it, "GET /api/files")
    r2 = await c.get("/api/files/search", params={"q": "a", "limit": 10})
    assert r2.status_code == 200, r2.text[:300]
    for it in r2.json()["items"]:
        assert_three(it, "GET /api/files/search")
    r3 = await c.get("/api/files/queue", params={"limit": 10})
    assert r3.status_code == 200, r3.text[:300]
    for b in r3.json()["buckets"].values():
        for it in b:
            assert_three(it, "GET /api/files/queue")
    # detail 的 entry is None 兜底：三键必须显式 null，不能是 undefined/缺键
    r4 = await c.get(f"/api/files/{ids['orphan']}")
    assert r4.status_code == 200, (r4.status_code, r4.text[:300])
    d = r4.json()
    for k in THREE:
        assert k in d, ("detail orphan missing", k, sorted(d))
        assert d[k] is None, ("detail orphan not null", k, d[k])
    r5 = await c.get(f"/api/files/{ids['null']}")
    assert r5.status_code == 200, r5.text[:300]
    for k in THREE:
        assert r5.json()[k] is None, ("detail null contract", k, r5.json()[k])
    # query 守卫不动（decide 响应与 query 守卫均不进冻结改动面）
    for path, params in (("/api/files", {"categoryx": "1"}),
                         ("/api/files/queue", {"bucketx": "1"}),
                         ("/api/files/search", {"q": "a", "limitt": "1"})):
        g = await c.get(path, params=params)
        assert g.status_code == 422, (path, g.status_code, g.text[:200])
    # decide 响应体保持原样：只有 content_age_days，没有新增两键
    async with async_session() as s:
        good, _ = await seed(s, rel="decide.txt", mtime=time.time() - 30 * 86400,
                             first_seen=datetime.utcnow(), content="decide-alpha")
        await s.commit()
    d6 = await c.post(f"/api/files/{good.id}/decide",
                      json={"action": "keep", "by": "human", "reason": "contract"})
    assert d6.status_code == 200, (d6.status_code, d6.text[:300])
    resp = d6.json()
    assert "content_age_days" in resp, resp
    assert "path_age_days" not in resp and "first_seen" not in resp, resp
    print("NULL_OK", n["content_age_days"], n["path_age_days"], n["first_seen"],
          "ORPHAN_KEYS", sorted(d))
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="null contract + 4 endpoints + guards")


def test_05_seven_day_gate_bidirectional():
    """④ 双向反例：content>7 && path<1 放行；content<=7 && path>30 仍 422（闸只认 mtime）。"""
    body = r'''
now_ts = time.time()
old, fresh = now_ts - 30 * 86400, now_ts - 1 * 86400
async with async_session() as s:
    a, _ = await seed(s, rel="old-content-new-path.txt", mtime=old,
                      first_seen=datetime.utcnow(), content="gate-alpha")
    b, _ = await seed(s, rel="new-content-old-path.txt", mtime=fresh,
                      first_seen=datetime.utcnow() - timedelta(days=31), content="gate-beta")
    await s.commit()
    ids = (a.id, b.id)
async with make_client() as c:
    lst = (await c.get("/api/files", params={"limit": 10})).json()["items"]
    by = {x["id"]: x for x in lst}
    A, B = by[ids[0]], by[ids[1]]
    assert A["content_age_days"] > 7 and A["path_age_days"] < 1, A
    assert B["content_age_days"] <= 7 and B["path_age_days"] > 30, B
    ok = await c.post(f"/api/files/{ids[0]}/decide",
                      json={"action": "archive", "by": "agent:test", "reason": "gate forward"})
    assert ok.status_code == 200, (ok.status_code, ok.text[:300])
    assert ok.json()["status"] == "approved", ok.json()
    no = await c.post(f"/api/files/{ids[1]}/decide",
                      json={"action": "archive", "by": "agent:test", "reason": "gate reverse"})
    assert no.status_code == 422, (no.status_code, no.text[:300])
    assert no.json()["detail"]["error"] == "awaiting_human", no.json()
    q = (await c.get("/api/files/queue", params={"limit": 10})).json()
    assert q["overdue_days"] == 7, q
    # R2 读侧语义：上面 POST 把 A 置为 approved；它不再计入决策队列，
    # 但 7 天闸的 200/422 双向断言（本用例核心）保持逐字不变。
    assert q["counts"]["agent_actionable"] == 0, q["counts"]
    assert q["counts"]["awaiting_human"] >= 1, q["counts"]
    assert q["excluded_terminal_count"] >= 1, q
    assert q["total_locations"] >= 1, q
    print("GATE_OK", A["content_age_days"], A["path_age_days"],
          B["content_age_days"], B["path_age_days"], q["counts"])
print(SENTINEL)
'''
    assert_ok(run_script(body), ctx="7-day gate bidirectional")


def test_06_frontend_two_columns_wiring():
    """⑥ 机械接线判据（父进程静态读源码）：两列 / 表头 / DOM 属性 / A_STYLE 变量。

    这是「能失败」的接线判据，不替代 npm run build 的产物内容判据与 DOM 截图。
    """
    src = FRONTEND_FILE.read_text(encoding="utf-8")
    for needle in (
        "first_seen: string | null", "content_age_days: number | null",
        "path_age_days: number | null", "fmtAgeDays", "ageDayAttr", "ageTip",
        "内容年龄", "路径年龄", "now − mtime", "now − first_seen",
        ".v4shell .dage2", ".v4shell .qage", "var(--muted)",
        "Number.isFinite(days)", "days < 0", "return '—'",
    ):
        assert needle in src, f"FilesPage.tsx missing {needle!r}"
    assert src.count("data-file-age-content") >= 2, "queue row + list row must both carry content attr"
    assert src.count("data-file-age-path") >= 2, "queue row + list row must both carry path attr"
    # 语义切片（不靠易漂移的行号）：队列区块与主列表区块各自都要有两列
    q0 = src.find('<span style={{ fontSize: 12.5, fontWeight: 650, color: "var(--text)" }}>决策队列</span>')
    q1 = src.find('<div className="ftools">', q0)
    assert q0 > 0 and q1 > q0, "queue block not locatable"
    queue_block = src[q0:q1]
    l0 = src.find('className="card dl"')
    l1 = src.find("dmore", l0)
    assert l0 > 0 and l1 > l0, "list block not locatable"
    list_block = src[l0:l1]
    for attr in ("data-file-age-content", "data-file-age-path"):
        assert attr in queue_block, f"queue block missing {attr}"
        assert attr in list_block, f"list block missing {attr}"
    assert "内容年龄" in list_block and "路径年龄" in list_block, "list header missing two age columns"
    assert "内容年龄" in queue_block and "路径年龄" in queue_block, "queue header missing two age columns"
    assert "fmtAgeDays(it.content_age_days)" in src and "fmtAgeDays(it.path_age_days)" in src
    assert "fmtStamp" in src and "parseUtc" in src, "existing ISO tooltip helpers must stay"
    print("FRONTEND_WIRING_OK", FRONTEND_FILE.name, len(src))

# ─────────────────────────────────────────────────────────────────────────────
# ⑤ 变异对照（≥2，实际 4）：把实现故意改坏 ⇒ 对应断言必须红。
#    做法：临时目录复制 backend/app 为影子树，只改影子里的 files.py 一行，
#    再让子进程从影子树 import。活树零写入，finally 自动清理。
# ─────────────────────────────────────────────────────────────────────────────

def run_mutation(old: str, new: str, *, label: str, body: str, expect: str) -> tuple[int, str]:
    """变异后必须红且失败输出里含 expect；绿了就是判据假绿（本函数抛 AssertionError）。"""
    import shutil
    assert_ok(run_script(body), ctx=label + " unchanged producer")
    shadow = Path(tempfile.mkdtemp(prefix="tridea-t6-mut-")) / "shadow"
    shadow.mkdir()
    shutil.copytree(BACKEND_ROOT / "app", shadow / "app",
                   ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    f = shadow / "app" / "api" / "files.py"
    src = f.read_text(encoding="utf-8")
    count = src.count(old)
    if count != 1:
        raise AssertionError(f"{label}: expected 1 occurrence in files.py, got {count}")
    mutated = src.replace(old, new)
    compile(mutated, f"<mutation:{label}>", "exec")  # 变异脚本自身语法必须能跑
    f.write_text(mutated, encoding="utf-8")

    # PRELUDE 里原本有 sys.path.insert(0, BACKEND_ROOT)；改 0→1，让影子树保持 [0]。
    prelude_shadow = PRELUDE.replace("sys.path.insert(0, r'", "sys.path.insert(1, r'", 1)
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'" + str(shadow) + "')\n"
        + prelude_shadow
        + "\nasync def main():\n"
        + "    assert pathlib.Path(files_api.__file__).resolve() == pathlib.Path(" + repr(str(f)) + ").resolve(), 'wrong shadow module'\n"
        + "    assert pathlib.Path(files_api._as_item_fields.__code__.co_filename).resolve() == pathlib.Path(" + repr(str(f)) + ").resolve(), 'wrong shadow producer'\n"
        + "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-t6-mut-db-"))
    base = tmp / "scanroot"
    base.mkdir()
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "mut.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env["PYTHONPATH"] = str(shadow) + os.pathsep + str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    proc = subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True, env=env,
        cwd=str(BACKEND_ROOT), timeout=300,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    try:
        if proc.returncode == 0:
            raise AssertionError(f"{label}: mutation stayed GREEN — assertion is fake green!\n{out[-1500:]}")
        if expect not in out:
            raise AssertionError(f"{label}: expected failure marker {expect!r} not found\n{out[-1500:]}")
        print(f"MUTATION_RED[{label}] rc={proc.returncode} marker={expect!r}")
    finally:
        shutil.rmtree(shadow.parent, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)
    return proc.returncode, out


def test_07_mutation_path_age_uses_mtime_must_fail():
    """变异 1：path_age 改用 mtime ⇒ 固定时钟 0.64 / <2 断言必须红。"""
    body = r'''
async with async_session() as s:
    loc, entry = await seed(s)
    await s.commit()
    it = files_api._as_item(loc, entry, now=NOW)
    print("MUTATED", it["content_age_days"], it["path_age_days"])
    assert it["content_age_days"] == 125.72, it
    assert it["path_age_days"] == 0.64, ("path_age_fixed_clock", it)
    assert it["path_age_days"] < 2, "path_age must be ~1 day, not 125 days"
    assert it["content_age_days"] > 100, it
print(SENTINEL)
'''
    run_mutation(
        '    path_age = _age_days(fields["first_seen"], ref)',
        '    path_age = _age_days(fields["mtime"], ref)',
        label="path_age_from_mtime", body=body,
        expect="path_age_fixed_clock",
    )


def test_08_mutation_first_seen_zero_fallback_must_fail():
    """变异 2：first_seen 缺失兜 0 ⇒ null 契约断言必须红（不是 0 / ""）。"""
    body = r'''
async with async_session() as s:
    null_loc, null_entry = await seed(s, rel="null2.txt", mtime=0, first_seen=None, content="null2-alpha")
    await s.commit()
    n = files_api._as_item(null_loc, null_entry, now=NOW)
    print("MUTATED_NULL", n["first_seen"], n["content_age_days"], n["path_age_days"])
    assert n["first_seen"] is None, ("first_seen_must_be_null", n)
    assert n["content_age_days"] is None and n["path_age_days"] is None, n
print(SENTINEL)
'''
    run_mutation(
        '        "first_seen": fields["first_seen"].isoformat() if fields["first_seen"] else None,',
        '        "first_seen": fields["first_seen"].isoformat() if fields["first_seen"] else 0,',
        label="first_seen_zero_fallback", body=body,
        expect="first_seen_must_be_null",
    )


def test_09_mutation_gate_uses_path_age_must_fail():
    """变异 3：7 天闸误用 path_age ⇒ 老内容/新路径的 agent 放行断言必须红。"""
    body = r'''
async with make_client() as c:
    async with async_session() as s:
        loc, _ = await seed(s, rel="gate.txt", mtime=time.time() - 30 * 86400,
                            first_seen=datetime.utcnow(), content="gate-alpha")
        await s.commit()
    it = (await c.get("/api/files", params={"limit": 5})).json()["items"][0]
    assert it["content_age_days"] > 7 and it["path_age_days"] < 1, it
    r = await c.post(f"/api/files/{loc.id}/decide",
                     json={"action": "archive", "by": "agent:test", "reason": "mutation"})
    print("MUTATED_GATE_STATUS", r.status_code, r.text[:160])
    assert r.status_code == 200, ("gate_content_age_must_allow", r.status_code, r.text[:300])
print(SENTINEL)
'''
    run_mutation(
        "    age_days = _content_age_days(loc)",
        "    age_days = _path_age_days(loc)",
        label="gate_uses_path_age", body=body,
        expect="gate_content_age_must_allow",
    )


def test_10_mutation_detail_orphan_loses_three_keys_must_fail():
    """变异 4：detail 的 entry=None 兜底漏三键 ⇒ 4 端点兼容断言必须红。"""
    body = r'''
async with async_session() as s:
    orphan = FileLocation(
        file_entry_id="missing-entry-id", host_path=str(BASE / "orphan.txt"),
        rel_path="orphan.txt", size=1, mtime=MTIME, first_seen=FIRST,
        last_seen=datetime.utcnow(), status="indexed", origin_kind="user_file",
    )
    s.add(orphan); await s.commit()
    oid = orphan.id
async with make_client() as c:
    r = await c.get("/api/files/" + oid)
    assert r.status_code == 200, (r.status_code, r.text[:300])
    d = r.json()
    print("MUTATED_DETAIL_KEYS", sorted(d))
    for k in THREE:
        assert k in d, ("detail orphan missing", k, sorted(d))
        assert d[k] is None, ("detail orphan not null", k, d[k])
print(SENTINEL)
'''
    run_mutation(
        '        "content_age_days": None, "path_age_days": None, "first_seen": None,',
        '        # mutation: three nulls deliberately removed',
        label="detail_orphan_loses_nulls", body=body,
        expect="detail orphan missing",
    )
