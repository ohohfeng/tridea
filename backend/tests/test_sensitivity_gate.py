"""敏感隔离阶段 1 门禁：数据模型 + 身份骨架 + 项目写闸。

总卡 267e64a4 / 用户裁决 R-20261122-06（"普通 agent 只能接触普通信息，敏感信息只有特殊
agent 能读、能写、能创建"）/ R-20261122-07（批准四阶段开工）。本文件只覆盖**阶段 1**：
`projects.sensitive` 迁移 + `app/sensitivity.py` 身份判定 + 项目 create/update 写闸 +
projects 列表/详情过滤。逐端点过滤是阶段 2，本文件**不**断言其它端点。

## 覆盖（每条都对应卡面验收）

| # | 验收 | 用例 |
|---|---|---|
| 1 | 未配置 TOKEN ⇒ is_privileged 恒 False（fail-closed） | `test_fail_closed_no_token_configured_nobody_is_privileged` |
| 2 | 配置后 对/错/空/缺头 四态 | `test_privileged_value_matrix` + `test_require_privileged_dependency_*` |
| 3 | 迁移后存量 projects 全为 sensitive=0 | `test_migration_344_legacy_upgrade_*` |
| 4 | 特权建 sensitive 成功 / 普通建带 sensitive ⇒ 403 | `test_privileged_creates_sensitive_project_*` / `test_ordinary_cannot_create_sensitive_project` |
| 5 | 普通读敏感项目详情 ⇒ 定死 404（与"不存在"逐字相同） | `test_privileged_creates_sensitive_project_*` |
| 6 | 回归对照：未配令牌 + 无敏感行 ⇒ GET /projects、/tasks 与改动前逐字相同 | `test_open_mode_regression_matches_pre_change_baseline` |
| 7 | projects 列表过滤 | `test_privileged_creates_sensitive_project_*` / `test_*_promote_*` |
| 8 | 写鉴权 ≠ 敏感特权（两层独立） | `test_write_token_alone_does_not_grant_sensitive_privilege` |
| 9 | 查询条件助手可直接拼进既有 select(...).where(...) | `test_visible_projects_clause_and_child_clause_semantics` |
| 10 | 降级（删列 + 删版本行）幂等且可再升级 | `test_downgrade_344_idempotent_and_reversible` |

## harness（三条隔离纪律）

1. **HTTP 用例**：进程内 `ASGITransport` + 独立 sqlite 引擎 + `dependency_overrides[get_db]`
   （同 `test_business_write_boundary.py`）—— 不启动 lifespan、不起后台任务、不连真实库；
2. **迁移/降级用例**：子进程 + 独立 `TRIDEA_DB_PATH`（同 `test_database_migrations.py`）——
   `app.database.engine` 在 import 期绑定，进程内无法换库；
3. **基线对照**：`tests/fixtures/sensitivity_p1_baseline.json` 是**改动前**（HEAD c2a8914）
   用同一份固定数据实际跑出来的响应体，不是手写期望值。

绝不对现役 8010 / 生产库发请求，绝不改 vault。
"""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "sensitivity_p1_baseline.json"

SENSITIVE_TOKEN_ENV = "TRIDEA_SENSITIVE_TOKEN"
SENSITIVE_HEADER = "X-Tridea-Sensitive-Token"
TOKEN = "sensitive-token-fixture"
#: 403 detail 的**定值**（不许带"是否存在敏感数据"这类可探测信息）。
PRIVILEGE_REQUIRED_DETAIL = "Sensitive access requires a privileged token"

sys.path.insert(0, str(BACKEND_ROOT))

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ---------------------------------------------------------------------------
# 固定前置数据（**与捕获基线时逐字相同**；改这里必须同时重捕 fixture）
# ---------------------------------------------------------------------------

SEED_PROJECTS = [
    dict(
        id="p-normal-1", name="普通项目A", slug="normal-a", status="active",
        completion=0.0, tech_stack=[], tags=[], direction=None, pain_points=None,
        is_locked=False,
        created_at=datetime(2026, 1, 1, 0, 0, 0),
        updated_at=datetime(2026, 1, 2, 0, 0, 0),
    ),
    dict(
        id="p-normal-2", name="普通项目B", slug="normal-b", status="developing",
        completion=0.5, tech_stack=["python"], tags=["t1"],
        direction="方向", pain_points="痛点", is_locked=False,
        upstream_url="https://github.com/owner/repo",
        upstream_latest_version="v2.0.0",
        upstream_known_version="v1.0.0",
        created_at=datetime(2026, 2, 1, 0, 0, 0),
        updated_at=datetime(2026, 2, 2, 0, 0, 0),
    ),
]
SEED_TASKS = [
    dict(
        id="t-normal-1", title="普通任务1", detail="", project_id="p-normal-1",
        status="inbox", priority=3, source="manual", evidence=[],
        created_at=datetime(2026, 3, 1, 0, 0, 0),
        updated_at=datetime(2026, 3, 1, 1, 0, 0),
    ),
    dict(
        id="t-normal-2", title="普通任务2", detail="detail", project_id="p-normal-2",
        status="doing", priority=1, source="agent:fixture", evidence=["note:x"],
        created_at=datetime(2026, 3, 2, 0, 0, 0),
        updated_at=datetime(2026, 3, 2, 1, 0, 0),
    ),
    dict(
        id="t-unbound-1", title="无归属任务", detail="", project_id=None,
        status="inbox", priority=2, source="manual", evidence=[],
        created_at=datetime(2026, 3, 3, 0, 0, 0),
        updated_at=datetime(2026, 3, 3, 1, 0, 0),
    ),
]


async def seed_baseline(sessions) -> None:
    from app.models.project import Project
    from app.models.task import Task

    async with sessions() as db:
        db.add_all([Project(**spec) for spec in SEED_PROJECTS])
        db.add_all([Task(**spec) for spec in SEED_TASKS])
        await db.commit()


# ---------------------------------------------------------------------------
# HTTP harness：进程内 ASGI + 独立 sqlite 引擎（不碰 app.database.engine）
# ---------------------------------------------------------------------------


@pytest.fixture
async def api(tmp_path, monkeypatch):
    from app import config
    from app.api import tasks_ext
    from app.database import Base, get_db
    from app.main import app

    # 默认 = **最普通的部署**：两个令牌都没配（开放写模式 + 没人敏感特权）。
    for name in (
        SENSITIVE_TOKEN_ENV, "TRIDEA_TOKEN", "TRIDEA_ACTOR_BINDING_MODE",
        "TRIDEA_ACTOR_ALLOWLIST", "TRIDEA_TOKEN_ACTOR", "TRIDEA_REQUIRE_READ_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config.settings, "TRIDEA_TOKEN", None)
    # 写鉴权缓存按 env 惰性解析；清掉防跨用例串味（同 test_business_write_boundary）。
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'sensitivity.sqlite').as_posix()}"
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def isolated_db():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, isolated_db)
    # ASGITransport 不跑 lifespan（不起 init_db / 后台循环 / 实例锁）。
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://tridea.test", trust_env=False
    ) as client:
        yield client, sessions
    await engine.dispose()


def configure_token(monkeypatch, token: str = TOKEN) -> dict[str, str]:
    """配好特权令牌并返回请求头。"""
    monkeypatch.setenv(SENSITIVE_TOKEN_ENV, token)
    return {SENSITIVE_HEADER: token}


async def project_sensitive_flag(sessions, project_id: str) -> bool:
    """直接读库：`sensitive` **刻意不在响应体里**（阶段 1 回归契约），只能从库里核对。"""
    from app.models.project import Project

    async with sessions() as db:
        return bool((await db.get(Project, project_id)).sensitive)


async def activity_rows(sessions, action: str = "") -> list:
    from app.models.activity import ActivityLog

    async with sessions() as db:
        q = select(ActivityLog)
        if action:
            q = q.where(ActivityLog.action == action)
        return list((await db.execute(q.order_by(ActivityLog.created_at))).scalars().all())


# ---------------------------------------------------------------------------
# ① 身份判定：fail-closed（没配令牌 ⇒ 没人特权）
# ---------------------------------------------------------------------------


def test_fail_closed_no_token_configured_nobody_is_privileged(monkeypatch):
    """**本卡最关键的 fail-closed 证据**：env 缺失 / 空串 ⇒ 任何输入都不算特权。

    为什么这是安全默认值：敏感数据一旦存在，绝不能因为"运维忘了配令牌"就整批可读。
    没配令牌 = 这个实例还没人获得敏感授权；此时没人能创建敏感数据、也没人能读它。
    """
    from fastapi import HTTPException

    from app.sensitivity import (
        is_privileged_request,
        is_privileged_value,
        require_privileged,
    )

    # env 未配置 / 空串 / 纯空白（后者是"配置了但不构成有效令牌"——空白值绝不能变成
    # 一个可被猜测的令牌）
    for configured in (None, "", "   "):
        if configured is None:
            monkeypatch.delenv(SENSITIVE_TOKEN_ENV, raising=False)
        else:
            monkeypatch.setenv(SENSITIVE_TOKEN_ENV, configured)
        for candidate in (None, "", "anything", " "):
            assert is_privileged_value(candidate) is False, (configured, candidate)
        # **配置值本身也不能当令牌**（纯空白 env 是最危险的形态：不 strip 就会变成
        # 一个"头发个空格就过"的令牌 —— 这一条是 M9 变异（strip 判断被删）的钩子）
        if configured is not None:
            assert is_privileged_value(configured) is False, configured
        # 请求头就算"看起来对"也必须是 False（没有可比的期望值）
        stub = type("_Stub", (), {"headers": httpx.Headers({SENSITIVE_HEADER: "anything"})})()
        assert is_privileged_request(stub) is False
        # 依赖：直调（request=None）也必须 403，不因"忘了给请求对象"放行
        with pytest.raises(HTTPException) as exc:
            require_privileged(None)
        assert exc.value.status_code == 403
        assert exc.value.detail == PRIVILEGE_REQUIRED_DETAIL


def test_privileged_value_matrix(monkeypatch):
    """配置后四态：对 / 错 / 空 / 缺头；并证明常量时间比较本身可失败（变异自检在下面）。"""
    from app.sensitivity import is_privileged_request, is_privileged_value

    monkeypatch.setenv(SENSITIVE_TOKEN_ENV, TOKEN)
    assert is_privileged_value(TOKEN) is True
    assert is_privileged_value(None) is False          # 缺头
    assert is_privileged_value("") is False            # 空头
    assert is_privileged_value("wrong") is False       # 错头
    assert is_privileged_value(TOKEN + " ") is False   # 多一个空格 ≠ 同一令牌
    assert is_privileged_value(TOKEN.upper()) is False  # 大小写敏感
    # 非 ASCII / 超长输入不得抛 TypeError（hmac.compare_digest 的 str 入参坑）：
    # 先对两侧做 sha256 定长化，再比固定 32 字节。
    assert is_privileged_value("秘钥") is False
    assert is_privileged_value("x" * 5000) is False

    def req(**headers):
        return type("_Stub", (), {"headers": httpx.Headers(headers)})()

    assert is_privileged_request(req(**{SENSITIVE_HEADER: TOKEN})) is True
    assert is_privileged_request(req(**{SENSITIVE_HEADER: "wrong"})) is False
    assert is_privileged_request(req()) is False       # 缺头
    assert is_privileged_request(None) is False        # 直调（无请求对象）
    assert is_privileged_request(type("_NoHeaders", (), {})()) is False  # 桩对象无 headers

    # 非 ASCII 令牌同样能命中（env 与头值都是 str，编码一侧统一）
    monkeypatch.setenv(SENSITIVE_TOKEN_ENV, "令牌-秘钥")
    assert is_privileged_value("令牌-秘钥") is True
    assert is_privileged_value("令牌-秘钥2") is False


async def test_require_privileged_dependency_is_wired_as_403(monkeypatch):
    """`require_privileged()` 作为 **FastAPI 依赖**的行为（阶段 2 将直接挂载它）。

    403 的 body 必须**逐字**只有固定 detail —— 不含"敏感项目/敏感数据存在"等可探测信息。
    """
    from fastapi import Depends, FastAPI

    from app.sensitivity import require_privileged

    mini = FastAPI()

    @mini.get("/sensitive")
    async def _sensitive(_=Depends(require_privileged)):
        return {"ok": True}

    transport = httpx.ASGITransport(app=mini)
    async with httpx.AsyncClient(transport=transport, base_url="http://mini", trust_env=False) as c:
        monkeypatch.delenv(SENSITIVE_TOKEN_ENV, raising=False)
        r = await c.get("/sensitive")
        assert r.status_code == 403
        assert r.json() == {"detail": PRIVILEGE_REQUIRED_DETAIL}
        # 不泄露存在性：响应体里没有 data/project/sensitive 之外的任何提示
        assert "data" not in r.json()["detail"].lower()
        assert "project" not in r.json()["detail"].lower()

        monkeypatch.setenv(SENSITIVE_TOKEN_ENV, TOKEN)
        assert (await c.get("/sensitive")).status_code == 403                       # 缺头
        assert (await c.get("/sensitive", headers={SENSITIVE_HEADER: ""})).status_code == 403  # 空头
        assert (await c.get("/sensitive", headers={SENSITIVE_HEADER: "wrong"})).status_code == 403
        r = await c.get("/sensitive", headers={SENSITIVE_HEADER: TOKEN})
        assert r.status_code == 200 and r.json() == {"ok": True}


async def test_write_token_alone_does_not_grant_sensitive_privilege(api, monkeypatch):
    """**两层鉴权互不替代**：写令牌只回答"能不能写"，敏感特权只回答"能不能碰敏感信息"。

    - 只配 `TRIDEA_TOKEN`：带着正确写令牌也建不了敏感项目 ⇒ 403（敏感层拒绝）；
    - 两个都配：只带敏感头不带给写头 ⇒ 401（写层先拒）；带齐才 201。
    """
    client, _sessions = api

    monkeypatch.setenv("TRIDEA_TOKEN", "write-token-fixture")
    r = await client.post(
        "/api/projects",
        json={"name": "2api-write-token-only", "sensitive": True},
        headers={"X-Tridea-Token": "write-token-fixture"},
    )
    assert r.status_code == 403, (r.status_code, r.text)
    assert r.json() == {"detail": PRIVILEGE_REQUIRED_DETAIL}

    monkeypatch.setenv(SENSITIVE_TOKEN_ENV, TOKEN)
    r = await client.post(
        "/api/projects",
        json={"name": "2api-both-tokens", "sensitive": True},
        headers={SENSITIVE_HEADER: TOKEN},
    )
    assert r.status_code == 401, "写鉴权必须先于敏感层拒绝（缺 X-Tridea-Token）"
    r = await client.post(
        "/api/projects",
        json={"name": "2api-both-tokens", "sensitive": True},
        headers={SENSITIVE_HEADER: TOKEN, "X-Tridea-Token": "write-token-fixture"},
    )
    assert r.status_code == 201, (r.status_code, r.text)


# ---------------------------------------------------------------------------
# ② 迁移 / 降级（子进程 + 独立 TRIDEA_DB_PATH）
# ---------------------------------------------------------------------------

_INIT_SNIPPET = (
    "import asyncio\n"
    "import app.models\n"
    "from app.database import engine, init_db\n"
    "async def main():\n"
    "    await init_db()\n"
    "    await engine.dispose()\n"
    "asyncio.run(main())\n"
    "print('__INIT_OK__')\n"
)

#: 迁移 344 之前的真实 projects 列集（当前模型去掉 sensitive 的形态）。
_LEGACY_PROJECTS_DDL = """
CREATE TABLE projects (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    name VARCHAR(200) NOT NULL,
    slug VARCHAR(200) NOT NULL UNIQUE,
    repo_path TEXT,
    status VARCHAR(20),
    completion FLOAT,
    tech_stack TEXT,
    tags TEXT,
    direction TEXT,
    pain_points TEXT,
    last_activity_at DATETIME,
    last_review_at DATETIME,
    last_incident_at DATETIME,
    stability_days INTEGER,
    is_locked BOOLEAN,
    upstream_url TEXT,
    upstream_latest_version TEXT,
    upstream_known_version TEXT,
    upstream_checked_at DATETIME,
    created_at DATETIME,
    updated_at DATETIME
);
INSERT INTO projects
    (id, name, slug, status, completion, tech_stack, tags, is_locked, created_at, updated_at)
VALUES
    ('legacy-proj', '老项目', 'legacy-proj', 'active', 0, '[]', '[]', 0,
     '2026-01-01', '2026-01-01');
"""


def run_py(code: str, db_path: Path) -> subprocess.CompletedProcess[str]:
    """子进程 + 独立 TRIDEA_DB_PATH（env 里抹掉所有令牌，隔离外部影响）。"""
    env = os.environ.copy()
    env["TRIDEA_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    for name in (SENSITIVE_TOKEN_ENV, "TRIDEA_TOKEN", "TRIDEA_REQUIRE_READ_TOKEN",
                 "TRIDEA_ACTOR_BINDING_MODE", "TRIDEA_ACTOR_ALLOWLIST", "TRIDEA_TOKEN_ACTOR"):
        env.pop(name, None)
    return subprocess.run(
        [PYTHON, "-c", code],
        cwd=BACKEND_ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=180,
        check=False,
    )


def table_columns(db_path: Path, table: str) -> dict[str, tuple]:
    """`name -> (type, notnull, dflt_value)`（pragma_table_info 的列序）。"""
    with closing(sqlite3.connect(db_path)) as conn:
        return {
            row[1]: (row[2], row[3], row[4])
            for row in conn.execute("SELECT * FROM pragma_table_info(?)", (table,))
        }


def migration_versions(db_path: Path) -> list[int]:
    with closing(sqlite3.connect(db_path)) as conn:
        return [row[0] for row in conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )]


def test_migration_344_legacy_upgrade_marks_existing_rows_non_sensitive(tmp_path):
    """老库升级：迁移 344 补 `sensitive BOOLEAN NOT NULL DEFAULT 0`，**存量行全为 0**。

    这是阶段 1「行为逐字不变」的数据侧前提：36 个存量项目升级后都是普通项目。
    """
    db_path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(_LEGACY_PROJECTS_DDL)

    proc = run_py(_INIT_SNIPPET, db_path)
    assert "__INIT_OK__" in proc.stdout, proc.stderr[-3000:]

    cols = table_columns(db_path, "projects")
    assert "sensitive" in cols, "迁移 344 没有补出 projects.sensitive"
    sensitive_type, notnull, default = cols["sensitive"]
    assert notnull == 1, "DDL 必须是 NOT NULL（卡面要求 BOOLEAN NOT NULL DEFAULT 0）"
    assert default == "0", f"DDL 默认值必须是 0（存量行靠它补齐），实测 {default!r}"
    assert "BOOLEAN" in sensitive_type.upper()
    assert 344 in migration_versions(db_path)

    with closing(sqlite3.connect(db_path)) as conn:
        rows = list(conn.execute("SELECT id, sensitive FROM projects ORDER BY id"))
        nulls = conn.execute("SELECT count(*) FROM projects WHERE sensitive IS NULL").fetchone()[0]
    assert rows == [("legacy-proj", 0)], rows
    assert nulls == 0, "存量行不得出现 NULL（NOT NULL + DEFAULT 0 的机械断言）"


def test_fresh_database_ddl_default_zero_allows_legacy_insert_shape(tmp_path):
    """新库（create_all 路径）DDL 必须与迁移后的老库**同义**。

    为什么单独立一条：`create_all` 只建新表不改老表 —— 如果模型里漏了 server_default，
    新库没有 DEFAULT 0、老库有 ⇒ 任何不写 sensitive 列的裸 SQL INSERT 老库成功新库失败
    （本仓测试里就有这种 INSERT：test_req_derivation.py / test_req_needs_review.py）。
    """
    db_path = tmp_path / "fresh.db"
    proc = run_py(_INIT_SNIPPET, db_path)
    assert "__INIT_OK__" in proc.stdout, proc.stderr[-3000:]

    _type, notnull, default = table_columns(db_path, "projects")["sensitive"]
    assert (notnull, default) == (1, "0"), (notnull, default)
    assert 344 in migration_versions(db_path)

    # 裸 SQL 不写 sensitive（= 迁移前代码的 INSERT 形状）⇒ 必须落 0 而不是报错
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO projects (id, name, slug, status, completion, tech_stack, tags,"
            " is_locked, created_at, updated_at) VALUES"
            " ('raw-proj', '裸插', 'raw-proj', 'active', 0, '[]', '[]', 0,"
            "  '2026-01-01', '2026-01-01')"
        )
        conn.commit()
        assert conn.execute(
            "SELECT sensitive FROM projects WHERE id = 'raw-proj'"
        ).fetchone() == (0,)


def test_downgrade_344_idempotent_and_reversible(tmp_path):
    """回滚方式的可执行证明：`downgrade_344()` 删列 + 删版本行、幂等、再升级即恢复。

    回滚口径（写进交付报告）：
      1) 仅允许隔离实例（TRIDEA_DB_PATH=<临时库>）上执行；
      2) 执行前请先 `SELECT id, slug FROM projects WHERE sensitive = 1` 留档 ——
         删列会丢掉"哪些项目是敏感的"这个事实（列本身不承载其它业务数据）；
      3) 重跑 init_db 即恢复 NOT NULL DEFAULT 0（存量行全部回到普通）。
    """
    db_path = tmp_path / "roundtrip.db"
    code = (
        "import asyncio, sqlite3\n"
        "import app.models\n"
        "from app.database import DB_PATH, engine, init_db, downgrade_344\n"
        "\n"
        "def cols():\n"
        "    con = sqlite3.connect(str(DB_PATH))\n"
        "    try:\n"
        "        return {r[1]: (r[3], r[4]) for r in con.execute('PRAGMA table_info(projects)')}\n"
        "    finally:\n"
        "        con.close()\n"
        "\n"
        "def versions():\n"
        "    con = sqlite3.connect(str(DB_PATH))\n"
        "    try:\n"
        "        return [r[0] for r in con.execute('SELECT version FROM schema_migrations ORDER BY version')]\n"
        "    finally:\n"
        "        con.close()\n"
        "\n"
        "async def main():\n"
        "    await init_db()\n"
        "    con = sqlite3.connect(str(DB_PATH))\n"
        "    con.execute(\"INSERT INTO projects (id,name,slug,status,completion,tech_stack,tags,\"\n"
        "                \"is_locked,sensitive,created_at,updated_at) VALUES\"\n"
        "                \" ('p-sens','敏感项目','p-sens','active',0,'[]','[]',0,1,\"\n"
        "                \"  '2026-01-01','2026-01-01')\")\n"
        "    con.commit(); con.close()\n"
        "    assert 'sensitive' in cols() and 344 in versions()\n"
        "\n"
        "    await downgrade_344()\n"
        "    assert 'sensitive' not in cols(), '降级后列仍在'\n"
        "    assert 344 not in versions(), '降级后版本行仍在'\n"
        "    await downgrade_344()\n"
        "    assert 'sensitive' not in cols(), '降级不幂等（第二次重跑炸了/列又回来了）'\n"
        "\n"
        "    await init_db()\n"
        "    notnull, default = cols()['sensitive']\n"
        "    assert (notnull, default) == (1, '0'), (notnull, default)\n"
        "    assert 344 in versions()\n"
        "    con = sqlite3.connect(str(DB_PATH))\n"
        "    rows = list(con.execute('SELECT id, sensitive FROM projects ORDER BY id'))\n"
        "    nulls = con.execute('SELECT count(*) FROM projects WHERE sensitive IS NULL').fetchone()[0]\n"
        "    con.close()\n"
        "    assert rows == [('p-sens', 0)], rows\n"
        "    assert nulls == 0\n"
        "    await engine.dispose()\n"
        "asyncio.run(main())\n"
        "print('__ROUNDTRIP_OK__')\n"
    )
    proc = run_py(code, db_path)
    assert "__ROUNDTRIP_OK__" in proc.stdout, proc.stderr[-4000:]


# ---------------------------------------------------------------------------
# ③ 回归对照：未配令牌 + 无敏感行 ⇒ 响应与改动前逐字相同
# ---------------------------------------------------------------------------


async def test_open_mode_regression_matches_pre_change_baseline(api):
    """**回归契约**：默认部署（未配敏感令牌、库中无 sensitive=1 行）响应逐字不变。

    基线来自**改动前代码**（HEAD c2a8914）实际跑出的响应体
    （`tests/fixtures/sensitivity_p1_baseline.json`，捕获时同一份固定数据跑两次逐字节相同）。
    这里重新 seed 同一份数据再比对 —— 任何新增字段/过滤/排序/派生值变化都会红。
    """
    client, sessions = api
    await seed_baseline(sessions)
    baseline = json.loads(FIXTURE.read_text(encoding="utf-8"))

    responses = {
        "projects": await client.get("/api/projects"),
        "tasks": await client.get("/api/tasks"),
        "project_detail": await client.get("/api/projects/p-normal-1"),
        "tasks_by_project": await client.get("/api/tasks", params={"project_id": "p-normal-1"}),
    }
    for key, resp in responses.items():
        assert resp.status_code == 200, (key, resp.status_code, resp.text)
        assert resp.json() == baseline[key], f"{key} 与改动前基线不一致"
        # **逐字**：FastAPI 的 JSONResponse 用紧凑分隔符 + ensure_ascii=False ⇒ 直接比原始
        # 响应体文本（含键序）。这条比 parsed 相等更严，专门防"键序/格式悄悄变"。
        assert resp.text == json.dumps(
            baseline[key], ensure_ascii=False, separators=(",", ":")
        ), f"{key} 响应体与改动前不逐字相同"
        # 阶段 1 刻意不在响应里暴露 sensitive（见 schemas/project.py 注释）；
        # 普通视图一旦多出该键，说明回归契约被破坏。
        assert "sensitive" not in resp.text

    # 审计面（比卡面点名的两个 GET 更宽的回归）：普通创建的项目**不在 detail 里新增**
    # sensitive 键 —— 未配令牌 + 无敏感行时 `GET /api/activity` 的 detail 同样逐字不变。
    r = await client.post("/api/projects", json={"name": "普通新项目"})
    assert r.status_code == 201, r.text
    act = await client.get("/api/activity", params={"action": "create_project"})
    detail = act.json()["items"][0]["detail"]
    assert "sensitive" not in detail["changed_keys"], detail
    assert "sensitive" not in detail["new"], detail


# ---------------------------------------------------------------------------
# ④ 特权创建 / 普通拒绝 / 列表与详情过滤
# ---------------------------------------------------------------------------


async def test_privileged_creates_sensitive_project_hidden_from_ordinary(api, monkeypatch):
    """特权建敏感项目成功；普通身份**列表不可见、详情 404（与不存在逐字相同）**。"""
    client, sessions = api
    headers = configure_token(monkeypatch)

    # 先建一个普通项目当对照
    r = await client.post("/api/projects", json={"name": "普通项目"})
    assert r.status_code == 201, r.text
    normal_id = r.json()["id"]

    r = await client.post(
        "/api/projects",
        json={"name": "qoder2api-敏感项目", "sensitive": True},
        headers=headers,
    )
    assert r.status_code == 201, (r.status_code, r.text)
    sensitive_id = r.json()["id"]
    assert await project_sensitive_flag(sessions, sensitive_id) is True

    # 普通列表：只有普通项目
    r = await client.get("/api/projects")
    body = r.json()
    assert body["total"] == 1, body
    assert [p["id"] for p in body["items"]] == [normal_id]
    # q 也搜不到（过滤发生在 SQL，不是前端隐藏）
    r = await client.get("/api/projects", params={"q": "2api"})
    assert r.json()["total"] == 0, r.json()

    # 普通详情：404，且与"不存在"**逐字相同**（连存在性都不可见）
    r_sensitive = await client.get(f"/api/projects/{sensitive_id}")
    r_missing = await client.get("/api/projects/does-not-exist")
    assert r_sensitive.status_code == 404, r_sensitive.text
    assert r_sensitive.json() == r_missing.json() == {"detail": "Project not found"}

    # 特权列表/详情：都看得到
    r = await client.get("/api/projects", headers=headers)
    assert r.json()["total"] == 2, r.json()
    assert sensitive_id in {p["id"] for p in r.json()["items"]}
    r = await client.get(f"/api/projects/{sensitive_id}", headers=headers)
    assert r.status_code == 200 and r.json()["name"] == "qoder2api-敏感项目"


async def test_ordinary_cannot_create_or_promote_sensitive(api, monkeypatch):
    """普通身份：建敏感项目 403；把普通项目升级成敏感 403；普通项目常规写逐字照旧。"""
    client, sessions = api

    # ① 未配令牌（最普通部署）：sensitive=true 建 ⇒ 403；不带该键仍 201
    r = await client.post("/api/projects", json={"name": "2api-x", "sensitive": True})
    assert r.status_code == 403, (r.status_code, r.text)
    assert r.json() == {"detail": PRIVILEGE_REQUIRED_DETAIL}
    r = await client.post("/api/projects", json={"name": "普通项目A"})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert await project_sensitive_flag(sessions, pid) is False

    # ② 配了令牌但普通身份（缺头 / 错头）：同样 403
    configure_token(monkeypatch)
    for headers in ({}, {SENSITIVE_HEADER: "wrong"}):
        r = await client.post("/api/projects", json={"name": "2api-y", "sensitive": True},
                              headers=headers)
        assert r.status_code == 403, (headers, r.status_code, r.text)
        r = await client.patch(f"/api/projects/{pid}", json={"sensitive": True}, headers=headers)
        assert r.status_code == 403, (headers, r.status_code, r.text)
    assert await project_sensitive_flag(sessions, pid) is False

    # ③ 普通项目上的常规写仍然照旧（写闸只拦敏感字段/敏感项目）
    r = await client.patch(f"/api/projects/{pid}", json={"direction": "方向D"})
    assert r.status_code == 200 and r.json()["direction"] == "方向D", r.text
    # 显式 sensitive=false（同值）不产生变化、不报错
    r = await client.patch(f"/api/projects/{pid}", json={"sensitive": False})
    assert r.status_code == 200, r.text


async def test_ordinary_cannot_patch_sensitive_project(api, monkeypatch):
    """普通身份改敏感项目：**任何字段**都 403（不只是 sensitive 字段）；特权可改。"""
    client, sessions = api
    headers = configure_token(monkeypatch)
    r = await client.post("/api/projects", json={"name": "trae2api-敏感", "sensitive": True},
                          headers=headers)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]

    before = len(await activity_rows(sessions, "update_project"))
    r = await client.patch(f"/api/projects/{pid}", json={"direction": "偷偷改"})
    assert r.status_code == 403, (r.status_code, r.text)
    assert r.json() == {"detail": PRIVILEGE_REQUIRED_DETAIL}
    assert len(await activity_rows(sessions, "update_project")) == before, "403 不该留 activity"

    from app.models.project import Project

    async with sessions() as db:
        assert (await db.get(Project, pid)).direction is None, "403 请求不得写入任何字段"

    r = await client.patch(f"/api/projects/{pid}", json={"direction": "特权改"},
                           headers=headers)
    assert r.status_code == 200 and r.json()["direction"] == "特权改", r.text


async def test_privileged_can_promote_and_demote(api, monkeypatch):
    """特权身份：普通项目 → 敏感（升级）、敏感 → 普通（降级）都可；普通视图随标记实时变化。"""
    client, sessions = api
    headers = configure_token(monkeypatch)
    r = await client.post("/api/projects", json={"name": "待升级项目"})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]

    r = await client.patch(f"/api/projects/{pid}", json={"sensitive": True}, headers=headers)
    assert r.status_code == 200, r.text
    assert await project_sensitive_flag(sessions, pid) is True
    assert (await client.get("/api/projects")).json()["total"] == 0  # 普通看不到了

    r = await client.patch(f"/api/projects/{pid}", json={"sensitive": False}, headers=headers)
    assert r.status_code == 200, r.text
    assert await project_sensitive_flag(sessions, pid) is False
    assert (await client.get("/api/projects")).json()["total"] == 1  # 回到普通面


async def test_privileged_sensitive_write_is_audited(api, monkeypatch):
    """特权建/改敏感项目同样留 activity（changed_keys 含 sensitive），403 尝试零留痕。"""
    client, sessions = api
    headers = configure_token(monkeypatch)
    r = await client.post("/api/projects", json={"name": "sub2api-敏感", "sensitive": True},
                          headers=headers)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]

    create_rows = await activity_rows(sessions, "create_project")
    assert len(create_rows) == 1
    detail = create_rows[0].detail
    assert "sensitive" in detail["changed_keys"], detail
    assert detail["new"]["sensitive"] is True, detail

    before = len(await activity_rows(sessions, "update_project"))
    r = await client.patch(f"/api/projects/{pid}", json={"direction": "x"})  # 普通身份
    assert r.status_code == 403
    assert len(await activity_rows(sessions, "update_project")) == before


async def test_repo_path_409_does_not_reveal_hidden_project(api, monkeypatch):
    """普通身份"试路径"不能借 409 文案枚举敏感项目的 slug/repo_path。

    为什么必须在阶段 1 处理：409 detail 原本会列出重复项目的 `slug（repo_path）`，
    而这是**我本次修改的同一个写端点**里现成的信息外泄 —— 普通身份只要拿路径撞一次，
    就能确认哪个 slug 占了它。修法：非特权身份命中**不可见项目**时只回通用文案
    （唯一残留是不可避的"该路径已被占用"，保留查重的收益大于这一点）。
    """
    client, _sessions = api
    headers = configure_token(monkeypatch)
    repo = "X:/Workspace/GitHub开源项目/secret2api"
    r = await client.post("/api/projects",
                          json={"name": "secret2api", "repo_path": repo, "sensitive": True},
                          headers=headers)
    assert r.status_code == 201, r.text

    # 普通身份：原样 / 反斜杠大小写变体都得 409，且文案里没有敏感项目的任何标识
    for probe in (repo, repo.replace("/", "\\").upper()):
        r = await client.post("/api/projects", json={"name": "想抢路径", "repo_path": probe})
        assert r.status_code == 409, (probe, r.status_code, r.text)
        assert "secret2api" not in r.text, r.text
        assert "secret2api" not in r.json()["detail"], r.text
        assert repo not in r.text and repo.upper() not in r.text, r.text

    # 特权身份：仍拿到原有"列出重复项目"的 409（对特权不构成泄露）
    r = await client.post("/api/projects",
                          json={"name": "想抢路径", "repo_path": repo}, headers=headers)
    assert r.status_code == 409 and "secret2api" in r.json()["detail"], r.text

    # update 路径同样走非泄露分支
    r = await client.post("/api/projects", json={"name": "普通项目"})
    pid = r.json()["id"]
    r = await client.patch(f"/api/projects/{pid}", json={"repo_path": repo})
    assert r.status_code == 409 and "secret2api" not in r.text, r.text


# ---------------------------------------------------------------------------
# ⑤ 查询条件助手（阶段 2 的接入点）：可直接拼进既有 select(...).where(...)
# ---------------------------------------------------------------------------


async def test_visible_projects_clause_and_child_clause_semantics(api):
    """`visible_projects_clause` / `hidden_project_ids` / `visible_child_clause` 的 SQL 语义。

    子表条件必须是 `project_id IS NULL OR project_id IN (可见项目)`：
    - 未归属行（project_id IS NULL）属于普通面（内容级敏感判定不在本阶段）；
    - 归属敏感项目的行对普通身份不可见；
    - 与 `notin_(hidden_project_ids())` 写法**等价**（两种形态由测试互相钉住，防阶段 2 漂移）。
    """
    from app.models.note import Note
    from app.models.project import Project
    from app.models.task import Task
    from app.sensitivity import (
        hidden_project_ids,
        visible_child_clause,
        visible_project_ids,
        visible_projects_clause,
    )

    _client, sessions = api
    async with sessions() as db:
        db.add_all([
            Project(id="p-visible-1", name="普通1", slug="p-visible-1"),
            Project(id="p-visible-2", name="普通2", slug="p-visible-2"),
            Project(id="p-sensitive", name="2api-敏感", slug="p-sensitive", sensitive=True),
            Task(id="t-visible-1", title="普通任务1", project_id="p-visible-1"),
            Task(id="t-visible-2", title="普通任务2", project_id="p-visible-2"),
            Task(id="t-sensitive", title="敏感任务", project_id="p-sensitive"),
            Task(id="t-unbound", title="未归属任务", project_id=None),
            Note(id="n-visible", content="普通纸条", project_id="p-visible-1"),
            Note(id="n-sensitive", content="敏感纸条", project_id="p-sensitive"),
            Note(id="n-unbound", content="未归属纸条", project_id=None),
        ])
        await db.commit()

        # ① 项目级：普通身份可见 = sensitive == False
        visible_projects = set((await db.execute(
            select(Project.id).where(visible_projects_clause())
        )).scalars().all())
        assert visible_projects == {"p-visible-1", "p-visible-2"}

        # ② 子查询助手：可见/不可见 id 集互为补集
        assert set((await db.execute(visible_project_ids())).scalars().all()) == {
            "p-visible-1", "p-visible-2"}
        assert set((await db.execute(hidden_project_ids())).scalars().all()) == {"p-sensitive"}

        # ③ 子表条件：直接拼进既有 where(...)
        task_rows = set((await db.execute(
            select(Task.id).where(visible_child_clause(Task))
        )).scalars().all())
        assert task_rows == {"t-visible-1", "t-visible-2", "t-unbound"}
        note_rows = set((await db.execute(
            select(Note.id).where(visible_child_clause(Note))
        )).scalars().all())
        assert note_rows == {"n-visible", "n-unbound"}

        # ④ 与 notin_(hidden_project_ids()) 写法等价（两种形态互相钉住）
        alternate = set((await db.execute(
            select(Task.id).where(or_(
                Task.project_id.is_(None),
                Task.project_id.notin_(hidden_project_ids()),
            ))
        )).scalars().all())
        assert alternate == task_rows

        # ⑤ 也接受"直接传列"形态（列名不是 project_id 的表，如 insights.target_project_id）
        by_column = set((await db.execute(
            select(Task.id).where(visible_child_clause(Task.project_id))
        )).scalars().all())
        assert by_column == task_rows