"""公开候选不携带环境归属表；合成映射验证建卡推断、精确 slug、显式归属与未命中回退。"""

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    """子进程内：init_db → ASGITransport 起 app → 执行脚本（变量 c = AsyncClient）。"""
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "from app.constants import PROJECT_OWNER_HINTS\n"
        "PROJECT_OWNER_HINTS.update({'demo-alpha': 'agent:demo-owner', 'demo-beta': 'agent:demo-peer'})\n"
        "import app.models\n"  # noqa: F401  (register all models)
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "owner_hints.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)  # 开放模式：写放行
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


# ---------------------------------------------------------------------------
# 常量层守卫：字典形状（快、无子进程、失败时定位直白）
# ---------------------------------------------------------------------------


def test_public_default_mapping_is_empty():
    from app.constants import PROJECT_OWNER_HINTS
    assert PROJECT_OWNER_HINTS == {}, "public defaults must not name a private deployment"


# ---------------------------------------------------------------------------
# HTTP 层：建卡推断行为（真实落库 + 响应回显）
# ---------------------------------------------------------------------------


def test_unmapped_project_does_not_infer_owner():
    proc = run_http_script('\n        proj = (await c.post("/api/projects", json={"name": "demo-unmapped"})).json()\n        task = (await c.post("/api/tasks", json={"title": "unmapped", "project_id": proj["id"]})).json()\n        assert task["owner_hint"] is None, task\n        got = (await c.get(f"/api/tasks/{task[\'id\']}")).json()\n        assert got["owner_hint"] is None, got\n')
    expect_ok(proc)


def test_synthetic_project_mapping_is_inferred():
    """(b) 补登生效：demo-beta 项目建卡 → agent:demo-peer。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "demo-beta"})).json()
        assert proj["slug"] == "demo-beta", proj

        t = (await c.post("/api/tasks", json={
            "title": "B 槽位卡", "project_id": proj["id"]})).json()
        assert t["owner_hint"] == "agent:demo-peer", t

        got = (await c.get(f"/api/tasks/{t['id']}")).json()
        assert got["owner_hint"] == "agent:demo-peer", got

        # 边界：同名项目去重后 slug = demo-beta-2，不是字典键 → 不推断（命中只认精确 slug）
        proj2 = (await c.post("/api/projects", json={"name": "demo-beta"})).json()
        assert proj2["slug"] == "demo-beta-2", proj2
        t2 = (await c.post("/api/tasks", json={
            "title": "B 槽位卡2", "project_id": proj2["id"]})).json()
        assert t2["owner_hint"] is None, (proj2, t2)
        """
    )
    expect_ok(proc)


def test_unlisted_and_no_project_stay_none():
    """(c) 回归保护：未列出 slug / 无项目 → None（口径调整没牵连这两条）。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Demo Unlisted"})).json()
        assert proj["slug"] == "demo-unlisted", proj
        t1 = (await c.post("/api/tasks", json={
            "title": "未列出项目", "project_id": proj["id"]})).json()
        assert t1["owner_hint"] is None, t1

        t2 = (await c.post("/api/tasks", json={"title": "无项目"})).json()
        assert t2["owner_hint"] is None, t2
        """
    )
    expect_ok(proc)


def test_explicit_owner_hint_not_overridden_by_inference():
    """(d) 显式传入优先：命中 slug 的项目 + 显式归属 → 显式值不被推断覆盖。"""
    proc = run_http_script(
        """
        # 命中已登记 slug（demo-beta）也以显式值为准
        proj_b = (await c.post("/api/projects", json={"name": "demo-beta"})).json()
        t1 = (await c.post("/api/tasks", json={
            "title": "显式优先", "project_id": proj_b["id"],
            "owner_hint": "agent:zcode"})).json()
        assert t1["owner_hint"] == "agent:zcode", t1

        # Explicit owner input is preserved for unmapped projects as well.
        proj_t = (await c.post("/api/projects", json={"name": "tridea"})).json()
        t2 = (await c.post("/api/tasks", json={
            "title": "tridea 显式", "project_id": proj_t["id"],
            "owner_hint": "agent:demo-scheduler"})).json()
        assert t2["owner_hint"] == "agent:demo-scheduler", t2

        # human 也是合法显式值（裁决池语义）
        t3 = (await c.post("/api/tasks", json={
            "title": "human 显式", "project_id": proj_t["id"], "owner_hint": "human"})).json()
        assert t3["owner_hint"] == "human", t3
        """
    )
    expect_ok(proc)
