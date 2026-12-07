"""T-48：P4-1 App Spec 绑定项目（project_id）+ P4-2 redirect 风险契约收紧。

测试策略（严格遵守「测试不写真实库」纪律）：
- 服务层/落库链路：本进程自建本地 engine + async_sessionmaker（照
  tests/test_persistent_jobs.py 范式），不碰 %LOCALAPPDATA%\\Tridea\\tridea.db，
  也不用「模块级 TemporaryDirectory + init_db()」（会与进程级 engine 生命周期耦合）。
- HTTP 契约层（入口 409 / ingest 归属 / redirect 422）：子进程隔离 harness
  （同 test_p2_spec_ingest.py / test_p3_insights.py 模式），TRIDEA_DB_PATH 指向临时库。

覆盖验收：
1. 落库 project_id（generate_spec 透传） + prompt 注入项目档案（#2/#7）
2. 无 project_id → project_id is None，且即使库里有加锁项目也不被挡（#4）
3. 服务层落库前二次 409（TOCTOU 防护）+ 不落库
4. regenerate 从 previous.project_id 继承（#5）
5. API 入口 409（加锁）/ 202（未锁）/ payload 携带 project_id（#3）
6. ingest 带未锁 project_id 落库归属、带加锁 → 409（#6）
7. redirect 空 risk → 422；非空 → 201；非 redirect 空 risk 仍允许（#8）
"""

import asyncio
import os
import subprocess
import sys
import tempfile
import textwrap
import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

import app.models  # noqa: E402,F401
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


# ---------------------------------------------------------------------------
# 服务层直测 harness（本地临时 engine）
# ---------------------------------------------------------------------------

def generated(score: float, name: str = "改进方案") -> dict:
    return {
        "name": name,
        "spec_markdown": f"# {name}\n\n## 风险与对策 (Risks)\n同步延迟需加锁重试。",
        "feasibility_score": score,
        "summary": "T-48 服务层测试",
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
    db_path = Path(tmp.name) / "t48.db"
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


def test_generate_spec_binds_project_and_injects_context():
    async def run():
        tmp, engine, sessions = await make_session()
        captured = {}

        async def fake_generator(combos, db, **kwargs):
            captured.update(kwargs)
            return generated(0.85)

        try:
            async with sessions() as session:
                await add_combo(session)
                project = await add_project(session)
                result = await generate_spec(
                    session,
                    RecommendRequest(prompt="加一个增量同步", project_id=project.id),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                )
                # 落库归属
                assert result.app_spec.project_id == project.id
                stored = await session.get(AppSpec, result.app_spec.id)
                assert stored and stored.project_id == project.id

                # prompt 注入：含项目名 + direction + tech_stack + pain_points
                gen_prompt = captured["user_prompt"]
                assert "加一个增量同步" in gen_prompt
                assert PROJECT_CONTEXT_HEADING in gen_prompt
                assert "Alpha 项目" in gen_prompt
                assert "桌面知识管理" in gen_prompt
                assert "fastapi" in gen_prompt
                assert "跨设备同步慢" in gen_prompt

                # DB 的 user_prompt 仍是用户原始输入（注入块不落库）
                assert stored.user_prompt == "加一个增量同步"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_generate_spec_without_project_is_unaffected_even_if_locked_exists():
    async def run():
        tmp, engine, sessions = await make_session()
        captured = {}

        async def fake_generator(combos, db, **kwargs):
            captured.update(kwargs)
            return generated(0.85)

        try:
            async with sessions() as session:
                await add_combo(session)
                await add_project(session, name="Locked 项目", locked=True)
                result = await generate_spec(
                    session,
                    RecommendRequest(prompt="一个记录型方案"),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                )
                assert result.app_spec.project_id is None
                assert PROJECT_CONTEXT_HEADING not in captured["user_prompt"]
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_generate_spec_rejects_locked_project_before_persist():
    async def run():
        tmp, engine, sessions = await make_session()
        calls = 0

        async def fake_generator(combos, db, **kwargs):
            nonlocal calls
            calls += 1
            return generated(0.85)

        try:
            async with sessions() as session:
                await add_combo(session)
                project = await add_project(session, name="已锁项目", locked=True)
                try:
                    await generate_spec(
                        session,
                        RecommendRequest(prompt="x", project_id=project.id),
                        generator=fake_generator,
                        llm_factory=llm_factory,
                    )
                except HTTPException as exc:
                    assert exc.status_code == 409
                    assert "已加锁" in exc.detail
                    assert "已锁项目" in exc.detail
                    assert calls == 0  # 未进入生成器、未浪费 LLM 调用
                    assert await session.scalar(select(AppSpec)) is None
                    return
                raise AssertionError("Expected HTTPException 409")
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_regenerate_inherits_project_binding():
    async def run():
        tmp, engine, sessions = await make_session()

        async def fake_generator(combos, db, **kwargs):
            return generated(0.9, "新版")

        try:
            async with sessions() as session:
                await add_combo(session)
                project = await add_project(session)
                previous = AppSpec(
                    name="旧版", spec_markdown="# 旧版", feasibility_score=0.6,
                    status="draft", user_prompt="旧需求", thread_id="thread-t48",
                    role="architect", project_id=project.id,
                )
                session.add(previous)
                await session.commit()
                await session.refresh(previous)

                result = await regenerate_spec(
                    session,
                    previous.id,
                    RegenerateRequest(prompt="新需求"),
                    generator=fake_generator,
                    llm_factory=llm_factory,
                )
                assert result.app_spec.project_id == project.id
                assert result.app_spec.parent_spec_id == previous.id
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# HTTP 契约层（子进程隔离）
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "t48.db")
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


def test_recommend_entry_gate_and_payload():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "Unlocked"})).json()
        locked = (await c.post("/api/projects", json={"name": "Locked"})).json()
        r = await c.patch(f"/api/projects/{locked['id']}", json={"is_locked": True})
        assert r.status_code == 200, r.text

        # 未锁项目 → 202，且 payload 带 project_id（会进 handler）
        r = await c.post("/api/ai/recommend", json={"prompt": "x", "project_id": proj["id"]})
        assert r.status_code == 202, r.text
        jid = r.json()["job_id"]
        from app.database import async_session
        from app.models.job import Job
        async with async_session() as db:
            job = await db.get(Job, jid)
            assert job.payload.get("project_id") == proj["id"], job.payload

        # 加锁项目 → 409（入口主闸，不入队）
        r = await c.post("/api/ai/recommend", json={"prompt": "x", "project_id": locked["id"]})
        assert r.status_code == 409, r.text
        assert "已加锁" in r.json()["detail"], r.text

        # 无归属 → 202（加锁项目的存在不影响记录型生成）
        r = await c.post("/api/ai/recommend", json={"prompt": "x"})
        assert r.status_code == 202, r.text

        # 解锁后同请求 → 202
        await c.patch(f"/api/projects/{locked['id']}", json={"is_locked": False})
        r = await c.post("/api/ai/recommend", json={"prompt": "x", "project_id": locked["id"]})
        assert r.status_code == 202, r.text
        """
    )
    expect_ok(proc)


def test_ingest_binds_project_and_rejects_locked():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "IngestProj"})).json()
        locked = (await c.post("/api/projects", json={"name": "IngestLocked"})).json()
        await c.patch(f"/api/projects/{locked['id']}", json={"is_locked": True})

        body = {
            "name": "中国象棋游戏",
            "spec_markdown": GOOD_MD,
            "feasibility": 0.9,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
            "project_id": proj["id"],
        }
        r = await c.post("/api/ai/specs/ingest", json=body)
        assert r.status_code == 201, r.text
        sid = r.json()["id"]
        detail = (await c.get(f"/api/ai/specs/{sid}")).json()
        assert detail["project_id"] == proj["id"], detail

        # 加锁项目 → 409（先于章节/在线核验，且不落库）
        r = await c.post("/api/ai/specs/ingest", json={**body, "project_id": locked["id"]})
        assert r.status_code == 409, r.text
        assert "已加锁" in r.json()["detail"], r.text
        """
    )
    expect_ok(proc)


def test_ingest_update_rebinds_project():
    proc = run_http_script(
        """
        proj = (await c.post("/api/projects", json={"name": "RebindProj"})).json()
        body = {
            "name": "中国象棋游戏",
            "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
        }
        sid = (await c.post("/api/ai/specs/ingest", json=body)).json()["id"]
        assert (await c.get(f"/api/ai/specs/{sid}")).json()["project_id"] is None

        # 覆写时补归属
        r = await c.put(f"/api/ai/specs/{sid}/ingest", json={**body, "project_id": proj["id"]})
        assert r.status_code == 200, r.text
        assert (await c.get(f"/api/ai/specs/{sid}")).json()["project_id"] == proj["id"]
        """
    )
    expect_ok(proc)


def test_redirect_insight_requires_risk():
    proc = run_http_script(
        """
        base = {"writer": "agent:hermes-advisor", "model": "gpt-4o",
                "confidence": 0.8, "evidence": ["note:1"]}
        # redirect + 空 risk → 422
        r = await c.post("/api/insights", json={**base, "kind": "redirect",
                                                "title": "迁移到新范式", "risk": ""})
        assert r.status_code == 422, r.text
        # redirect + 空白 risk → 422
        r = await c.post("/api/insights", json={**base, "kind": "redirect",
                                                "title": "迁移到新范式", "risk": "   "})
        assert r.status_code == 422, r.text
        # redirect + 非空 risk → 201
        r = await c.post("/api/insights", json={**base, "kind": "redirect",
                                                "title": "迁移到新范式", "risk": "会打断现有用户习惯"})
        assert r.status_code == 201, r.text
        assert r.json()["risk"] == "会打断现有用户习惯"
        # 非 redirect 空 risk 仍允许（回归）
        r = await c.post("/api/insights", json={**base, "kind": "optimize",
                                                "title": "抽公共层", "risk": ""})
        assert r.status_code == 201, r.text
        """
    )
    expect_ok(proc)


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
