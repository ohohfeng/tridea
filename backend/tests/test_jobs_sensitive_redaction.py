"""P1（task-20）：jobs 自由文本 / 无归属聚合不得对普通身份暴露。

总卡 6aba6e95 的 jobs 部分（阶段 3 复核 R2 / 阶段 2 复核 B1）。两条泄漏面：

1. `JobResponse.error_message` 是异常原文截断（`services/jobs.py` 的 `_finish_job` /
   `_retry_or_fail`），不在 `visible_job_clause()` 的约束里；
2. `req_derivation_sync` 等 **payload 为空、result 里没有归属键** 的作业（生产 270 行）
   `result` 是跨项目合计（applied/groups/members/…）⇒ 普通身份能读到含敏感项目数量的
   聚合值（数量泄漏，不是内容泄漏）。

修法（卡面已定）：**无可判定归属 ⇒ 普通身份隐藏 `result` 与 `error_message`**，列表 /
详情 / 取消 / 重试**同一装配口径**（`JobResponse.from_job` 唯一入口）；有可判定归属的
作业沿用既有可见性（归属隐藏整行不可见、可见正常）；特权身份全量。判据只用
`app/sensitivity.py` 里与 `visible_job_clause()` **共用**的常量归属键，不做关键词解析。

## 用例（卡面 4 条 + 变异自检）

1. `test_ordinary_list_redacts_unattributed_content`：列表里无归属作业 result=标记、
   error_message=None，响应体不含聚合计数/敏感项目 id；有归属可见作业照常。
2. `test_ordinary_detail_matches_list_and_hidden_stays_404`：详情与列表**同口径**；
   归属隐藏的作业仍是 404 且与"不存在"逐字相同。
3. `test_privileged_sees_full_unattributed_content`：同一批数据带特权令牌 ⇒ 聚合值、
   异常原文、嵌套敏感项目 id 全部可见（证明不是"整表隐藏"）。
4. `test_ordinary_attributed_visible_job_keeps_error_message`：有归属且可见的失败作业，
   普通身份的 error_message 照常可见（证明不是"一律清空"）。
5. `test_mutation_without_redaction_leaks`（变异自检）：把归属判据替换成恒 True（= 效果上
   删掉 redaction）⇒ 聚合计数与异常原文**必须出现**（证明第 1/2 条断言能失败）。

## harness 纪律（与 `test_sensitivity_endpoints.py` 同款）

进程内 `ASGITransport` + 独立 sqlite + `dependency_overrides[get_db]`：不启动 lifespan、
不起后台任务、不连真实库 / 不碰 8010；令牌按用例 `monkeypatch.setenv`（`sensitivity.py`
每次调用重读 env，同进程切换身份是真实支持语义）。
"""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest

pytestmark = pytest.mark.anyio

TOKEN_ENV = "TRIDEA_SENSITIVE_TOKEN"
TOKEN_HEADER = "X-Tridea-Sensitive-Token"
TOKEN = "jobs-redaction-fixture-token"

S_PID = "p-jobs-sens-6a4c"
S_NAME = "JOBSSENSPROJ-6a4c"
S_SLUG = "jobs-sens-slug-6a4c"
S_UPSTREAM_VERSION = "SENSVERSION-918278"
S_STORE = "SENSSTORE-918280"

N_PID = "p-jobs-norm-6a4c"
N_NAME = "JOBSNORMPROJ-6a4c"
N_SLUG = "jobs-norm-slug-6a4c"
N_NOTE = "n-jobs-norm-6a4c"

#: 无归属作业 result 里的跨项目聚合（含敏感项目参与后的数字）。
S_APPLIED = 918273
S_GROUPS = 918274
S_MEMBERS = 918275
#: 无归属失败作业的异常原文（含哨兵，普通身份一个字符都不该看到）。
S_ERR_UNATTR = "JOBERR-918276"
#: 有归属、可见的失败作业的异常原文（普通身份照常可见）。
S_ERR_ATTR = "EMBED-NORMAL-ERR-918279"

J_UNATTR_SUCC = "job-reqderiv-succ-6a4c"
J_UNATTR_FAIL = "job-filescan-fail-6a4c"
J_ATTR_NORMAL = "job-upstream-norm-6a4c"
J_ATTR_NORMAL_FAIL = "job-embed-norm-fail-6a4c"
J_ATTR_HIDDEN = "job-upstream-sens-6a4c"

#: 普通身份响应体里**一个都不许出现**的令牌（聚合计数 / 敏感 id / 自由文本 / 异常原文）。
SENSITIVE_TOKENS = (
    str(S_APPLIED), str(S_GROUPS), str(S_MEMBERS),
    S_PID, S_UPSTREAM_VERSION, S_STORE, S_ERR_UNATTR,
)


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

    for name in (
        TOKEN_ENV, "TRIDEA_TOKEN", "TRIDEA_ACTOR_BINDING_MODE",
        "TRIDEA_ACTOR_ALLOWLIST", "TRIDEA_TOKEN_ACTOR", "TRIDEA_REQUIRE_READ_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config.settings, "TRIDEA_TOKEN", None)
    # 写鉴权/身份绑定缓存按 env 惰性解析；清掉防跨用例串味（同 test_sensitivity_endpoints）。
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'jobs_redaction.sqlite').as_posix()}"
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def isolated_db():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, isolated_db)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://tridea.test",
        trust_env=False,
    ) as client:
        yield client, sessions
    await engine.dispose()


def privileged_headers(monkeypatch) -> dict[str, str]:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    return {TOKEN_HEADER: TOKEN}


async def seed(sessions) -> dict[str, str]:
    """合成敏感项目 + 普通项目 + 5 个作业（3 种形态各覆盖）。"""
    from app.models.job import Job
    from app.models.note import Note
    from app.models.project import Project

    t0 = datetime(2026, 11, 20, 12, 0, 0)
    async with sessions() as db:
        db.add_all([
            Project(id=S_PID, name=S_NAME, slug=S_SLUG,
                    repo_path="E:/secret-repo-6a4c", sensitive=True,
                    status="active", completion=0.0, tech_stack=[], tags=[]),
            Project(id=N_PID, name=N_NAME, slug=N_SLUG,
                    repo_path="E:/normal-repo-6a4c",
                    status="active", completion=0.0, tech_stack=[], tags=[]),
            Note(id=N_NOTE, content="normal note", project_id=N_PID, kind="note"),
        ])
        db.add_all([
            # ① 无归属成功作业：payload 为空，result 是跨项目合计（含敏感项目贡献）。
            Job(id=J_UNATTR_SUCC, job_type="req_derivation_sync", status="succeeded",
                stage="completed", progress=1.0, payload={},
                result={
                    "mode": "apply",
                    "store": S_STORE,
                    "applied": S_APPLIED,
                    "groups": S_GROUPS,
                    "members": S_MEMBERS,
                    "projects": [
                        {"project_id": S_PID, "groups": S_GROUPS, "members": S_MEMBERS},
                    ],
                },
                error_code=None, error_message=None,
                attempt=1, max_attempts=2, created_at=t0, updated_at=t0),
            # ② 无归属失败作业：payload 为空、result 无归属键；error_message 是异常原文。
            Job(id=J_UNATTR_FAIL, job_type="file_scan", status="failed",
                stage="failed", progress=0.0, payload={},
                result={"status": "deferred", "run_id": "scan-run-9182"},
                error_code="OperationalError",
                error_message=f"OSError: database is locked while scanning "
                              f"{S_STORE} ({S_ERR_UNATTR})",
                attempt=2, max_attempts=2, created_at=t0, updated_at=t0),
            # ③ 有归属（payload.project_id）且可见：普通身份照常看到 result。
            Job(id=J_ATTR_NORMAL, job_type="upstream_check", status="succeeded",
                stage="completed", progress=1.0,
                payload={"project_id": N_PID},
                result={"project_id": N_PID, "latest_version": "normal-v1",
                        "has_update": False},
                attempt=1, max_attempts=2, created_at=t0, updated_at=t0),
            # ④ 有归属且可见的失败作业：error_message 必须**不能**被误清空。
            Job(id=J_ATTR_NORMAL_FAIL, job_type="note_embedding", status="failed",
                stage="failed", progress=0.0,
                payload={"note_id": N_NOTE},
                result={},
                error_code="RuntimeError", error_message=S_ERR_ATTR,
                attempt=2, max_attempts=2, created_at=t0, updated_at=t0),
            # ⑤ 有归属但**归属隐藏**（真实存量里 upstream_check 的 payload 为空、
            #    归属只在 result.project_id）⇒ 普通身份整行不可见，不是"只隐藏字段"。
            Job(id=J_ATTR_HIDDEN, job_type="upstream_check", status="succeeded",
                stage="completed", progress=1.0, payload={},
                result={"project_id": S_PID, "latest_version": S_UPSTREAM_VERSION,
                        "has_update": True},
                attempt=1, max_attempts=2, created_at=t0, updated_at=t0),
        ])
        await db.commit()
    return {}


def _by_id(body: dict) -> dict[str, dict]:
    return {item["id"]: item for item in body["items"]}


# ---------------------------------------------------------------------------
# 1) 普通身份列表：无归属作业的内容面隐藏；有归属可见作业照常
# ---------------------------------------------------------------------------


async def test_ordinary_list_redacts_unattributed_content(api):
    client, sessions = api
    await seed(sessions)

    r = await client.get("/api/jobs")
    assert r.status_code == 200, (r.status_code, r.text[:300])
    body = r.json()
    items = _by_id(body)

    # 无归属作业的行本身仍可见（隐藏的是内容，不是整行）；total 口径不变。
    assert body["total"] == 4, body["total"]
    assert set(items) == {J_UNATTR_SUCC, J_UNATTR_FAIL, J_ATTR_NORMAL,
                          J_ATTR_NORMAL_FAIL}, set(items)

    # result 是显式 redacted 标记（不是空 dict —— 可机械区分"本来没有结果"）。
    assert items[J_UNATTR_SUCC]["result"] == {"redacted": True}
    assert items[J_UNATTR_FAIL]["result"] == {"redacted": True}
    # error_message 是异常原文截断 ⇒ 普通身份置空。
    assert items[J_UNATTR_SUCC]["error_message"] is None
    assert items[J_UNATTR_FAIL]["error_message"] is None

    # 有可判定归属且可见的作业：沿用既有可见性（result / error_message 原样）。
    assert items[J_ATTR_NORMAL]["result"] == {
        "project_id": N_PID, "latest_version": "normal-v1", "has_update": False,
    }
    assert items[J_ATTR_NORMAL_FAIL]["error_message"] == S_ERR_ATTR

    # 响应体文本里不得出现聚合计数 / 敏感项目 id / 自由文本 / 异常原文。
    text = json.dumps(body, ensure_ascii=False)
    for token in SENSITIVE_TOKENS:
        assert token not in text, f"普通身份响应泄漏 {token!r}"
    for key in ("applied", "groups", "members"):
        assert f'"{key}"' not in text, f"普通身份响应泄漏 result 键 {key!r}"


async def test_ordinary_cancel_response_uses_same_redaction(api):
    """取消响应返回的是同一个 JobResponse ⇒ 不得成为读侧隐藏的旁路。

    `J_UNATTR_SUCC` 是终态作业：`request_cancel` 原样返回（result 里仍有聚合），
    这正是"写端点响应漏装配就会泄漏"的形态。
    """
    client, sessions = api
    await seed(sessions)

    r = await client.post(f"/api/jobs/{J_UNATTR_SUCC}/cancel")
    assert r.status_code == 200, (r.status_code, r.text[:300])
    body = r.json()
    assert body["result"] == {"redacted": True}, body["result"]
    assert body["error_message"] is None
    text = json.dumps(body, ensure_ascii=False)
    for token in (str(S_APPLIED), str(S_GROUPS), str(S_MEMBERS), S_PID, S_STORE):
        assert token not in text, f"取消响应泄漏 {token!r}"


# ---------------------------------------------------------------------------
# 2) 普通身份详情：与列表同口径；归属隐藏的作业仍是 404
# ---------------------------------------------------------------------------


async def test_ordinary_detail_matches_list_and_hidden_stays_404(api):
    client, sessions = api
    await seed(sessions)

    listed = _by_id((await client.get("/api/jobs")).json())
    for job_id in listed:
        r = await client.get(f"/api/jobs/{job_id}")
        assert r.status_code == 200, (job_id, r.status_code, r.text[:200])
        assert r.json() == listed[job_id], f"列表/详情口径不一致：{job_id}"

    detail = (await client.get(f"/api/jobs/{J_UNATTR_FAIL}")).json()
    assert detail["result"] == {"redacted": True}
    assert detail["error_message"] is None
    assert S_ERR_UNATTR not in json.dumps(detail, ensure_ascii=False)

    # 有归属但归属隐藏 ⇒ 整行不可见；与"作业不存在"逐字相同（不给存在性 oracle）。
    hidden = await client.get(f"/api/jobs/{J_ATTR_HIDDEN}")
    missing = await client.get("/api/jobs/does-not-exist-6a4c")
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json() == missing.json()


# ---------------------------------------------------------------------------
# 3) 特权对照：同一批数据全量可见（证明不是"恒空"）
# ---------------------------------------------------------------------------


async def test_privileged_sees_full_unattributed_content(api, monkeypatch):
    client, sessions = api
    await seed(sessions)
    headers = privileged_headers(monkeypatch)

    r = await client.get("/api/jobs", headers=headers)
    assert r.status_code == 200, (r.status_code, r.text[:300])
    body = r.json()
    items = _by_id(body)
    assert body["total"] == 5, body["total"]
    assert set(items) == {J_UNATTR_SUCC, J_UNATTR_FAIL, J_ATTR_NORMAL,
                          J_ATTR_NORMAL_FAIL, J_ATTR_HIDDEN}

    # 无归属作业：聚合值 + 嵌套敏感项目 id + 异常原文全部可见。
    assert items[J_UNATTR_SUCC]["result"]["applied"] == S_APPLIED
    assert items[J_UNATTR_SUCC]["result"]["groups"] == S_GROUPS
    assert items[J_UNATTR_SUCC]["result"]["members"] == S_MEMBERS
    assert items[J_UNATTR_SUCC]["result"]["store"] == S_STORE
    assert items[J_UNATTR_SUCC]["result"]["projects"][0]["project_id"] == S_PID
    assert items[J_UNATTR_FAIL]["error_message"] and S_ERR_UNATTR in \
        items[J_UNATTR_FAIL]["error_message"]
    # 归属隐藏的作业对特权身份可见。
    assert items[J_ATTR_HIDDEN]["result"]["latest_version"] == S_UPSTREAM_VERSION

    # 特权身份的列表/详情也同口径（全部 5 行）。
    for job_id in items:
        r = await client.get(f"/api/jobs/{job_id}", headers=headers)
        assert r.status_code == 200, (job_id, r.status_code)
        assert r.json() == items[job_id], f"特权列表/详情口径不一致：{job_id}"


# ---------------------------------------------------------------------------
# 4) 有归属可见作业：普通身份的 error_message / result 不得被误伤
# ---------------------------------------------------------------------------


async def test_ordinary_attributed_visible_job_keeps_error_message(api):
    client, sessions = api
    await seed(sessions)

    r = await client.get(f"/api/jobs/{J_ATTR_NORMAL_FAIL}")
    assert r.status_code == 200, (r.status_code, r.text[:200])
    assert r.json()["error_message"] == S_ERR_ATTR, r.json()
    assert r.json()["result"] == {}

    r = await client.get(f"/api/jobs/{J_ATTR_NORMAL}")
    assert r.status_code == 200
    assert r.json()["result"]["latest_version"] == "normal-v1", r.json()


# ---------------------------------------------------------------------------
# 5) 变异自检：去掉 redaction ⇒ 泄漏必须出现（证明第 1/2 条断言能失败）
# ---------------------------------------------------------------------------


async def test_mutation_without_redaction_leaks(api, monkeypatch):
    client, sessions = api
    await seed(sessions)

    # 前置：修后普通身份看不到内容面。
    before = (await client.get(f"/api/jobs/{J_UNATTR_SUCC}")).json()
    assert before["result"] == {"redacted": True}
    assert S_ERR_UNATTR not in (await client.get(f"/api/jobs/{J_UNATTR_FAIL}")).text

    # 变异：把"能否判定归属"替换成恒 True ⇒ 效果等价于删掉 redaction 分支。
    # 走真实装配路径（JobResponse.from_job 依赖模块全局名），不是测试里重算一份。
    monkeypatch.setattr("app.schemas.job.job_has_determinable_attribution",
                        lambda job: True)

    leaked = (await client.get(f"/api/jobs/{J_UNATTR_SUCC}")).json()
    assert leaked["result"]["applied"] == S_APPLIED, "变异后仍未泄漏 ⇒ 断言恒真"
    assert leaked["result"]["members"] == S_MEMBERS
    assert leaked["result"]["store"] == S_STORE
    failed = (await client.get(f"/api/jobs/{J_UNATTR_FAIL}")).json()
    assert failed["error_message"] and S_ERR_UNATTR in failed["error_message"], \
        "变异后 error_message 未泄漏 ⇒ 断言恒真"

    listed = (await client.get("/api/jobs")).json()
    text = json.dumps(listed, ensure_ascii=False)
    assert str(S_APPLIED) in text and S_PID in text