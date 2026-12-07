"""R16 · 图注写入后自动刷新 FTS 源（隔离 ASGI + 临时 DB，红→绿 + 变异）。

不对现役 8010 发真实 POST /scan、不碰 X:/Workspace/tridea-data/tridea.db、不调 LLM。
形态：子进程 + TRIDEA_DB_PATH + httpx.ASGITransport；monkeypatch
file_caption.caption_pass 返回伪造 CaptionStats，避免网络/模型。

真源：docs/plans/2026-11-06_team-round16-plan.md（02:32 自核 / 02:35 Preflight）
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SOURCE = BACKEND_ROOT / "app" / "api" / "files.py"
PYTHON = sys.executable

PRELUDE = r'''
import asyncio, os, sys, uuid, time
from datetime import datetime
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa: F401
from app.database import init_db, async_session
from app.models.file_scan import FileEntry, FileLocation, FileNote, FileScanRun, ScanRoot
from app.services import file_caption, file_scan as fs_service
from sqlalchemy import select, text
import httpx

SENTINEL = "__SUBPROC_OK__"
CAPTION_WORD = "r16uniqvisible"
REDACTED_WORD = "r16uniqredacted"
REBUILD_CALLS = []


async def seed():
    """临时库造图片 + 一条 FTS src（模拟 scan_root 已跑完），不写磁盘图片。"""
    async with async_session() as s:
        root = ScanRoot(host_root="/fixture", include_glob="**/*", enabled=True,
                        first_scan_at=datetime.utcnow(), last_scan_at=datetime.utcnow())
        s.add(root); await s.commit(); await s.refresh(root)
        e = FileEntry(sha256=uuid.uuid4().hex, size=38, ext=".png", category="图片",
                      content_text=None, content_bytes=38, truncated=False, is_text=False)
        s.add(e); await s.flush()
        loc = FileLocation(file_entry_id=e.id, host_path="/fixture/" + e.id[:8] + ".png",
                           rel_path=e.id[:8] + ".png", size=38, mtime=1782974885.49344,
                           first_seen=datetime.utcnow(), last_seen=datetime.utcnow(), status="indexed")
        s.add(loc); await s.flush()
        s.add(FileNote(file_location_id=loc.id, caption=CAPTION_WORD,
                       caption_model="fake", caption_at=datetime.utcnow(), vision_status="ok"))
        # 脱敏图不得进 FTS：独立 note，不绑定 location 的 id 不参与 rebuild。
        red = FileLocation(file_entry_id=e.id, host_path="/fixture/r16-redacted-" + e.id[:6] + ".png",
                           rel_path="r16-redacted-" + e.id[:6] + ".png", size=38,
                           mtime=1782974885.49344, first_seen=datetime.utcnow(),
                           last_seen=datetime.utcnow(), status="indexed")
        s.add(red); await s.flush()
        s.add(FileNote(file_location_id=red.id, caption=REDACTED_WORD,
                       caption_model="fake", caption_at=datetime.utcnow(),
                       vision_status="redacted_no_fts"))
        # 先手工 rebuild 一次 src（此时无图注可见性同步：图注已存在但在本场景里
        # 由 caption_pass 模拟「刚写入」，先构造旧 src 行）。
        for l in (await s.execute(select(FileLocation))).scalars().all():
            s.add(fs_service.FileSearchSrc(location_id=l.id, filename=l.rel_path, content_text=None))
        await s.commit()
        await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))
        await s.commit()
        return root.id, loc.id, red.id


def install_stub(stats, *, rebuild_raises=False):
    """替换 caption_pass / scan_root / rebuild 探针；不真调 LLM、不扫真实磁盘。"""
    from app.api import files as api
    from app.services import file_scan as fsvc

    async def fake_caption_pass(session, client):
        return stats

    async def fake_scan_root(session, root, host_prefix=None):
        class R:
            incomplete = False
            scanned = 0
            new = 0
            updated = 0
            skipped_links = 0
            skipped_size = 0
        return R()

    api.file_caption_enabled = lambda: True
    api.file_summary.SUMMARY_ENABLED = False
    api._vision_client = fake_vision
    api.file_caption.caption_pass = fake_caption_pass
    api.fs_service.scan_root = fake_scan_root
    real_rebuild = fsvc.rebuild_search_src

    async def counted_rebuild(session, changed_only=True):
        REBUILD_CALLS.append(time.time())
        if rebuild_raises:
            raise RuntimeError("injected rebuild failure")
        return await real_rebuild(session, changed_only=changed_only)

    api.fs_service.rebuild_search_src = counted_rebuild
    return real_rebuild


async def fake_vision():
    return None


def make_client():
    from app.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def wait_run(c, run_id, timeout=8.0):
    """等后台 _worker 收尾；不轮询生产进程，只查隔离库里的 run。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        async with async_session() as s:
            r = (await s.execute(select(FileScanRun).where(FileScanRun.id == run_id))).scalar_one_or_none()
        if r is not None and r.status != "running":
            return r.status
        await asyncio.sleep(0.05)
    return "timeout"
'''.replace('@@BACKEND@@', str(BACKEND_ROOT))


def run_script(body: str, *, env_extra: dict | None = None) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys\n"
        + PRELUDE
        + "\nasync def main():\n"
        + "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-r16-"))
    base = tmp / "scanroot"
    base.mkdir()
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "r16.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=120)


BODY_SEARCH = r'''
root_id, loc_id, red_id = await seed()
stats = file_caption.CaptionStats(created=1, refreshed=0)
install_stub(stats)
async with make_client() as c:
    # 对隔离 ASGI 发 POST /scan（不是 8010、不碰生产库），后台 worker 在 temp DB 跑。
    r = await c.post("/api/files/scan")
    assert r.status_code == 200, (r.status_code, r.text[:300])
    run_id = r.json()["run_id"]
    st = await wait_run(c, run_id)
    print("R16_RUN", st, "rebuild_calls", len(REBUILD_CALLS))
    assert st == "complete", st
    # ① 同轮新图注按词搜索命中
    hit = await c.get("/api/files/search", params={"q": CAPTION_WORD, "limit": 10})
    assert hit.status_code == 200, hit.text[:300]
    hit_ids = [x["id"] for x in hit.json()["items"]]
    assert loc_id in hit_ids, ("new caption not searchable in same run", hit.json())
    # ③ redacted_no_fts 不可搜
    no = await c.get("/api/files/search", params={"q": REDACTED_WORD, "limit": 10})
    assert no.status_code == 200, no.text[:300]
    assert no.json()["items"] == [], ("redacted caption leaked into FTS", no.json())
    # ④ R3 语义：scan run 仍正常 complete，counts/状态没被补调异常改写
    runs = (await c.get("/api/files/runs", params={"limit": 1})).json()["items"]
    assert runs and runs[0]["status"] == "complete", runs
    assert len(REBUILD_CALLS) == 1, REBUILD_CALLS
print(SENTINEL)
'''

BODY_NO_CHANGE = r'''
await seed()
stats = file_caption.CaptionStats(created=0, refreshed=0, skipped=1)
install_stub(stats)
async with make_client() as c:
    r = await c.post("/api/files/scan")
    assert r.status_code == 200, r.text[:300]
    st = await wait_run(c, r.json()["run_id"])
    print("R16_NOCHANGE", st, "rebuild_calls", len(REBUILD_CALLS))
    assert st == "complete", st
    # ② 无图注变化 ⇒ 不调用 rebuild_search_src（防全表 SELECT / 写锁）
    assert len(REBUILD_CALLS) == 0, REBUILD_CALLS
print(SENTINEL)
'''

BODY_REBUILD_ERROR = r'''
import logging
await seed()
stats = file_caption.CaptionStats(created=1, refreshed=1)
install_stub(stats, rebuild_raises=True)
logs = []
class Capture(logging.Handler):
    def emit(self, record): logs.append(record.getMessage())
h = Capture(); logging.getLogger("tridea.files").addHandler(h)
async with make_client() as c:
    r = await c.post("/api/files/scan")
    assert r.status_code == 200, r.text[:300]
    st = await wait_run(c, r.json()["run_id"])
    print("R16_REBUILD_ERROR", st, "rebuild_calls", len(REBUILD_CALLS))
    assert st == "complete", st
    assert len(REBUILD_CALLS) == 1, REBUILD_CALLS
    # 内层 try/warning 必须把补调异常就地降级；若删掉内层 try，异常会冒到
    # 外层 caption_pass 的 except ⇒ 出现 "caption pass failed"，判据必须红。
    assert not any("caption pass failed" in m for m in logs), logs
    assert any("FTS_SYNC_FAILED" in m and "strategy=savepoint" in m for m in logs), logs
print(SENTINEL)
'''


def test_01_new_caption_is_searchable_in_same_scan_run():
    assert_ok(run_script(BODY_SEARCH), ctx="R16 same-run caption search")


def test_02_no_caption_change_skips_extra_rebuild():
    assert_ok(run_script(BODY_NO_CHANGE), ctx="R16 no-change gate")


def test_03_rebuild_failure_still_completes_run():
    assert_ok(run_script(BODY_REBUILD_ERROR), ctx="R16 rebuild failure degraded")


def test_04_source_mechanically_follows_frozen_order():
    """源码机械：created+refreshed 闸 / 同 session / 内层 warning / 不改收尾顺序。"""
    src = SOURCE.read_text(encoding="utf-8")
    # R20 裁决：不再把补调块整段写死（第六次同族复发）。改语义判据：
    # 闸条件 / begin_nested 隔离 / rebuild 调用 / warning / 顺序，锚可失败且不随写法漂移。
    import re as _re
    gate = _re.search(r"if cap\.created \+ cap\.refreshed > 0:", src)
    assert gate, "created+refreshed gate missing"
    sp = src.find("async with s.begin_nested():", gate.end())
    assert sp > 0, "R20 savepoint missing (must isolate FTS source rebuild)"
    rb = src.find("await fs_service.rebuild_search_src(s)", sp)
    assert rb > sp, "rebuild_search_src must be inside savepoint"
    warn = src.find("FTS_SYNC_FAILED", rb)
    assert warn > 0, "inner warning missing"
    assert "await s.rollback()" not in src[gate.end():warn], "main path must not rollback the whole run"
    assert "if cap:" not in src, "dataclass CaptionStats is always truthy; forbid if cap:"
    # 最终 FTS 处理须在图注补调之后、run 终态发布之前，禁止提前完成。
    sync = src.find("await _sync_file_fts_after_scan(", warn)
    terminal = src.find("r.status = terminal_status", sync)
    tail = src.find("r.finished_at =", terminal)
    assert warn < sync < terminal < tail, "run terminal status must follow FTS cleanup"
    fts = src.find("INSERT INTO file_fts(file_fts) VALUES('rebuild')")
    assert rb < fts, "src rebuild must precede FTS index rebuild"
    print("R16_SOURCE_OK", SOURCE.name, len(src))


def _shadow(old: str, new: str, label: str) -> Path:
    shadow = Path(tempfile.mkdtemp(prefix="tridea-r16-mut-")) / "backend"
    shutil.copytree(BACKEND_ROOT / "app", shadow / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    f = shadow / "app" / "api" / "files.py"
    src = f.read_text(encoding="utf-8")
    assert src.count(old) == 1, (label, src.count(old))
    mutated = src.replace(old, new)
    compile(mutated, f"<mutation:{label}>", "exec")
    f.write_text(mutated, encoding="utf-8")
    return shadow


def _block(src: str) -> str:
    """定位补调块（闸行 → 与 warning 同缩进的右括号行）。

    ⚠️ 不用 `懒量词正则` 定位：`(?:[ \t]*.*\n)*?` 的 `[ \t]*`/`.*` 拆分歧义在
    "锚点存在但远端 warning 缩进不匹配"时会**指数回溯**（2026-11-14 实测 43KB 源码
    直接挂死 pytest）。改用 find 链，每一步都可失败、零回溯。
    （原 `_PATCH_RE` 已删除 —— 换 find 链后它成了死代码，留着会被误用。）
    """
    gate = src.find("if cap.created + cap.refreshed > 0:")
    assert gate >= 0, "created+refreshed gate missing (semantic)"
    line_start = src.rfind("\n", 0, gate) + 1
    indent = gate - line_start
    warn = src.find("logger.warning(\n", gate)
    assert warn > gate, "inner warning missing"
    warn_line_start = src.rfind("\n", 0, warn) + 1
    warn_indent = warn - warn_line_start
    assert warn_indent == indent + 8, "warning must be one level inside the gate"
    close = src.find("\n" + " " * warn_indent + ")\n", warn)
    assert close > warn, "warning call closing paren missing"
    # close 指向「)」行**前面**的换行；块必须包含「)」行本身 ⇒ 从 close+1 找行尾
    end = src.find("\n", close + 1) + 1
    block = src[line_start:end]
    assert block.count("FTS_SYNC_FAILED") == 1, "block must contain exactly one structured event"
    assert block.count("begin_nested") == 1, "block must keep the savepoint"
    assert block.rstrip().endswith(")"), "block must include the warning call's closing paren"
    # 唯一性断言（原 _PATCH_RE 时代同款语义）：同一块在源码里出现且仅出现一次
    assert src.count(block) == 1, "patch block must be unique in source"
    return block

def run_shadow(shadow: Path, body: str) -> subprocess.CompletedProcess[str]:
    prelude = PRELUDE.replace("sys.path.insert(0, r'", "sys.path.insert(1, r'", 1)
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'" + str(shadow) + "')\n"
        + prelude
        + "\nasync def main():\n"
        + "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    tmp = Path(tempfile.mkdtemp(prefix="tridea-r16-mut-db-"))
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "mut.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(tmp / "scanroot")
    Path(env["TRIDEA_FILE_SCAN_BASE"]).mkdir()
    env["PYTHONPATH"] = str(shadow) + os.pathsep + str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", finalize(script)], capture_output=True,
                          text=True, env=env, cwd=str(BACKEND_ROOT), timeout=120)


@pytest.mark.parametrize("label,new,body,marker", [
    # 三种坏块都语法合法且真的改坏行为：删补调 / 恒同步 / 去 savepoint 直调。
    # （批次 2 缩进：块现居模块级 run_scan_worker，闸行 24 空格起。）
    ("delete_patch", "                        pass\n", BODY_SEARCH, "new caption not searchable"),
    (
        "always_rebuild",
        "                        if True:\n"
        "                            try:\n"
        "                                async with s.begin_nested():\n"
        "                                    await fs_service.rebuild_search_src(s)\n"
        "                            except Exception:  # noqa: BLE001\n"
        "                                logger.warning(\"FTS_SYNC_FAILED event=...\", exc_info=True)\n",
        BODY_NO_CHANGE, "assert len(REBUILD_CALLS) == 0",
    ),
    (
        "remove_inner_try",
        "                        if cap.created + cap.refreshed > 0:\n"
        "                            await fs_service.rebuild_search_src(s)\n",
        BODY_REBUILD_ERROR, "caption pass failed",
    ),
])
def test_05_mutations_must_turn_assertions_red(label, new, body, marker):
    """≥3 变异：删补调 / 恒调用 / 删内层 try，各自对应断言必须红。"""
    src = (BACKEND_ROOT / "app" / "api" / "files.py").read_text(encoding="utf-8")
    shadow = _shadow(_block(src), new, label)
    try:
        proc = run_shadow(shadow, body)
        out = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode != 0, f"{label}: mutation stayed GREEN (fake assertion)\n{out[-1200:]}"
        assert marker in out or "AssertionError" in out, (label, out[-1200:])
        print(f"MUTATION_RED[{label}] rc={proc.returncode}")
    finally:
        shutil.rmtree(shadow.parent, ignore_errors=True)
