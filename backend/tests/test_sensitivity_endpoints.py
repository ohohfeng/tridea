"""敏感隔离阶段 2：**全读端点行为验收**（泄漏 / 负向 / 特权对照 / 变异自检）。

总卡 267e64a4 / 用户裁决 R-20261122-06/07。阶段 1（commit ffc5004）只过滤了 projects
列表/详情与项目写闸；本文件验收阶段 2 的两条硬要求：

1. **0 泄漏**：普通身份遍历全部 `filtered` 读端点，响应文本里**敏感项目的 name/slug/id**
   以及挂在其下的任务/纸条/需求/建议/谱系/活动/方案/作业/组合/文件的哨兵串必须
   **出现 0 次**（负向断言）。
2. **不是恒空**：同一批请求带 `X-Tridea-Sensitive-Token`（特权身份）⇒ 敏感行必须可见；
   并且**普通行在普通身份下仍然可见**（防止把过滤写成"整表隐藏"）。

## harness 三条纪律（同 `test_sensitivity_gate.py`）

1. 进程内 `ASGITransport` + 独立 sqlite 引擎 + `dependency_overrides[get_db]`
   —— 不启动 lifespan、不起后台任务、**不连真实库 / 不碰 8010**；
2. 零文件系统副作用：文件行只落库（`/preview` 对普通文件走 MIME 判定即 415，
   不读盘；敏感文件在 404 前就返回）；
3. 令牌按用例 `monkeypatch.setenv` —— `app/sensitivity.py` **每次调用重读 env**，
   所以同进程切换身份是真实支持的语义。

## 变异自检（≥3 条，卡面硬要求）

`test_m1..m4` 用 `monkeypatch` 把**端点模块里导入的过滤条件**替换成 `true()`
（= 效果上删掉那条 `conditions.append(...)`），然后断言"泄漏必须出现"。
这是证明**泄漏断言本身能失败**的机械锚点 —— 如果断言恒真，变异后仍是绿的，用例就红。
（不修改活树文件：本卡边界要求不 commit / 不留破坏性改动；效果等价于删条件。）
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import true

pytestmark = pytest.mark.anyio

TOKEN_ENV = "TRIDEA_SENSITIVE_TOKEN"
TOKEN_HEADER = "X-Tridea-Sensitive-Token"
TOKEN = "sensitivity-phase2-fixture-token"


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---------------------------------------------------------------------------
# 固定数据：两个项目 + 各自的全套子行（哨兵串用于"出现 0 次"断言）
# ---------------------------------------------------------------------------

S_PID = "p-sens-8f3a"
S_NAME = "SENSPROJNAME-8f3a"
S_SLUG = "sensslug-8f3a"
S_TASK = "t-sens-8f3a"
S_TASK_TITLE = "SENSTASKTITLE-8f3a"
S_STEP_TITLE = "SENSSTEPTITLE-8f3a"
S_NOTE = "n-sens-8f3a"
S_NOTE_CONTENT = "SENSNOTECONTENT-8f3a"
S_ISSUE_NOTE = "n-sens-issue-8f3a"
S_ISSUE_CONTENT = "SENSISSUECONTENT-8f3a"
S_REQ_VERBATIM = "SENSREQVERBATIM-8f3a"
S_INSIGHT = "i-sens-8f3a"
S_INSIGHT_TITLE = "SENSINSIGHTTITLE-8f3a"
S_INSIGHT_RATIONALE = "SENSINSIGHTRATIONALE-8f3a"
S_REL_INSIGHT = "i-sens-rel-8f3a"
S_REL_TITLE = "SENSRELATEDINSIGHT-8f3a"
S_REVISION_TITLE = "SENSREVISIONTITLE-8f3a"
S_LINEAGE = "ln-sens-8f3a"
S_LINEAGE_NOTE = "SENSLINEAGENOTE-8f3a"
S_ACT_NOTE = "SENSACTIVITYNOTE-8f3a"
S_ACT_ACTOR = "agent:sensactor-8f3a"
S_UPSTREAM_VERSION = "SENSVERSION-8f3a"
S_SPEC = "spec-sens-8f3a"
S_SPEC2 = "spec-sens2-8f3a"
S_SPEC_NAME = "SENSSPECNAME-8f3a"
S_SPEC_MD = "SENSSPECMARKDOWN-8f3a"
S_JOB = "job-sens-8f3a"
S_JOB_SUMMARY = "SENSJOBSUMMARY-8f3a"
S_COMBO = "combo-sens-8f3a"
S_COMBO_CONTENT = "SENSCOMBOCONTENT-8f3a"
# 卡 a050e10a / A1：三层派生链 + [combo, combo] 升级产物（parent_ids 里混着 combo id）。
S_COMBO_L2 = "combo-sens-l2-8f3a"
S_COMBO_L2_CONTENT = "SENSCOMBOL2CONTENT-8f3a"
S_COMBO_L3 = "combo-sens-l3-8f3a"
S_COMBO_L3_CONTENT = "SENSCOMBOL3CONTENT-8f3a"
S_COMBO_UP = "combo-sens-up-8f3a"
S_COMBO_UP_CONTENT = "SENSCOMBOUPCONTENT-8f3a"
# 环 + 自引用（脏数据形态）：展开必须终止，且链上节点仍被隐藏。
S_COMBO_LOOP_A = "combo-sens-loop-a-8f3a"
S_COMBO_LOOP_A_CONTENT = "SENSCOMBOLOOPACONTENT-8f3a"
S_COMBO_LOOP_B = "combo-sens-loop-b-8f3a"
S_COMBO_LOOP_B_CONTENT = "SENSCOMBOLOOPBCONTENT-8f3a"
S_JOB_COMBO = "job-sens-combo-8f3a"
S_JOB_COMBO_SUMMARY = "SENSJOBCOMBOSUMMARY-8f3a"
# 卡 a050e10a / A2：doing + write_scopes 的可见卡 / 敏感卡（父子路径重叠）。
S_DOING = "t-sens-doing-8f3a"
S_DOING_TITLE = "SENSTASKDOTITLE-8f3a"
S_WORK = "work-sens-8f3a"
S_FILE = "fl-sens-8f3a"
S_FILE2 = "fl-sens2-8f3a"
S_FILE_CONTENT = "SENSFILECONTENT-8f3a"
S_FILENAME = "SENSFILENAME-8f3a.txt"
S_BATCH = "batch-sens-8f3a"
S_DERIV_CLAIM = "SENSDERIVATIONCLAIM-8f3a"
S_REPO_SEGMENT = "SECRETREPO-8f3a"

N_PID = "p-norm-8f3a"
N_NAME = "NORMALPROJNAME-8f3a"
N_SLUG = "normalslug-8f3a"
N_TASK = "t-norm-8f3a"
N_TASK_TITLE = "NORMALTASKTITLE-8f3a"
N_STEP_TITLE = "NORMALSTEPTITLE-8f3a"
N_NOTE = "n-norm-8f3a"
N_NOTE_CONTENT = "NORMALNOTECONTENT-8f3a"
N_ISSUE_CONTENT = "NORMALISSUECONTENT-8f3a"
N_REQ_VERBATIM = "NORMALREQVERBATIM-8f3a"
N_INSIGHT = "i-norm-8f3a"
N_INSIGHT_TITLE = "NORMALINSIGHTTITLE-8f3a"
N_REVISION_TITLE = "NORMALREVISIONTITLE-8f3a"
N_LINEAGE = "ln-norm-8f3a"
N_LINEAGE_NOTE = "NORMALLINEAGENOTE-8f3a"
N_ACT_NOTE = "NORMALACTIVITYNOTE-8f3a"
N_ACT_ACTOR = "agent:normalactor-8f3a"
N_SPEC = "spec-norm-8f3a"
N_SPEC_NAME = "NORMALSPECNAME-8f3a"
N_JOB = "job-norm-8f3a"
N_JOB_SUMMARY = "NORMALJOBSUMMARY-8f3a"
N_COMBO = "combo-norm-8f3a"
N_COMBO_CONTENT = "NORMALCOMBOCONTENT-8f3a"
N_COMBO_L2 = "combo-norm-l2-8f3a"
N_COMBO_L2_CONTENT = "NORMALCOMBOL2CONTENT-8f3a"
N_JOB_COMBO = "job-norm-combo-8f3a"
N_JOB_COMBO_SUMMARY = "NORMALJOBCOMBOSUMMARY-8f3a"
N_DOING = "t-norm-doing-8f3a"
N_DOING_TITLE = "NORMALTASKDOTITLE-8f3a"
N_WORK = "work-norm-8f3a"
N_FILE = "fl-norm-8f3a"
N_FILE2 = "fl-norm2-8f3a"
N_FILE_CONTENT = "NORMALFILECONTENT-8f3a"
N_FILENAME = "NORMALFILENAME-8f3a.txt"
N_BATCH = "batch-norm-8f3a"
N_DERIV_CLAIM = "NORMALDERIVATIONCLAIM-8f3a"

#: 普通身份响应里**一个都不许出现**的哨兵（敏感项目及其全部子行 + 敏感路径段）。
SENSITIVE_TOKENS = (
    S_PID, S_NAME, S_SLUG,
    S_TASK, S_TASK_TITLE, S_STEP_TITLE,
    S_NOTE, S_NOTE_CONTENT, S_ISSUE_NOTE, S_ISSUE_CONTENT, S_REQ_VERBATIM,
    S_INSIGHT, S_INSIGHT_TITLE, S_INSIGHT_RATIONALE, S_REL_INSIGHT, S_REL_TITLE,
    S_REVISION_TITLE, S_LINEAGE, S_LINEAGE_NOTE, S_ACT_NOTE, S_ACT_ACTOR,
    S_UPSTREAM_VERSION,
    S_SPEC, S_SPEC2, S_SPEC_NAME, S_SPEC_MD, S_JOB, S_JOB_SUMMARY,
    S_COMBO, S_COMBO_CONTENT, S_WORK, S_FILE, S_FILE2, S_FILE_CONTENT,
    S_FILENAME, S_BATCH, S_DERIV_CLAIM, S_REPO_SEGMENT,
    # 卡 a050e10a：传递可见性的三层派生链 + 升级产物 + 引用它的作业
    S_COMBO_L2, S_COMBO_L2_CONTENT, S_COMBO_L3, S_COMBO_L3_CONTENT,
    S_COMBO_UP, S_COMBO_UP_CONTENT, S_JOB_COMBO, S_JOB_COMBO_SUMMARY,
    # 环 / 自引用（脏数据）也必须被隐藏且展开终止
    S_COMBO_LOOP_A, S_COMBO_LOOP_A_CONTENT, S_COMBO_LOOP_B, S_COMBO_LOOP_B_CONTENT,
    # 卡 a050e10a / A2：敏感 doing 卡的 id/标题
    S_DOING, S_DOING_TITLE,
)


# ---------------------------------------------------------------------------
# HTTP harness（进程内 ASGI + 独立 sqlite；不跑 lifespan）
# ---------------------------------------------------------------------------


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
    # 写鉴权/身份绑定缓存按 env 惰性解析；清掉防跨用例串味（同 test_sensitivity_gate）。
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)

    engine = create_async_engine_for(tmp_path / "sensitivity_p2.sqlite")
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


def create_async_engine_for(db_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    return engine


def _sessionmaker(engine):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(engine, expire_on_commit=False)


def privileged_headers(monkeypatch) -> dict[str, str]:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    return {TOKEN_HEADER: TOKEN}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 数据种子：1 个敏感项目 + 1 个普通项目，**每类各 ≥1 行**（卡面硬要求）
# ---------------------------------------------------------------------------


async def seed(sessions, tmp_path):
    """两套同构数据。返回 ids 字典（测试里按需引用）。"""
    from app.models.activity import ActivityLog
    from app.models.app_spec import AppSpec
    from app.models.combo import Combo
    from app.models.file_scan import (
        DisposeApprovalBatch,
        DisposeApprovalBatchItem,
        FileEntry,
        FileLocation,
        GitRepo,
    )
    from app.models.insight import Insight
    from app.models.insight_revision import InsightRevision
    from app.models.job import Job
    from app.models.lineage import LineageNode
    from app.models.note import Note
    from app.models.project import Project
    from app.models.requirement import RequirementEntry
    from app.models.requirement_derivation import (
        RequirementDerivation,
        RequirementDerivationMember,
        RequirementDerivationProjectState,
        RequirementDerivationRun,
    )
    from app.models.task import Task
    from app.models.task_step import TaskStep
    from app.models.work import WorkItem

    normal_repo = str(tmp_path / "repos" / "NORMALREPO-8f3a")
    sensitive_repo = str(tmp_path / "repos" / S_REPO_SEGMENT)
    now = datetime.utcnow()

    async with sessions() as db:
        db.add_all([
            Project(id=S_PID, name=S_NAME, slug=S_SLUG, repo_path=sensitive_repo,
                    sensitive=True,
                    status="active", completion=0.0, tech_stack=[], tags=[],
                    direction="SENSITIVEDIRECTION-8f3a", pain_points="SENSITIVEPAINS-8f3a"),
            Project(id=N_PID, name=N_NAME, slug=N_SLUG, repo_path=normal_repo,
                    status="active", completion=0.0, tech_stack=[], tags=[]),
        ])
        db.add_all([
            Task(id=S_TASK, title=S_TASK_TITLE, detail="SENSITIVEDETAIL-8f3a",
                 project_id=S_PID, status="inbox", priority=2, source="manual"),
            TaskStep(id="st-sens-8f3a", task_id=S_TASK, seq=1, title=S_STEP_TITLE),
            Task(id=N_TASK, title=N_TASK_TITLE, detail="normal detail",
                 project_id=N_PID, status="inbox", priority=2, source="manual"),
            TaskStep(id="st-norm-8f3a", task_id=N_TASK, seq=1, title=N_STEP_TITLE),
            # 卡 a050e10a / A2：可见 doing 卡与敏感 doing 卡的 write_scopes **父子路径重叠**
            # （repo 相对路径跨项目同名是真实形状）⇒ 修前 `_attach_scope_conflicts` 在
            # 全表 doing 卡上求交集，会把敏感卡的 id/标题注入 N_DOING.scope_conflicts。
            Task(id=N_DOING, title=N_DOING_TITLE, project_id=N_PID, status="doing",
                 priority=2, source="manual", write_scopes=["backend/app/api"]),
            Task(id=S_DOING, title=S_DOING_TITLE, project_id=S_PID, status="doing",
                 priority=2, source="manual", write_scopes=["backend/app/api/deps.py"]),
        ])
        db.add_all([
            Note(id=S_NOTE, content=S_NOTE_CONTENT, project_id=S_PID, kind="note"),
            Note(id=S_ISSUE_NOTE, content=S_ISSUE_CONTENT, project_id=S_PID,
                 kind="issue", status="open"),
            Note(id=N_NOTE, content=N_NOTE_CONTENT, project_id=N_PID, kind="note"),
            Note(id="n-norm-issue-8f3a", content=N_ISSUE_CONTENT, project_id=N_PID,
                 kind="issue", status="open"),
            Note(id="n-unbound-8f3a", content="UNBOUNDNOTECONTENT-8f3a", project_id=None),
        ])
        db.add_all([
            RequirementEntry(id=1, project_id=S_PID, verbatim=S_REQ_VERBATIM,
                             source="user-original", status="active", r_id="R-S-1"),
            RequirementEntry(id=2, project_id=N_PID, verbatim=N_REQ_VERBATIM,
                             source="user-original", status="active", r_id="R-N-1"),
        ])
        db.add_all([
            RequirementDerivationRun(run_id="run-s-8f3a", mode="live", model="fixture",
                                     source_rows=1, source_digest="a" * 64, sends=1),
            RequirementDerivationRun(run_id="run-n-8f3a", mode="live", model="fixture",
                                     source_rows=1, source_digest="b" * 64, sends=1),
        ])
        await db.flush()
        s_deriv = RequirementDerivation(
            run_id="run-s-8f3a", project_id=S_PID, group_key="g-s", claim=S_DERIV_CLAIM,
            state="current", relation="standalone", flags='["conflict"]',
            flag_reason="SENSFLAGREASON-8f3a", confidence="certain", n_members=1,
        )
        n_deriv = RequirementDerivation(
            run_id="run-n-8f3a", project_id=N_PID, group_key="g-n", claim=N_DERIV_CLAIM,
            state="current", relation="standalone", flags='["conflict"]',
            confidence="certain", n_members=1,
        )
        db.add_all([s_deriv, n_deriv])
        await db.flush()
        db.add_all([
            RequirementDerivationMember(derivation_id=s_deriv.id, entry_id=1),
            RequirementDerivationMember(derivation_id=n_deriv.id, entry_id=2),
            RequirementDerivationProjectState(
                project_id=S_PID, project=S_NAME, last_max_entry_id=1,
                last_run_id="run-s-8f3a"),
            RequirementDerivationProjectState(
                project_id=N_PID, project=N_NAME, last_max_entry_id=2,
                last_run_id="run-n-8f3a"),
        ])
        db.add_all([
            Insight(id=S_INSIGHT, title=S_INSIGHT_TITLE, rationale=S_INSIGHT_RATIONALE,
                    target_project_id=S_PID, related_project_ids=[S_PID],
                    state="new", writer="human", evidence=[]),
            # related_project_ids 单独命中（target 为空）—— 卡面点名要滤的那一路
            Insight(id=S_REL_INSIGHT, title=S_REL_TITLE, rationale="sens related",
                    target_project_id=None, related_project_ids=[S_PID],
                    state="new", writer="human", evidence=[]),
            Insight(id=N_INSIGHT, title=N_INSIGHT_TITLE, rationale="normal insight",
                    target_project_id=N_PID, related_project_ids=[N_PID],
                    state="new", writer="human", evidence=[]),
            InsightRevision(id="rev-sens-8f3a", insight_id=S_INSIGHT, revision=1,
                            title=S_REVISION_TITLE, rationale="sens old", note="SENSREVNOTE-8f3a"),
            InsightRevision(id="rev-norm-8f3a", insight_id=N_INSIGHT, revision=1,
                            title=N_REVISION_TITLE, rationale="normal old", note="normal rev"),
        ])
        db.add_all([
            LineageNode(id=S_LINEAGE, node_type="fork", source_ref=S_TASK,
                        project_id=S_PID, note=S_LINEAGE_NOTE, actor="human",
                        root_id=S_LINEAGE, parent_id=None, title="sens lineage",
                        branch_label="A", depth=0, is_mainline=False, status="active"),
            LineageNode(id=N_LINEAGE, node_type="fork", source_ref=N_TASK,
                        project_id=N_PID, note=N_LINEAGE_NOTE, actor="human",
                        root_id=N_LINEAGE, parent_id=None, title="normal lineage",
                        branch_label="A", depth=0, is_mainline=False, status="active"),
        ])
        db.add_all([
            ActivityLog(id="act-sens-task-8f3a", task_id=S_TASK, actor=S_ACT_ACTOR,
                        action="create", note=S_ACT_NOTE),
            ActivityLog(id="act-sens-project-8f3a", task_id=None, actor=S_ACT_ACTOR,
                        action="update_project", note="project " + S_SLUG,
                        detail={"endpoint": "PATCH /api/projects/{project_id}",
                                "project_id": S_PID, "project_slug": S_SLUG,
                                "changed_keys": ["direction"]}),
            ActivityLog(id="act-norm-task-8f3a", task_id=N_TASK, actor=N_ACT_ACTOR,
                        action="create", note=N_ACT_NOTE),
            ActivityLog(id="act-global-8f3a", task_id=None, actor="agent:globalactor-8f3a",
                        action="lease_takeover", note="global event",
                        detail={"endpoint": "POST /api/agent/acquire"}),
            # 真实存量数据普查出来的"只有 insight_id"形态（旧 to_task create /
            # strip_upstream_rationale_snapshot）：必须靠 insight_id → 建议归属过滤。
            ActivityLog(id="act-sens-insight-8f3a", task_id=None, actor="human",
                        action="strip_upstream_rationale_snapshot", note="snapshot",
                        detail={"insight_id": S_INSIGHT, "removed_lines": 3,
                                "keys": ["rationale"]}),
            ActivityLog(id="act-norm-insight-8f3a", task_id=None, actor="human",
                        action="strip_upstream_rationale_snapshot", note="snapshot",
                        detail={"insight_id": N_INSIGHT, "removed_lines": 3,
                                "keys": ["rationale"]}),
        ])
        db.add_all([
            AppSpec(id=S_SPEC, name=S_SPEC_NAME, spec_markdown=S_SPEC_MD,
                    project_id=S_PID, thread_id="th-s-8f3a", status="draft"),
            AppSpec(id=S_SPEC2, name="SENSSPEC2NAME-8f3a", spec_markdown="SENSSPEC2MD-8f3a",
                    project_id=S_PID, thread_id="th-s-8f3a", status="draft"),
            AppSpec(id=N_SPEC, name=N_SPEC_NAME, spec_markdown="NORMALSPECMD-8f3a",
                    project_id=N_PID, thread_id="th-n-8f3a", status="draft"),
        ])
        db.add_all([
            Job(id=S_JOB, job_type="spec_generate", status="complete",
                payload={"prompt": "SENSPROMPT-8f3a", "project_id": S_PID},
                result={"result_type": "app_spec", "result_id": S_SPEC,
                        "summary": S_JOB_SUMMARY},
                result_type="app_spec", result_id=S_SPEC),
            Job(id=N_JOB, job_type="spec_generate", status="complete",
                payload={"prompt": "normal prompt", "project_id": N_PID},
                result={"result_type": "app_spec", "result_id": N_SPEC,
                        "summary": N_JOB_SUMMARY},
                result_type="app_spec", result_id=N_SPEC),
            # 真实存量里 upstream_check 的归属只在 **result** 侧（payload 为空）：
            # 不判 result.project_id / result.insight_id 就会泄漏敏感项目 id 与版本串。
            Job(id="job-sens-upstream-8f3a", job_type="upstream_check", status="complete",
                payload={},
                result={"project_id": S_PID, "insight_id": S_INSIGHT,
                        "latest_version": S_UPSTREAM_VERSION, "has_update": True}),
            Job(id="job-norm-upstream-8f3a", job_type="upstream_check", status="complete",
                payload={},
                result={"project_id": N_PID, "insight_id": N_INSIGHT,
                        "latest_version": "normal-v1", "has_update": False}),
            # 卡 a050e10a / A1 联动：`result.combo_ids` 指向**派生** combo ⇒ 作业本身
            # 也要按传递闭包隐藏（只判直接父 note 的旧实现会漏）。
            Job(id=S_JOB_COMBO, job_type="auto_combo", status="complete",
                payload={}, result={"combo_ids": [S_COMBO_UP],
                                    "summary": S_JOB_COMBO_SUMMARY}),
            Job(id=N_JOB_COMBO, job_type="auto_combo", status="complete",
                payload={}, result={"combo_ids": [N_COMBO_L2],
                                    "summary": N_JOB_COMBO_SUMMARY}),
        ])
        db.add_all([
            Combo(id=S_COMBO, content=S_COMBO_CONTENT, parent_ids=[S_NOTE]),
            Combo(id=N_COMBO, content=N_COMBO_CONTENT, parent_ids=[N_NOTE]),
            # 卡 a050e10a / A1：**传递**可见性用的派生链（parent_ids 混着 combo id）：
            #   S_COMBO(L1，直接父 = 敏感纸条) → S_COMBO_L2（纯 combo 父）
            #     → S_COMBO_L3（combo 父 + 普通纸条，混合父集）；
            #   升级产物 S_COMBO_UP = [S_COMBO_L2, S_COMBO_L3]（纯 combo 父）。
            # 修前只比对"直接父里的纸条" ⇒ L2/L3/UP 对普通身份全可见 —— 内容却是
            # LLM 基于敏感纸条融合出来的。
            Combo(id=S_COMBO_L2, content=S_COMBO_L2_CONTENT, parent_ids=[S_COMBO]),
            Combo(id=S_COMBO_L3, content=S_COMBO_L3_CONTENT,
                  parent_ids=[S_COMBO_L2, N_COMBO]),
            Combo(id=S_COMBO_UP, content=S_COMBO_UP_CONTENT,
                  parent_ids=[S_COMBO_L2, S_COMBO_L3]),
            Combo(id=N_COMBO_L2, content=N_COMBO_L2_CONTENT, parent_ids=[N_COMBO]),
            # 环 + 自引用（脏数据）：A↔B 互相引用、A 还引用自己。递归展开必须靠
            # `UNION` 去重终止，且两个节点都因 L2 祖先被隐藏（不能因环而漏判/挂死）。
            Combo(id=S_COMBO_LOOP_A, content=S_COMBO_LOOP_A_CONTENT,
                  parent_ids=[S_COMBO_LOOP_B, S_COMBO_LOOP_A]),
            Combo(id=S_COMBO_LOOP_B, content=S_COMBO_LOOP_B_CONTENT,
                  parent_ids=[S_COMBO_L2, S_COMBO_LOOP_A]),
        ])
        db.add_all([
            WorkItem(id=S_WORK, work_type="triage", target_type="note", target_id=S_NOTE,
                     status="pending", payload={"note_id": S_NOTE}),
            WorkItem(id="work-sens-file-8f3a", work_type="file_delete",
                     target_type="file_location", target_id=S_FILE, status="pending",
                     payload={"host_path": sensitive_repo + "/" + S_FILENAME}),
            WorkItem(id=N_WORK, work_type="triage", target_type="note", target_id=N_NOTE,
                     status="pending", payload={"note_id": N_NOTE}),
            WorkItem(id="work-norm-file-8f3a", work_type="file_delete",
                     target_type="file_location", target_id=N_FILE, status="pending",
                     payload={"host_path": normal_repo + "/" + N_FILENAME}),
            # 真实存量里 target_type='project' 的行（只读备份普查：project/advisor）：
            # 不判 target_type=project 就会把敏感项目挂在队列里。
            WorkItem(id="work-sens-project-8f3a", work_type="advisor",
                     target_type="project", target_id=S_PID, status="pending",
                     payload={"project_id": S_PID}),
        ])
        # 文件域：两套各 2 条（一条有正文、一条无正文 → needs_human 桶）
        entries = [
            ("fe-sens-8f3a", S_FILE_CONTENT, S_FILE, sensitive_repo + "/" + S_FILENAME,
             "文档", True),
            ("fe-sens2-8f3a", None, S_FILE2, sensitive_repo + "/sub/other.txt", "其他", False),
            ("fe-norm-8f3a", N_FILE_CONTENT, N_FILE, normal_repo + "/" + N_FILENAME,
             "文档", True),
            ("fe-norm2-8f3a", None, N_FILE2, normal_repo + "/other.txt", "其他", False),
        ]
        for entry_id, content, loc_id, host_path, category, is_text in entries:
            sha = _sha(entry_id)
            db.add(FileEntry(id=entry_id, sha256=sha, size=len(content or ""),
                             ext=".txt", category=category, content_text=content,
                             is_text=is_text, content_bytes=len(content or "")))
            db.add(FileLocation(
                id=loc_id, file_entry_id=entry_id, host_path=host_path,
                rel_path=host_path.rsplit("/", 1)[-1], size=len(content or ""),
                mtime=time.time() - 30 * 86400 if content else time.time(),
                first_seen=now - timedelta(days=1), last_seen=now,
                status="indexed", origin_kind="user_file",
            ))
        db.add_all([
            GitRepo(id="repo-sens-8f3a", repo_root=sensitive_repo, remote_kind="none",
                    size_bytes=100),
            GitRepo(id="repo-norm-8f3a", repo_root=normal_repo, remote_kind="none",
                    size_bytes=100),
        ])
        db.add_all([
            DisposeApprovalBatch(id=S_BATCH, created_by="human", status="open",
                                 note="sens batch"),
            DisposeApprovalBatch(id=N_BATCH, created_by="human", status="open",
                                 note="normal batch"),
        ])
        db.add_all([
            DisposeApprovalBatchItem(batch_id=S_BATCH, location_id=S_FILE2),
            DisposeApprovalBatchItem(batch_id=N_BATCH, location_id=N_FILE2),
        ])
        await db.commit()
    return {
        "sensitive_repo": sensitive_repo,
        "normal_repo": normal_repo,
    }


# ---------------------------------------------------------------------------
# 普通身份：全部 filtered 端点都不得泄漏敏感哨兵
# ---------------------------------------------------------------------------


def _ordinary_requests(ids):
    """(label, path, params) —— 覆盖 FILTERED 清单里每个端点**会真的返回数据**的形态。"""
    return [
        ("projects", "/api/projects", None),
        ("projects_q", "/api/projects", {"q": "SENSPROJ"}),
        ("project_detail_sens", f"/api/projects/{S_PID}", None),
        ("project_detail_norm", f"/api/projects/{N_PID}", None),
        ("requirements_sens", f"/api/projects/{S_PID}/requirements", None),
        ("requirements_norm", f"/api/projects/{N_PID}/requirements", None),
        ("requirements_view_sens", f"/api/projects/{S_PID}/requirements/view", None),
        ("requirements_view_norm", f"/api/projects/{N_PID}/requirements/view", None),
        ("requirements_derived_sens", f"/api/projects/{S_PID}/requirements/derived", None),
        ("requirements_derived_norm", f"/api/projects/{N_PID}/requirements/derived", None),
        ("needs_review", "/api/requirements/derived/needs-review", None),
        ("tasks", "/api/tasks", None),
        ("tasks_status_in", "/api/tasks", {"status_in": "inbox,doing"}),
        ("tasks_ready", "/api/tasks", {"ready": "true"}),
        ("tasks_by_sens_project", "/api/tasks", {"project_id": S_PID}),
        ("tasks_unchecked", "/api/tasks", {"unchecked": "true"}),
        ("task_detail_sens", f"/api/tasks/{S_TASK}", None),
        ("task_detail_norm", f"/api/tasks/{N_TASK}", None),
        # 卡 a050e10a / A2：doing + write_scopes 的注入点（列表 / 单卡 / 接手包）
        ("task_detail_doing_norm", f"/api/tasks/{N_DOING}", None),
        ("task_handoff_doing_norm", f"/api/tasks/{N_DOING}/handoff", None),
        ("task_steps_sens", f"/api/tasks/{S_TASK}/steps", None),
        ("task_steps_norm", f"/api/tasks/{N_TASK}/steps", None),
        ("task_handoff_sens", f"/api/tasks/{S_TASK}/handoff", None),
        ("task_handoff_norm", f"/api/tasks/{N_TASK}/handoff", None),
        ("tasks_stats", "/api/tasks/stats", None),
        ("tasks_stats_by_sens", "/api/tasks/stats", {"project_id": S_PID}),
        ("tasks_plan", "/api/tasks/schedule/plan", None),
        ("notes", "/api/notes", None),
        ("notes_by_sens", "/api/notes", {"project": S_PID}),
        ("notes_unjudged", "/api/notes", {"unjudged": "true"}),
        ("note_detail_sens", f"/api/notes/{S_NOTE}", None),
        ("note_detail_norm", f"/api/notes/{N_NOTE}", None),
        ("notes_summary", "/api/notes/summary", {"kind": "issue"}),
        ("insights", "/api/insights", None),
        ("insights_by_sens", "/api/insights", {"project": S_PID}),
        ("insight_revisions_sens", f"/api/insights/{S_INSIGHT}/revisions", None),
        ("insight_revisions_norm", f"/api/insights/{N_INSIGHT}/revisions", None),
        ("lineage", "/api/lineage", None),
        ("lineage_by_sens", "/api/lineage", {"project_id": S_PID}),
        ("lineage_tree", "/api/lineage/tree", None),
        ("lineage_tree_sens", "/api/lineage/tree", {"root_id": S_LINEAGE}),
        ("lineage_tree_source_sens", "/api/lineage/tree", {"source_ref": S_TASK}),
        ("lineage_branches", "/api/lineage/branches", None),
        ("lineage_branches_sens", "/api/lineage/branches", {"root_id": S_LINEAGE}),
        ("activity", "/api/activity", None),
        ("activity_by_sens_task", "/api/activity", {"task_id": S_TASK}),
        ("activity_latest", "/api/activity/latest", {"task_ids": N_TASK}),
        ("work", "/api/work", None),
        ("work_stats", "/api/work/stats", None),
        # search 五路各打一次（note/task/spec/insight 直接命中敏感串；combo 靠父纸条）
        ("search_note", "/api/search", {"q": S_NOTE_CONTENT}),
        ("search_task", "/api/search", {"q": S_TASK_TITLE}),
        ("search_combo", "/api/search", {"q": S_COMBO_CONTENT}),
        # 卡 a050e10a / A1：派生 combo 的正文也不得被检索命中
        ("search_combo_nested", "/api/search", {"q": S_COMBO_L3_CONTENT}),
        ("search_combo_upgrade", "/api/search", {"q": S_COMBO_UP_CONTENT}),
        ("search_spec", "/api/search", {"q": S_SPEC_MD}),
        ("search_insight", "/api/search", {"q": S_INSIGHT_TITLE}),
        ("specs", "/api/ai/specs", None),
        ("spec_detail_sens", f"/api/ai/specs/{S_SPEC}", None),
        ("spec_detail_norm", f"/api/ai/specs/{N_SPEC}", None),
        ("spec_thread_sens", f"/api/ai/specs/{S_SPEC}/thread", None),
        ("spec_thread_norm", f"/api/ai/specs/{N_SPEC}/thread", None),
        ("reqpack_sens", "/api/ai/specs/reqpack", {"project_id": S_PID}),
        ("reqpack_combo_sens", "/api/ai/specs/reqpack", {"combo_id": S_COMBO}),
        ("jobs", "/api/jobs", None),
        ("job_detail_sens", f"/api/jobs/{S_JOB}", None),
        ("job_detail_norm", f"/api/jobs/{N_JOB}", None),
        ("combos", "/api/combos", None),
        ("combo_detail_sens", f"/api/combos/{S_COMBO}", None),
        ("combo_detail_norm", f"/api/combos/{N_COMBO}", None),
        # 卡 a050e10a / A1：派生链单卡（修前 200 + 正文泄漏）
        ("combo_detail_nested_sens", f"/api/combos/{S_COMBO_L3}", None),
        ("combo_detail_upgrade_sens", f"/api/combos/{S_COMBO_UP}", None),
        ("files", "/api/files", None),
        ("files_tree", "/api/files/tree", None),
        ("files_search_sens", "/api/files/search", {"q": S_FILE_CONTENT}),
        ("files_queue", "/api/files/queue", None),
        ("files_dispose", "/api/files/dispose-queue", None),
        ("files_repos", "/api/files/repos", None),
        ("files_batches", "/api/files/approval-batches", None),
        ("files_batch_export_sens",
         f"/api/files/approval-batches/{S_BATCH}/export", None),
        ("file_detail_sens", f"/api/files/{S_FILE}", None),
        ("file_detail_norm", f"/api/files/{N_FILE}", None),
        ("file_preview_sens", f"/api/files/{S_FILE}/preview", None),
        ("file_preview_norm", f"/api/files/{N_FILE}/preview", None),
        ("file_raw_sens", f"/api/files/{S_FILE}/raw", None),
        ("file_raw_norm", f"/api/files/{N_FILE}/raw", None),
        ("usage", "/api/settings/usage", None),
    ]


async def test_ordinary_identity_leaks_no_sensitive_token(api):
    """**核心负向断言**：遍历全部 filtered 端点，敏感哨兵出现 0 次。

    ⚠️ 两个 search 端点会**回显调用方给的 `q`**（`"q": ...` / `"query": ...`）——
    回显用户输入不是泄漏，所以这两条只检查 `items`（真数据面）且要求 items 为空。
    """
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)

    failures = []
    for label, path, params in _ordinary_requests(tmp_path):
        resp = await client.get(path, params=params)
        if path in ("/api/search", "/api/files/search"):
            body = resp.json()
            data_text = json.dumps(body.get("items"), ensure_ascii=False)
            leaked = [tok for tok in SENSITIVE_TOKENS if tok in data_text]
            if leaked or body.get("items"):
                failures.append((label, path, resp.status_code, leaked[:5],
                                 "search items not empty"))
            continue
        leaked = [tok for tok in SENSITIVE_TOKENS if tok in resp.text]
        if leaked:
            failures.append((label, path, resp.status_code, leaked[:5]))
    assert not failures, "普通身份泄漏了敏感哨兵：" + repr(failures)


async def test_ordinary_identity_still_sees_normal_rows(api):
    """**负向的负向**：过滤不能把普通数据一起滤掉（否则"全隐藏"也能过泄漏断言）。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    req = _ordinary_requests(tmp_path)
    by_label = {label: (path, params) for label, path, params in req}

    async def get(label):
        path, params = by_label[label]
        r = await client.get(path, params=params)
        assert not any(tok in r.text for tok in SENSITIVE_TOKENS), (label, r.status_code)
        return r

    r = await get("projects")
    assert r.status_code == 200 and N_NAME in r.text and N_SLUG in r.text
    r = await get("tasks")
    assert r.status_code == 200 and N_TASK_TITLE in r.text
    r = await get("task_detail_norm")
    assert r.status_code == 200 and N_TASK_TITLE in r.text
    r = await get("task_steps_norm")
    assert r.status_code == 200 and N_STEP_TITLE in r.text
    r = await get("task_handoff_norm")
    assert r.status_code == 200 and N_TASK_TITLE in r.text
    r = await get("notes")
    assert r.status_code == 200 and N_NOTE_CONTENT in r.text
    r = await get("note_detail_norm")
    assert r.status_code == 200 and N_NOTE_CONTENT in r.text
    r = await get("notes_summary")
    assert r.status_code == 200 and N_PID in r.text and N_ISSUE_CONTENT not in r.text
    r = await get("requirements_norm")
    assert r.status_code == 200 and N_REQ_VERBATIM in r.text
    r = await get("requirements_view_norm")
    assert r.status_code == 200 and N_REQ_VERBATIM in r.text
    r = await get("requirements_derived_norm")
    assert r.status_code == 200 and N_DERIV_CLAIM in r.text
    r = await get("needs_review")
    assert r.status_code == 200 and N_DERIV_CLAIM in r.text
    r = await get("insights")
    assert r.status_code == 200 and N_INSIGHT_TITLE in r.text
    r = await get("insight_revisions_norm")
    assert r.status_code == 200 and N_REVISION_TITLE in r.text
    r = await get("lineage")
    assert r.status_code == 200 and N_LINEAGE_NOTE in r.text
    r = await get("lineage_tree")
    assert r.status_code == 200 and N_LINEAGE_NOTE in r.text
    r = await get("lineage_branches")
    assert r.status_code == 200 and N_LINEAGE in r.text
    r = await get("activity")
    assert r.status_code == 200 and N_ACT_NOTE in r.text
    r = await get("activity_latest")
    assert r.status_code == 200
    assert r.json()["items"][N_TASK] is not None, r.text
    r = await get("work")
    assert r.status_code == 200 and N_WORK in r.text
    assert r.json()["total"] == 2, r.json()  # 普通 triage + 普通 file_delete
    r = await get("work_stats")
    assert r.status_code == 200 and r.json()["total"] == 2, r.json()
    # search 会回显 q，故单独请求、只看 items（真数据面）
    r = await client.get("/api/search", params={"q": N_NOTE_CONTENT})
    assert r.status_code == 200 and any(i["id"] == N_NOTE for i in r.json()["items"]), r.text
    r = await get("specs")
    assert r.status_code == 200 and N_SPEC_NAME in r.text
    r = await get("spec_detail_norm")
    assert r.status_code == 200 and N_SPEC_NAME in r.text
    r = await get("spec_thread_norm")
    assert r.status_code == 200 and N_SPEC_NAME in r.text
    r = await get("jobs")
    assert r.status_code == 200 and N_JOB in r.text
    r = await get("job_detail_norm")
    assert r.status_code == 200 and N_JOB_SUMMARY in r.text
    r = await get("combos")
    assert r.status_code == 200 and N_COMBO_CONTENT in r.text
    r = await get("combo_detail_norm")
    assert r.status_code == 200 and N_COMBO_CONTENT in r.text
    r = await get("files")
    assert r.status_code == 200 and r.json()["total"] == 2, r.json()
    assert N_FILENAME in r.text
    r = await get("files_tree")
    assert r.status_code == 200 and r.json()["tree"], r.json()
    r = await client.get("/api/files/search", params={"q": N_FILE_CONTENT})
    assert r.status_code == 200 and r.json()["items"], r.text
    r = await get("files_queue")
    assert r.status_code == 200
    assert r.json()["counts"]["needs_human"] == 1, r.json()["counts"]  # 只有普通那条无正文
    r = await get("files_dispose")
    assert r.status_code == 200 and r.json()["total"] == 1, r.json()
    r = await get("files_repos")
    assert r.status_code == 200 and N_FILENAME not in r.text  # 仓库行是目录，不含文件名
    assert len(r.json()["items"]) == 1, r.json()
    r = await get("files_batches")
    assert r.status_code == 200 and r.json()["total"] == 1, r.json()
    r = await get("file_detail_norm")
    assert r.status_code == 200 and N_FILE_CONTENT in r.text
    r = await get("file_raw_norm")
    assert r.status_code == 200 and N_FILE_CONTENT in r.text
    r = await get("file_preview_norm")
    assert r.status_code == 415, (r.status_code, r.text)  # txt 不是图片：不是 404 即未隐藏
    r = await get("reqpack_sens")
    assert r.status_code == 400  # 敏感项目 = 不存在
    r = await get("usage")
    assert r.status_code == 200 and N_ACT_ACTOR in r.text
    assert S_ACT_ACTOR not in r.text


async def test_hidden_rows_are_indistinguishable_from_missing(api, monkeypatch):
    """**单行读端点**：不可见必须与"不存在"逐字相同（连存在性都不给）。

    覆盖：项目 / 任务 / 任务步骤 / 接手包 / 纸条 / 建议版本 / 方案 / 方案线程 /
    作业 / 组合 / 文件详情 / 文件预览 / 文件正文 / 需求台账 / 派生视图 / 批次导出。
    """
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    missing = "does-not-exist-8f3a"

    pairs = [
        ("project", f"/api/projects/{S_PID}", f"/api/projects/{missing}"),
        ("requirements", f"/api/projects/{S_PID}/requirements",
         f"/api/projects/{missing}/requirements"),
        ("requirements_view", f"/api/projects/{S_PID}/requirements/view",
         f"/api/projects/{missing}/requirements/view"),
        ("requirements_derived", f"/api/projects/{S_PID}/requirements/derived",
         f"/api/projects/{missing}/requirements/derived"),
        ("task", f"/api/tasks/{S_TASK}", f"/api/tasks/{missing}"),
        ("task_steps", f"/api/tasks/{S_TASK}/steps", f"/api/tasks/{missing}/steps"),
        ("task_handoff", f"/api/tasks/{S_TASK}/handoff", f"/api/tasks/{missing}/handoff"),
        ("note", f"/api/notes/{S_NOTE}", f"/api/notes/{missing}"),
        ("insight_revisions", f"/api/insights/{S_INSIGHT}/revisions",
         f"/api/insights/{missing}/revisions"),
        ("spec", f"/api/ai/specs/{S_SPEC}", f"/api/ai/specs/{missing}"),
        ("spec_thread", f"/api/ai/specs/{S_SPEC}/thread",
         f"/api/ai/specs/{missing}/thread"),
        ("job", f"/api/jobs/{S_JOB}", f"/api/jobs/{missing}"),
        ("combo", f"/api/combos/{S_COMBO}", f"/api/combos/{missing}"),
        ("file_detail", f"/api/files/{S_FILE}", f"/api/files/{missing}"),
        ("file_preview", f"/api/files/{S_FILE}/preview",
         f"/api/files/{missing}/preview"),
        ("file_raw", f"/api/files/{S_FILE}/raw", f"/api/files/{missing}/raw"),
        ("batch_export", f"/api/files/approval-batches/{S_BATCH}/export",
         f"/api/files/approval-batches/{missing}/export"),
    ]
    failures = []
    for label, hidden_path, missing_path in pairs:
        hidden = await client.get(hidden_path)
        absent = await client.get(missing_path)
        if hidden.status_code != absent.status_code or hidden.content != absent.content:
            failures.append((
                label, hidden.status_code, absent.status_code,
                hidden.text[:120], absent.text[:120],
            ))
        if any(tok in hidden.text for tok in SENSITIVE_TOKENS):
            failures.append((label, "leak", hidden.text[:200]))
    assert not failures, failures

    # reqpack：敏感项目与"未知项目"同为 400 + 同一文案
    hidden = await client.get("/api/ai/specs/reqpack", params={"project_id": S_PID})
    absent = await client.get("/api/ai/specs/reqpack", params={"project_id": missing})
    assert hidden.status_code == absent.status_code == 400
    assert hidden.json() == absent.json() == {"detail": "target project not found"}
    # 敏感组合与"未知组合"同为 404 + 同一文案
    hidden = await client.get("/api/ai/specs/reqpack", params={"combo_id": S_COMBO})
    absent = await client.get("/api/ai/specs/reqpack", params={"combo_id": missing})
    assert hidden.status_code == absent.status_code == 404
    assert hidden.json() == absent.json() == {"detail": "Combo not found"}


# ---------------------------------------------------------------------------
# 特权对照：同一批请求带头 ⇒ 敏感行可见（防"过滤成恒空"）
# ---------------------------------------------------------------------------


async def test_privileged_identity_sees_sensitive_rows(api, monkeypatch):
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    headers = privileged_headers(monkeypatch)

    async def get(path, params=None):
        return await client.get(path, params=params, headers=headers)

    r = await get("/api/projects")
    assert r.status_code == 200 and S_NAME in r.text and S_SLUG in r.text
    r = await get(f"/api/projects/{S_PID}")
    assert r.status_code == 200 and S_NAME in r.text
    r = await get(f"/api/projects/{S_PID}/requirements")
    assert r.status_code == 200 and S_REQ_VERBATIM in r.text
    r = await get(f"/api/projects/{S_PID}/requirements/view")
    assert r.status_code == 200 and S_REQ_VERBATIM in r.text
    r = await get(f"/api/projects/{S_PID}/requirements/derived")
    assert r.status_code == 200 and S_DERIV_CLAIM in r.text
    r = await get("/api/requirements/derived/needs-review")
    assert r.status_code == 200 and S_DERIV_CLAIM in r.text
    r = await get("/api/tasks")
    assert r.status_code == 200 and S_TASK_TITLE in r.text
    r = await get(f"/api/tasks/{S_TASK}")
    assert r.status_code == 200 and S_TASK_TITLE in r.text
    r = await get(f"/api/tasks/{S_TASK}/steps")
    assert r.status_code == 200 and S_STEP_TITLE in r.text
    r = await get(f"/api/tasks/{S_TASK}/handoff")
    assert r.status_code == 200 and S_TASK_TITLE in r.text
    r = await get("/api/tasks/stats")
    assert r.status_code == 200 and r.json()["by_status"]["inbox"] == 2
    r = await get("/api/tasks/schedule/plan")
    assert r.status_code == 200 and S_TASK_TITLE in r.text
    r = await get("/api/notes")
    assert r.status_code == 200 and S_NOTE_CONTENT in r.text
    r = await get(f"/api/notes/{S_NOTE}")
    assert r.status_code == 200 and S_NOTE_CONTENT in r.text
    r = await get("/api/notes/summary", params={"kind": "issue"})
    assert r.status_code == 200 and S_PID in r.text
    r = await get("/api/insights")
    assert r.status_code == 200 and S_INSIGHT_TITLE in r.text and S_REL_TITLE in r.text
    r = await get(f"/api/insights/{S_INSIGHT}/revisions")
    assert r.status_code == 200 and S_REVISION_TITLE in r.text
    r = await get("/api/lineage")
    assert r.status_code == 200 and S_LINEAGE_NOTE in r.text
    r = await get("/api/lineage/tree", params={"root_id": S_LINEAGE})
    assert r.status_code == 200 and S_LINEAGE_NOTE in r.text
    r = await get("/api/lineage/branches")
    assert r.status_code == 200 and S_LINEAGE in r.text
    r = await get("/api/activity")
    assert r.status_code == 200 and S_ACT_NOTE in r.text
    r = await get("/api/activity/latest", params={"task_ids": S_TASK})
    assert r.status_code == 200 and r.json()["items"][S_TASK] is not None
    r = await get("/api/work")
    assert r.status_code == 200 and S_WORK in r.text
    r = await get("/api/work/stats")
    assert r.status_code == 200 and r.json()["total"] == 5
    for label, q in (("note", S_NOTE_CONTENT), ("task", S_TASK_TITLE),
                     ("combo", S_COMBO_CONTENT), ("spec", S_SPEC_MD),
                     ("insight", S_INSIGHT_TITLE)):
        r = await get("/api/search", params={"q": q})
        assert r.status_code == 200 and r.json()["items"], (label, r.text)
    r = await get("/api/ai/specs")
    assert r.status_code == 200 and S_SPEC_NAME in r.text
    r = await get(f"/api/ai/specs/{S_SPEC}")
    assert r.status_code == 200 and S_SPEC_MD in r.text
    r = await get(f"/api/ai/specs/{S_SPEC}/thread")
    assert r.status_code == 200 and S_SPEC_NAME in r.text
    r = await get("/api/ai/specs/reqpack", params={"project_id": S_PID})
    assert r.status_code == 200 and S_NAME in r.text
    r = await get("/api/jobs")
    assert r.status_code == 200 and S_JOB in r.text and S_JOB_SUMMARY in r.text
    assert S_UPSTREAM_VERSION in r.text  # upstream_check 的归属在 result 侧
    r = await get(f"/api/jobs/{S_JOB}")
    assert r.status_code == 200 and S_JOB_SUMMARY in r.text
    r = await get("/api/combos")
    assert r.status_code == 200 and S_COMBO_CONTENT in r.text
    r = await get(f"/api/combos/{S_COMBO}")
    assert r.status_code == 200 and S_COMBO_CONTENT in r.text
    # 文件域：列表/搜索/队列/仓库/批次/详情/预览/正文
    r = await get("/api/files")
    assert r.status_code == 200 and r.json()["total"] == 4 and S_FILENAME in r.text
    r = await get("/api/files/tree")
    assert r.status_code == 200 and r.json()["tree"]
    r = await get("/api/files/search", params={"q": S_FILE_CONTENT})
    assert r.status_code == 200 and r.json()["items"], r.text
    r = await get("/api/files/queue")
    assert r.status_code == 200 and r.json()["counts"]["needs_human"] == 2
    r = await get("/api/files/dispose-queue")
    assert r.status_code == 200 and r.json()["total"] == 2
    r = await get("/api/files/repos")
    assert r.status_code == 200 and len(r.json()["items"]) == 2
    r = await get("/api/files/approval-batches")
    assert r.status_code == 200 and r.json()["total"] == 2
    r = await get(f"/api/files/approval-batches/{S_BATCH}/export")
    assert r.status_code == 200 and S_REPO_SEGMENT in r.text and "other.txt" in r.text
    r = await get(f"/api/files/{S_FILE}")
    assert r.status_code == 200 and S_FILE_CONTENT in r.text
    r = await get(f"/api/files/{S_FILE}/raw")
    assert r.status_code == 200 and S_FILE_CONTENT in r.text
    r = await get(f"/api/files/{S_FILE}/preview")
    # 特权身份下：不是 404 = 没被敏感隔离拦（可能命中既有的路径黑名单 403 /
    # 非图片 415，两者都是**别的闸**；关键是没有被"不可见"吞掉）。
    assert r.status_code != 404, (r.status_code, r.text)
    r = await get("/api/settings/usage")
    assert r.status_code == 200 and S_ACT_ACTOR in r.text


async def test_demand_read_path_is_scoped(api, monkeypatch):
    """`POST /api/combos/demand` 是**读**（路由原因用 POST）：它也必须按身份收窄。

    为什么单独测：路由分类门禁只穷举 `GET /api/**`（卡面口径）；这个端点在
    `test_business_write_boundary` 里也被标为"读"豁免写闸，若漏了它，语义检索就是
    绕过 `/api/notes` + `/api/combos` 两个列表过滤的旁路。这里只验"身份标志被真实
    传进检索服务"（真数据面过滤在服务层，由上面同一套 clause 完成）。
    """
    client, sessions, tmp_path = api
    import app.api.combos as combos_api

    seen = {}

    async def fake_match(db, demand, **kwargs):
        seen.update(kwargs)
        return {"items": [], "candidates": [], "candidate_count": 0}

    monkeypatch.setattr(combos_api.demand_match, "match_demand", fake_match)
    r = await client.post("/api/combos/demand", json={"demand": "fixture demand"})
    assert r.status_code == 200 and seen["privileged"] is False, (r.text, seen)
    headers = privileged_headers(monkeypatch)
    r = await client.post("/api/combos/demand", json={"demand": "fixture demand"},
                          headers=headers)
    assert r.status_code == 200 and seen["privileged"] is True, (r.text, seen)


# ---------------------------------------------------------------------------
# 回归：**没有敏感项目时行为不变**（隐藏集为空 ⇒ 每个条件恒真）
# ---------------------------------------------------------------------------


async def test_no_sensitive_project_keeps_legacy_rows_visible(api):
    """默认部署（无 sensitive=1 行）必须逐字不变 —— 包括**悬空 project_id** 的存量行。

    为什么单独立一条：阶段 2 的过滤条件统一写成"隐藏集"形态，正是为了让
    `project_id` 指向不存在的项目时**不被误伤**（写成"可见集"会把这些行吞掉）。
    """
    from app.models.activity import ActivityLog
    from app.models.combo import Combo
    from app.models.note import Note
    from app.models.project import Project
    from app.models.task import Task

    client, sessions, tmp_path = api
    async with sessions() as db:
        db.add(Project(id="p-only-norm", name="只有一个普通项目", slug="only-norm"))
        # 悬空引用：项目不存在（历史数据/删库残留）
        db.add(Task(id="t-dangling", title="悬空任务", project_id="ghost-project",
                    status="inbox", source="manual"))
        db.add(Note(id="n-dangling", content="悬空纸条", project_id="ghost-project"))
        db.add(Task(id="t-normal", title="普通任务", project_id="p-only-norm",
                    status="inbox", source="manual"))
        db.add(Note(id="n-normal", content="普通纸条", project_id="p-only-norm"))
        db.add(Combo(id="c-dangling", content="悬空组合", parent_ids=["n-dangling"]))
        db.add(ActivityLog(id="act-global", task_id=None, actor="human",
                           action="lease_takeover", note="全局事件",
                           detail={"endpoint": "POST /api/agent/acquire"}))
        db.add(ActivityLog(id="act-dangling", task_id="t-dangling", actor="human",
                           action="create", note="悬空任务动态"))
        await db.commit()

    r = await client.get("/api/tasks")
    assert r.status_code == 200 and r.json()["total"] == 2, r.json()
    assert "悬空任务" in r.text and "普通任务" in r.text
    r = await client.get("/api/tasks/stats")
    assert r.status_code == 200 and r.json()["by_status"]["inbox"] == 2, r.json()
    r = await client.get("/api/notes")
    assert r.status_code == 200 and r.json()["total"] == 2, r.json()
    assert "悬空纸条" in r.text and "普通纸条" in r.text
    r = await client.get("/api/combos")
    assert r.status_code == 200 and r.json()["total"] == 1, r.json()
    assert "悬空组合" in r.text
    r = await client.get("/api/activity")
    assert r.status_code == 200 and r.json()["total"] == 2, r.json()
    assert "悬空任务动态" in r.text and "全局事件" in r.text
    r = await client.get("/api/work")
    assert r.status_code == 200 and r.json()["total"] == 0
    r = await client.get("/api/files")
    assert r.status_code == 200 and r.json()["total"] == 0
    r = await client.get("/api/activity/latest", params={"task_ids": "t-dangling,t-normal"})
    assert r.status_code == 200 and r.json()["items"]["t-dangling"] is not None


# ---------------------------------------------------------------------------
# 变异自检（≥3）：把端点模块里的过滤条件替换成 `true()`（= 删掉那条条件），
# 对应的泄漏断言必须**变红**；否则说明断言恒真（假绿）。
# ---------------------------------------------------------------------------


async def test_m1_remove_tasks_filter_must_leak(api, monkeypatch):
    """变异 1：`GET /api/tasks` 的 `visible_child_clause(Task)` 被置真 ⇒ 敏感任务泄漏。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    r = await client.get("/api/tasks")
    assert r.status_code == 200 and S_TASK_TITLE not in r.text

    import app.api.tasks as tasks_api

    monkeypatch.setattr(tasks_api, "visible_child_clause", lambda *a, **k: true())
    r = await client.get("/api/tasks")
    assert S_TASK_TITLE in r.text, "删掉任务过滤后仍未泄漏 ⇒ 泄漏断言是恒真的（假绿）"


async def test_m2_remove_activity_filter_must_leak(api, monkeypatch):
    """变异 2：`/api/activity` 的 `visible_activity_clause()` 被置真 ⇒ 敏感动态泄漏。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    r = await client.get("/api/activity")
    assert r.status_code == 200 and S_ACT_NOTE not in r.text

    import app.api.tasks_ext as tasks_ext_api

    monkeypatch.setattr(tasks_ext_api, "visible_activity_clause", lambda *a, **k: true())
    r = await client.get("/api/activity")
    assert S_ACT_NOTE in r.text, "删掉 activity 过滤后仍未泄漏 ⇒ 断言恒真"


async def test_m3_remove_file_prefix_filter_must_leak(api, monkeypatch):
    """变异 3：文件域隐藏前缀集被清空 ⇒ 敏感路径/正文泄漏。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    r = await client.get("/api/files")
    assert r.status_code == 200 and S_REPO_SEGMENT not in r.text

    import app.api.files as files_api

    async def _no_prefixes(_db):
        return []

    monkeypatch.setattr(files_api, "hidden_repo_path_prefixes", _no_prefixes)
    r = await client.get("/api/files")
    assert S_REPO_SEGMENT in r.text, "清空前缀集后仍未泄漏 ⇒ 断言恒真"
    r = await client.get(f"/api/files/{S_FILE}/raw")
    assert r.status_code == 200 and S_FILE_CONTENT in r.text


async def test_m4_remove_notes_filter_must_leak(api, monkeypatch):
    """变异 4：`/api/notes` 的 `visible_child_clause(Note)` 被置真 ⇒ 敏感纸条泄漏。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    r = await client.get("/api/notes")
    assert r.status_code == 200 and S_NOTE_CONTENT not in r.text

    import app.api.note as note_api

    monkeypatch.setattr(note_api, "visible_child_clause", lambda *a, **k: true())
    r = await client.get("/api/notes")
    assert S_NOTE_CONTENT in r.text, "删掉纸条过滤后仍未泄漏 ⇒ 断言恒真"


async def test_m5_remove_requirement_project_gate_must_leak(api, monkeypatch):
    """变异 5：需求台账的"敏感项目 = 不存在"闸被绕过 ⇒ verbatim 原文泄漏。"""
    from app.models.project import Project

    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    r = await client.get(f"/api/projects/{S_PID}/requirements")
    assert r.status_code == 404 and S_REQ_VERBATIM not in r.text

    import app.api.requirements as req_api

    async def _no_gate(db, pid, request=None, **kwargs):
        return await db.get(Project, pid)

    monkeypatch.setattr(req_api, "get_visible_project_or_404", _no_gate)
    r = await client.get(f"/api/projects/{S_PID}/requirements")
    assert r.status_code == 200 and S_REQ_VERBATIM in r.text, "闸被绕过仍未泄漏 ⇒ 断言恒真"

# ---------------------------------------------------------------------------
# 卡 a050e10a（阶段 2 独立复核阻断项）：A1 传递可见性 / A2 scope_conflicts /
# 数量差 / 非 5xx —— 每条都带"修前会红"的机制。
# ---------------------------------------------------------------------------


async def test_a1_nested_combo_visibility_is_transitive(api, monkeypatch):
    """A1：三层派生链 + [combo, combo] 升级产物对普通身份**不可见**（特权对照可见）。

    修前判据只比对"直接父里的纸条"（`parent_ids` 混着 combo id ⇒ L2/L3/UP 的直接父
    全是 combo）⇒ 本用例在修前**必然红**（长名单断言 + 单卡 200）；同文件
    `test_a1_mutation_direct_parent_only_must_leak` 是它的机械反转证明。
    """
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    missing = "does-not-exist-combo-8f3a"

    # 列表：只剩两条普通 combo（N_COMBO + 它的 L2），total 与 items 同口径
    r = await client.get("/api/combos")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 2, body["total"]
    assert len(body["items"]) == body["total"]
    assert N_COMBO_CONTENT in r.text and N_COMBO_L2_CONTENT in r.text
    leaked = [tok for tok in SENSITIVE_TOKENS if tok in r.text]
    assert not leaked, leaked

    # 单卡：派生 combo 的 404 必须与"组合不存在"逐字相同（连存在性都不给）
    absent = await client.get(f"/api/combos/{missing}")
    for cid, label in ((S_COMBO_L2, "L2"), (S_COMBO_L3, "L3"), (S_COMBO_UP, "UP")):
        hidden = await client.get(f"/api/combos/{cid}")
        assert hidden.status_code == absent.status_code == 404, (label, hidden.status_code)
        assert hidden.content == absent.content, (label, hidden.text[:120], absent.text[:120])

    # search：派生 combo 的正文不得被检索命中
    for q, label in ((S_COMBO_L3_CONTENT, "L3"), (S_COMBO_UP_CONTENT, "UP")):
        r = await client.get("/api/search", params={"q": q})
        assert r.status_code == 200 and r.json()["items"] == [], (label, r.text)

    # jobs：`result.combo_ids` 指向派生 combo ⇒ 作业也必须按同一闭包隐藏
    r = await client.get("/api/jobs")
    assert r.status_code == 200 and r.json()["total"] == 3, r.json()["total"]
    assert S_JOB_COMBO_SUMMARY not in r.text
    assert N_JOB_COMBO_SUMMARY in r.text

    # 特权对照：同一批请求带头 ⇒ 全链可见（证明不是"整层隐藏"）
    headers = privileged_headers(monkeypatch)
    r = await client.get("/api/combos", headers=headers)
    assert r.status_code == 200 and r.json()["total"] == 8, r.json()["total"]
    for tok in (S_COMBO_L2_CONTENT, S_COMBO_L3_CONTENT, S_COMBO_UP_CONTENT,
                S_COMBO_LOOP_A_CONTENT, S_COMBO_LOOP_B_CONTENT):
        assert tok in r.text, tok
    for cid in (S_COMBO_L2, S_COMBO_L3, S_COMBO_UP, S_COMBO_LOOP_A, S_COMBO_LOOP_B):
        rr = await client.get(f"/api/combos/{cid}", headers=headers)
        assert rr.status_code == 200, (cid, rr.status_code, rr.text[:120])
    r = await client.get("/api/jobs", headers=headers)
    assert r.status_code == 200 and r.json()["total"] == 6, r.json()["total"]
    assert S_JOB_COMBO_SUMMARY in r.text


async def test_a1_mutation_direct_parent_only_must_leak(api, monkeypatch):
    """A1 变异自检：把可见性换回**修前**的"只比对直接父里的纸条" ⇒ 派生链必须泄漏。

    与 m1..m5 同一目的：证明本文件的"不可见"断言**能失败**，不是恒真。
    """
    from sqlalchemy import exists, func, select

    from app.sensitivity import hidden_project_ids

    def _old_visible_combo_clause(*, privileged=False):
        if privileged:
            return true()
        from app.models.combo import Combo
        from app.models.note import Note

        hidden_note_ids = select(Note.id).where(Note.project_id.in_(hidden_project_ids()))
        parents = func.json_each(Combo.parent_ids).table_valued("value")
        return ~exists(select(1).select_from(parents).where(parents.c.value.in_(hidden_note_ids)))

    async def _old_hidden_combo_ref(db, combo, request=None):
        from app.models.note import Note

        if is_privileged_request(request):
            return False
        parent_ids = [p for p in (getattr(combo, "parent_ids", None) or []) if p]
        if not parent_ids:
            return False
        row = (await db.execute(
            select(Note.id)
            .where(Note.id.in_(parent_ids), Note.project_id.in_(hidden_project_ids()))
            .limit(1)
        )).first()
        return row is not None

    from app.sensitivity import is_privileged_request

    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    r = await client.get("/api/combos")
    assert r.status_code == 200 and S_COMBO_L3_CONTENT not in r.text

    import app.api.combos as combos_api

    monkeypatch.setattr(combos_api, "visible_combo_clause", _old_visible_combo_clause)
    monkeypatch.setattr(combos_api, "hidden_combo_ref", _old_hidden_combo_ref)
    r = await client.get("/api/combos")
    assert S_COMBO_L3_CONTENT in r.text, "退回直接父比对后派生 combo 仍不可见 ⇒ A1 断言恒真"
    assert S_COMBO_UP_CONTENT in r.text
    r = await client.get(f"/api/combos/{S_COMBO_UP}")
    assert r.status_code == 200 and S_COMBO_UP_CONTENT in r.text


async def test_a2_scope_conflicts_do_not_leak_hidden_doing_cards(api, monkeypatch):
    """A2：可见 doing 卡与敏感 doing 卡 `write_scopes` 重叠时，普通身份的
    `scope_conflicts` 里不得出现敏感卡的 task_id / title / scopes。

    修前 helper 在**全表** doing 卡上求交集 ⇒ 本用例会红（列表 / 单卡 / 接手包 /
    建卡响应 / PATCH 响应五个注入点全测）。特权对照证明修法是"收窄候选集"而不是
    "把 advisory 机制关掉"。
    """
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)

    def _sensitive_hits(text):
        return [tok for tok in (S_DOING, S_DOING_TITLE) if tok in text]

    r = await client.get("/api/tasks")
    assert r.status_code == 200
    assert not _sensitive_hits(r.text), _sensitive_hits(r.text)
    n_doing = next(t for t in r.json()["items"] if t["id"] == N_DOING)
    assert n_doing["scope_conflicts"] == [], n_doing["scope_conflicts"]

    r = await client.get(f"/api/tasks/{N_DOING}")
    assert r.status_code == 200 and not _sensitive_hits(r.text), _sensitive_hits(r.text)
    assert r.json()["scope_conflicts"] == [], r.json()["scope_conflicts"]

    r = await client.get(f"/api/tasks/{N_DOING}/handoff")
    assert r.status_code == 200 and not _sensitive_hits(r.text), _sensitive_hits(r.text)
    assert r.json()["card"]["scope_conflicts"] == [], r.json()["card"]["scope_conflicts"]

    # 建卡 / PATCH 的响应走同一个 helper（调用点比卡面列的清单更广）。
    # 注意：可见卡之间的冲突**必须照旧报出**（收窄的是"谁能进候选集"，不是关掉机制）。
    r = await client.post("/api/tasks", json={
        "title": "NORMALNEWDOINGTASK-8f3a", "project_id": N_PID, "status": "doing",
        "write_scopes": ["backend/app/api"],
    })
    assert r.status_code == 201, (r.status_code, r.text[:200])
    assert not _sensitive_hits(r.text), _sensitive_hits(r.text)
    created_conflicts = r.json()["scope_conflicts"]
    assert any(c["task_id"] == N_DOING for c in created_conflicts), created_conflicts
    assert all(c["task_id"] != S_DOING for c in created_conflicts), created_conflicts

    r = await client.patch(f"/api/tasks/{N_TASK}", json={
        "status": "doing", "write_scopes": ["backend/app/api"],
    })
    assert r.status_code == 200, (r.status_code, r.text[:200])
    assert not _sensitive_hits(r.text), _sensitive_hits(r.text)
    patched_conflicts = r.json()["scope_conflicts"]
    assert any(c["task_id"] == N_DOING for c in patched_conflicts), patched_conflicts
    assert all(c["task_id"] != S_DOING for c in patched_conflicts), patched_conflicts

    # 特权对照：同一张卡带头请求 ⇒ 冲突可见（否则等于把机制关掉）
    headers = privileged_headers(monkeypatch)
    r = await client.get(f"/api/tasks/{N_DOING}", headers=headers)
    assert r.status_code == 200 and S_DOING_TITLE in r.text, r.text[:300]
    conflicts = r.json()["scope_conflicts"]
    assert any(c["task_id"] == S_DOING for c in conflicts), conflicts
    assert any(c["scopes"] for c in conflicts), conflicts


async def test_a2_mutation_global_doing_scan_must_leak(api, monkeypatch):
    """A2 变异自检：把 helper 的候选集退回**全表 doing** ⇒ 敏感标题必须出现在
    可见 doing 卡的 scope_conflicts 里（证明 A2 断言能失败）。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    r = await client.get(f"/api/tasks/{N_DOING}")
    assert r.status_code == 200 and S_DOING_TITLE not in r.text

    import app.api.tasks_ext as tasks_ext_api

    monkeypatch.setattr(tasks_ext_api, "visible_child_clause", lambda *a, **k: true())
    r = await client.get(f"/api/tasks/{N_DOING}")
    assert S_DOING_TITLE in r.text, "候选集退回全表 doing 后仍未泄漏 ⇒ A2 断言恒真"
    assert any(c["task_id"] == S_DOING for c in r.json()["scope_conflicts"])


async def test_totals_match_visible_row_counts(api, monkeypatch):
    """数量差断言：sensitive 在场时，7 个列表端点的 `total` 必须与普通身份
    **真实可见条数**逐一相等；tasks 的 `by_status` 逐状态同口径；特权对照的差值
    恰好等于敏感行数（数量本身也是信息，不能靠列表过滤、total 照旧）。"""
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)

    # 期望值来自 seed 的显式构造（不调用被测 helper —— 否则是同源自证）
    ordinary_expected = {
        "/api/tasks": 2,      # N_TASK(inbox) + N_DOING(doing)
        "/api/notes": 3,      # N_NOTE + n-norm-issue + 未归属 n-unbound
        "/api/insights": 1,   # N_INSIGHT
        "/api/activity": 3,   # norm-task + global + norm-insight
        "/api/jobs": 3,       # N_JOB + job-norm-upstream + N_JOB_COMBO
        "/api/ai/specs": 1,   # N_SPEC
        "/api/combos": 2,     # N_COMBO + N_COMBO_L2
    }
    for path, expected in ordinary_expected.items():
        r = await client.get(path)
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
        body = r.json()
        assert body["total"] == expected, (path, body["total"], expected)
        assert len(body["items"]) == expected, (path, len(body["items"]), expected)

    r = await client.get("/api/tasks/stats")
    assert r.status_code == 200
    by_status = r.json()["by_status"]
    assert by_status["inbox"] == 1 and by_status["doing"] == 1, by_status
    assert sum(by_status.values()) == ordinary_expected["/api/tasks"], by_status

    # 特权对照：逐个端点读回实测 total，再**用实测值相减**验证差值 = 敏感行数
    # （不是常量恒等式：两边都是本轮响应里的数）。
    headers = privileged_headers(monkeypatch)
    privileged_expected = {
        "/api/tasks": 4,
        "/api/notes": 5,
        "/api/insights": 3,
        "/api/activity": 6,
        "/api/jobs": 6,
        "/api/ai/specs": 3,
        "/api/combos": 8,
    }
    # 敏感行数（来自 seed 的显式构造：任务 2 / 纸条 2 / 建议 2 / 动态 3 / 作业 3 / 方案 2 / 组合 6）
    sensitive_expected = {
        "/api/tasks": 2,
        "/api/notes": 2,
        "/api/insights": 2,
        "/api/activity": 3,
        "/api/jobs": 3,
        "/api/ai/specs": 2,
        "/api/combos": 6,
    }
    measured_privileged = {}
    for path, expected in privileged_expected.items():
        r = await client.get(path, headers=headers)
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
        assert r.json()["total"] == expected, (path, r.json()["total"], expected)
        measured_privileged[path] = r.json()["total"]
    for path in ordinary_expected:
        diff = measured_privileged[path] - ordinary_expected[path]
        assert diff == sensitive_expected[path], (path, diff, sensitive_expected[path])
    r = await client.get("/api/tasks/stats", headers=headers)
    by_status = r.json()["by_status"]
    assert by_status["inbox"] == 2 and by_status["doing"] == 2, by_status
    assert sum(by_status.values()) == privileged_expected["/api/tasks"], by_status


async def test_ordinary_requests_never_5xx(api):
    """普通身份跑遍全部 filtered 读端点（含新增的派生 combo / doing 卡形态）不得 5xx。

    敏感过滤是新加的 SQL 条件（递归 CTE、JSON 展开），写错最容易的表现就是 500；
    这里把"非 5xx"钉成独立断言（与泄漏断言分开，红的时候一眼能分辨）。
    """
    client, sessions, tmp_path = api
    await seed(sessions, tmp_path)
    bad = []
    for label, path, params in _ordinary_requests(tmp_path):
        r = await client.get(path, params=params)
        if r.status_code >= 500:
            bad.append((label, path, r.status_code, r.text[:200]))
    assert not bad, bad
