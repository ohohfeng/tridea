"""R15 · 「图注详情可见」红→绿 + 变异机械/ASGI 测试。

隔离形态：子进程 + 临时 DB（TRIDEA_DB_PATH）+ httpx.ASGITransport，
不碰生产库、不碰 8010、不发真实 POST 写端点、不启动浏览器。
后端只断言 GET /api/files/{id} 详情响应；前端只做源码字符串接线判据。

真源：
- docs/plans/2026-11-06_team-round15-plan.md
- backend/tests/fixtures/2026-11-06_r15-red-probe.json（现役 22 键无 caption）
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
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402
from test_file_preview_r4 import DETAIL_KEYS, detail_contract_script  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_ROOT = BACKEND_ROOT.parent / "frontend"
SOURCE = FRONTEND_ROOT / "src" / "pages" / "FilesPage.tsx"
BACKEND_SOURCE = BACKEND_ROOT / "app" / "api" / "files.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
RED_PROBE = FIXTURES / "2026-11-06_r15-red-probe.json"
PYTHON = sys.executable

FOUR = ("caption", "caption_model", "caption_at", "vision_status")
BASE_KEYS = {
    "id", "host_path", "rel_path", "size", "ext", "category", "status", "decision",
    "has_text", "truncated", "mtime", "first_seen", "last_seen",
    "content_age_days", "path_age_days", "content_preview", "summary", "snippet",
    "tree_path", "summary_stale", "has_preview", "preview_url",
}
CAPTION_TEXT = "蓝底白色按钮与左侧筛选栏，右上角有搜索框"
NOTICE = "图注 · 内置视觉索引"  # R70 A：图注区不再有免责句；锚点改区标题

PRELUDE = r'''
import asyncio, os, sys, uuid
from datetime import datetime
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa: F401
from app.database import init_db, async_session
from app.models.file_scan import FileEntry, FileLocation, FileNote
from sqlalchemy import select
import httpx

SENTINEL = "__SUBPROC_OK__"
FOUR = ("caption", "caption_model", "caption_at", "vision_status")
CAPTION_TEXT = "蓝底白色按钮与左侧筛选栏，右上角有搜索框"
CAPTION_AT = datetime(2026, 11, 4, 17, 2, 23, 123456)
CAPTION_AT_ISO = CAPTION_AT.isoformat()


async def seed(with_caption: bool):
    async with async_session() as s:
        e = FileEntry(sha256=uuid.uuid4().hex, size=38, ext=".png", category="图片",
                      content_text=None, content_bytes=38, truncated=False, is_text=False)
        s.add(e); await s.flush()
        loc = FileLocation(file_entry_id=e.id, host_path="X:/Workspace/temp/agent-work/r15-" + e.id[:8] + ".png",
                           rel_path="agent-work/r15-" + e.id[:8] + ".png", size=38,
                           mtime=1782974885.49344, first_seen=datetime(2026, 11, 4, 8, 34, 37, 308350),
                           last_seen=datetime(2026, 11, 5, 0, 0, 0), status="indexed")
        s.add(loc); await s.flush()
        n = FileNote(file_location_id=loc.id, summary=None, snippet=None, tree_path=None,
                     caption=CAPTION_TEXT if with_caption else None,
                     caption_model="agnes-3.0-flash" if with_caption else None,
                     caption_at=CAPTION_AT if with_caption else None,
                     vision_status="ok" if with_caption else None)
        s.add(n); await s.commit()
        return loc.id


def make_client():
    from app.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
'''.replace("@@BACKEND@@", str(BACKEND_ROOT))


def run_backend(body: str) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys\n"
        + PRELUDE
        + "\nasync def main():\n"
        + "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-r15-"))
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "r15.db")
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True, env=env,
        cwd=str(BACKEND_ROOT), timeout=300,
    )


def test_00_probe_is_in_repo():
    """R29: 红态探针必须仓内可达，不依赖仓外临时目录。"""
    assert RED_PROBE.is_relative_to(BACKEND_ROOT), "RED_PROBE must live inside repo"
    assert "tests/fixtures" in RED_PROBE.as_posix(), "RED_PROBE must come from fixtures"
    assert RED_PROBE.exists(), "in-repo probe missing"


def test_01_detail_exposes_caption_metadata_or_is_red():
    """R15-1/2：有图注四键真值；无图注四键全 null；旧 22 键 + R7 两键不变。"""
    assert DETAIL_KEYS == BASE_KEYS | set(FOUR) | {"internal_analysis"}
    body = r'''
yes = await seed(True)
no = await seed(False)
async with make_client() as c:
    r1 = await c.get("/api/files/" + yes)
    r2 = await c.get("/api/files/" + no)
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text[:200], r2.text[:200])
    a, b = r1.json(), r2.json()
    print("R15_KEYS", len(a), sorted(a))
    for k in FOUR:
        assert k in a, ("missing caption key", k, sorted(a))
        assert k in b, ("missing null key", k, sorted(b))
    assert a["caption"] == CAPTION_TEXT, a
    assert a["caption_model"] == "agnes-3.0-flash", a
    assert a["caption_at"] == CAPTION_AT_ISO, a
    assert a["vision_status"] == "ok", a
    for k in FOUR:
        assert b[k] is None, ("empty note must be JSON null", k, b[k])
    # 旧 22 键必须逐字保留（红态探针键集），R7 两键也在里面。
    assert_detail_keys(a)
    assert_detail_keys(b)
    assert set(b) == set(a), (sorted(a), sorted(b))
    # Visible legacy captions without an input hash are not current screening evidence.
    assert a["internal_analysis"] == b["internal_analysis"] == {"basis": "unavailable"}
    assert a["has_preview"] is True and a["preview_url"].endswith("/preview"), a["preview_url"]
    # 只改 detail，不改 _as_item：列表端点不应出现四键。
    lst = (await c.get("/api/files", params={"limit": 5})).json()["items"]
    assert len(lst) >= 1
    for it in lst:
        for k in FOUR:
            assert k not in it, ("_as_item leaked caption key", k, sorted(it))
print(SENTINEL)
'''
    # 把父进程常量注入子进程（独立真值，不用被测公式重算）。
    body = detail_contract_script() + body
    assert_ok(run_backend(body), ctx="R15 detail caption metadata")


def test_detail_internal_analysis_tracks_current_caption_and_summary():
    body = r'''
import hashlib, json

for mode in ("caption", "summary"):
    lid = await seed(True)
    async with async_session() as s:
        loc = await s.get(FileLocation, lid)
        entry = await s.get(FileEntry, loc.file_entry_id)
        note = await s.scalar(select(FileNote).where(FileNote.file_location_id == lid))
        if mode == "caption":
            note.caption_input_sha256 = entry.sha256
            values = [note.id, CAPTION_TEXT, "agnes-3.0-flash", entry.sha256, "ok", CAPTION_AT_ISO]
        else:
            entry.ext = ".txt"
            entry.content_text = "synthetic summary source"
            note.summary = "synthetic summary result"
            note.summary_model = "fixture-model"
            note.summary_input_sha256 = hashlib.sha256(b"synthetic summary source").hexdigest()
            values = [note.id, "synthetic summary result", "fixture-model", note.summary_input_sha256]
        await s.commit()
    literal = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    expected = {"basis": mode, "snapshot_sha256": hashlib.sha256(literal.encode("utf-8")).hexdigest()}
    async with make_client() as c:
        response = await c.get("/api/files/" + lid)
        assert response.status_code == 200, response.text
        detail = response.json()
        assert_detail_keys(detail)
        assert detail["internal_analysis"] == expected, (mode, detail)
    # Stale evidence becomes unavailable without hiding its visible caption/summary.
    async with async_session() as s:
        note = await s.scalar(select(FileNote).where(FileNote.file_location_id == lid))
        if mode == "caption":
            note.caption_input_sha256 = "stale-input"
        else:
            note.summary_input_sha256 = "stale-input"
        await s.commit()
    async with make_client() as c:
        detail = (await c.get("/api/files/" + lid)).json()
        assert_detail_keys(detail)
        assert detail["internal_analysis"] == {"basis": "unavailable"}, (mode, detail)
        assert detail["caption"] == CAPTION_TEXT
        if mode == "summary":
            assert detail["summary"] == "synthetic summary result" and detail["summary_stale"] is True
print(SENTINEL)
'''
    assert_ok(run_backend(detail_contract_script() + body), ctx="current caption/summary snapshots and stale bindings")


def test_02_frontend_caption_wiring():
    """源码机械判据：4 可选字段 / 条件渲染 / 三 DOM 属性 / 逐字免责声明 / 位置。"""
    src = SOURCE.read_text(encoding="utf-8")
    for needle in (
        "caption?: string | null", "caption_model?: string | null",
        "caption_at?: string | null", "vision_status?: string | null",
        "图注 · 内置视觉索引", NOTICE,
        "data-caption-frame", "data-caption-text", "data-caption-meta",
        "detail.caption && (",
        "detail.caption_model", "detail.vision_status",
        "drw-sec", "drw-sum", "drw-pre",
    ):
        assert needle in src, f"FilesPage.tsx missing {needle!r}"
    # 时间字段用语义判据而非写死调用字面量：TS2345 修复把
    # fmtStamp(detail.caption_at) 改成 fmtStamp(detail.caption_at ?? null)，
    # 再写死新形态会在下次类型修复时同族复发。只核「调用存在 + 可空安全」。
    import re as _re
    stamp = _re.search(r"fmtStamp\(detail\.caption_at[^)]*\)", src)
    assert stamp, "图注时间未走 fmtStamp"
    assert "??" in stamp.group(0) or "||" in stamp.group(0), (
        f"图注时间未做可空兜底: {stamp.group(0)!r}"
    )
    # 不得自行调用 /vision；既有文案里可以出现说明文字，但不得有字符串调用形态。
    assert "'/vision'" not in src and '"/vision"' not in src, "frontend must not call /vision"
    assert "caption_pass" not in src, "frontend must not trigger caption regeneration"
    body = _drawer_body(src)
    p, s = body.find("data-caption-frame"), body.find("摘要 · 确定性抽取")
    assert p > 0 and s > p, "caption must be before summary"
    preview = body.find("R4DrawerPreview")
    assert preview >= 0 and preview < p, "caption must be after image preview"
    assert body.count("data-caption-frame") == 1
    assert body.count("data-caption-text") == 1
    assert body.count("data-caption-meta") == 1
    print("R15_FRONTEND_OK", SOURCE.name, len(src))


def _drawer_body(src: str) -> str:
    start = src.find('<div className="drw-body">')
    assert start > 0
    end = src.find('<div className="drw-foot">', start)
    assert end > start
    return src[start:end]


def test_03_red_probe_records_old_22_keys():
    """红态探针：现役 detail 22 键无 caption/vision_status。"""
    probe = json.loads(RED_PROBE.read_text(encoding="utf-8"))
    assert probe["status"] == 200 and len(probe["keys"]) == 22
    assert "caption" not in probe["keys"] and "vision_status" not in probe["keys"]
    assert probe["captionKeyPresent"] is False and probe["visionStatusKeyPresent"] is False
    assert set(probe["keys"]) == BASE_KEYS, "red probe key set drifted"
    print("R15_RED_PROBE_OK", len(probe["keys"]))


def _shadow_backend(old: str, new: str, label: str) -> Path:
    """在临时影子树改坏 files.py 一行；返回影子 backend 根（活树零写入）。"""
    shadow = Path(tempfile.mkdtemp(prefix="tridea-r15-mut-")) / "backend"
    shutil.copytree(BACKEND_ROOT / "app", shadow / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    f = shadow / "app" / "api" / "files.py"
    src = f.read_text(encoding="utf-8")
    n = src.count(old)
    assert n == 1, (label, "expected 1 occurrence, got", n)
    mutated = src.replace(old, new)
    compile(mutated, f"<mutation:{label}:files.py>", "exec")
    f.write_text(mutated, encoding="utf-8")
    return shadow


def run_backend_mutation(shadow: Path, body: str) -> subprocess.CompletedProcess[str]:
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
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-r15-mut-db-"))
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "mut.db")
    env["PYTHONPATH"] = str(shadow) + os.pathsep + str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=300)


DETAIL_BODY = r'''
yes = await seed(True)
async with make_client() as c:
    a = (await c.get("/api/files/" + yes)).json()
    for k in FOUR:
        assert k in a, ("missing caption key", k, sorted(a))
    assert a["caption"] == CAPTION_TEXT, a
print(SENTINEL)
'''


def test_04_mutation_backend_drops_four_keys_must_fail():
    """变异 1：detail 删 4 键 ⇒ ASGI 契约断言必须红。"""
    old = '        "caption": note.caption if note and note.caption else None,\n        "caption_model": note.caption_model if note and note.caption else None,\n        "caption_at": note.caption_at.isoformat() if note and note.caption and note.caption_at else None,\n        "vision_status": note.vision_status if note and note.caption else None,\n'
    shadow = _shadow_backend(old, "", "backend_drops_four_keys")
    try:
        proc = run_backend_mutation(shadow, DETAIL_BODY)
        out = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode != 0, "mutation stayed GREEN — fake assertion!"
        assert "missing caption key" in out, out[-1200:]
        print("MUTATION_RED[backend_drops_four_keys]", proc.returncode)
    finally:
        shutil.rmtree(shadow.parent, ignore_errors=True)


def _frontend_mutation(old: str, new: str, label: str) -> str:
    src = SOURCE.read_text(encoding="utf-8")
    n = src.count(old)
    assert n == 1, (label, "expected 1 occurrence, got", n)
    return src.replace(old, new)


def _assert_frontend(src: str) -> None:
    # 复用正式判据的关键子集；变异后必须抛 AssertionError。
    for needle in ("detail.caption && (", NOTICE, "data-caption-frame", "data-caption-text", "data-caption-meta"):
        assert needle in src, f"missing {needle!r}"
    body = _drawer_body(src)
    assert body.count("data-caption-frame") == 1


def test_05_mutation_frontend_always_render_caption_must_fail():
    """变异 2：把 caption 条件改成恒渲染 ⇒ 条件判据必须红。"""
    mutated = _frontend_mutation("{detail.caption && (", "{true && (", "frontend_always_render")
    with pytest.raises(AssertionError):
        _assert_frontend(mutated)
    print("MUTATION_RED[frontend_always_render]")


def test_06_mutation_frontend_drops_notice_must_fail():
    """变异 3：删逐字免责声明 ⇒ 文案判据必须红。"""
    mutated = _frontend_mutation(NOTICE, "图注仅供检索", "frontend_drops_notice")
    with pytest.raises(AssertionError):
        _assert_frontend(mutated)
    print("MUTATION_RED[frontend_drops_notice]")
