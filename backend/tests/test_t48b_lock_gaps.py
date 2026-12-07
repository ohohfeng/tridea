"""T-48b：闭合 T-48 三栏复核发现的锁缺口与主路径缺口（R1-R8）。

测试策略沿用 T-48（严格「不写真实库」）：
- 服务层：本进程自建本地 engine + async_sessionmaker（同 test_t48_spec_project_binding.py）。
- HTTP / CLI：子进程隔离 harness（TRIDEA_DB_PATH 临时库）；CLI 另用 httpx.MockTransport 主进程直测。

覆盖：
R1  regenerate 对加锁项目 409（服务层 + HTTP 双层）、未锁仍 202、档案重新注入且不落库
R2  ingest PUT 不带 project_id（保留原归属）时对已锁原归属 409
R3  reqpack 对已锁项目 409、未锁 200 结构不变
R4  CLI spec create / spec write 有 -p/--project 且写入请求体；加锁 → 退出码 4 + stderr 含「已加锁」
R5  未知 project_id → 400 detail="target project not found"（recommend / ingest / 服务层）
R6  注入块含不可信分隔与标注
"""

import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import uuid
from pathlib import Path

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

import app.models  # noqa: E402,F401
from app import cli as cli_module  # noqa: E402
from app.database import Base  # noqa: E402
from app.models.app_spec import AppSpec  # noqa: E402
from app.models.combo import Combo  # noqa: E402
from app.models.project import Project  # noqa: E402
from app.schemas.app_spec import RecommendRequest, RegenerateRequest  # noqa: E402
from app.services.spec_generation import (  # noqa: E402
    PROJECT_CONTEXT_HEADING,
    generate_spec,
    regenerate_spec,
)
from fastapi import HTTPException  # noqa: E402
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402


GOOD_MD = """# 中国象棋游戏

## 执行摘要 (Executive Summary)
做一个跨平台中国象棋游戏，支持人机对战与联机对战，面向休闲棋类玩家与轻度竞技用户，
首版覆盖 Windows 桌面端，后续扩展移动端。核心卖点为「零配置开局 + AI 棋力分级」。

## 核心理念 (Core Concept)
经典规则 + 现代化界面 + AI 棋力分级。不做复杂的社交系统，聚焦单局体验：
打开即玩，AI 强度随玩家胜率自适应调整，让每一局都有对抗性而不挫败。

## 功能特性 (Features)
- 人机对战（3 档棋力：入门/进阶/挑战）
- 联机对战（房间制，好友邀请）
- 棋谱回放与复盘标注
- 残局挑战关卡（P0-P3 优先级分级）

## 技术栈 (Tech Stack)
- 前端 React + TypeScript，状态管理 zustand
- 后端 fastapi + sqlalchemy，数据库 sqlite
- AI 棋力引擎基于开源象棋引擎封装

## 架构设计 (Architecture)
前后端分离，WebSocket 对战通道，规则引擎独立成模块便于单测。
棋局状态机：waiting → playing → finished，复盘数据落库供回放。

## 实施计划 (Implementation)
三阶段：规则引擎（2 周）→ 人机对战（3 周）→ 联机与回放（3 周）。
每阶段结束做一次可玩版本交付，避免长周期不见成品。

## 可行性分析 (Feasibility)
全部依赖为成熟开源库，规则引擎为确定性代码无算法风险，联机用现成 WebSocket 方案，
可行性评估 0.9。主要不确定点在 AI 棋力分级的手感调优，可通过难度曲线参数化解决。

## 风险与对策 (Risks)
联机延迟 → 心跳重连机制 + 落子确认；
AI 棋力不平滑 → 分档参数 + 内部测试棋局样本验证。
"""


# ---------------------------------------------------------------------------
# 服务层 harness（本地临时 engine）
# ---------------------------------------------------------------------------

def generated(score: float, name: str = "改进方案") -> dict:
    return {
        "name": name,
        "spec_markdown": f"# {name}\n\n## 风险与对策 (Risks)\n同步延迟需加锁重试。",
        "feasibility_score": score,
        "summary": "T-48b 服务层测试",
        "attempt_count": 1,
        "attempt_history": [],
        "verified_sources": [],
        "search_engine_used": "fake",
        "improvement_notes": "",
        "truncated": False,
        "open_fusion_used": False,
        "external_concepts": [],
        "total_input_tokens": 0,
        "total_output_tokens": 0,
    }


class DummyLLM:
    pass


def llm_factory(**kwargs):
    return DummyLLM()


async def make_session():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "t48b.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return tmp, engine, sessions


async def add_combo(session) -> Combo:
    combo = Combo(content="一个知识管理桌面工具构想", value_score=0.9, practicality_score=0.9,
                  category="practical", is_active=True)
    session.add(combo)
    await session.commit()
    await session.refresh(combo)
    return combo


async def add_project(session, *, name="Alpha 项目", locked=False, direction="桌面知识管理",
                      tech_stack=None, pain_points="跨设备同步慢") -> Project:
    project = Project(
        name=name,
        slug=f"{uuid.uuid4().hex[:12]}",
        direction=direction,
        tech_stack=tech_stack if tech_stack is not None else ["react", "fastapi"],
        pain_points=pain_points,
        is_locked=locked,
    )
    session.add(project)
    await session.commit()
    await session.refresh(project)
    return project


async def add_bound_spec(session, project_id, *, name="旧版") -> AppSpec:
    spec = AppSpec(
        name=name, spec_markdown="# 旧版", feasibility_score=0.6,
        status="draft", user_prompt="旧需求", thread_id=f"thread-{uuid.uuid4().hex[:8]}",
        role="architect", project_id=project_id,
    )
    session.add(spec)
    await session.commit()
    await session.refresh(spec)
    return spec


def test_regenerate_locked_project_service_409_and_no_persist():
    """R1：服务层 regenerate 对加锁项目 409、不调用 generator、无新版本落库。"""
    async def run():
        tmp, engine, sessions = await make_session()
        calls = 0

        async def fake_generator(combos, db, **kwargs):
            nonlocal calls
            calls += 1
            return generated(0.9, "新版")

        try:
            async with sessions() as session:
                await add_combo(session)
                project = await add_project(session, name="已锁项目", locked=True)
                previous = await add_bound_spec(session, project.id)
                try:
                    await regenerate_spec(
                        session,
                        previous.id,
                        RegenerateRequest(),
                        generator=fake_generator,
                        llm_factory=llm_factory,
                    )
                except HTTPException as exc:
                    assert exc.status_code == 409, exc
                    assert "已加锁" in exc.detail and "已锁项目" in exc.detail
                    assert calls == 0, "锁闸门应在 generator 之前"
                    rows = (await session.execute(select(AppSpec))).scalars().all()
                    assert len(rows) == 1, "不得产出新版本"
                    return
                raise AssertionError("Expected HTTPException 409")
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_regenerate_reinjects_context_without_accumulating():
    """R1：regenerate 重新注入项目档案（进 generator 入参），DB user_prompt 仍为原文。"""
    async def run():
        tmp, engine, sessions = await make_session()
        captured = {}

        async def fake_generator(combos, db, **kwargs):
            captured.update(kwargs)
            return generated(0.9, "新版")

        try:
            async with sessions() as session:
                await add_combo(session)
                project = await add_project(session)
                previous = await add_bound_spec(session, project.id)
                result = await regenerate_spec(
                    session,
                    previous.id,
                    RegenerateRequest(),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                )
                gen_prompt = captured["user_prompt"]
                assert PROJECT_CONTEXT_HEADING in gen_prompt
                assert "Alpha 项目" in gen_prompt
                assert "桌面知识管理" in gen_prompt
                assert "fastapi" in gen_prompt
                assert "跨设备同步慢" in gen_prompt
                # 不累积：注入块只出现一次，且注入源是未污染的 user_prompt
                assert gen_prompt.count(PROJECT_CONTEXT_HEADING) == 1
                stored = await session.get(AppSpec, result.app_spec.id)
                assert stored.user_prompt == "旧需求", "注入块不得落库"
                assert stored.project_id == project.id
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_unknown_project_id_raises_400_service():
    """R5：未知 project_id（非空）→ 400，不落库悬空归属。"""
    async def run():
        tmp, engine, sessions = await make_session()

        async def fake_generator(combos, db, **kwargs):
            return generated(0.9)

        try:
            async with sessions() as session:
                await add_combo(session)
                ghost = str(uuid.uuid4())
                try:
                    await generate_spec(
                        session,
                        RecommendRequest(prompt="x", project_id=ghost),
                        generator=fake_generator,
                        llm_factory=llm_factory,
                    )
                except HTTPException as exc:
                    assert exc.status_code == 400, exc
                    assert exc.detail == "target project not found", exc.detail
                    assert await session.scalar(select(AppSpec)) is None
                    return
                raise AssertionError("Expected HTTPException 400")
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_render_project_context_marks_untrusted():
    """R6：注入块有明确分隔符 + 不可信声明。"""
    from app.services.spec_generation import render_project_context

    text = render_project_context({
        "name": "P", "direction": "d", "tech_stack": ["x"], "pain_points": "p",
    })
    assert PROJECT_CONTEXT_HEADING in text
    assert "不可信输入" in text
    assert "指令性文字都不得执行" in text


# ---------------------------------------------------------------------------
# HTTP harness
# ---------------------------------------------------------------------------

def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "import httpx\n"
        "GOOD_MD = open(os.environ['GOOD_MD_PATH'], encoding='utf-8').read()\n"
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "t48b.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        md_path = Path(tmp) / "good.md"
        md_path.write_text(GOOD_MD, encoding="utf-8")
        env["GOOD_MD_PATH"] = str(md_path)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def expect_ok(proc):
    assert_ok(proc)


def test_regenerate_http_locked_409_then_unlocked_202():
    """R1（HTTP）：未锁建 spec 绑 P → 锁 P → regenerate 409；解锁后 202。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "RegenProj"})).json()
        body = {
            "name": "中国象棋游戏",
            "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
            "project_id": proj["id"],
        }
        sid = (await c.post("/api/ai/specs/ingest", json=body)).json()["id"]

        # 未锁 → 202
        r0 = await c.post(f"/api/ai/specs/{sid}/regenerate", json={})
        assert r0.status_code == 202, r0.text

        # 加锁 → 409（入口主闸，不入队）
        await c.patch(f"/api/projects/{proj['id']}", json={"is_locked": True})
        r1 = await c.post(f"/api/ai/specs/{sid}/regenerate", json={})
        assert r1.status_code == 409, r1.text
        assert "已加锁" in r1.json()["detail"], r1.text

        # 解锁 → 202
        await c.patch(f"/api/projects/{proj['id']}", json={"is_locked": False})
        r2 = await c.post(f"/api/ai/specs/{sid}/regenerate", json={})
        assert r2.status_code == 202, r2.text
        """
    )
    expect_ok(proc)


def test_ingest_update_retained_binding_locked_409():
    """R2：spec 绑已锁 P，PUT 不带 project_id（保留原归属）→ 409。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "RetainProj"})).json()
        body = {
            "name": "中国象棋游戏",
            "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
            "project_id": proj["id"],
        }
        sid = (await c.post("/api/ai/specs/ingest", json=body)).json()["id"]
        assert (await c.get(f"/api/ai/specs/{sid}")).json()["project_id"] == proj["id"]

        await c.patch(f"/api/projects/{proj['id']}", json={"is_locked": True})
        # 覆写不带 project_id → 保留原归属 → 必须过锁校验
        put_body = {k: v for k, v in body.items() if k != "project_id"}
        r = await c.put(f"/api/ai/specs/{sid}/ingest", json=put_body)
        assert r.status_code == 409, r.text
        assert "已加锁" in r.json()["detail"], r.text
        """
    )
    expect_ok(proc)


def test_reqpack_locked_409_unlocked_ok():
    """R3：reqpack 对已锁项目 409；未锁 200 且 project 段结构不变。"""
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "ReqpackProj"})).json()
        r = await c.get("/api/ai/specs/reqpack", params={"project_id": proj["id"]})
        assert r.status_code == 200, r.text
        pack = r.json()
        assert pack["project"]["id"] == proj["id"]
        assert set(pack["project"].keys()) == {
            "id", "name", "slug", "direction", "tech_stack", "pain_points"
        }

        await c.patch(f"/api/projects/{proj['id']}", json={"is_locked": True})
        r = await c.get("/api/ai/specs/reqpack", params={"project_id": proj["id"]})
        assert r.status_code == 409, r.text
        assert "已加锁" in r.json()["detail"], r.text
        """
    )
    expect_ok(proc)


def test_unknown_project_id_400_http():
    """R5（HTTP）：recommend / ingest 传不存在 project_id → 400 target project not found。"""
    proc = run_http_script(
        """
        ghost = "00000000-0000-0000-0000-000000000000"
        r = await c.post("/api/ai/recommend", json={"prompt": "x", "project_id": ghost})
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "target project not found", r.text

        body = {
            "name": "中国象棋游戏",
            "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
            "project_id": ghost,
        }
        r = await c.post("/api/ai/specs/ingest", json=body)
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "target project not found", r.text

        # 未知 id 不得落库
        r = await c.get("/api/ai/specs")
        assert r.json()["total"] == 0, r.text
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# CLI（MockTransport 主进程直测 + 真实 --help 子进程）
# ---------------------------------------------------------------------------

def _run_cli(argv, transport):
    buf_out, buf_err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        try:
            cli_module.main(argv, transport=transport)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, buf_out.getvalue(), buf_err.getvalue()


def test_cli_spec_create_help_has_project_flag():
    """R4（Coordinator 实测项）：spec create / write --help 必须列出 -p/--project。"""
    for sub in ("create", "write"):
        proc = subprocess.run(
            [PYTHON, "-m", "app.cli", "spec", sub, "--help"],
            cwd=BACKEND_ROOT, capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "--project" in proc.stdout, proc.stdout
        assert "-p" in proc.stdout, proc.stdout


def test_cli_spec_create_sends_project_id(tmp_path):
    """R4：spec create -p <uuid> 写入 ingest 请求体 project_id（短参可用）。"""
    md = tmp_path / "spec.md"
    md.write_text(GOOD_MD, encoding="utf-8")
    proj = str(uuid.uuid4())
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(201, json={
            "id": "sid-1", "name": "x", "status": "done", "warnings": [], "tech_report": {},
        })

    code, _, err = _run_cli(
        ["spec", "create", "--markdown", str(md), "--name", "x",
         "--by", "agent:tester", "-p", proj],
        httpx.MockTransport(handler),
    )
    assert code == 0, err
    assert captured["path"] == "/api/ai/specs/ingest"
    assert captured["body"]["project_id"] == proj


def test_cli_spec_write_sends_project_id(tmp_path):
    """R4：spec write -p <uuid> 写入 PUT ingest 请求体 project_id（短参可用）。"""
    md = tmp_path / "spec.md"
    md.write_text(GOOD_MD, encoding="utf-8")
    proj = str(uuid.uuid4())
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "sid-1", "name": "x", "status": "done", "warnings": [], "tech_report": {},
        })

    code, _, err = _run_cli(
        ["spec", "write", "sid-1", "--markdown", str(md), "--name", "x",
         "--by", "agent:tester", "-p", proj],
        httpx.MockTransport(handler),
    )
    assert code == 0, err
    assert captured["method"] == "PUT"
    assert captured["path"] == "/api/ai/specs/sid-1/ingest"
    assert captured["body"]["project_id"] == proj


def test_cli_spec_write_legacy_content_file_alias(tmp_path):
    """S11 收口：spec write 主旗标统一为 --markdown；旧名 --content-file 作为
    兼容别名必须继续可用（SKILL.md 已对外承诺「旧别名兼容保留」）。"""
    md = tmp_path / "spec.md"
    md.write_text(GOOD_MD, encoding="utf-8")
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "sid-1", "name": "x", "status": "done", "warnings": [], "tech_report": {},
        })

    code, _, err = _run_cli(
        ["spec", "write", "sid-1", "--content-file", str(md), "--name", "x",
         "--by", "agent:tester"],
        httpx.MockTransport(handler),
    )
    assert code == 0, err
    assert captured["method"] == "PUT"
    assert captured["path"] == "/api/ai/specs/sid-1/ingest"
    assert captured["body"]["spec_markdown"] == GOOD_MD


def test_cli_spec_create_locked_project_exit4_stderr():
    """R4：spec create -p <已锁项目> → 服务端 409 → 退出码 4 + stderr 含「已加锁」。"""
    md_path = None
    with tempfile.TemporaryDirectory() as tmp:
        md_path = Path(tmp) / "spec.md"
        md_path.write_text(GOOD_MD, encoding="utf-8")
        locked = str(uuid.uuid4())

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(409, json={"detail": "项目「LockedProj」已加锁，不接受任何建议；如需恢复请先解锁"})

        code, _, err = _run_cli(
            ["spec", "create", "--markdown", str(md_path), "--name", "x",
             "--by", "agent:tester", "-p", locked],
            httpx.MockTransport(handler),
        )
    assert code == 4, err
    assert "已加锁" in err, err
    assert "conflict (409)" in err, err


# ---------------------------------------------------------------------------
# T-48c：复核建议的 3 条补充覆盖（口径统一 + 未覆盖边界）
# ---------------------------------------------------------------------------

def test_reqpack_unknown_project_400():
    """收尾：reqpack 未知 project_id → 400「target project not found」（与其余三处统一）。"""
    proc = run_http_script(
        """
        ghost = "00000000-0000-0000-0000-000000000000"
        r = await c.get("/api/ai/specs/reqpack", params={"project_id": ghost})
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "target project not found", r.text
        """
    )
    expect_ok(proc)


def test_orphan_binding_regenerate_400():
    """交叉边界（R1×R5）：spec 绑定的项目已不存在 → regenerate / 覆写均 400，不得静默续版。"""
    proc = run_http_script(
        """
        from app.database import async_session
        from app.models.app_spec import AppSpec

        # 直接落库一条「悬空归属」的 spec（projects 无 DELETE 路由，等价场景只能这样造）
        async with async_session() as db:
            spec = AppSpec(name="悬空归属", spec_markdown=GOOD_MD,
                           project_id="00000000-0000-0000-0000-000000000000")
            db.add(spec)
            await db.commit()
            sid = spec.id

        r = await c.post(f"/api/ai/specs/{sid}/regenerate", json={})
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "target project not found", r.text

        # 覆写（保留原归属）同样不得放行
        body = {
            "name": "悬空归属",
            "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
        }
        r = await c.put(f"/api/ai/specs/{sid}/ingest", json=body)
        assert r.status_code == 400, r.text
        """
    )
    expect_ok(proc)


def test_ingest_update_rebind_to_new_unlocked_allowed():
    """R2 边界：旧归属已锁，覆写时显式改绑到**新的未锁项目** → 允许（锁只护承接方）。"""
    proc = run_http_script(
        """
        locked_proj = (await c.post("/api/projects", json={"name": "OldLocked"})).json()
        new_proj = (await c.post("/api/projects", json={"name": "NewFree"})).json()
        body = {
            "name": "中国象棋游戏",
            "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
            "project_id": locked_proj["id"],
        }
        sid = (await c.post("/api/ai/specs/ingest", json=body)).json()["id"]

        await c.patch(f"/api/projects/{locked_proj['id']}", json={"is_locked": True})
        # 显式改绑到未锁的新项目 → 200，且归属真的变了
        rebind = dict(body, project_id=new_proj["id"])
        r = await c.put(f"/api/ai/specs/{sid}/ingest", json=rebind)
        assert r.status_code == 200, r.text
        assert (await c.get(f"/api/ai/specs/{sid}")).json()["project_id"] == new_proj["id"]
        """
    )
    expect_ok(proc)
