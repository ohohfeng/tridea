"""敏感隔离阶段 3：**写闸 + 读式 POST/回显出口 + spec 派生洗白**。

总卡 267e64a4（用户裁决 R-20261122-06/07：A/B 两槽共用同一 Tridea，隔离在实例内按
调用者身份完成）。阶段 1（ffc5004）做身份与项目写闸，阶段 2（d7e7a4e + 0056a9f）做全部
**读**路径过滤。本文件验收阶段 3：

| 组 | 卡面要求 | 本文件落点 |
|---|---|---|
| A | 写端点目标资源归属隐藏项目 ⇒ 403；建卡/改绑到隐藏项目 ⇒ 403；后台直写跳过 | `test_ordinary_hidden_write_*`、`test_cross_project_write_*`、`test_background_*` |
| B | 读式 POST / 写响应回显不得取到隐藏内容（vision 404、path-rules 聚合、work public_view、combo 融合、spec regenerate 404） | `test_vision_*`、`test_path_rules_*`、`test_work_*`、`test_combo_generate_*`、`test_spec_regenerate_*` |
| C | 身份无关生成器（`spec_generation._select_combos`）无条件排除隐藏 combo（传递闭包） | `test_select_combos_excludes_hidden_*` + 变异自检 |

## 四条验收（卡面）与本文件的对应

1. **每类各一条机械用例**：`test_ordinary_hidden_write_denied` 按"类"参数化（tasks / notes /
   insights / lineage / requirements / combos / specs / jobs / work / files），断言
   **403/404 + 响应体不含任何隐藏哨兵**；`test_privileged_control_*` 是**负向的负向**
   （同一批目标带特权令牌 ⇒ 不被拦，证明不是"全隐藏"）。
2. **可见资源写操作照常成功**：`test_ordinary_can_write_visible_resources`（每个域一条）。
3. **后台直写跳过敏感项目**：`test_background_upstream_check_skips_sensitive`（handler 级）
   + `test_background_fill_script_skips_sensitive`（脚本子进程级，断言**零写入**）。
4. **冻结断言 r16/r20/r25 不动 + 受影响域回归绿**：由跑 `test_file_scan_*` /
   `test_caption*` / `test_fts*` 等既有套件证明（本文件不复制它们的断言）。

## 变异自检（证明这些断言能失败，不是假绿）

`test_mutation_*` 用 `monkeypatch` 把端点/服务里**已接线**的判据替换成"不过滤"，
然后断言"泄漏必须出现"（例如：把 `files.hidden_file_ref` 换成恒 False ⇒ vision 不再 404；
把 `spec_generation.hidden_combo_ids` 换成空集 ⇒ 隐藏 combo 进入候选）。
不修改活树文件，效果等价于删掉那条过滤条件。

## harness 纪律（同阶段 1/2 的两份测试）

进程内 `ASGITransport` + 独立 sqlite 引擎 + `dependency_overrides[get_db]`；
不启动 lifespan、不连真实库、不碰 8010；令牌按用例 `monkeypatch.setenv`
（`app/sensitivity.py` 每次调用重读 env，同进程切换身份是真实支持的语义）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, true

pytestmark = pytest.mark.anyio

TOKEN_ENV = "TRIDEA_SENSITIVE_TOKEN"
TOKEN_HEADER = "X-Tridea-Sensitive-Token"
TOKEN = "sensitivity-phase3-fixture-token"

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

# ---------------------------------------------------------------------------
# 固定数据：1 个敏感项目 + 1 个普通项目，每个域各 ≥1 行（哨兵串用于"出现 0 次"断言）
# ---------------------------------------------------------------------------

S_PID = "p-sens-p3"
S_NAME = "SENSPROJNAME-p3"
S_SLUG = "sensslug-p3"
S_REPO_SEGMENT = "SECRETREPO-p3"
S_TASK = "t-sens-p3"
S_TASK_TITLE = "SENSTASKTITLE-p3"
S_STEP = "st-sens-p3"
S_STEP_TITLE = "SENSSTEPTITLE-p3"
S_NOTE = "n-sens-p3"
S_NOTE_CONTENT = "SENSNOTECONTENT-p3"
S_INSIGHT = "i-sens-p3"
S_INSIGHT_TITLE = "SENSINSIGHTTITLE-p3"
S_LINEAGE = "ln-sens-p3"
S_LINEAGE_NOTE = "SENSLINEAGENOTE-p3"
S_REQ_VERBATIM = "SENSREQVERBATIM-p3"
S_ENTRY_ID = 901
S_COMBO = "combo-sens-p3"
S_COMBO_CONTENT = "SENSCOMBOCONTENT-p3"
S_COMBO_L2 = "combo-sens-l2-p3"
S_COMBO_L2_CONTENT = "SENSCOMBOL2CONTENT-p3"
S_COMBO_MIX = "combo-sens-mix-p3"
S_COMBO_MIX_CONTENT = "SENSCOMBOMIXCONTENT-p3"
S_SPEC = "spec-sens-p3"
S_SPEC_NAME = "SENSSPECNAME-p3"
S_SPEC_MD = "SENSSPECMARKDOWN-p3"
S_JOB_QUEUED = "job-sens-queued-p3"
S_JOB_FAILED = "job-sens-failed-p3"
S_JOB_SUMMARY = "SENSJOBSUMMARY-p3"
S_WORK = "work-sens-p3"
S_FILE = "fl-sens-p3"
S_FILE_CONTENT = "SENSFILECONTENT-p3"
S_FILENAME = "SENSFILENAME-p3.txt"
S_BATCH = "batch-sens-p3"

N_PID = "p-norm-p3"
N_NAME = "NORMALPROJNAME-p3"
N_SLUG = "normalslug-p3"
N_TASK = "t-norm-p3"
N_TASK_TITLE = "NORMALTASKTITLE-p3"
N_STEP = "st-norm-p3"
N_NOTE = "n-norm-p3"
N_INSIGHT = "i-norm-p3"
N_INSIGHT_TITLE = "NORMALINSIGHTTITLE-p3"
N_LINEAGE = "ln-norm-p3"
N_ENTRY_ID = 902
N_COMBO = "combo-norm-p3"
N_COMBO_CONTENT = "NORMALCOMBOCONTENT-p3"
N_SPEC = "spec-norm-p3"
N_JOB_QUEUED = "job-norm-queued-p3"
N_WORK = "work-norm-p3"
N_FILE = "fl-norm-p3"
N_FILENAME = "NORMALFILENAME-p3.txt"
N_BATCH = "batch-norm-p3"

#: 普通身份的**任何写请求响应**里一个都不许出现的哨兵（敏感项目 + 全部子行 + 路径段）。
SENSITIVE_TOKENS = (
    S_PID, S_NAME, S_SLUG, S_REPO_SEGMENT,
    S_TASK, S_TASK_TITLE, S_STEP, S_STEP_TITLE,
    S_NOTE, S_NOTE_CONTENT,
    S_INSIGHT, S_INSIGHT_TITLE,
    S_LINEAGE, S_LINEAGE_NOTE,
    S_REQ_VERBATIM,
    S_COMBO, S_COMBO_CONTENT, S_COMBO_L2, S_COMBO_L2_CONTENT,
    S_COMBO_MIX, S_COMBO_MIX_CONTENT,
    S_SPEC, S_SPEC_NAME, S_SPEC_MD,
    S_JOB_QUEUED, S_JOB_FAILED, S_JOB_SUMMARY,
    S_WORK, S_FILE, S_FILE_CONTENT, S_FILENAME, S_BATCH,
)

#: 冻结断言（r16/r20/r25）所在文件由回归命令直接覆盖（本卡不改它们；
#: 本文档开头「验收 4」段已说明——此处不再重复登记文件清单）。


# ---------------------------------------------------------------------------
# HTTP harness（进程内 ASGI + 独立 sqlite；不跑 lifespan）
# ---------------------------------------------------------------------------


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def api(tmp_path, monkeypatch):
    from app import config
    from app.api import tasks_ext
    from app.database import Base, get_db
    from app.main import app

    scan_base = tmp_path / "scanroot"
    scan_base.mkdir()
    monkeypatch.setenv("TRIDEA_FILE_SCAN_BASE", str(scan_base))
    monkeypatch.setenv("TRIDEA_ISSUE_INDEX", str(tmp_path / "absent-index.json"))
    for name in (
        TOKEN_ENV, "TRIDEA_TOKEN", "TRIDEA_ACTOR_BINDING_MODE",
        "TRIDEA_ACTOR_ALLOWLIST", "TRIDEA_TOKEN_ACTOR", "TRIDEA_REQUIRE_READ_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config.settings, "TRIDEA_TOKEN", None)
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)

    engine = _engine_for(tmp_path / "sensitivity_p3.sqlite")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = _sessionmaker(engine)

    async def isolated_db():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, isolated_db)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://tridea.test",
        trust_env=False,
    ) as client:
        yield client, sessions, tmp_path
    await engine.dispose()


def _engine_for(db_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    return create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")


def _sessionmaker(engine):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(engine, expire_on_commit=False)


def privileged_headers(monkeypatch) -> dict[str, str]:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    return {TOKEN_HEADER: TOKEN}


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 数据种子
# ---------------------------------------------------------------------------


async def seed(sessions, tmp_path):
    """两套同构数据：敏感项目 + 普通项目，每域各 ≥1 行。返回路径。"""
    from app.models.app_spec import AppSpec
    from app.models.combo import Combo
    from app.models.file_scan import (
        DisposeApprovalBatch,
        DisposeApprovalBatchItem,
        FileEntry,
        FileLocation,
    )
    from app.models.insight import Insight
    from app.models.job import Job
    from app.models.lineage import LineageNode
    from app.models.note import Note
    from app.models.project import Project
    from app.models.requirement import RequirementEntry
    from app.models.task import Task
    from app.models.task_step import TaskStep
    from app.models.work import WorkItem

    sensitive_repo = str(tmp_path / "repos" / S_REPO_SEGMENT)
    normal_repo = str(tmp_path / "repos" / "NORMALREPO-p3")
    now = datetime.utcnow()

    async with sessions() as db:
        db.add_all([
            Project(id=S_PID, name=S_NAME, slug=S_SLUG, repo_path=sensitive_repo,
                    sensitive=True, status="active", completion=0.0,
                    tech_stack=[], tags=[]),
            Project(id=N_PID, name=N_NAME, slug=N_SLUG, repo_path=normal_repo,
                    status="active", completion=0.0, tech_stack=[], tags=[]),
        ])
        db.add_all([
            Task(id=S_TASK, title=S_TASK_TITLE, detail="SENSITIVEDETAIL-p3",
                 project_id=S_PID, status="inbox", priority=2, source="manual"),
            TaskStep(id=S_STEP, task_id=S_TASK, seq=1, title=S_STEP_TITLE),
            Task(id=N_TASK, title=N_TASK_TITLE, detail="normal detail",
                 project_id=N_PID, status="inbox", priority=2, source="manual"),
            TaskStep(id=N_STEP, task_id=N_TASK, seq=1, title="NORMALSTEPTITLE-p3"),
            Note(id=S_NOTE, content=S_NOTE_CONTENT, project_id=S_PID, kind="note"),
            Note(id=N_NOTE, content="NORMALNOTECONTENT-p3", project_id=N_PID, kind="note"),
            RequirementEntry(id=S_ENTRY_ID, project_id=S_PID, verbatim=S_REQ_VERBATIM,
                             source="user-original", status="active", r_id="R-S-p3"),
            RequirementEntry(id=N_ENTRY_ID, project_id=N_PID, verbatim="NORMALREQVERBATIM-p3",
                             source="user-original", status="active", r_id="R-N-p3"),
            Insight(id=S_INSIGHT, title=S_INSIGHT_TITLE, rationale="sens rationale",
                    target_project_id=S_PID, related_project_ids=[S_PID],
                    state="new", writer="human", evidence=[]),
            Insight(id=N_INSIGHT, title=N_INSIGHT_TITLE, rationale="normal rationale",
                    target_project_id=N_PID, related_project_ids=[N_PID],
                    state="new", writer="human", evidence=[]),
            LineageNode(id=S_LINEAGE, node_type="fork", source_ref=S_TASK,
                        project_id=S_PID, note=S_LINEAGE_NOTE, actor="human",
                        root_id=S_LINEAGE, parent_id=None, title="sens lineage",
                        branch_label="A", depth=0, is_mainline=False, status="active"),
            LineageNode(id=N_LINEAGE, node_type="fork", source_ref=N_TASK,
                        project_id=N_PID, note="normal lineage note", actor="human",
                        root_id=N_LINEAGE, parent_id=None, title="normal lineage",
                        branch_label="A", depth=0, is_mainline=False, status="active"),
            Combo(id=S_COMBO, content=S_COMBO_CONTENT, parent_ids=[S_NOTE],
                  value_score=0.9, practicality_score=0.9, category="practical",
                  combo_level=1, is_active=True),
            # 传递闭包：纯 combo 父（不直接引用隐藏纸条）也必须被排除。
            Combo(id=S_COMBO_L2, content=S_COMBO_L2_CONTENT, parent_ids=[S_COMBO],
                  value_score=0.9, practicality_score=0.9, category="practical",
                  combo_level=2, is_active=True),
            # 混合父集（敏感 + 普通）：fail-safe 方向也要排除。
            Combo(id=S_COMBO_MIX, content=S_COMBO_MIX_CONTENT,
                  parent_ids=[S_NOTE, N_NOTE], value_score=0.9,
                  practicality_score=0.9, category="practical", combo_level=1,
                  is_active=True),
            Combo(id=N_COMBO, content=N_COMBO_CONTENT, parent_ids=[N_NOTE],
                  value_score=0.9, practicality_score=0.9, category="practical",
                  combo_level=1, is_active=True),
            AppSpec(id=S_SPEC, name=S_SPEC_NAME, spec_markdown=S_SPEC_MD,
                    project_id=S_PID, thread_id="th-s-p3", status="draft"),
            AppSpec(id=N_SPEC, name="NORMALSPECNAME-p3", spec_markdown="NORMALSPECMD-p3",
                    project_id=N_PID, thread_id="th-n-p3", status="draft"),
            Job(id=S_JOB_QUEUED, job_type="spec_generate", status="queued",
                payload={"project_id": S_PID, "prompt": "SENSPROMPT-p3"}),
            Job(id=S_JOB_FAILED, job_type="upstream_check", status="failed",
                payload={}, result={"project_id": S_PID,
                                    "summary": S_JOB_SUMMARY}),
            Job(id=N_JOB_QUEUED, job_type="spec_generate", status="queued",
                payload={"project_id": N_PID}),
            WorkItem(id=S_WORK, work_type="file_delete", target_type="file_location",
                     target_id=S_FILE, status="pending", attempts=0,
                     payload={"host_path": sensitive_repo + "/" + S_FILENAME}),
            # 阶段 3 补的形状：目标=隐藏文件、**payload 为空**（只判 payload.host_path 会漏）。
            WorkItem(id="work-sens-loc-target-p3", work_type="file_delete",
                     target_type="file_location", target_id=S_FILE, status="pending",
                     attempts=0, payload={}),
            WorkItem(id=N_WORK, work_type="triage", target_type="note",
                     target_id=N_NOTE, status="pending", attempts=0,
                     payload={"note_id": N_NOTE}),
            DisposeApprovalBatch(id=S_BATCH, created_by="human", status="open",
                                 note="sens batch"),
            DisposeApprovalBatch(id=N_BATCH, created_by="human", status="open",
                                 note="normal batch"),
        ])
        entries = [
            ("fe-sens-p3", S_FILE_CONTENT, S_FILE, sensitive_repo + "/" + S_FILENAME,
             "sub/" + S_FILENAME, "文档", True, now - timedelta(days=30)),
            ("fe-norm-p3", "NORMALFILECONTENT-p3", N_FILE, normal_repo + "/" + N_FILENAME,
             "sub/" + N_FILENAME, "文档", True, now - timedelta(days=30)),
        ]
        for entry_id, content, loc_id, host_path, rel_path, category, is_text, mtime in entries:
            db.add(FileEntry(id=entry_id, sha256=_sha(entry_id), size=len(content),
                             ext=".txt", category=category, content_text=content,
                             is_text=is_text, content_bytes=len(content)))
            db.add(FileLocation(
                id=loc_id, file_entry_id=entry_id, host_path=host_path,
                rel_path=rel_path, size=len(content), mtime=time.time() - 30 * 86400,
                first_seen=now - timedelta(days=1), last_seen=now,
                status="indexed", origin_kind="user_file",
            ))
        db.add_all([
            DisposeApprovalBatchItem(batch_id=S_BATCH, location_id=S_FILE),
            DisposeApprovalBatchItem(batch_id=N_BATCH, location_id=N_FILE),
        ])
        await db.commit()
    return {"sensitive_repo": sensitive_repo, "normal_repo": normal_repo}


def assert_no_leak(resp, label, *, where=None):
    """**负向断言**：响应体里不得出现任何隐藏哨兵（id / 标题 / 正文 / 路径段）。"""
    text = resp.text
    leaked = [tok for tok in SENSITIVE_TOKENS if tok in text]
    assert not leaked, f"{label}: 响应泄漏了隐藏哨兵 {leaked[:5]}（status={resp.status_code}）"
    if where is not None:
        assert not any(tok in json.dumps(where, ensure_ascii=False) for tok in SENSITIVE_TOKENS)


# ---------------------------------------------------------------------------
# 数据构造 helper：请求体
# ---------------------------------------------------------------------------


def insight_body(project_id: str, evidence: list) -> dict:
    return {
        "kind": "optimize",
        "target_project_id": project_id,
        "title": "ORDINARYINSIGHT-p3",
        "rationale": "ordinary rationale",
        "evidence": evidence,
        "writer": "agent:tester",
        "model": "fixture-model",
        "confidence": 0.9,
    }


def spec_ingest_body(project_id: str | None = None, combo_id: str | None = None) -> dict:
    return {
        "name": "ORDINARYSPEC-p3",
        "spec_markdown": "# ordinary spec\n\nbody",
        "feasibility": 0.8,
        "tech_stack": [],
        "by": "agent:tester",
        "project_id": project_id,
        "from_combo": combo_id,
    }


def ordinary_hidden_write_cases(tmp_path) -> list[tuple[str, str, str, dict, int]]:
    """(class, label, path, kwargs, expected_status)。

    普通身份对**隐藏目标**的写请求：全部 403；两个"读式 POST"按读规则 404。
    """
    sensitive_repo = str(tmp_path / "repos" / S_REPO_SEGMENT)
    hidden_path = sensitive_repo + "/" + S_FILENAME
    return [
        # ── A：tasks ─────────────────────────────────────────────────────
        ("tasks", "task_patch", f"/api/tasks/{S_TASK}", {"json": {"priority": 3}}, 403),
        ("tasks", "task_done", f"/api/tasks/{S_TASK}/done", {"json": {"note": "x"}}, 403),
        ("tasks", "task_note", f"/api/tasks/{S_TASK}/note", {"json": {"note": "x"}}, 403),
        ("tasks", "task_review", f"/api/tasks/{S_TASK}/review",
         {"json": {"note": "x", "checked_by": "human", "check_method": "manual"}}, 403),
        ("tasks", "task_steps_post", f"/api/tasks/{S_TASK}/steps",
         {"json": {"title": "x"}}, 403),
        ("tasks", "task_step_patch", f"/api/tasks/steps/{S_STEP}",
         {"json": {"status": "in_progress"}}, 403),
        ("tasks", "task_create_hidden_project", "/api/tasks",
         {"json": {"title": "x", "project_id": S_PID}}, 403),
        ("tasks", "task_patch_move_to_hidden", f"/api/tasks/{N_TASK}",
         {"json": {"project_id": S_PID}}, 403),
        ("tasks", "task_reference_hidden_note", "/api/tasks",
         {"json": {"title": "x", "evidence": [f"note:{S_NOTE}"]}}, 403),
        # ── A：notes ─────────────────────────────────────────────────────
        ("notes", "note_patch", f"/api/notes/{S_NOTE}", {"json": {"content": "x"}}, 403),
        ("notes", "note_delete", f"/api/notes/{S_NOTE}", {}, 403),
        ("notes", "note_restore", f"/api/notes/{S_NOTE}/restore", {}, 403),
        ("notes", "note_create_hidden_project", "/api/notes",
         {"json": {"content": "x", "project_id": S_PID}}, 403),
        ("notes", "note_judge_hidden_note", "/api/notes/judge",
         {"json": {"by": "human", "items": [{"note_id": S_NOTE, "priority": 1}]}}, 403),
        ("notes", "note_judge_move_to_hidden", "/api/notes/judge",
         {"json": {"by": "human",
                   "items": [{"note_id": N_NOTE, "project_id": S_PID}]}}, 403),
        # ── A：insights ──────────────────────────────────────────────────
        ("insights", "insight_adopt", f"/api/insights/{S_INSIGHT}/adopt", {"json": {}}, 403),
        ("insights", "insight_to_task", f"/api/insights/{S_INSIGHT}/to_task", {"json": {}}, 403),
        ("insights", "insight_dismiss", f"/api/insights/{S_INSIGHT}/dismiss", {"json": {}}, 403),
        ("insights", "insight_revise", f"/api/insights/{S_INSIGHT}/revise",
         {"json": {"note": "x", "title": "t"}}, 403),
        ("insights", "insight_create_hidden_target", "/api/insights",
         {"json": insight_body(S_PID, [S_NOTE])}, 403),
        # ── A：lineage ───────────────────────────────────────────────────
        ("lineage", "lineage_patch", f"/api/lineage/{S_LINEAGE}", {"json": {"title": "x"}}, 403),
        ("lineage", "lineage_fork", f"/api/lineage/{S_LINEAGE}/fork",
         {"json": {"note": "x", "actor": "human"}}, 403),
        ("lineage", "lineage_merge", f"/api/lineage/{S_LINEAGE}/merge",
         {"json": {"note": "x", "actor": "human"}}, 403),
        ("lineage", "lineage_revive", f"/api/lineage/{S_LINEAGE}/revive",
         {"json": {"note": "x", "actor": "human"}}, 403),
        # ── A：requirements ──────────────────────────────────────────────
        ("requirements", "requirements_append", f"/api/projects/{S_PID}/requirements",
         {"json": {"verbatim": "x", "source": "user-original", "by": "human"}}, 403),
        ("requirements", "requirements_status",
         f"/api/requirements/{S_ENTRY_ID}/status",
         {"json": {"status": "sunk", "by": "human"}}, 403),
        # ── A：combos ────────────────────────────────────────────────────
        ("combos", "combo_patch", f"/api/combos/{S_COMBO}",
         {"json": {"content_en": "x"}}, 403),
        # 父 combo 是**派生**的（纯 combo 父）—— 只判直接父纸条的实现会漏。
        ("combos", "combo_generate_derived_parent", "/api/combos/generate",
         {"json": {"parent_ids": [S_COMBO_L2, N_COMBO]}}, 403),
        ("combos", "combo_generate_note_parent", "/api/combos/generate",
         {"json": {"parent_ids": [S_NOTE, N_NOTE]}}, 403),
        # ── A：specs ─────────────────────────────────────────────────────
        ("specs", "spec_patch", f"/api/ai/specs/{S_SPEC}",
         {"json": {"user_prompt": "x"}}, 403),
        ("specs", "spec_delete", f"/api/ai/specs/{S_SPEC}", {}, 403),
        ("specs", "spec_ingest_update", f"/api/ai/specs/{S_SPEC}/ingest",
         {"json": spec_ingest_body()}, 403),
        # 创建子行时归属隐藏项目（方案生成/回灌两条入口）
        ("specs", "spec_ingest_create_hidden_project", "/api/ai/specs/ingest",
         {"json": spec_ingest_body(S_PID)}, 403),
        ("specs", "ai_recommend_hidden_project", "/api/ai/recommend",
         {"json": {"project_id": S_PID}}, 403),
        # 读式 POST：按读规则 404（卡面 B 组点名"隐藏 spec → 404，不是 202"）。
        ("specs", "spec_regenerate_hidden", f"/api/ai/specs/{S_SPEC}/regenerate",
         {"json": {}}, 404),
        # ── A：jobs ──────────────────────────────────────────────────────
        ("jobs", "job_cancel", f"/api/jobs/{S_JOB_QUEUED}/cancel", {}, 403),
        ("jobs", "job_retry", f"/api/jobs/{S_JOB_FAILED}/retry", {}, 403),
        # ── A/B：work ────────────────────────────────────────────────────
        ("work", "work_claim", f"/api/work/{S_WORK}/claim",
         {"json": {"by": "agent:tester"}}, 403),
        ("work", "work_complete", f"/api/work/{S_WORK}/complete",
         {"json": {"by": "agent:tester", "result": "x"}}, 403),
        ("work", "work_fail", f"/api/work/{S_WORK}/fail", {"json": {"error": "x"}}, 403),
        ("work", "work_enqueue_hidden_path", "/api/work/enqueue",
         {"json": {"target_type": "file_location", "target_id": S_FILE,
                   "work_type": "file_delete", "payload": {"host_path": hidden_path}}}, 403),
        ("work", "work_enqueue_hidden_note", "/api/work/enqueue",
         {"json": {"target_type": "note", "target_id": S_NOTE,
                   "work_type": "triage", "payload": {"note_id": S_NOTE}}}, 403),
        # target=隐藏文件、payload 为空：归属只在 target_id 上（payload.host_path 判据漏这种）
        ("work", "work_enqueue_hidden_location_target", "/api/work/enqueue",
         {"json": {"target_type": "file_location", "target_id": S_FILE,
                   "work_type": "file_delete", "payload": {}}}, 403),
        # ── A：projects（阶段 1 的写闸；阶段 3 复核未回退）─────────────────
        ("projects", "project_patch_hidden", f"/api/projects/{S_PID}",
         {"json": {"sensitive": False}}, 403),
        ("projects", "project_patch_hidden_rename", f"/api/projects/{S_PID}",
         {"json": {"name": "RENAMED-p3"}}, 403),
        # ── B：files（读式 POST vision 404；写 decide 403）────────────────
        ("files", "vision_hidden", f"/api/files/{S_FILE}/vision", {}, 404),
        ("files", "decide_hidden", f"/api/files/{S_FILE}/decide",
         {"json": {"action": "keep", "by": "human"}}, 403),
        ("files", "decide_batch_hidden", "/api/files/decide-batch",
         {"json": {"ids": [S_FILE, N_FILE], "action": "keep", "by": "human"}}, 403),
        ("files", "approval_batch_hidden", "/api/files/approval-batches",
         {"json": {"location_ids": [S_FILE], "by": "human"}}, 403),
        ("files", "approval_batch_close_hidden",
         f"/api/files/approval-batches/{S_BATCH}/close",
         {"json": {"by": "human"}}, 403),
    ]


# ---------------------------------------------------------------------------
# 机械用例 #1：普通身份对隐藏目标的**每一类**写请求都被拒 + 响应体 0 泄漏
# ---------------------------------------------------------------------------


@pytest.fixture(params=[
    "projects", "tasks", "notes", "insights", "lineage", "requirements",
    "combos", "specs", "jobs", "work", "files",
])
def write_class(request):
    """按**类**参数化：每个域至少一条写闸机械用例（失败 node id 直接指到类）。"""
    return request.param


async def test_ordinary_hidden_write_denied(api, write_class):
    """普通身份（未配敏感令牌）对隐藏目标的写请求：403 / 读式 POST 404，响应体 0 泄漏。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    cases = [c for c in ordinary_hidden_write_cases(tmp_path) if c[0] == write_class]
    assert cases, f"类 {write_class} 没有用例"
    failures = []
    for _cls, label, path, kwargs, expected in cases:
        resp = await _send(client, label, path, kwargs)
        if resp.status_code != expected:
            failures.append((label, resp.status_code, expected, resp.text[:200]))
            continue
        leaked = [tok for tok in SENSITIVE_TOKENS if tok in resp.text]
        if leaked:
            failures.append((label, "LEAK", leaked[:5], resp.text[:200]))
    assert not failures, f"隐藏写闸失败：{failures}"


_METHODS = {
    "task_patch": "PATCH", "task_done": "POST", "task_note": "POST",
    "task_review": "POST", "task_steps_post": "POST", "task_step_patch": "PATCH",
    "task_create_hidden_project": "POST", "task_patch_move_to_hidden": "PATCH",
    "task_reference_hidden_note": "POST",
    "note_patch": "PATCH", "note_delete": "DELETE", "note_restore": "POST",
    "note_create_hidden_project": "POST", "note_judge_hidden_note": "POST",
    "note_judge_move_to_hidden": "POST",
    "insight_adopt": "POST", "insight_to_task": "POST", "insight_dismiss": "POST",
    "insight_revise": "POST", "insight_create_hidden_target": "POST",
    "lineage_patch": "PATCH", "lineage_fork": "POST", "lineage_merge": "POST",
    "lineage_revive": "POST",
    "requirements_append": "POST", "requirements_status": "PATCH",
    "combo_patch": "PATCH", "combo_generate_derived_parent": "POST",
    "combo_generate_note_parent": "POST",
    "spec_patch": "PATCH", "spec_delete": "DELETE", "spec_ingest_update": "PUT",
    "spec_ingest_create_hidden_project": "POST", "ai_recommend_hidden_project": "POST",
    "spec_regenerate_hidden": "POST",
    "job_cancel": "POST", "job_retry": "POST",
    "project_patch_hidden": "PATCH", "project_patch_hidden_rename": "PATCH",
    "work_claim": "POST", "work_complete": "POST", "work_fail": "POST",
    "work_enqueue_hidden_path": "POST", "work_enqueue_hidden_note": "POST",
    "work_enqueue_hidden_location_target": "POST",
    "vision_hidden": "POST", "decide_hidden": "POST", "decide_batch_hidden": "POST",
    "approval_batch_hidden": "POST", "approval_batch_close_hidden": "POST",
}


async def _send(client, label: str, path: str, kwargs: dict):
    return await client.request(_METHODS[label], path, **kwargs)


# ---------------------------------------------------------------------------
# 负向的负向：同一批目标带特权令牌 ⇒ 不被写闸拦（防"全隐藏"式假绿）
# ---------------------------------------------------------------------------


async def test_privileged_control_write_hidden_targets(api, monkeypatch):
    """特权身份对同一批隐藏目标：**不被 403 写闸拦**（证明隔离不是"一律拒绝"）。

    逐条断言"不是 403/404 写闸响应"，且能看到隐藏内容（响应体含对应哨兵）。
    """
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    headers = privileged_headers(monkeypatch)

    checks = []

    async def ok(label, method, path, expect_status, sentinel, **kwargs):
        r = await client.request(method, path, headers=headers, **kwargs)
        checks.append((label, r.status_code, r.text[:120]))
        assert r.status_code == expect_status, f"{label}: {r.status_code} {r.text[:300]}"
        assert sentinel in r.text, f"{label}: 特权身份反而看不到 {sentinel!r}"

    # tasks：PATCH 隐藏卡 200 且回显标题
    await ok("task_patch", "PATCH", f"/api/tasks/{S_TASK}",
             200, S_TASK_TITLE, json={"priority": 3})
    # notes：PATCH 隐藏纸条 200 且回显正文
    await ok("note_patch", "PATCH", f"/api/notes/{S_NOTE}",
             200, S_NOTE_CONTENT, json={"content": S_NOTE_CONTENT + "+"})
    # insights：adopt 隐藏建议 200 且回显标题
    await ok("insight_adopt", "POST", f"/api/insights/{S_INSIGHT}/adopt",
             200, S_INSIGHT_TITLE, json={})
    # lineage：fork 隐藏节点 200 且回显继承的 project_id
    await ok("lineage_fork", "POST", f"/api/lineage/{S_LINEAGE}/fork",
             200, S_PID, json={"note": "x", "actor": "human"})
    # requirements：改隐藏条目状态 200 且回显 verbatim
    await ok("requirements_status", "PATCH",
             f"/api/requirements/{S_ENTRY_ID}/status",
             200, S_REQ_VERBATIM, json={"status": "sunk", "by": "human"})
    # combos：PATCH 隐藏组合 200 且回显正文
    await ok("combo_patch", "PATCH", f"/api/combos/{S_COMBO}",
             200, S_COMBO_CONTENT, json={"content_en": "x"})
    # specs：PATCH 隐藏方案 200 且回显 markdown
    await ok("spec_patch", "PATCH", f"/api/ai/specs/{S_SPEC}",
             200, S_SPEC_MD, json={"user_prompt": "x"})
    # specs：regenerate 隐藏方案 ⇒ 特权身份看到 202（不是 404）
    await ok("spec_regenerate", "POST", f"/api/ai/specs/{S_SPEC}/regenerate",
             202, "job_id", json={})
    # jobs：cancel 隐藏 queued 作业 200 且回显作业 id
    await ok("job_cancel", "POST", f"/api/jobs/{S_JOB_QUEUED}/cancel",
             200, S_JOB_QUEUED)
    # work：claim 隐藏工作项 200 —— `public_view` 回显 payload.host_path
    await ok("work_claim", "POST", f"/api/work/{S_WORK}/claim",
             200, S_FILENAME, json={"by": "agent:tester"})
    # work：enqueue 隐藏路径 201 且 payload 回显
    await ok("work_enqueue", "POST", "/api/work/enqueue",
             201, S_FILENAME,
             json={"target_type": "file_location", "target_id": S_FILE,
                   "work_type": "file_delete",
                   "payload": {"host_path": str(tmp_path / "repos" / S_REPO_SEGMENT
                                               / S_FILENAME)}})
    # files：vision 隐藏文件 —— 特权身份过写闸后才因"不是图片"415（证明 404 来自写闸）
    r = await client.post(f"/api/files/{S_FILE}/vision", headers=headers)
    assert r.status_code == 415, (r.status_code, r.text[:300])
    # files：approval-batches close 隐藏批次 200（进度数字可见）
    r = await client.post(f"/api/files/approval-batches/{S_BATCH}/close",
                          headers=headers, json={"by": "human"})
    assert r.status_code == 200, (r.status_code, r.text[:300])
    # spec 生成：特权身份也只是"不再 403"——combo 选材按 C 组纪律无条件排除隐藏
    # （所以这里只断言没过写闸；LLM 未配置 ⇒ 400 是本仓既有降级形态）
    r = await client.post("/api/combos/generate", headers=headers,
                          json={"parent_ids": [S_COMBO_L2, N_COMBO]})
    assert r.status_code == 400, (r.status_code, r.text[:300])


async def test_privileged_create_rows_in_hidden_project(api, monkeypatch):
    """特权身份可以在隐藏项目里建子行（task/note/insight）—— 写闸不是"隐藏项目只读"。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    headers = privileged_headers(monkeypatch)

    r = await client.post("/api/tasks", headers=headers,
                          json={"title": "PRIVTASK-p3", "project_id": S_PID})
    assert r.status_code == 201, r.text
    assert S_PID in r.text

    r = await client.post("/api/notes", headers=headers,
                          json={"content": "PRIVNOTE-p3", "project_id": S_PID})
    assert r.status_code == 201, r.text

    r = await client.post("/api/insights", headers=headers,
                          json=insight_body(S_PID, [S_NOTE]))
    assert r.status_code == 201, r.text
    assert S_PID in r.text


async def test_sensitive_downgrade_requires_privilege(api, monkeypatch):
    """卡面 A 组：把敏感项目降级为普通（sensitive=false）只有特权能做。

    普通身份 ⇒ 403（连"改名"都不行：敏感项目上的任何写都要特权）；
    特权身份 ⇒ 200，且降级后普通视图真的能看见它（证明不是"看着成功、其实没落库"）。
    """
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)

    r = await client.patch(f"/api/projects/{S_PID}", json={"sensitive": False})
    assert r.status_code == 403, (r.status_code, r.text[:300])
    assert_no_leak(r, "downgrade_ordinary")
    r = await client.get(f"/api/projects/{S_PID}")
    assert r.status_code == 404, r.status_code   # 仍未降级

    headers = privileged_headers(monkeypatch)
    r = await client.patch(f"/api/projects/{S_PID}", headers=headers,
                           json={"sensitive": False})
    assert r.status_code == 200, (r.status_code, r.text[:300])
    r = await client.get(f"/api/projects/{S_PID}")
    assert r.status_code == 200, r.status_code
    assert S_PID in r.text


# ---------------------------------------------------------------------------
# 验收 #2：可见资源上的写操作**普通身份照常成功**（防误伤）
# ---------------------------------------------------------------------------


async def test_ordinary_can_write_visible_resources(api):
    """普通身份对可见资源的写：每个域至少一条必须成功（否则就是过度收紧）。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    results = []

    async def must(label, method, path, expect, **kwargs):
        r = await client.request(method, path, **kwargs)
        results.append((label, r.status_code, r.text[:160]))
        assert r.status_code == expect, f"{label}: {r.status_code} {r.text[:400]}"

    # tasks：建卡 / 改卡 / 拆步 / 完成 / 加留言 / 复核
    await must("task_create", "POST", "/api/tasks", 201,
               json={"title": "ORDINARYTASK-p3"})
    await must("task_create_visible_project", "POST", "/api/tasks", 201,
               json={"title": "ORDINARYTASK2-p3", "project_id": N_PID})
    await must("task_patch", "PATCH", f"/api/tasks/{N_TASK}", 200,
               json={"priority": 3})
    await must("task_steps", "POST", f"/api/tasks/{N_TASK}/steps", 200,
               json={"title": "ORDINARYSTEP-p3"})
    await must("task_step_patch", "PATCH", f"/api/tasks/steps/{N_STEP}", 200,
               json={"status": "in_progress"})
    await must("task_note", "POST", f"/api/tasks/{N_TASK}/note", 200,
               json={"note": "ordinary note"})
    # notes：建 / 改 / 判定
    await must("note_create", "POST", "/api/notes", 201,
               json={"content": "ORDINARYNOTE-p3"})
    await must("note_patch", "PATCH", f"/api/notes/{N_NOTE}", 200,
               json={"content": "NORMALNOTECONTENT-p3+"})
    await must("note_judge", "POST", "/api/notes/judge", 200,
               json={"by": "human", "items": [{"note_id": N_NOTE, "priority": 1}]})
    # insights：建（可见项目 + 可见纸条依据）
    await must("insight_create", "POST", "/api/insights", 201,
               json=insight_body(N_PID, [N_NOTE]))
    # lineage：fork 可见节点
    await must("lineage_fork", "POST", f"/api/lineage/{N_LINEAGE}/fork", 200,
               json={"note": "ordinary fork", "actor": "human"})
    # requirements：改可见条目状态
    await must("requirements_status", "PATCH",
               f"/api/requirements/{N_ENTRY_ID}/status", 200,
               json={"status": "sunk", "by": "human"})
    # combos：改可见组合
    await must("combo_patch", "PATCH", f"/api/combos/{N_COMBO}", 200,
               json={"content_en": "x"})
    # specs：改可见方案
    await must("spec_patch", "PATCH", f"/api/ai/specs/{N_SPEC}", 200,
               json={"user_prompt": "x"})
    # specs：recommend 可见项目 ⇒ 只入队 job（202），不受写闸影响
    await must("ai_recommend_visible", "POST", "/api/ai/recommend", 202,
               json={"project_id": N_PID})
    # jobs：取消可见 queued 作业
    await must("job_cancel", "POST", f"/api/jobs/{N_JOB_QUEUED}/cancel", 200)
    # work：可见工作项 claim + 可见入队
    await must("work_claim", "POST", f"/api/work/{N_WORK}/claim", 200,
               json={"by": "agent:tester"})
    await must("work_enqueue", "POST", "/api/work/enqueue", 201,
               json={"target_type": "note", "target_id": N_NOTE,
                     "work_type": "triage"})
    # files：可见路径的 dry-run 规则（matched=1）—— 写端点在可见域正常
    await must("path_rules_visible", "POST", "/api/files/path-rules", 200,
               json={"rel_dir_prefix": "sub", "name_pattern": N_FILENAME,
                     "origin_kind": "user_file", "verdict": "ask", "by": "human"})
    # files：可见文件的 decide（keep；user_file 来源 + 已过期，闸应放行）
    await must("decide_visible", "POST", f"/api/files/{N_FILE}/decide", 200,
               json={"action": "keep", "by": "human"})
    assert len(results) >= 18


async def test_work_enqueue_hidden_does_not_persist(api):
    """写闸必须在 commit **之前**：403 之后隐藏工作项一行都不能落库。"""
    from sqlalchemy import func

    from app.models.work import WorkItem

    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    r = await client.post("/api/work/enqueue", json={
        "target_type": "note", "target_id": S_NOTE,
        "work_type": "triage", "payload": {"note_id": S_NOTE},
    })
    assert r.status_code == 403, (r.status_code, r.text[:300])
    async with sessions() as db:
        count = await db.scalar(
            select(func.count()).select_from(WorkItem).where(WorkItem.target_id == S_NOTE)
        )
    assert count == 0, f"403 之后仍写入了隐藏工作项：{count}"


async def test_work_file_location_target_hidden_on_read_and_write(api, monkeypatch):
    """阶段 3 补的形状：`target_type=file_location` 且 payload 为空 —— 归属只在 target_id。

    读：普通身份列表里不得出现（否则隐藏文件 id 泄漏）；特权可见。
    写：enqueue 指向隐藏文件 ⇒ 403（否则普通身份能排队操作看不见的文件）。
    """
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)

    r = await client.get("/api/work")
    assert r.status_code == 200, r.text
    assert "work-sens-loc-target-p3" not in r.text, r.text
    assert_no_leak(r, "work_list_file_location_target")

    headers = privileged_headers(monkeypatch)
    r = await client.get("/api/work", headers=headers)
    assert r.status_code == 200, r.text
    assert "work-sens-loc-target-p3" in r.text, r.text

    r = await client.post("/api/work/enqueue", json={
        "target_type": "file_location", "target_id": S_FILE,
        "work_type": "file_keep", "payload": {},
    })
    assert r.status_code == 403, (r.status_code, r.text[:300])
    assert_no_leak(r, "work_enqueue_file_location_target")


# ---------------------------------------------------------------------------
# B 组：path-rules dry-run —— 聚合读数不得含隐藏行（matched/total/sample）
# ---------------------------------------------------------------------------


async def test_path_rules_dry_run_filters_hidden_rows(api, monkeypatch):
    """普通身份 dry-run：matched/total/sample 都不含隐藏行；特权身份看全量。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    body = {"rel_dir_prefix": "sub", "origin_kind": "unknown",
            "verdict": "ask", "by": "human"}

    r = await client.post("/api/files/path-rules", json=body)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["matched"] == 1, data
    assert data["total"] == 1, data          # 隐藏行不计入 total（数量差也是信息）
    assert len(data["sample"]) == 1, data
    assert N_FILENAME in data["sample"][0], data
    assert S_FILENAME not in data["sample"][0], data
    assert_no_leak(r, "path_rules_ordinary")

    headers = privileged_headers(monkeypatch)
    r = await client.post("/api/files/path-rules", headers=headers, json=body)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["matched"] == 2, data
    assert data["total"] == 2, data
    assert any(S_FILENAME in s for s in data["sample"]), data


async def test_path_rules_mutation_filter_is_load_bearing(api, monkeypatch):
    """变异自检：把 path-rules 的可见性条件替换成恒真 ⇒ 隐藏行必须重新出现（断言能失败）。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    from app.api import files as files_mod

    monkeypatch.setattr(files_mod, "is_privileged_request", lambda request=None: True)
    r = await client.post("/api/files/path-rules",
                          json={"rel_dir_prefix": "sub", "origin_kind": "unknown",
                                "verdict": "ask", "by": "human"})
    assert r.status_code == 200, r.text
    assert r.json()["matched"] == 2, r.json()


# ---------------------------------------------------------------------------
# B 组：vision —— 隐藏前缀 404 必须发生在读盘/外发之前
# ---------------------------------------------------------------------------


async def test_vision_hidden_404_happens_before_llm(api):
    """隐藏文件 ⇒ 404（与不存在逐字相同）；响应不含路径。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    r = await client.post(f"/api/files/{S_FILE}/vision")
    assert r.status_code == 404, (r.status_code, r.text[:300])
    assert r.json() == {"detail": {"error": "not_found"}}, r.json()
    assert_no_leak(r, "vision_hidden")


async def test_vision_mutation_gate_is_load_bearing(api, monkeypatch):
    """变异自检：把 vision 的隐藏判定换成恒 False ⇒ 不再 404（走到 415 非图片）。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    from app.api import files as files_mod

    async def _not_hidden(db, host_path, request=None):
        return False

    monkeypatch.setattr(files_mod, "hidden_file_ref", _not_hidden)
    r = await client.post(f"/api/files/{S_FILE}/vision")
    assert r.status_code == 415, (r.status_code, r.text[:300])


# ---------------------------------------------------------------------------
# B 组：写响应回显（PATCH 成功后返回体不得含隐藏资源）—— 用一个可见卡的反例证明
# ---------------------------------------------------------------------------


async def test_write_response_does_not_echo_hidden_cross_resource(api):
    """可见资源的写响应也不得夹带隐藏资源。

    具体形态：可见卡 PATCH 的响应会挂 `scope_conflicts`（由全表 doing 卡求交集）；
    阶段 2 已在读路径收窄，这里验证**写路径**同一判据（阶段 3 的回显出口）。
    """
    from app.models.task import Task

    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    async with sessions() as db:
        db.add_all([
            Task(id="t-norm-doing-p3", title="NORMALDOING-p3", project_id=N_PID,
                 status="doing", priority=2, source="manual",
                 write_scopes=["backend/app/api"]),
            Task(id="t-sens-doing-p3", title="SENSDOING-p3", project_id=S_PID,
                 status="doing", priority=2, source="manual",
                 write_scopes=["backend/app/api/deps.py"]),
        ])
        await db.commit()
    r = await client.patch("/api/tasks/t-norm-doing-p3", json={"priority": 3})
    assert r.status_code == 200, r.text
    assert "t-sens-doing-p3" not in r.text
    assert "SENSDOING-p3" not in r.text


# ---------------------------------------------------------------------------
# C 组：spec 派生洗白 —— `_select_combos` 无条件排除隐藏 combo（传递闭包）
# ---------------------------------------------------------------------------


async def _select_combos(api):
    from app.services import spec_generation

    sessions = api[1]
    async with sessions() as db:
        return await spec_generation._select_combos(
            db, user_prompt="", max_combos=10, min_score=0.0,
            min_practicality=0.0, category_filter=None,
        )


async def test_select_combos_excludes_hidden_closures(api):
    """C 组：直接父 / 派生链 / 混合父集 三种隐藏 combo 全部被排除，普通 combo 保留。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    combos = await _select_combos(api)
    ids = {c.id for c in combos}
    assert N_COMBO in ids, ids
    assert S_COMBO not in ids, ids
    assert S_COMBO_L2 not in ids, ids      # 传递闭包：纯 combo 父
    assert S_COMBO_MIX not in ids, ids     # 混合父集 fail-safe


async def test_select_combos_mutation_exclusion_is_load_bearing(api, monkeypatch):
    """变异自检：把隐藏 combo 子查询换成空集 ⇒ 隐藏 combo 必须重新进入候选（断言能失败）。"""
    from app.models.combo import Combo
    from app.services import spec_generation

    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    monkeypatch.setattr(
        spec_generation, "hidden_combo_ids",
        lambda: select(Combo.id).where(Combo.id == "__no_such_combo__"),
    )
    async with sessions() as db:
        combos = await spec_generation._select_combos(
            db, user_prompt="", max_combos=10, min_score=0.0,
            min_practicality=0.0, category_filter=None,
        )
    ids = {c.id for c in combos}
    assert {S_COMBO, S_COMBO_L2, S_COMBO_MIX} <= ids, ids


async def test_generate_spec_result_uses_only_visible_combos(api, monkeypatch):
    """生成落库路径（`generate_spec`）拿到的 combo 集合同样不含隐藏 combo。

    用 stub generator 记录传入的 combos、stub LLM 工厂（不联网），断言落库
    `app_specs.combo_id` 里不含隐藏 id —— 这是"洗白"这件事的终局断言。
    """
    from app.models.app_spec import AppSpec
    from app.services import spec_generation
    from app.schemas.app_spec import RecommendRequest

    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    seen = {}

    async def fake_generator(combos, db, **kwargs):
        seen["ids"] = [c.id for c in combos]
        return {
            "name": "STUBSPEC-p3",
            "spec_markdown": "# stub spec\n\nordinary",
            "feasibility_score": 0.85,
            "attempt_count": 1,
            "improvement_notes": "stub",
        }

    def fake_llm(**kwargs):
        return object()

    async with sessions() as db:
        result = await spec_generation.generate_spec(
            db, RecommendRequest(prompt="ordinary"),
            generator=fake_generator, llm_factory=fake_llm,
        )
        spec_id = result.app_spec.id
    assert N_COMBO in seen["ids"], seen
    assert not ({S_COMBO, S_COMBO_L2, S_COMBO_MIX} & set(seen["ids"])), seen
    assert not any(tok in (result.app_spec.combo_id or "") for tok in
                   (S_COMBO, S_COMBO_L2, S_COMBO_MIX))
    async with sessions() as db:
        spec = await db.get(AppSpec, spec_id)
        assert spec is not None
        assert "SENSCOMBOCONTENT" not in (spec.spec_markdown or "")


# ---------------------------------------------------------------------------
# 验收 #3a：后台直写（job handler）默认跳过敏感项目 + 日志留痕
# ---------------------------------------------------------------------------


async def test_background_upstream_check_skips_sensitive(api, monkeypatch, caplog):
    """`handle_upstream_check`：敏感项目零写入 + warning；普通项目控制组照常写。"""
    import logging

    from app.models.project import Project
    from app.services import upstream_jobs as UJ

    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    async with sessions() as db:
        db.add(Project(id="p-sens-bg-p3", name="SENSBG-p3", slug="sensbg-p3",
                       upstream_url="https://github.com/o/sens-bg", sensitive=True,
                       repo_path=str(tmp_path / "repos" / S_REPO_SEGMENT)))
        db.add(Project(id="p-norm-bg-p3", name="NORMBG-p3", slug="normbg-p3",
                       upstream_url="https://github.com/o/norm-bg"))
        await db.commit()

    called = {"version": 0, "insight": 0}

    async def fake_resolve(url):
        called["version"] += 1
        return "v9.9.9"

    async def fake_insight(db, project, version):
        called["insight"] += 1
        return "ins-fake-p3"

    monkeypatch.setattr(UJ, "get_async_session", lambda: sessions)
    monkeypatch.setattr(UJ, "_resolve_latest_version", fake_resolve)
    monkeypatch.setattr(UJ, "_ensure_update_insight", fake_insight)

    caplog.set_level(logging.WARNING, logger="tridea.upstream")
    out = await UJ.handle_upstream_check(None, {"project_id": "p-sens-bg-p3"})
    assert out == {"project_id": "p-sens-bg-p3", "skipped": "sensitive"}, out
    assert called == {"version": 0, "insight": 0}, called
    assert any("敏感项目" in r.message for r in caplog.records), [
        r.message for r in caplog.records
    ]
    async with sessions() as db:
        sens = await db.get(Project, "p-sens-bg-p3")
        assert sens.upstream_checked_at is None
        assert sens.upstream_latest_version is None
        assert sens.upstream_url == "https://github.com/o/sens-bg"
    # 控制组：普通项目照常写（证明不是"后台上游检查整个坏了"）
    out = await UJ.handle_upstream_check(None, {"project_id": "p-norm-bg-p3"})
    assert out["latest_version"] == "v9.9.9", out
    async with sessions() as db:
        norm = await db.get(Project, "p-norm-bg-p3")
        assert norm.upstream_checked_at is not None
        assert norm.upstream_latest_version == "v9.9.9"


def test_select_upstream_candidates_pure_filter_excludes_sensitive():
    """调度侧第一层防护（纯函数）：sensitive=1 即使未加锁也不进队。"""
    from app.models.project import Project
    from app.services.upstream_jobs import select_upstream_candidates

    plain = Project(id="p-plain-p3", name="p", slug="p", upstream_url="https://github.com/o/a")
    sens = Project(id="p-sens-p3", name="s", slug="s",
                   upstream_url="https://github.com/o/b", sensitive=True)
    assert [p.id for p in select_upstream_candidates([plain, sens])] == ["p-plain-p3"]


# ---------------------------------------------------------------------------
# 验收 #3b：后台直写（脚本）默认跳过敏感项目 —— 子进程 + 临时库，绝不打真网
# ---------------------------------------------------------------------------


def _run_fill_script() -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys, sqlite3\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db, DB_PATH\n"
        "from app.models.project import Project\n"
        "from app.services import upstream_jobs as U\n"
        "import scripts.fill_upstream_baseline as F\n"
        "\n"
        "async def main():\n"
        "    await init_db()\n"
        "    async with F.get_async_session()() as db:\n"
        "        db.add_all([\n"
        "            Project(id='p-sens-bg-p3', name='SENSBG-p3', slug='sensbg-p3',\n"
        "                    repo_path='/nope/sens', sensitive=True,\n"
        "                    upstream_url='https://github.com/o/sens'),\n"
        "            Project(id='p-norm-bg-p3', name='NORMBG-p3', slug='normbg-p3',\n"
        "                    repo_path='/nope/norm',\n"
        "                    upstream_url='https://github.com/o/norm'),\n"
        "        ])\n"
        "        await db.commit()\n"
        "    # 全部网络/本地探测打成确定的桩（本测试不许打真网、不许依赖宿主机 git 仓）\n"
        "    U._read_local_version = lambda repo_path: ('v1.0.0', 'fixture')\n"
        "    F.describe_raw = lambda repo_path: None\n"
        "    async def fake_quota(self, *, refresh=False):\n"
        "        return {'remaining': 5000, 'bucket': 'fixture', 'note': 'fixture'}\n"
        "    async def fake_tags(self, url, *, allow_network=True):\n"
        "        return ({'v1.0.0'}, F.OUTCOME_OK, 'fixture')\n"
        "    F.TagCollector.quota_now = fake_quota\n"
        "    F.TagCollector.tags_for = fake_tags\n"
        "    rc = await F.run(F.build_parser().parse_args(['--apply', '--by', 'agent:fixture']))\n"
        "    with sqlite3.connect(DB_PATH) as conn:\n"
        "        rows = dict(conn.execute(\n"
        "            'SELECT slug, upstream_known_version FROM projects').fetchall())\n"
        "    print('RC=%%d' %% rc)\n"
        "    print('ROWS=' + repr(rows))\n"
        "asyncio.run(main())\n"
    ) % (str(BACKEND_ROOT),)
    with __import__("tempfile").TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "fill-bg.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        env.pop("GITHUB_TOKEN", None)
        env.pop("TRIDEA_HOST_MOUNTS", None)
        env.pop(TOKEN_ENV, None)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def test_background_fill_script_skips_sensitive():
    """脚本 `--apply`：敏感项目**零写入**（基线留 NULL）、普通项目照常填；日志留痕。"""
    proc = _run_fill_script()
    assert proc.returncode == 0, (proc.returncode, proc.stdout[-2000:], proc.stderr[-2000:])
    assert "RC=0" in proc.stdout, proc.stdout[-2000:]
    rows_line = [l for l in proc.stdout.splitlines() if l.startswith("ROWS=")]
    assert rows_line, proc.stdout[-2000:]
    rows = eval(rows_line[0][len("ROWS="):])  # noqa: S307 - 本测试自己的输出
    assert rows["sensbg-p3"] is None, rows            # 敏感项目：零写入
    assert rows["normbg-p3"] == "v1.0.0", rows        # 普通项目：照常填
    assert "敏感项目" in proc.stdout, proc.stdout[-2000:]
    assert "敏感跳过=1" in proc.stdout, proc.stdout[-2000:]


# ---------------------------------------------------------------------------
# 写路由分类门禁（deny-by-default）：每个非 GET /api 路由都要分类 + 接线
# ---------------------------------------------------------------------------

#: **写闸已接线**的写端点（每个都必须能在端点源码里看到敏感判据 helper）。
WRITE_GATED = {
    # ai（方案写路径）
    "POST /api/ai/recommend",
    "POST /api/ai/specs/ingest",
    "PATCH /api/ai/specs/{spec_id}",
    "DELETE /api/ai/specs/{spec_id}",
    "PUT /api/ai/specs/{spec_id}/ingest",
    "POST /api/ai/specs/{spec_id}/regenerate",
    # combos
    "POST /api/combos/auto-trigger",
    "POST /api/combos/generate",
    "PATCH /api/combos/{combo_id}",
    # files（写 / 读式 POST）
    "POST /api/files/index-paths",
    "POST /api/files/approval-batches",
    "POST /api/files/approval-batches/{batch_id}/close",
    "POST /api/files/decide-batch",
    "POST /api/files/path-rules",
    "POST /api/files/{location_id}/decide",
    "POST /api/files/{location_id}/vision",
    # insights
    "POST /api/insights",
    "POST /api/insights/{insight_id}/adopt",
    "POST /api/insights/{insight_id}/dismiss",
    "POST /api/insights/{insight_id}/revise",
    "POST /api/insights/{insight_id}/to_task",
    # jobs
    "POST /api/jobs/{job_id}/cancel",
    "POST /api/jobs/{job_id}/retry",
    # lineage
    "PATCH /api/lineage/{node_id}",
    "POST /api/lineage/{node_id}/fork",
    "POST /api/lineage/{node_id}/merge",
    "POST /api/lineage/{node_id}/revive",
    # notes
    "POST /api/notes",
    "POST /api/notes/judge",
    "PATCH /api/notes/{note_id}",
    "DELETE /api/notes/{note_id}",
    "POST /api/notes/{note_id}/restore",
    # projects（阶段 1 已有写闸；阶段 3 复核未回退）
    "POST /api/projects",
    "POST /api/projects/{pid}/requirements",
    "PATCH /api/projects/{project_id}",
    "PATCH /api/requirements/{entry_id}/status",
    # tasks
    "POST /api/tasks",
    "PATCH /api/tasks/steps/{step_id}",
    "PATCH /api/tasks/{task_id}",
    "POST /api/tasks/{task_id}/done",
    "POST /api/tasks/{task_id}/note",
    "POST /api/tasks/{task_id}/review",
    "POST /api/tasks/{task_id}/steps",
    # work
    "POST /api/work/enqueue",
    "POST /api/work/{work_id}/claim",
    "POST /api/work/{work_id}/complete",
    "POST /api/work/{work_id}/fail",
}

#: 读式 POST（"用写方法做读"）：不写库或只写机器级配置，但会**回显读到的数据**
#: ⇒ 必须按读规则过滤（阶段 2 已接线；阶段 3 复核未回退）。
READ_STYLE = {
    "POST /api/combos/demand",
}

#: 显式豁免（**必须**写理由；理由要能说服下一个读代码的人"为什么这里没有业务行数据"）。
EXEMPT = {
    "POST /api/agent/acquire": (
        "写者租约协调：只动 writer_lease 机器级字段（holder/TTL/epoch），"
        "无业务行数据、不按项目聚合；与敏感项目无归属关系。"
    ),
    "POST /api/agent/release": (
        "写者租约协调：释放机器级租约（holder 匹配才生效），无业务行数据、"
        "不按项目聚合，也不读取或回显任何项目/任务/纸条内容。"
    ),
    "POST /api/ai/test-llm": (
        "纯连通性探测：只把调用方给的连接参数发一次测试请求并回成败，不读不写任何"
        "业务行（既不查项目/任务，也不落库），因此没有可隐藏的资源。"
    ),
    "POST /api/files/roots": (
        "机器级扫描根配置：host_root/include_glob/exclude_glob/enabled，"
        "是管理员配置面而非业务行；文件行的项目归属由各文件端点按敏感项目 repo_path "
        "前缀执行（本端点不聚合任何文件行/项目行）。"
    ),
    "PATCH /api/files/roots/{root_id}": (
        "机器级扫描根配置修改（启停/glob/路径）：同 POST /api/files/roots，"
        "不读不写任何文件行或项目行。"
    ),
    "DELETE /api/files/roots/{root_id}": (
        "机器级扫描根配置删除：同 POST /api/files/roots；删除前只检查该根是否仍有"
        "file_locations/git_repos 计数。该计数是**机器级聚合、不按身份过滤**（包含隐藏"
        "前缀路径的行）—— 它只决定能否删根，不读取/回显任何业务行内容。"
    ),
    "POST /api/files/scan": (
        "机器级扫描触发：端点只做单飞判定 + 建 run 行 + 返回 run_id，响应里没有业务行"
        "数据。执行体是**身份无关后台作业**：它写文件清单行（隐藏前缀的行也在内，这些行"
        "由文件域读/写端点按敏感项目前缀过滤），而它的 LLM 面（图注）已在**取数阶段**"
        "排除隐藏前缀候选（task-18），不读盘、不外发。"
    ),
    "PUT /api/settings/schedule": (
        "机器级调度配置：provider 地址/掩码凭据/间隔开关，无业务行数据、"
        "不按项目聚合（凭据只回尾 4 位 hint）。"
    ),
}

#: "写闸真的接线"的机械代理：端点源码里必须出现至少一个判据 helper 名。
_WRITE_WIRING_MARKERS = (
    "require_write_visible",
    "hidden_from_request",
    "hidden_insight_ref",
    "hidden_combo_ref",
    "hidden_work_ref",
    "hidden_job_ref",
    "hidden_file_ref",
    "is_privileged_request",
    "visible_child_clause",
    "file_path_hidden",
    "file_path_visible_clause",
)

#: 读式 POST 的判据 helper 名（阶段 2 的读过滤面）。
_READ_WIRING_MARKERS = (
    "is_privileged_request",
    "visible_combo_clause",
    "visible_child_clause",
    "hidden_combo_ref",
    "hidden_from_request",
    "file_path_visible_clause",
)

_PLACEHOLDER_WORDS = ("TODO", "FIXME", "以后再说", "先跳过", "待定", "不知道")


def _api_non_get_routes() -> dict:
    """{"METHOD /path": route} —— 与阶段 2 门禁同一种惰性 router 遍历。"""
    from app.main import app

    def api_routes(router):
        for route in router.routes:
            if hasattr(route, "dependant"):
                yield route
            elif hasattr(route, "original_router"):
                yield from api_routes(route.original_router)

    out = {}
    for route in api_routes(app):
        if not route.path.startswith("/api/"):
            continue
        methods = [m for m in (route.methods or set()) if m not in ("GET", "HEAD", "OPTIONS")]
        for method in methods:
            out[f"{method} {route.path}"] = route
    return out


def test_every_write_api_route_is_classified():
    """**deny-by-default**：每个非 GET /api 路由必须在 WRITE_GATED / READ_STYLE / EXEMPT。"""
    registered = set(_api_non_get_routes())
    classified = WRITE_GATED | READ_STYLE | set(EXEMPT)
    assert registered == classified, {
        "missing_classification": sorted(registered - classified),
        "stale_classification": sorted(classified - registered),
    }
    assert len(registered) == 56, len(registered)
    assert len(WRITE_GATED) == 47, len(WRITE_GATED)
    assert len(READ_STYLE) == 1, len(READ_STYLE)
    assert len(EXEMPT) == 8, len(EXEMPT)
    assert not (WRITE_GATED & READ_STYLE)
    assert not (WRITE_GATED & set(EXEMPT))
    assert not (READ_STYLE & set(EXEMPT))


def test_every_write_gated_route_wires_a_gate():
    """分类了但没接线 ⇒ 红：端点源码里必须能看到敏感判据 helper。"""
    import inspect

    routes = _api_non_get_routes()
    missing = []
    for key in sorted(WRITE_GATED):
        try:
            source = inspect.getsource(routes[key].endpoint)
        except (OSError, TypeError) as exc:
            missing.append((key, f"<source unavailable: {exc}>"))
            continue
        if not any(marker in source for marker in _WRITE_WIRING_MARKERS):
            missing.append((key, "no sensitivity gate in endpoint source"))
    assert not missing, missing


def test_every_read_style_post_wires_a_read_filter():
    """读式 POST 必须接读过滤（"用写方法做读"不能漏成写豁免）。"""
    import inspect

    routes = _api_non_get_routes()
    missing = []
    for key in sorted(READ_STYLE):
        source = inspect.getsource(routes[key].endpoint)
        if not any(marker in source for marker in _READ_WIRING_MARKERS):
            missing.append((key, "no sensitivity read filter in endpoint source"))
    assert not missing, missing


def test_every_write_exempt_has_a_specific_reason():
    """exempt 不是免死金牌：理由非空、够具体、不含占位词。"""
    for key, reason in EXEMPT.items():
        assert isinstance(reason, str) and reason.strip(), f"{key}: 理由为空"
        assert len(reason.strip()) >= 30, f"{key}: 理由太短（{reason!r}）"
        for word in _PLACEHOLDER_WORDS:
            assert word not in reason, f"{key}: 理由含占位词 {word!r}"


def test_write_exempt_routes_are_machine_level_only():
    """exempt 的**类别**约束：业务域不能借 exempt 逃写闸。"""
    allowed_prefixes = (
        "/api/agent/acquire",
        "/api/agent/release",
        "/api/ai/test-llm",
        "/api/files/roots",
        "/api/files/scan",
        "/api/settings/schedule",
    )
    unexpected = [
        key for key in EXEMPT
        if not any(key.split(" ", 1)[1] == p or key.split(" ", 1)[1].startswith(p + "/")
                   for p in allowed_prefixes)
    ]
    assert not unexpected, unexpected


# ---------------------------------------------------------------------------
# 变异自检（另有 3 条已在上面各节：path-rules / vision / combo 选材）
# ---------------------------------------------------------------------------


async def test_mutation_task_gate_is_load_bearing(api, monkeypatch):
    """变异：把 tasks 模块的 hidden 判定替换成恒 False ⇒ 隐藏卡 PATCH 变 200（断言能失败）。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    from app.api import tasks as tasks_mod

    async def _never_hidden(db, project_id, request=None):
        return False

    monkeypatch.setattr(tasks_mod, "hidden_from_request", _never_hidden)
    r = await client.patch(f"/api/tasks/{S_TASK}", json={"priority": 3})
    assert r.status_code == 200, (r.status_code, r.text[:300])
    assert S_TASK_TITLE in r.text


async def test_mutation_insight_gate_is_load_bearing(api, monkeypatch):
    """变异：把 insights 模块的 hidden 判定替换成恒 False ⇒ 隐藏建议 adopt 变 200。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    from app.api import insights as insights_mod

    async def _never_hidden(db, obj, request=None):
        return False

    monkeypatch.setattr(insights_mod, "hidden_insight_ref", _never_hidden)
    r = await client.post(f"/api/insights/{S_INSIGHT}/adopt", json={})
    assert r.status_code == 200, (r.status_code, r.text[:300])
    assert S_INSIGHT_TITLE in r.text
