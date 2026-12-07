"""P2-2: spec reqpack + agent 回灌服务端校验。

覆盖验收（P2-2 任务单）：
1. 好 spec 通过（结构+章节+tech_stack 齐全 → 201）；
2. 缺章节拒收（422 列出缺失章节）；
3. tech_stack 无 registry/未知 registry 拒收；
4. --by 缺失或非 agent: 拒收（422）；
5. reqpack 出包（combo/project 原料 + 验收标准 + 章节模板）；
6. 校验器纯函数级测试（脱敏无关，主进程直测）；
7. tech_stack 真实性核验：mock verify_tech_stack 验证幻觉包拦截与离线降级。

测试策略：与 P2-1 同款子进程隔离跑 HTTP；纯函数主进程直测。
tech_stack 在线核验通过 monkeypatch verify_tech_stack 桩定（不发真网络请求）。
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest


BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

from app.services.spec_validation import (  # noqa: E402
    validate_spec_structure,
    validate_spec_with_online_check,
    REQUIRED_SECTIONS,
)
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402


def run_http_script(script_body: str, *, token: str | None = None,
                    files: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """files: {env_var_name: content} —— 写临时文件并把路径放进环境变量。
    用于向子进程传多行文本（md 等），避免注入破坏脚本缩进。"""
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "import httpx\n"
        "GOOD_MD = open(os.environ['GOOD_MD_PATH'], encoding='utf-8').read() "
        "if os.environ.get('GOOD_MD_PATH') else None\n"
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "p22.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        if token is None:
            env.pop("TRIDEA_TOKEN", None)
        else:
            env["TRIDEA_TOKEN"] = token
        for var, content in (files or {}).items():
            fp = Path(tmp) / var
            fp.write_text(content, encoding="utf-8")
            env[f"{var}_PATH"] = str(fp)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc):
    assert_ok(proc)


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

GOOD_STACK = [
    {"name": "fastapi", "registry": "pypi"},
    {"name": "react", "registry": "npm"},
    {"name": "sqlite", "registry": "builtin"},
]


# ---------------------------------------------------------------------------
# 校验器纯函数级
# ---------------------------------------------------------------------------

def test_validator_good_spec_passes():
    r = validate_spec_structure(
        name="中国象棋游戏", spec_markdown=GOOD_MD, feasibility=0.9, tech_stack=GOOD_STACK
    )
    assert r.ok, r.errors


def test_validator_missing_sections_rejected():
    broken = GOOD_MD.replace("## 架构设计 (Architecture)\n", "")
    r = validate_spec_structure(
        name="x", spec_markdown=broken, feasibility=0.9, tech_stack=GOOD_STACK
    )
    assert not r.ok
    assert any("架构设计" in e for e in r.errors)
    assert any("缺少必需章节" in e for e in r.errors)


def test_validator_all_sections_missing_lists_all():
    r = validate_spec_structure(name="x", spec_markdown="too short", tech_stack=GOOD_STACK)
    assert not r.ok
    joined = " ".join(r.errors)
    for zh, _ in REQUIRED_SECTIONS:
        assert zh in joined


def test_validator_string_stack_normalized():
    r = validate_spec_structure(
        name="x", spec_markdown=GOOD_MD, feasibility=0.9,
        tech_stack=["fastapi", {"name": "react", "registry": "npmjs"}],
    )
    assert r.ok, r.errors


def test_validator_unknown_registry_rejected():
    r = validate_spec_structure(
        name="x", spec_markdown=GOOD_MD,
        tech_stack=[{"name": "fastapi", "registry": "magical-registry"}],
    )
    assert not r.ok
    assert any("白名单" in e for e in r.errors)


def test_validator_empty_stack_rejected():
    r = validate_spec_structure(name="x", spec_markdown=GOOD_MD, tech_stack=[])
    assert not r.ok
    assert any("至少 1 项" in e for e in r.errors)


def test_validator_short_markdown_rejected():
    r = validate_spec_structure(
        name="x", spec_markdown="# t\n## 执行摘要\nbrief", tech_stack=GOOD_STACK
    )
    assert not r.ok
    assert any("过短" in e for e in r.errors)


def test_validator_feasibility_range():
    r = validate_spec_structure(
        name="x", spec_markdown=GOOD_MD, feasibility=1.5, tech_stack=GOOD_STACK
    )
    assert not r.ok
    assert any("feasibility" in e for e in r.errors)


def test_validator_blank_name_rejected():
    r = validate_spec_structure(name="  ", spec_markdown=GOOD_MD, tech_stack=GOOD_STACK)
    assert not r.ok


@pytest.mark.anyio
async def test_online_check_hallucinated_packages_rejected(monkeypatch):
    """核验比率低于阈值 → 拒收（幻觉包拦截）。"""
    async def fake_verify(packages):
        details = [
            {"name": p["name"], "exists": i == 0, "registry": p["registry"], "method": "registry"}
            for i, p in enumerate(packages)
        ]
        return {"total": len(packages), "verified": 1, "ratio": 1 / max(len(packages), 1),
                "details": details}

    import app.ai.searcher as searcher
    monkeypatch.setattr(searcher, "verify_tech_stack", fake_verify)

    r = await validate_spec_with_online_check(
        name="x", spec_markdown=GOOD_MD,
        tech_stack=[
            {"name": "fastapi", "registry": "pypi"},
            {"name": "totally-fake-pkg", "registry": "pypi"},
            {"name": "another-fake", "registry": "npm"},
            {"name": "more-fake", "registry": "npm"},
        ],
    )
    assert not r.ok
    assert any("真实性核验未通过" in e for e in r.errors)


@pytest.mark.anyio
async def test_online_check_offline_degrades_to_warning(monkeypatch):
    """核验器全部不可达（exists=None）→ 不拒收，只 warning。"""
    async def fake_verify(packages):
        details = [
            {"name": p["name"], "exists": None, "registry": p["registry"], "method": "registry"}
            for p in packages
        ]
        return {"total": len(packages), "verified": 0, "ratio": 0.0, "details": details}

    import app.ai.searcher as searcher
    monkeypatch.setattr(searcher, "verify_tech_stack", fake_verify)

    r = await validate_spec_with_online_check(
        name="x", spec_markdown=GOOD_MD, tech_stack=GOOD_STACK[:2]  # 两个在线可查项
    )
    assert r.ok, r.errors
    assert any("不可达" in w or "未核验" in w for w in r.warnings)


@pytest.mark.anyio
async def test_online_check_builtin_not_in_denominator():
    """builtin 项不参与在线核验（分母不含 builtin）。"""
    r = await validate_spec_with_online_check(
        name="x", spec_markdown=GOOD_MD,
        tech_stack=[{"name": "sqlite", "registry": "builtin"}],
    )
    assert r.ok, r.errors
    assert r.tech_report["checkable"] == 0


# ---------------------------------------------------------------------------
# HTTP 层（子进程）
# ---------------------------------------------------------------------------

def test_reqpack_issues_pack_with_material():
    proc = run_http_script(
        """
        # 无 combo 无 project → 422（GET 带 query 参数即可，无需 body）
        r = await c.get("/api/ai/specs/reqpack", params={"prompt": "做一个中国象棋游戏"})
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert "combo_id" in detail or "project_id" in detail
        """
    )
    expect_ok(proc)


def test_reqpack_with_project_and_template():
    proc = run_http_script(
        """
        r = await c.post("/api/projects", json={"name": "ChessProj"})
        pid = r.json()["id"]
        r = await c.get("/api/ai/specs/reqpack",
                        params={"project_id": pid, "prompt": "做一个中国象棋游戏"})
        assert r.status_code == 200, r.text
        pack = r.json()
        assert pack["prompt"] == "做一个中国象棋游戏"
        assert pack["project"]["name"] == "ChessProj"
        acc = pack["acceptance"]
        assert "执行摘要" in acc["required_sections"]
        assert "风险与对策" in acc["required_sections"]
        assert "## 执行摘要 (Executive Summary)" in pack["template"]
        assert acc["tech_verify_min_ratio"] > 0
        # writeback 指令自描述
        assert "spec create" in pack["writeback"]["new"]
        """
    )
    expect_ok(proc)


def test_ingest_good_spec_created():
    proc = run_http_script(
        """
        body = {
            "name": "中国象棋游戏",
            "spec_markdown": GOOD_MD,
            "feasibility": 0.9,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"},
                           {"name": "unknown-reg-thing", "registry": "builtin"}],
            "by": "agent:hermes-coder",
        }
        r = await c.post("/api/ai/specs/ingest", json=body)
        assert r.status_code == 201, r.text
        data = r.json()
        # 卡 2a942477 / A7（2026-10-04）：原断言 `"done"` —— 那是 ingest 的**硬编码值**，
        # 而它不在任何展示词表里（前端 statusLabel 只认 verified/draft/needs_revision/superseded
        # ⇒ 会原样显示英文）。现统一为 `SPEC_STATUS_DEFAULT`（= "verified"）。
        # ⚠️ 这里是**子进程 body**（独立解释器），不能 import 主进程的常量 ⇒ 写字面量，
        #    并由 `test_spec_status_contract.py::test_ingest_no_longer_writes_literal_done`
        #    机械保证"常量 == verified"这件事不会漂移。
        assert data["status"] == "verified", data["status"]
        assert data["id"]
        # spec 详情可查，role/status 正确
        r2 = await c.get(f"/api/ai/specs/{data['id']}")
        assert r2.status_code == 200
        assert r2.json()["name"] == "中国象棋游戏"
        """,
        files={"GOOD_MD": GOOD_MD},
    )
    expect_ok(proc)


def test_ingest_missing_section_rejected_422():
    broken = GOOD_MD.replace("## 架构设计 (Architecture)\n", "")
    proc = run_http_script(
        """
        body = {
            "name": "坏方案",
            "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
        }
        r = await c.post("/api/ai/specs/ingest", json=body)
        assert r.status_code == 422, r.text
        errs = r.json()["detail"]["errors"]
        assert any("架构设计" in e for e in errs)
        # 拒收留痕：activity 有 spec_ingest_rejected
        log = (await c.get("/api/activity", params={"action": "spec_ingest_rejected"})).json()
        assert log["total"] == 1
        """,
        files={"GOOD_MD": broken},
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# E85 独立复核发现①的回归守卫：**不信"行为零变化"这句声称，直接测边界**
#
# 复核者实测到的分歧：把 `_resolve_write_actor` 的默认校验直接套到 ingest 上之后，
# `SpecIngestBody.by` 只查前缀（无 max_length），而 `_validate_actor` 有 `len > 100 → 422`
# ⇒ `len(by) = 101` 起"旧通新 422"（精确边界：99/100 无差异，101/102 分歧）。
#
# ⇒ 修法是在 `_resolve_write_actor` 上加 `validate_explicit=False` 开关（判据没变松：
#    `by` 的合法性仍由 schema 层原有校验器把关），本用例把边界钉死。
# ---------------------------------------------------------------------------
def test_ingest_actor_length_boundary_is_now_64():
    """`len(by)` 的边界**已由 100 收紧为 64**（卡 `c3700337` 定夺结果）。

    ⚠️ **本用例在 2026-09-26 被有意改过** —— 它原先断言的是相反的事：
    "99/100/101/102 一律 201（= E85 修前行为），不许出现 422 台阶"。
    当时的取舍是**保行为零变化**（宁可让 ingest 的值域比别处宽，也不引入任何新拒绝）。

    **为什么现在改成相反**：老板 2026-09-26 的定位指令把"值域一致性"重新提上台面，且
    Lead 实测普查确认**存量零风险**（全库 agent: 形态的长值 = 0）⇒ 保留宽值域**只带来不一致、不带来兼容性**。
    收紧后 ingest 与 `by`/`checked_by`/claim/writer 的 <name> 上界**统一为 64**（`actor_name_error` 单一来源）。

    为什么照旧值得单独立一条：这条路径**可达性低**（正常 actor 远短于 64），
    任何"顺手加/撤一道校验"都不会在生产里被发现 —— 只有这条用例会红。
    """
    # 必须用**完整** md：缺章节会在 actor 分支之前就被校验器拒掉，测不到我们要测的那条路。
    proc = run_http_script(
        """
        # 64 = 边界内（放行）
        for n in (1, 63, 64):
            body = {
                "name": f"边界 {n}",
                "spec_markdown": GOOD_MD,
                "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
                "by": "agent:" + "a" * n,
            }
            r = await c.post("/api/ai/specs/ingest", json=body)
            assert r.status_code == 201, (n, r.status_code, r.text[:200])
        # 65 起 = 越界（422，且在写库前拦下）
        for n in (65, 99, 100, 101, 102):
            body = {
                "name": f"边界 {n}",
                "spec_markdown": GOOD_MD,
                "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
                "by": "agent:" + "a" * n,
            }
            r = await c.post("/api/ai/specs/ingest", json=body)
            assert r.status_code == 422, (n, r.status_code, r.text[:200])
        """,
        files={"GOOD_MD": GOOD_MD},
    )
    expect_ok(proc)
def test_ingest_rejects_non_agent_by():
    proc = run_http_script(
        """
        body = {
            "name": "x", "spec_markdown": "short", "by": "human",
        }
        r = await c.post("/api/ai/specs/ingest", json=body)
        assert r.status_code == 422, r.text
        assert "agent:" in str(r.json()["detail"])
        r = await c.post("/api/ai/specs/ingest", json={**body, "by": ""})
        assert r.status_code == 422
        """
    )
    expect_ok(proc)


def test_ingest_unknown_registry_rejected():
    proc = run_http_script(
        """
        body = {
            "name": "x",
            "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "fastapi", "registry": "pypi"},
                           {"name": "weird", "registry": "nonexistent-registry"}],
            "by": "agent:hermes-coder",
        }
        r = await c.post("/api/ai/specs/ingest", json=body)
        assert r.status_code == 422, r.text
        errs = r.json()["detail"]["errors"]
        assert any("白名单" in e for e in errs)
        """,
        files={"GOOD_MD": GOOD_MD},
    )
    expect_ok(proc)


def test_ingest_update_existing_spec_versions():
    proc = run_http_script(
        """
        body = {
            "name": "中国象棋游戏",
            "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
        }
        r = await c.post("/api/ai/specs/ingest", json=body)
        assert r.status_code == 201, r.text
        sid = r.json()["id"]

        # 第二版覆写：attempt_count +1，旧内容进 attempt_history
        md_v2 = GOOD_MD.replace("支持人机对战与联机对战", "支持人机对战、联机与棋力天梯")
        body2 = {**body, "spec_markdown": md_v2}
        r = await c.put(f"/api/ai/specs/{sid}/ingest", json=body2)
        assert r.status_code == 200, r.text
        r2 = await c.get(f"/api/ai/specs/{sid}")
        spec = r2.json()
        assert spec["attempt_count"] == 2
        assert len(spec["attempt_history"]) == 1
        assert "支持人机对战与联机对战" in spec["attempt_history"][0]["spec_markdown"]
        assert "棋力天梯" in spec["spec_markdown"]
        """,
        files={"GOOD_MD": GOOD_MD},
    )
    expect_ok(proc)


def test_ingest_from_combo_lineage():
    proc = run_http_script(
        """
        # 造一个 combo（直接经 notes+ai 管线太重，这里直接走 DB）
        from app.database import async_session
        from app.models.combo import Combo
        async with async_session() as db:
            combo = Combo(content="象棋+AI 对战想法融合", value_score=0.7)
            db.add(combo)
            await db.commit()
            cid = combo.id
        body = {
            "name": "中国象棋游戏",
            "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
            "from_combo": cid,
        }
        r = await c.post("/api/ai/specs/ingest", json=body)
        assert r.status_code == 201, r.text
        r2 = await c.get(f"/api/ai/specs/{r.json()['id']}")
        assert r2.json()["combo_id"] == cid
        """,
        files={"GOOD_MD": GOOD_MD},
    )
    expect_ok(proc)


def test_ingest_from_combo_missing_404():
    proc = run_http_script(
        """
        body = {
            "name": "x", "spec_markdown": GOOD_MD,
            "tech_stack": [{"name": "sqlite", "registry": "builtin"}],
            "by": "agent:hermes-coder",
            "from_combo": "no-such-combo",
        }
        r = await c.post("/api/ai/specs/ingest", json=body)
        assert r.status_code == 404, r.text
        """,
        files={"GOOD_MD": GOOD_MD},
    )
    expect_ok(proc)


def test_reqpack_activity_recorded():
    proc = run_http_script(
        """
        r = await c.post("/api/projects", json={"name": "P"})
        pid = r.json()["id"]
        await c.get("/api/ai/specs/reqpack", params={"project_id": pid, "prompt": "x"})
        log = (await c.get("/api/activity", params={"action": "reqpack_issued"})).json()
        assert log["total"] == 1
        """
    )
    expect_ok(proc)
