"""P0 后台外发收口（task-18）：**身份无关**的后台/派生作业不得处理/外发隐藏内容。

阶段 3 复核（task-17）的 R5/R6/R11：身份无关作业仍在处理隐藏内容并把它送到外部模型。
本文件是那四个出口的**机械验收**，外加 R1/R2 的间接写闸。

## 统一规则与落点

| 出口 | 身份无关作业 | 修复落点（取数阶段） | 本文件用例 |
|---|---|---|---|
| 1 | 自动融合 | `scheduler.enqueue_scheduled_combo` 候选池 / `derived_jobs.handle_auto_combo` 二层 / `auto_combiner.auto_combine` 源+候选+既有 combo | `test_scheduler_*`、`test_auto_combo_handler_*`、`test_auto_combine_retrieval_*`、`test_auto_combine_hidden_combo_*` |
| 2 | embedding 回填 | `derived_jobs.handle_embedding_backfill` 候选池 / `handle_note_embedding` 前后二次判 | `test_embedding_*` |
| 3 | 图注 | `file_caption._load_caption_candidates` 按敏感项目 `repo_path` 前缀排除 | `test_caption_*` |
| 4 | spec job | `spec_jobs` 执行时二次判 + `spec_generation._ensure_project_visible` | `test_spec_*` |
| R1/R2 | 间接写 | `sensitivity.visible_note_ids()` + done/dropped/dismiss 结算点 | `test_indirect_settlement_*` |

## 每条验收都要能失败（变异自检）

每个用例在**同一份数据**上先跑"修好的代码"（断言零外发 / 零派生行），再把该出口的
判据替换成"恒放行"（monkeypatch 模块里已接线的名字 —— 不修改活树文件），断言**泄漏
必须出现**。只做正向断言的话，"修了个空"和"本来就没调用"在结果上无法区分；变异后的
泄漏就是判据承重的机械证据。

## harness 纪律

子进程 + 独立临时库（`TRIDEA_DB_PATH` 在 import `app.*` 之前注入），不连现役 8010、
不碰生产库；外部客户端一律**记账桩**（不联网、不读密钥）。R1/R2 用进程内 ASGI +
同一临时库（不跑 lifespan），判据一律**回读库里的值**（`consumed_at` / 派生行计数），
不看提示文字。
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
PYTHON = sys.executable

#: 子进程必须清掉的身份/网络 env：后台作业**没有身份**，测试也不许给它发特权令牌。
_STRIPPED_ENV = (
    "TRIDEA_SENSITIVE_TOKEN",   # 后台不得持特权（本卡铁律）
    "TRIDEA_TOKEN",             # 写令牌与本卡无关
    "TRIDEA_REQUIRE_READ_TOKEN",
    "OPENAI_API_KEY",           # 真 provider 不得被触达
    "TRIDEA_FILE_SCAN_BASE",    # 不扫真实目录
    "TRIDEA_HOST_PREFIX",
)


def run_body(body: str, *, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    """把一段异步 body 拼进「init_db → body → dispose」模板并在独立库上跑。

    body 最后一行必须是 `print(SENTINEL)`（`_subproc_harness` 的 strict 哨兵：
    哨兵在**所有断言之后**打印 ⇒ 中途异常只会缺哨兵，不会假绿）。
    """
    script = (
        "import asyncio, logging, os, sys, unittest\n"
        f"sys.path.insert(0, r'{BACKEND_ROOT}')\n"
        "import app.models  # noqa: F401\n"
        "from app.database import init_db, engine\n"
        "\n"
        "async def main():\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\n    await engine.dispose()\n"
        "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-bg-egress-"))
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "egress.db")
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    for name in _STRIPPED_ENV:
        env.pop(name, None)
    return subprocess.run(
        [PYTHON, "-c", script],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


#: 各 body 共用：模型/桩/日志断言小工具。
_COMMON = r'''
SENTINEL = "__SUBPROC_OK__"

HIDDEN_PID = "p-hidden-bg-egress"
HIDDEN_NOTE = "n-hidden-bg-egress"
HIDDEN_CONTENT = "SENSHIDDENCONTENT-bg-egress"
VISIBLE_PID = "p-visible-bg-egress"
VISIBLE_NOTE = "n-visible-bg-egress"
VISIBLE_CONTENT = "VISIBLECONTENT-bg-egress"


class Ctx:
    """最小 JobContext 桩（不写 job 表；用于直调 handler）。"""

    def __init__(self, job_id="job-bg-egress-fixture"):
        self.job_id = job_id

    async def update(self, *, progress=None, stage=None):
        return None

    async def check_cancelled(self):
        return None


def skip_hits(records, **needles):
    """从 assertLogs 的 output 里找结构化跳过日志（键值逐对出现）。"""
    return [
        m for m in records
        if "SENSITIVE_SKIP" in m and all(f"{k}={v}" in m for k, v in needles.items())
    ]
'''


# ---------------------------------------------------------------------------
# 出口 1a：调度器自动融合 —— 隐藏纸条在**取数阶段**就不进候选池
# ---------------------------------------------------------------------------


def test_scheduler_auto_combo_excludes_hidden_notes():
    body = _COMMON + r'''
from sqlalchemy import false, func, select, true

from app.database import async_session
from app.engine import scheduler
from app.models.job import Job
from app.models.note import Note
from app.models.project import Project
from app.models.settings import ScheduleConfig


async def auto_combo_jobs():
    async with async_session() as db:
        return int(await db.scalar(
            select(func.count()).select_from(Job).where(Job.job_type == "auto_combo")) or 0)


# ① 只有隐藏项目里的 ready 纸条 ⇒ 候选池为空：零 job、零派生行
async with async_session() as db:
    db.add(Project(id=HIDDEN_PID, name="Hidden", slug="hidden-bg-egress", sensitive=True))
    db.add(Note(id=HIDDEN_NOTE, content=HIDDEN_CONTENT, project_id=HIDDEN_PID,
                embedding=[1.0, 0.0], embedding_status="ready", is_active=True))
    await db.commit()

tc = unittest.TestCase()
async with async_session() as db:
    with tc.assertLogs("tridea.scheduler", level="INFO") as cm:
        job = await scheduler.enqueue_scheduled_combo(db, ScheduleConfig(interval_value=24, interval_unit="hours"))
assert job is None, f"隐藏纸条不应入队：{job!r}"
assert await auto_combo_jobs() == 0, "隐藏纸条产出了新的 auto_combo 派生行"
assert skip_hits(cm.output, job="auto_combo", reason="hidden_project", count="1"), \
    f"缺少结构化跳过日志（数量+原因）：{cm.output}"

# ② 变异自检：把取数过滤换成"恒真" ⇒ 隐藏纸条必须重新成为候选（证明判据承重）
orig_clause, orig_hidden = scheduler.visible_child_clause, scheduler.hidden_project_ids
scheduler.visible_child_clause = lambda *a, **k: true()
scheduler.hidden_project_ids = lambda: select(Project.id).where(false())
async with async_session() as db:
    mutated = await scheduler.enqueue_scheduled_combo(db, ScheduleConfig(interval_value=24, interval_unit="hours"))
scheduler.visible_child_clause, scheduler.hidden_project_ids = orig_clause, orig_hidden
assert mutated is not None and mutated.payload["note_id"] == HIDDEN_NOTE, \
    f"变异后应抽到隐藏纸条（判据不承重）：{getattr(mutated, 'payload', None)!r}"

# ③ 负向对照：可见 ready 纸条照常入队（防"全跳过"冒充修复）
async with async_session() as db:
    db.add(Project(id=VISIBLE_PID, name="Visible", slug="visible-bg-egress"))
    db.add(Note(id=VISIBLE_NOTE, content=VISIBLE_CONTENT, project_id=VISIBLE_PID,
                embedding=[1.0, 0.0], embedding_status="ready", is_active=True))
    await db.commit()
async with async_session() as db:
    visible_job = await scheduler.enqueue_scheduled_combo(db, ScheduleConfig(interval_value=24, interval_unit="hours"))
assert visible_job is not None and visible_job.payload["note_id"] == VISIBLE_NOTE, \
    f"可见纸条必须照常处理：{getattr(visible_job, 'payload', None)!r}"
print("scheduler: hidden skipped + log, mutation leaks, visible processed")
print(SENTINEL)
'''
    assert_ok(run_body(body))


# ---------------------------------------------------------------------------
# 出口 1b：auto_combo handler —— 隐藏源纸条零 LLM 调用 / 零派生行
# ---------------------------------------------------------------------------


def test_auto_combo_handler_skips_hidden_source():
    body = _COMMON + r'''
from sqlalchemy import func, select, true

from app.database import async_session
from app.engine import auto_combiner
from app.engine.derived_data import content_hash
from app.models.combo import Combo
from app.models.note import Note
from app.models.project import Project
from app.services import derived_jobs

VISIBLE_NOTE2 = "n-visible2-bg-egress"
CALLED = []


async def stub_combine(parents, **kwargs):
    CALLED.append([str(getattr(p, "id", "?")) for p in parents])
    n = len(CALLED)
    return {
        "content": f"融合产物{n}：把素材 A 与素材 B 合起来。PROBE-COMBO-{n}",
        "content_en": f"probe {n}",
        "value_score": 0.9,
        "source": "synergy",
        "category": "practical",
        "practicality_score": 0.9,
        "tags": ["probe"],
        "score_breakdown": {},
    }


auto_combiner.combine_with_llm = stub_combine


async def combo_count():
    async with async_session() as db:
        return int(await db.scalar(select(func.count()).select_from(Combo)) or 0)


async with async_session() as db:
    db.add(Project(id=HIDDEN_PID, name="Hidden", slug="hidden-bg-egress", sensitive=True))
    db.add(Project(id=VISIBLE_PID, name="Visible", slug="visible-bg-egress"))
    db.add(Note(id=HIDDEN_NOTE, content=HIDDEN_CONTENT, project_id=HIDDEN_PID,
                embedding=[1.0, 0.0], embedding_status="ready", is_active=True))
    db.add(Note(id=VISIBLE_NOTE, content=VISIBLE_CONTENT, project_id=VISIBLE_PID,
                embedding=[1.0, 0.0], embedding_status="ready", is_active=True))
    await db.commit()

# ① 隐藏源纸条：handler 二层直接跳过 ⇒ 桩 LLM 零调用、库内零 combo 行
tc = unittest.TestCase()
async with async_session() as db:
    with tc.assertLogs("tridea.derived_jobs", level="INFO") as cm:
        result = await derived_jobs.handle_auto_combo(
            Ctx("job-hidden-source"),
            {"note_id": HIDDEN_NOTE, "expected_hash": content_hash(HIDDEN_CONTENT)},
        )
assert result["status"] == "skipped" and result.get("reason") == "hidden_project", result
assert CALLED == [], f"隐藏源纸条产生了外部 chat LLM 调用：{CALLED}"
assert await combo_count() == 0, "隐藏源纸条产出了派生 combo 行"
assert skip_hits(cm.output, job="auto_combo", reason="hidden_project"), cm.output

# ② 变异自检：三层判据同时失效 ⇒ 隐藏正文必须发给桩 LLM 并落派生行
async def _never_hidden(*a, **k):
    return False


orig = (derived_jobs.hidden_project_ref, auto_combiner.hidden_project_ref,
        auto_combiner.visible_child_clause, auto_combiner.visible_combo_clause)
derived_jobs.hidden_project_ref = _never_hidden
auto_combiner.hidden_project_ref = _never_hidden
auto_combiner.visible_child_clause = lambda *a, **k: true()
auto_combiner.visible_combo_clause = lambda *a, **k: true()
async with async_session() as db:
    await derived_jobs.handle_auto_combo(
        Ctx("job-mutated"),
        {"note_id": HIDDEN_NOTE, "expected_hash": content_hash(HIDDEN_CONTENT)},
    )
(derived_jobs.hidden_project_ref, auto_combiner.hidden_project_ref,
 auto_combiner.visible_child_clause, auto_combiner.visible_combo_clause) = orig
mutated_ids = {pid for call in CALLED for pid in call}
assert HIDDEN_NOTE in mutated_ids, f"变异后隐藏纸条仍未进 LLM（判据不承重）：{CALLED}"
assert await combo_count() > 0, "变异后应落派生 combo 行"

# ③ 负向对照：可见源 + 可见候选照常融合，且调用里没有任何隐藏 id
CALLED.clear()
async with async_session() as db:
    db.add(Note(id=VISIBLE_NOTE2, content="VISIBLECONTENT2-bg-egress", project_id=VISIBLE_PID,
                embedding=[1.0, 0.0], embedding_status="ready", is_active=True))
    await db.commit()
async with async_session() as db:
    visible_result = await derived_jobs.handle_auto_combo(
        Ctx("job-visible"),
        {"note_id": VISIBLE_NOTE, "expected_hash": content_hash(VISIBLE_CONTENT)},
    )
assert visible_result["status"] == "ready" and visible_result["created"] > 0, visible_result
assert CALLED, "可见纸条必须照常走 LLM（防全跳过）"
visible_ids = {pid for call in CALLED for pid in call}
assert HIDDEN_NOTE not in visible_ids, f"可见路径仍把隐藏纸条发给 LLM：{CALLED}"
assert VISIBLE_NOTE2 in visible_ids, f"可见候选必须进入融合：{CALLED}"
print("auto_combo handler: hidden skip + log, mutation leaks, visible processed")
print(SENTINEL)
'''
    assert_ok(run_body(body))


# ---------------------------------------------------------------------------
# 出口 1c：auto_combine 取数阶段排除隐藏候选（服务层，直接调用方也覆盖）
# ---------------------------------------------------------------------------


def test_auto_combine_retrieval_excludes_hidden_candidate():
    body = _COMMON + r'''
from sqlalchemy import select, true

from app.database import async_session
from app.engine import auto_combiner
from app.models.note import Note
from app.models.project import Project

VISIBLE_NOTE2 = "n-visible2-bg-egress"
CALLED = []


async def stub_combine(parents, **kwargs):
    CALLED.append([str(getattr(p, "id", "?")) for p in parents])
    return {"content": f"probe {len(CALLED)}", "value_score": 0.9, "source": "synergy",
            "category": "practical", "practicality_score": 0.9, "tags": [],
            "score_breakdown": {}}


auto_combiner.combine_with_llm = stub_combine

# 可见源 + 只有隐藏候选（同一向量 ⇒ 相似度够高，修前必进候选）
async with async_session() as db:
    db.add(Project(id=HIDDEN_PID, name="Hidden", slug="hidden-bg-egress", sensitive=True))
    db.add(Project(id=VISIBLE_PID, name="Visible", slug="visible-bg-egress"))
    db.add(Note(id=HIDDEN_NOTE, content=HIDDEN_CONTENT, project_id=HIDDEN_PID,
                embedding=[1.0, 0.0], embedding_status="ready", is_active=True))
    db.add(Note(id=VISIBLE_NOTE, content=VISIBLE_CONTENT, project_id=VISIBLE_PID,
                embedding=[1.0, 0.0], embedding_status="ready", is_active=True))
    await db.commit()

# ① 修好的代码：隐藏候选取数阶段就被排除 ⇒ 无候选、零 LLM
async with async_session() as db:
    produced = await auto_combiner.auto_combine(VISIBLE_NOTE, db)
assert produced == [] and CALLED == [], \
    f"隐藏候选进了取数面：produced={produced!r} calls={CALLED}"

# ② 变异自检：取数过滤换成恒真 ⇒ 隐藏候选必须进 LLM
auto_combiner.visible_child_clause = lambda *a, **k: true()
async with async_session() as db:
    await auto_combiner.auto_combine(VISIBLE_NOTE, db)
hidden_ids = {pid for call in CALLED for pid in call}
assert HIDDEN_NOTE in hidden_ids, f"变异后隐藏候选仍未进 LLM（判据不承重）：{CALLED}"
auto_combiner.visible_child_clause = None
# 恢复入口：重新 import 一下真实判据（模块级名字必须还原，否则负向对照失真）
import app.sensitivity as _sensitivity
auto_combiner.visible_child_clause = _sensitivity.visible_child_clause

# ③ 负向对照：加一个可见候选 ⇒ 照常融合，且隐藏 id 不在调用里
CALLED.clear()
async with async_session() as db:
    db.add(Note(id=VISIBLE_NOTE2, content="VISIBLECONTENT2-bg-egress", project_id=VISIBLE_PID,
                embedding=[1.0, 0.0], embedding_status="ready", is_active=True))
    await db.commit()
async with async_session() as db:
    produced2 = await auto_combiner.auto_combine(VISIBLE_NOTE, db)
assert produced2, "可见候选必须照常产出（防全跳过）"
assert CALLED, "可见候选必须走 LLM"
assert HIDDEN_NOTE not in {pid for call in CALLED for pid in call}, CALLED
assert VISIBLE_NOTE2 in {pid for call in CALLED for pid in call}, CALLED
print("auto_combine retrieval: hidden candidate excluded + mutation leaks + visible ok")
print(SENTINEL)
'''
    assert_ok(run_body(body))


# ---------------------------------------------------------------------------
# 出口 1d：auto_combine 既有 combo 池排除隐藏组合（融合 / 升级两条 LLM 路）
# ---------------------------------------------------------------------------


def test_auto_combine_excludes_hidden_combo_from_fusion():
    body = _COMMON + r'''
from sqlalchemy import select, true

from app.database import async_session
from app.engine import auto_combiner
from app.models.combo import Combo
from app.models.note import Note
from app.models.project import Project

HIDDEN_PARENT_NOTE = "n-hidden-parent-bg-egress"
VISIBLE_NOTE_B = "n-visible-b-bg-egress"
VISIBLE_NOTE_C = "n-visible-c-bg-egress"
VISIBLE_COMBO = "combo-visible-bg-egress"
HIDDEN_COMBO = "combo-hidden-bg-egress"
COMBO_CONTENT = "同一份素材换个包装再产一次 COMBO-CONTENT-PROBE"
CALLED = []


async def stub_combine(parents, **kwargs):
    CALLED.append([str(getattr(p, "id", "?")) for p in parents])
    return {"content": f"融合产物 {len(CALLED)} PROBE-COMBO", "value_score": 0.9,
            "source": "synergy", "category": "practical", "practicality_score": 0.9,
            "tags": [], "score_breakdown": {}}


auto_combiner.combine_with_llm = stub_combine

async with async_session() as db:
    db.add(Project(id=HIDDEN_PID, name="Hidden", slug="hidden-bg-egress", sensitive=True))
    db.add(Project(id=VISIBLE_PID, name="Visible", slug="visible-bg-egress"))
    db.add(Note(id=VISIBLE_NOTE, content=VISIBLE_CONTENT, project_id=VISIBLE_PID,
                embedding=[1.0, 0.0], embedding_status="ready", is_active=True))
    db.add(Note(id=VISIBLE_NOTE_B, content="VISIBLE-B-bg-egress", project_id=VISIBLE_PID,
                embedding=[1.0, 0.0], embedding_status="ready", is_active=True))
    db.add(Note(id=VISIBLE_NOTE_C, content="VISIBLE-C-bg-egress", project_id=VISIBLE_PID,
                embedding=[0.0, 1.0], embedding_status="ready", is_active=True))
    db.add(Note(id=HIDDEN_PARENT_NOTE, content=HIDDEN_CONTENT, project_id=HIDDEN_PID,
                embedding=[0.6, 0.8], embedding_status="ready", is_active=True))
    db.add(Combo(id=VISIBLE_COMBO, content=COMBO_CONTENT, parent_ids=[VISIBLE_NOTE_C],
                 value_score=0.9, practicality_score=0.9, category="practical",
                 combo_level=1, is_active=True))
    db.add(Combo(id=HIDDEN_COMBO, content=COMBO_CONTENT,
                 parent_ids=[HIDDEN_PARENT_NOTE], value_score=0.9,
                 practicality_score=0.9, category="practical", combo_level=1,
                 is_active=True))
    await db.commit()

# ① 修好的代码：隐藏组合不在既有池 ⇒ 升级对（内容同质）凑不出来，隐藏 id 不进 LLM
async with async_session() as db:
    await auto_combiner.auto_combine(VISIBLE_NOTE, db)
called_ids = {pid for call in CALLED for pid in call}
assert CALLED, "可见素材必须照常触发 LLM（否则负向对照失效）"
assert HIDDEN_PARENT_NOTE not in called_ids and HIDDEN_COMBO not in called_ids, \
    f"隐藏组合/隐藏父纸条进了 LLM：{CALLED}"

# ② 变异自检：既有 combo 池过滤换成恒真 ⇒ combo×combo 升级必须把隐藏组合发给 LLM
CALLED.clear()
auto_combiner.visible_combo_clause = lambda *a, **k: true()
async with async_session() as db:
    await auto_combiner.auto_combine(VISIBLE_NOTE, db)
import app.sensitivity as _sensitivity
auto_combiner.visible_combo_clause = _sensitivity.visible_combo_clause
mutated_ids = {pid for call in CALLED for pid in call}
assert HIDDEN_COMBO in mutated_ids, \
    f"变异后隐藏组合仍未进 LLM（判据不承重）：{CALLED}"
print("auto_combine combo pool: hidden combo excluded + mutation leaks + visible fusion ok")
print(SENTINEL)
'''
    assert_ok(run_body(body))


# ---------------------------------------------------------------------------
# 出口 2：embedding 回填 / note_embedding —— 隐藏正文不发 embed 提供方
# ---------------------------------------------------------------------------


def test_embedding_backfill_and_note_embedding_skip_hidden():
    body = _COMMON + r'''
from sqlalchemy import func, select, true

from app.database import async_session
from app.engine.derived_data import content_hash
from app.models.job import Job
from app.models.note import Note
from app.models.project import Project
from app.services import derived_jobs

EMBED_CALLS = []


class _StubEmbed:
    async def embed(self, content, model=None):
        EMBED_CALLS.append(content)
        return [0.1, 0.2]


def _fake_create_llm(**kwargs):
    return _StubEmbed()


derived_jobs.create_llm = _fake_create_llm

BACKFILL_PAYLOAD = {"embed_base_url": "http://stub.invalid/v1", "embed_api_key": "stub-key",
                    "embed_model": "stub-embed", "limit": 20}

async with async_session() as db:
    db.add(Project(id=HIDDEN_PID, name="Hidden", slug="hidden-bg-egress", sensitive=True))
    db.add(Project(id=VISIBLE_PID, name="Visible", slug="visible-bg-egress"))
    db.add(Note(id=HIDDEN_NOTE, content=HIDDEN_CONTENT, project_id=HIDDEN_PID,
                embedding_status="missing", is_active=True))
    db.add(Note(id=VISIBLE_NOTE, content=VISIBLE_CONTENT, project_id=VISIBLE_PID,
                embedding_status="missing", is_active=True))
    await db.commit()

# ① 回填取数阶段排除隐藏纸条：只给可见纸条入队，隐藏纸条状态一字不动
tc = unittest.TestCase()
async with async_session() as db:
    with tc.assertLogs("tridea.derived_jobs", level="INFO") as cm:
        backfill = await derived_jobs.handle_embedding_backfill(Ctx(), dict(BACKFILL_PAYLOAD))
assert backfill["scanned"] == 1 and backfill["enqueued"] == 1, backfill
assert skip_hits(cm.output, job="embedding_backfill", reason="hidden_project", count="1"), \
    cm.output
async with async_session() as db:
    hidden = await db.get(Note, HIDDEN_NOTE)
    visible = await db.get(Note, VISIBLE_NOTE)
    assert hidden.embedding is None and hidden.embedding_status == "missing", \
        f"隐藏纸条被回填改动：{hidden.embedding_status}"
    assert visible.embedding_status == "pending", visible.embedding_status
    jobs = list((await db.execute(select(Job).where(Job.job_type == "note_embedding"))).scalars())
assert len(jobs) == 1 and jobs[0].payload["note_id"] == VISIBLE_NOTE, \
    f"派生 job 行不符合预期：{[j.payload.get('note_id') for j in jobs]}"

# ② 即使显式给隐藏纸条入队，note_embedding 也二次判、零 embed 调用
hidden_job_payload = {"note_id": HIDDEN_NOTE,
                      "expected_hash": content_hash(HIDDEN_CONTENT),
                      "embed_base_url": "http://stub.invalid/v1",
                      "embed_api_key": "stub-key", "embed_model": "stub-embed"}
async with async_session() as db:
    with tc.assertLogs("tridea.derived_jobs", level="INFO") as cm2:
        skipped = await derived_jobs.handle_note_embedding(Ctx(), dict(hidden_job_payload))
assert skipped["status"] == "skipped", skipped
assert all(c != HIDDEN_CONTENT for c in EMBED_CALLS), f"隐藏正文发给了 embed：{EMBED_CALLS}"
assert skip_hits(cm2.output, job="note_embedding", reason="hidden_project"), cm2.output
async with async_session() as db:
    hidden = await db.get(Note, HIDDEN_NOTE)
    assert hidden.embedding is None and hidden.embedding_status == "missing"

# ③ 变异自检：判据恒放行 ⇒ 隐藏正文必须发给桩 embed 并落派生列
async def _never_hidden(*a, **k):
    return False


orig = (derived_jobs.hidden_project_ref, derived_jobs.visible_child_clause,
        derived_jobs.hidden_project_ids)
derived_jobs.hidden_project_ref = _never_hidden
derived_jobs.visible_child_clause = lambda *a, **k: true()
derived_jobs.hidden_project_ids = lambda: select(Note.id).where(Note.id == "__none__")
EMBED_CALLS.clear()
async with async_session() as db:
    await derived_jobs.handle_embedding_backfill(Ctx(), dict(BACKFILL_PAYLOAD, limit=20))
async with async_session() as db:
    await derived_jobs.handle_note_embedding(Ctx(), dict(hidden_job_payload))
(derived_jobs.hidden_project_ref, derived_jobs.visible_child_clause,
 derived_jobs.hidden_project_ids) = orig
assert HIDDEN_CONTENT in EMBED_CALLS, f"变异后隐藏正文仍未外发（判据不承重）：{EMBED_CALLS}"
async with async_session() as db:
    hidden = await db.get(Note, HIDDEN_NOTE)
    assert hidden.embedding == [0.1, 0.2], "变异后应落隐藏纸条的 embedding 派生列"

# ④ 负向对照：可见纸条照常 embed 落库
EMBED_CALLS.clear()
async with async_session() as db:
    jobs = list((await db.execute(select(Job).where(Job.job_type == "note_embedding"))).scalars())
visible_payload = dict(hidden_job_payload, note_id=VISIBLE_NOTE,
                       expected_hash=content_hash(VISIBLE_CONTENT))
async with async_session() as db:
    done = await derived_jobs.handle_note_embedding(Ctx(), visible_payload)
assert done["status"] == "ready" and done["dim"] == 2, done
assert EMBED_CALLS == [VISIBLE_CONTENT], EMBED_CALLS
async with async_session() as db:
    visible = await db.get(Note, VISIBLE_NOTE)
    assert visible.embedding == [0.1, 0.2] and visible.embedding_status == "ready"
print("embedding: backfill/handler hidden skip + log, mutation leaks, visible ok")
print(SENTINEL)
'''
    assert_ok(run_body(body))


# ---------------------------------------------------------------------------
# 出口 3：图注 —— 隐藏前缀图片在读盘/视觉模型之前就被排除
# ---------------------------------------------------------------------------


def test_caption_skips_hidden_repo_prefix_before_vision():
    body = _COMMON + r'''
import hashlib
import pathlib
import tempfile
import time

from sqlalchemy import select

from app.database import async_session
from app.models.file_scan import FileEntry, FileLocation, FileNote
from app.models.project import Project
from app.services import file_caption

VISION_CALLS = []


class _Completions:
    async def create(self, **kwargs):
        VISION_CALLS.append(kwargs)
        class _Msg:
            content = "一张真实的测试图"
        class _Choice:
            message = _Msg()
        class _Resp:
            choices = [_Choice()]
        return _Resp()


class _Chat:
    completions = _Completions()


class _ChatClient:
    chat = _Chat()


class _StubVisionLog:
    chat_client = _ChatClient()
    chat_model = "stub-vision"


BASE = pathlib.Path(tempfile.mkdtemp(prefix="tridea-caption-egress-"))
HIDDEN_DIR = BASE / "hidden-repo"
VISIBLE_DIR = BASE / "visible-repo"
HIDDEN_DIR.mkdir()
VISIBLE_DIR.mkdir()
HIDDEN_IMG = HIDDEN_DIR / "hidden.png"
VISIBLE_IMG = VISIBLE_DIR / "visible.png"
HIDDEN_IMG.write_bytes(b"\x89PNG\r\n\x1a\n" + b"H" * 40)
VISIBLE_IMG.write_bytes(b"\x89PNG\r\n\x1a\n" + b"V" * 40)


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


async with async_session() as db:
    db.add(Project(id=HIDDEN_PID, name="Hidden", slug="hidden-bg-egress",
                   sensitive=True, repo_path=str(HIDDEN_DIR)))
    db.add(Project(id=VISIBLE_PID, name="Visible", slug="visible-bg-egress",
                   repo_path=str(VISIBLE_DIR)))
    db.add(FileEntry(id="fe-hidden-egress", sha256=_sha(HIDDEN_IMG), size=len(HIDDEN_IMG.read_bytes()),
                     ext=".png", category="图片", content_text=None, is_text=False,
                     content_bytes=len(HIDDEN_IMG.read_bytes())))
    db.add(FileEntry(id="fe-visible-egress", sha256=_sha(VISIBLE_IMG), size=len(VISIBLE_IMG.read_bytes()),
                     ext=".png", category="图片", content_text=None, is_text=False,
                     content_bytes=len(VISIBLE_IMG.read_bytes())))
    db.add(FileLocation(id="fl-hidden-egress", file_entry_id="fe-hidden-egress",
                        host_path=str(HIDDEN_IMG), rel_path=HIDDEN_IMG.name,
                        size=len(HIDDEN_IMG.read_bytes()), mtime=time.time(),
                        status="indexed", origin_kind="user_file"))
    db.add(FileLocation(id="fl-visible-egress", file_entry_id="fe-visible-egress",
                        host_path=str(VISIBLE_IMG), rel_path=VISIBLE_IMG.name,
                        size=len(VISIBLE_IMG.read_bytes()), mtime=time.time(),
                        status="indexed", origin_kind="user_file"))
    await db.commit()

# ① 修好的代码：隐藏前缀图片在**候选取数**阶段被排除 ⇒ 零读盘/零视觉调用/零 FileNote
async with async_session() as session:
    stats = await file_caption.caption_pass(session, _StubVisionLog(), host_prefix="")
assert stats.llm_calls == 1, f"只应给可见图片调一次视觉模型：{stats}"
# 返回契约不新增字段（既有九字段被 test_caption_lock_window 钉住）⇒ 跳过数看日志
assert len(VISION_CALLS) == 1, VISION_CALLS
async with async_session() as db:
    hidden_notes = list((await db.execute(
        select(FileNote).where(FileNote.file_location_id == "fl-hidden-egress"))).scalars())
    visible_notes = list((await db.execute(
        select(FileNote).where(FileNote.file_location_id == "fl-visible-egress"))).scalars())
assert hidden_notes == [], "隐藏前缀图片被写入了图注派生行"
assert len(visible_notes) == 1 and visible_notes[0].caption, "可见图片必须照常生成图注"

# ② 结构化跳过日志（数量 + 原因）
tc = unittest.TestCase()
async with async_session() as session:
    with tc.assertLogs("tridea.file_caption", level="INFO") as cm:
        await file_caption.caption_pass(session, _StubVisionLog(), host_prefix="")
assert skip_hits(cm.output, job="file_caption", reason="hidden_repo_prefix", count="1"), cm.output

# ③ 变异自检：前缀判据恒放行 ⇒ 隐藏图片必须被读盘并送视觉模型（判据承重）
async def _no_prefixes(db):
    return []


orig = (file_caption.hidden_repo_path_prefixes, file_caption.file_path_hidden)
file_caption.hidden_repo_path_prefixes = _no_prefixes
file_caption.file_path_hidden = lambda path, prefixes: False
VISION_CALLS.clear()
async with async_session() as session:
    mutated = await file_caption.caption_pass(session, _StubVisionLog(), host_prefix="")
(file_caption.hidden_repo_path_prefixes, file_caption.file_path_hidden) = orig
assert mutated.llm_calls == 1, mutated  # 可见图已有图注被跳过；隐藏图这一轮被送模型
assert len(VISION_CALLS) == 1, ("变异后隐藏图片仍未送视觉模型（判据不承重）：" + repr(VISION_CALLS))
async with async_session() as db:
    hidden_notes = list((await db.execute(
        select(FileNote).where(FileNote.file_location_id == "fl-hidden-egress"))).scalars())
assert len(hidden_notes) == 1, "变异后应给隐藏前缀图片写入图注派生行"
print("file_caption: hidden prefix excluded at retrieval + log, mutation leaks, visible ok")
print(SENTINEL)
'''
    assert_ok(run_body(body))


# ---------------------------------------------------------------------------
# 出口 4：spec job TOCTOU —— 入队后被标敏感，也不得把项目档案/旧方案喂 LLM
# ---------------------------------------------------------------------------


def test_spec_jobs_skip_hidden_project_and_previous_spec():
    body = _COMMON + r'''
import json

from sqlalchemy import func, select

from app.database import async_session
from app.models.app_spec import AppSpec
from app.models.combo import Combo
from app.models.project import Project
from app.schemas.app_spec import RecommendRequest, RegenerateRequest
from app.services import spec_generation as sg
from app.services import spec_jobs as sj

HIDDEN_PROJECT_DIRECTION = "HIDDENPROJDIRECTION-bg-egress"
HIDDEN_SPEC = "spec-hidden-bg-egress"
HIDDEN_SPEC_MD = "SENSHIDDENSPECMARKDOWN-bg-egress"
VISIBLE_SPEC = "spec-visible-bg-egress"
GEN_CALLS = []


async def stub_generator(combos, db, **kwargs):
    GEN_CALLS.append({
        "prompt": kwargs.get("user_prompt") or "",
        "previous": kwargs.get("previous_spec"),
        "combo_ids": [str(c.id) for c in combos],
    })
    return {
        "name": "stub spec",
        "spec_markdown": "# stub spec\n\n" + (kwargs.get("user_prompt") or "")[:20],
        "feasibility_score": 0.85,
        "summary": "stub",
        "attempt_count": 1,
    }


class _DummyLLM:
    pass


def _llm_factory(**kwargs):
    return _DummyLLM()


async def _wrap_generate(db, data, **kwargs):
    kwargs.pop("progress_callback", None)
    kwargs.pop("cancel_callback", None)
    return await sg.generate_spec(db, data, generator=stub_generator,
                                  llm_factory=_llm_factory, **kwargs)


async def _wrap_regenerate(db, spec_id, data, **kwargs):
    kwargs.pop("progress_callback", None)
    kwargs.pop("cancel_callback", None)
    return await sg.regenerate_spec(db, spec_id, data, generator=stub_generator,
                                    llm_factory=_llm_factory, **kwargs)


sj.generate_spec = _wrap_generate
sj.regenerate_spec = _wrap_regenerate

async with async_session() as db:
    db.add(Project(id=HIDDEN_PID, name="Hidden", slug="hidden-bg-egress", sensitive=True,
                   direction=HIDDEN_PROJECT_DIRECTION, pain_points="HIDDENPAIN-bg-egress",
                   tech_stack=[]))
    db.add(Project(id=VISIBLE_PID, name="Visible", slug="visible-bg-egress",
                   direction="VISIBLEDIRECTION-bg-egress", tech_stack=[]))
    db.add(Combo(id="combo-spec-egress", content="一个普通的自动化构想", value_score=0.9,
                 practicality_score=0.9, category="practical", is_active=True))
    db.add(AppSpec(id=HIDDEN_SPEC, name="hidden spec", spec_markdown=HIDDEN_SPEC_MD,
                   project_id=HIDDEN_PID, thread_id="th-hidden-egress", status="draft"))
    db.add(AppSpec(id=VISIBLE_SPEC, name="visible spec", spec_markdown="# visible spec",
                   project_id=VISIBLE_PID, thread_id="th-visible-egress", status="draft"))
    await db.commit()


async def app_spec_count():
    async with async_session() as db:
        return int(await db.scalar(select(func.count()).select_from(AppSpec)) or 0)


BASELINE_SPECS = 2

# ① spec_generate：目标项目已敏感 ⇒ handler 直接 skip（零 LLM、零新方案、有日志）
tc = unittest.TestCase()
async with async_session() as db:
    payload = RecommendRequest(project_id=HIDDEN_PID, prompt="普通需求").model_dump(mode="json")
    with tc.assertLogs("tridea.spec_jobs", level="INFO") as cm:
        gen_result = await sj.handle_spec_generate(Ctx("job-spec-gen-hidden"), payload)
assert gen_result["status"] == "skipped" and gen_result["reason"] == "hidden_project", gen_result
assert GEN_CALLS == [], f"隐藏项目档案进了 LLM：{GEN_CALLS}"
assert await app_spec_count() == BASELINE_SPECS, "隐藏项目产出了新方案行"
assert skip_hits(cm.output, job="spec_generate", reason="hidden_project"), cm.output

# ② spec_regenerate：隐藏项目的旧方案正文不得作为 previous_spec 进 LLM
async with async_session() as db:
    with tc.assertLogs("tridea.spec_jobs", level="INFO") as cm2:
        regen_result = await sj.handle_spec_regenerate(
            Ctx("job-spec-regen-hidden"), {"spec_id": HIDDEN_SPEC})
assert regen_result["status"] == "skipped" and regen_result["reason"] == "hidden_project", \
    regen_result
assert GEN_CALLS == [], f"隐藏旧方案进了 LLM：{GEN_CALLS}"
assert await app_spec_count() == BASELINE_SPECS
assert skip_hits(cm2.output, job="spec_regenerate", reason="hidden_project"), cm2.output

# ③ 服务层第二层（TOCTOU）：直接调用也必须拒绝（handler 之外的调用方）
async with async_session() as db:
    try:
        await sg.generate_spec(db, RecommendRequest(project_id=HIDDEN_PID),
                               generator=stub_generator, llm_factory=_llm_factory)
        raise AssertionError("generate_spec 未拒绝隐藏项目（服务层闸缺失）")
    except sg.SensitiveResourceError:
        pass
async with async_session() as db:
    try:
        await sg.regenerate_spec(db, HIDDEN_SPEC, RegenerateRequest(),
                                 generator=stub_generator, llm_factory=_llm_factory)
        raise AssertionError("regenerate_spec 未拒绝隐藏方案（服务层闸缺失）")
    except sg.SensitiveResourceError:
        pass
assert GEN_CALLS == [], f"服务层闸之前已发生 LLM 调用：{GEN_CALLS}"

# ④ 变异自检：两层判据都恒放行 ⇒ 隐藏项目档案/旧方案必须进 LLM 并落新方案
async def _never_hidden(*a, **k):
    return False


orig = (sj.hidden_project_ref, sg.hidden_project_ref)
sj.hidden_project_ref = _never_hidden
sg.hidden_project_ref = _never_hidden
async with async_session() as db:
    await sj.handle_spec_generate(Ctx("job-spec-gen-mutated"),
                                  RecommendRequest(project_id=HIDDEN_PID,
                                                   prompt="普通需求").model_dump(mode="json"))
(sj.hidden_project_ref, sg.hidden_project_ref) = orig
assert GEN_CALLS, "变异后隐藏项目仍未进 LLM（判据不承重）"
all_prompts = json.dumps(GEN_CALLS, ensure_ascii=False)
assert HIDDEN_PROJECT_DIRECTION in all_prompts, \
    f"变异后隐藏项目档案未出现在 prompt：{all_prompts[:400]}"
assert await app_spec_count() == BASELINE_SPECS + 1, "变异后应落一份隐藏项目的新方案"

# ⑤ 负向对照：可见项目的旧方案重生成照常走 LLM 并落新方案
GEN_CALLS.clear()
before = await app_spec_count()
async with async_session() as db:
    visible_result = await sj.handle_spec_regenerate(
        Ctx("job-spec-regen-visible"), {"spec_id": VISIBLE_SPEC})
assert visible_result.get("result_id"), visible_result
assert visible_result["result_type"] == "app_spec", visible_result
assert GEN_CALLS, "可见方案必须照常重生成"
assert await app_spec_count() == before + 1, "可见方案必须落新版本"
print("spec jobs: hidden project/spec skip + log, service guard, mutation leaks, visible ok")
print(SENTINEL)
'''
    assert_ok(run_body(body))


# ---------------------------------------------------------------------------
# R1/R2：间接写 —— done / dismiss 的消费结算不得改写隐藏纸条
# ---------------------------------------------------------------------------


def test_indirect_settlement_does_not_write_hidden_notes():
    body = _COMMON + r'''
import httpx
from sqlalchemy import select

from app.database import async_session
from app.main import app
from app.models.insight import Insight
from app.models.note import Note
from app.models.project import Project
from app.models.task import Task

HIDDEN_NOTE_1 = "n-hidden-1-bg-egress"
HIDDEN_NOTE_2 = "n-hidden-2-bg-egress"
HIDDEN_NOTE_3 = "n-hidden-3-bg-egress"
HIDDEN_INSIGHT_1 = "i-hidden-1-bg-egress"
HIDDEN_INSIGHT_2 = "i-hidden-2-bg-egress"
VISIBLE_NOTE_1 = "n-visible-1-bg-egress"
VISIBLE_NOTE_2 = "n-visible-2-bg-egress"
VISIBLE_INSIGHT = "i-visible-bg-egress"
VISIBLE_INSIGHT_2 = "i-visible-2-bg-egress"

async with async_session() as db:
    db.add(Project(id=HIDDEN_PID, name="Hidden", slug="hidden-bg-egress", sensitive=True))
    db.add(Project(id=VISIBLE_PID, name="Visible", slug="visible-bg-egress"))
    db.add_all([
        Note(id=HIDDEN_NOTE_1, content=HIDDEN_CONTENT, project_id=HIDDEN_PID, is_active=True),
        Note(id=HIDDEN_NOTE_2, content=HIDDEN_CONTENT + "2", project_id=HIDDEN_PID, is_active=True),
        Note(id=HIDDEN_NOTE_3, content=HIDDEN_CONTENT + "3", project_id=HIDDEN_PID, is_active=True),
        Note(id=VISIBLE_NOTE_1, content="VISIBLE1-bg-egress", project_id=VISIBLE_PID, is_active=True),
        Note(id=VISIBLE_NOTE_2, content="VISIBLE2-bg-egress", project_id=VISIBLE_PID, is_active=True),
        Insight(id=HIDDEN_INSIGHT_1, title="hidden insight 1", rationale="r",
                target_project_id=HIDDEN_PID, related_project_ids=[HIDDEN_PID],
                state="adopted", writer="human", evidence=[HIDDEN_NOTE_1]),
        Insight(id=HIDDEN_INSIGHT_2, title="hidden insight 2", rationale="r",
                target_project_id=HIDDEN_PID, related_project_ids=[HIDDEN_PID],
                state="adopted", writer="human", evidence=[HIDDEN_NOTE_2]),
        Insight(id=VISIBLE_INSIGHT, title="visible insight", rationale="r",
                target_project_id=VISIBLE_PID, related_project_ids=[VISIBLE_PID],
                state="new", writer="human", evidence=[HIDDEN_NOTE_1, VISIBLE_NOTE_1]),
        Insight(id=VISIBLE_INSIGHT_2, title="visible insight 2", rationale="r",
                target_project_id=VISIBLE_PID, related_project_ids=[VISIBLE_PID],
                state="new", writer="human", evidence=[HIDDEN_NOTE_3]),
        Task(id="t-visible-1-bg-egress", title="visible task 1", detail="d",
             project_id=VISIBLE_PID, status="inbox", priority=2, source="manual"),
        Task(id="t-visible-2-bg-egress", title="visible task 2", detail="d",
             project_id=VISIBLE_PID, status="inbox", priority=2,
             source="insight:" + HIDDEN_INSIGHT_1),
        Task(id="t-visible-3-bg-egress", title="visible task 3", detail="d",
             project_id=VISIBLE_PID, status="inbox", priority=2,
             source="note:" + VISIBLE_NOTE_2),
    ])
    await db.commit()


async def consumed(note_id):
    async with async_session() as db:
        note = await db.get(Note, note_id)
        return note.consumed_at


async def task_status(task_id):
    async with async_session() as db:
        task = await db.get(Task, task_id)
        return task.status


transport = httpx.ASGITransport(app=app)
tc = unittest.TestCase()
async with httpx.AsyncClient(transport=transport, base_url="http://tridea.test",
                             trust_env=False) as client:
    # ① R1：可见卡 source=insight:<hidden> —— done 必须成功，但隐藏纸条不得被结算
    with tc.assertLogs("tridea.tasks_ext", level="INFO") as cm:
        r = await client.post("/api/tasks/t-visible-2-bg-egress/done", json={"note": "done"})
    assert r.status_code == 200, (r.status_code, r.text[:300])
    assert await consumed(HIDDEN_NOTE_1) is None, "可见卡的 done 结算改写了隐藏纸条"
    assert skip_hits(cm.output, path="task_done_settlement", reason="hidden_note", count="1"), \
        cm.output
    assert await task_status("t-visible-2-bg-egress") == "done"

    # ② 负向对照：可见纸条经 `source=note:<id>` 的 done 照常结算
    r2 = await client.post("/api/tasks/t-visible-3-bg-egress/done", json={"note": "done"})
    assert r2.status_code == 200, (r2.status_code, r2.text[:300])
    assert await consumed(VISIBLE_NOTE_2) is not None, "可见纸条必须照常结算（防全跳过）"

    # ③ R2：可见建议 evidence 含隐藏纸条裸 id —— dismiss 成功，但隐藏纸条不结算
    with tc.assertLogs("tridea.insights", level="INFO") as cm2:
        r3 = await client.post("/api/insights/{}/dismiss".format(VISIBLE_INSIGHT),
                               json={"by": "agent:fixture", "note": "忽略"})
    assert r3.status_code == 200, (r3.status_code, r3.text[:300])
    assert await consumed(HIDDEN_NOTE_1) is None, "可见建议的 dismiss 结算改写了隐藏纸条"
    assert await consumed(VISIBLE_NOTE_1) is not None, "可见纸条必须照常结算"
    assert skip_hits(cm2.output, path="insight_dismiss_settlement", reason="hidden_note",
                     count="1"), cm2.output

    # ④ 变异自检 R1：把结算过滤换成直通 ⇒ 隐藏纸条必须被结算（判据承重）
    async def _pass_through(db, note_ids, **kwargs):
        return list(dict.fromkeys(str(n) for n in (note_ids or ()))), 0


    from app.api import tasks_ext as tasks_ext_mod
    orig_r1 = tasks_ext_mod.visible_note_ids
    tasks_ext_mod.visible_note_ids = _pass_through
    r4 = await client.post("/api/tasks/t-visible-1-bg-egress/done", json={"note": "done"})
    tasks_ext_mod.visible_note_ids = orig_r1
    assert r4.status_code == 200, (r4.status_code, r4.text[:300])
    # t-visible-1 不引用隐藏纸条；用一张新建的、source=insight:<hidden2> 的可见卡验证
    async with async_session() as db:
        db.add(Task(id="t-mut-r1-bg-egress", title="mut r1", detail="d",
                    project_id=VISIBLE_PID, status="inbox", priority=2,
                    source="insight:" + HIDDEN_INSIGHT_2))
        await db.commit()
    tasks_ext_mod.visible_note_ids = _pass_through
    r5 = await client.post("/api/tasks/t-mut-r1-bg-egress/done", json={"note": "done"})
    tasks_ext_mod.visible_note_ids = orig_r1
    assert r5.status_code == 200, (r5.status_code, r5.text[:300])
    assert await consumed(HIDDEN_NOTE_2) is not None, \
        "变异后隐藏纸条仍未结算（R1 判据不承重）"

    # ⑤ 变异自检 R2：dismiss 结算过滤直通 ⇒ 隐藏纸条必须被结算
    from app.api import insights as insights_mod
    orig_r2 = insights_mod.visible_note_ids
    insights_mod.visible_note_ids = _pass_through
    r6 = await client.post("/api/insights/{}/dismiss".format(VISIBLE_INSIGHT_2),
                           json={"by": "agent:fixture", "note": "忽略"})
    insights_mod.visible_note_ids = orig_r2
    assert r6.status_code == 200, (r6.status_code, r6.text[:300])
    assert await consumed(HIDDEN_NOTE_3) is not None, \
        "变异后隐藏纸条仍未结算（R2 判据不承重）"

print("indirect settlement: R1/R2 hidden notes untouched + logs, mutation writes, visible settled")
print(SENTINEL)
'''
    assert_ok(run_body(body))


def test_indirect_settlement_drop_does_not_write_hidden_notes():
    """卡 13733fc7：PATCH 转 dropped 的结算点与 done 对称回溯 insight 来源链后，
    间接写同样要过 `visible_note_ids()`（R1 同款）——可见卡 `source=insight:<hidden>`
    的 drop 成功，但隐藏纸条不得被结算；可见链照常结算；过滤换成直通 ⇒ 隐藏纸条被写（承重）。
    """
    body = _COMMON + r'''
import httpx

from app.database import async_session
from app.main import app
from app.models.insight import Insight
from app.models.note import Note
from app.models.project import Project
from app.models.task import Task

HIDDEN_NOTE_1 = "n-hidden-drop-1"
HIDDEN_NOTE_2 = "n-hidden-drop-2"
HIDDEN_INSIGHT_1 = "i-hidden-drop-1"
HIDDEN_INSIGHT_2 = "i-hidden-drop-2"
VISIBLE_NOTE_1 = "n-visible-drop-1"
VISIBLE_INSIGHT_1 = "i-visible-drop-1"

async with async_session() as db:
    db.add(Project(id=HIDDEN_PID, name="Hidden", slug="hidden-drop-egress", sensitive=True))
    db.add(Project(id=VISIBLE_PID, name="Visible", slug="visible-drop-egress"))
    db.add_all([
        Note(id=HIDDEN_NOTE_1, content=HIDDEN_CONTENT, project_id=HIDDEN_PID, is_active=True),
        Note(id=HIDDEN_NOTE_2, content=HIDDEN_CONTENT + "2", project_id=HIDDEN_PID, is_active=True),
        Note(id=VISIBLE_NOTE_1, content="VISIBLE1-drop-egress", project_id=VISIBLE_PID, is_active=True),
        Insight(id=HIDDEN_INSIGHT_1, title="hidden insight 1", rationale="r",
                target_project_id=HIDDEN_PID, related_project_ids=[HIDDEN_PID],
                state="adopted", writer="human", evidence=[HIDDEN_NOTE_1]),
        Insight(id=HIDDEN_INSIGHT_2, title="hidden insight 2", rationale="r",
                target_project_id=HIDDEN_PID, related_project_ids=[HIDDEN_PID],
                state="adopted", writer="human", evidence=[HIDDEN_NOTE_2]),
        Insight(id=VISIBLE_INSIGHT_1, title="visible insight 1", rationale="r",
                target_project_id=VISIBLE_PID, related_project_ids=[VISIBLE_PID],
                state="adopted", writer="human", evidence=[VISIBLE_NOTE_1]),
        Task(id="t-drop-hidden-1", title="visible task on hidden chain", detail="d",
             project_id=VISIBLE_PID, status="inbox", priority=2,
             source="insight:" + HIDDEN_INSIGHT_1),
        Task(id="t-drop-visible-1", title="visible task on visible chain", detail="d",
             project_id=VISIBLE_PID, status="inbox", priority=2,
             source="insight:" + VISIBLE_INSIGHT_1),
        Task(id="t-drop-mut-1", title="mutation probe", detail="d",
             project_id=VISIBLE_PID, status="inbox", priority=2,
             source="insight:" + HIDDEN_INSIGHT_2),
    ])
    await db.commit()


async def consumed(note_id):
    async with async_session() as db:
        note = await db.get(Note, note_id)
        return note.consumed_at


async def drop(client, task_id):
    r = await client.patch("/api/tasks/" + task_id,
                           json={"status": "dropped", "by": "agent:fixture"})
    assert r.status_code == 200, (task_id, r.status_code, r.text[:300])
    assert r.json()["status"] == "dropped", r.json()


transport = httpx.ASGITransport(app=app)
tc = unittest.TestCase()
async with httpx.AsyncClient(transport=transport, base_url="http://tridea.test",
                             trust_env=False) as client:
    # ① 可见卡 source=insight:<hidden> —— drop 成功，隐藏纸条不得被结算，结构化跳过日志在场
    with tc.assertLogs("tridea.tasks", level="INFO") as cm:
        await drop(client, "t-drop-hidden-1")
    assert await consumed(HIDDEN_NOTE_1) is None, "可见卡的 drop 结算改写了隐藏纸条"
    assert skip_hits(cm.output, path="task_drop_settlement", reason="hidden_note", count="1"), \
        cm.output

    # ② 负向对照：可见链（source=insight:<visible>）的 drop 照常回溯结算（防全跳过）
    await drop(client, "t-drop-visible-1")
    assert await consumed(VISIBLE_NOTE_1) is not None, "可见链 drop 必须照常结算"

    # ③ 变异自检：drop 结算的过滤换成直通 ⇒ 隐藏纸条必须被结算（判据承重）
    async def _pass_through(db, note_ids, **kwargs):
        return list(dict.fromkeys(str(n) for n in (note_ids or ()))), 0

    from app.api import tasks as tasks_mod
    orig = tasks_mod.visible_note_ids
    tasks_mod.visible_note_ids = _pass_through
    try:
        await drop(client, "t-drop-mut-1")
    finally:
        tasks_mod.visible_note_ids = orig
    assert await consumed(HIDDEN_NOTE_2) is not None, "变异后隐藏纸条仍未结算（drop 过滤不承重）"

print("indirect drop settlement: hidden untouched + log, visible settled, mutation writes")
print(SENTINEL)
'''
    assert_ok(run_body(body))