"""读侧令牌开关（`TRIDEA_REQUIRE_READ_TOKEN`）—— 默认关闭 + fail-closed 契约。

卡 task-2 / 方案 B（敏感独立空间）。本文件验证的全部是不变量：

1. **默认关闭**：开关未设/关闭值 ⇒ 无令牌 GET 200（与改动前逐字相同）；
2. **打开后**：`/api/**` GET/HEAD 缺/错令牌 401，detail 与写路径**逐字一致**；
3. **fail-closed**：开关开着但 `TRIDEA_TOKEN` 未配置 ⇒ 503 + error 日志，
   任意请求头都**不能**让它放行（这条是"没有退化成开放读"的证据）；
4. **豁免恰好三条健康端点**（含 fail-closed 下仍 200）；OPTIONS 预检不被拦；
5. 非 `/api` 路径（静态资源 / SPA）不受影响；
6. 写路径语义不变（仍由 `require_write_token` 判，401 detail 同源）；
7. 开关**每次请求重读 env**（同一 app 实例可在测试里反复切换，不需要重建 app）。

库：ASGI transport + 临时 SQLite（`tmp_path`），**不连任何现役服务/生产库**。
"""
from __future__ import annotations

import logging

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TOKEN = "synthetic-read-token"
AUTH = {"X-Tridea-Token": TOKEN}
DETAIL_401 = "Missing or invalid X-Tridea-Token"
DETAIL_503 = "Read token required but TRIDEA_TOKEN is not configured"

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def api(tmp_path, monkeypatch):
    """注册好的 app + ASGI client + 临时库；每个用例都把开关/令牌清到基线。"""
    import app.models  # noqa: F401  —— 让 Base.metadata 认识全部表
    from app import config
    from app import read_auth
    from app.database import Base, get_db
    from app.main import app

    # 基线：开关关、令牌未配、日志 once 标记清零（否则"每进程一次"会跨用例泄漏）。
    monkeypatch.delenv("TRIDEA_REQUIRE_READ_TOKEN", raising=False)
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    monkeypatch.setattr(config.settings, "TRIDEA_TOKEN", None)
    read_auth.reset_read_auth_state()

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'read-auth.sqlite').as_posix()}"
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def isolated_db():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, isolated_db)
    try:
        # ASGITransport 不跑 lifespan ⇒ 不起后台循环 / 不碰真实库（与写边界用例同法）。
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://tridea.test",
            trust_env=False,
        ) as client:
            yield client
    finally:
        read_auth.reset_read_auth_state()
        await engine.dispose()


class _HealthProbeStub:
    """健康端点只读、不碰库：替换探针，让三段路径都稳定返回 ok。"""

    def diagnostics(self, db_path, platform, linux=None):
        return {"state": "ok", "why": "fixture"}

    def readiness(self, db_path, platform, linux=None):
        return {"state": "ok", "why": "fixture"}


def _use_health_stub(monkeypatch):
    from app import main as main_module

    monkeypatch.setattr(main_module, "_health_probe", _HealthProbeStub())


# ── 1. 默认关闭：读行为逐字不变 ────────────────────────────────────────────────


async def test_switch_absent_keeps_reads_open(api):
    """没有这个 env 时：无令牌 GET 200 —— 普通实例（8010）行为零变化。"""
    client = api
    r = await client.get("/api/tasks")
    assert r.status_code == 200
    assert r.json() == {"items": [], "total": 0}


async def test_switch_off_with_write_token_configured_still_open_reads(api, monkeypatch):
    """写令牌已配置 + 读开关关闭 ⇒ 读仍免 token（旧的"读免 token"契约不动）。"""
    client = api
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)
    assert (await client.get("/api/tasks")).status_code == 200


@pytest.mark.parametrize("value", ["0", "false", "off", "no", ""])
async def test_falsy_switch_values_keep_reads_open(api, monkeypatch, value):
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", value)
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)
    assert (await client.get("/api/tasks")).status_code == 200


# ── 2. 打开后：401 且 detail 与写路径逐字一致 ─────────────────────────────────


@pytest.mark.parametrize("value", ["1", "true", "on", "TRUE", "On", " true "])
async def test_truthy_switch_values_require_token(api, monkeypatch, value):
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", value)
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)

    missing = await client.get("/api/tasks")
    assert missing.status_code == 401
    assert missing.json() == {"detail": DETAIL_401}

    wrong = await client.get("/api/tasks", headers={"X-Tridea-Token": "wrong-token"})
    assert wrong.status_code == 401
    assert wrong.json() == {"detail": DETAIL_401}

    ok = await client.get("/api/tasks", headers=AUTH)
    assert ok.status_code == 200 and ok.json() == {"items": [], "total": 0}


async def test_read_401_detail_is_identical_to_write_path(api, monkeypatch):
    """机械断言：读路径与写路径的 401 body **完全相等**（同一个 detail 字面量）。"""
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)

    read_401 = await client.get("/api/tasks")
    write_401 = await client.post("/api/tasks", json={"title": "fixture"})
    assert read_401.status_code == write_401.status_code == 401
    assert read_401.json() == write_401.json() == {"detail": DETAIL_401}


async def test_token_from_settings_fallback_also_accepted(api, monkeypatch):
    """令牌来源复用 `_expected_token()`：env 没配时回落 Settings 字段（同写路径）。"""
    from app import config

    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")
    monkeypatch.setattr(config.settings, "TRIDEA_TOKEN", TOKEN)
    assert (await client.get("/api/tasks")).status_code == 401
    assert (await client.get("/api/tasks", headers=AUTH)).status_code == 200


# ── 3. fail-closed：开关开但没配令牌 ⇒ 503，绝不开放 ─────────────────────────


async def test_fail_closed_when_switch_on_without_token(api, monkeypatch, caplog):
    """开关开着、TRIDEA_TOKEN 未配置 ⇒ 受保护读一律 503 + 一条 error（不是 200）。"""
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")
    # 已由 fixture 清掉 TRIDEA_TOKEN（env 与 Settings 字段都为 None）
    caplog.set_level(logging.WARNING, logger="tridea.read_auth")

    denied = await client.get("/api/tasks")
    assert denied.status_code == 503, denied.text
    assert denied.json() == {"detail": DETAIL_503}
    assert denied.status_code != 200  # 显式：没有退化成"没人校验所以放行"

    # 带任意令牌头也不能放行：没有配置可供比对 ⇒ 不能凭"有头"就信任。
    for bogus in ("", "anything", TOKEN):
        r = await client.get("/api/tasks", headers={"X-Tridea-Token": bogus})
        assert r.status_code == 503 and r.json() == {"detail": DETAIL_503}

    errors = [rec for rec in caplog.records
              if rec.name == "tridea.read_auth" and rec.levelno == logging.ERROR]
    assert len(errors) == 1, [rec.getMessage() for rec in errors]
    assert "read token required but TRIDEA_TOKEN is not configured" in errors[0].getMessage()

    # 每进程一次：继续命中仍 503，但不重复刷 error。
    assert (await client.get("/api/tasks")).status_code == 503
    errors_again = [rec for rec in caplog.records
                    if rec.name == "tridea.read_auth" and rec.levelno == logging.ERROR]
    assert len(errors_again) == 1


async def test_fail_closed_still_allows_health_and_non_api_paths(api, monkeypatch):
    """fail-closed 只关业务读：健康端点与非 /api 路径不受本开关影响。"""
    _use_health_stub(monkeypatch)
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")
    for path in ("/api/health", "/api/health/live", "/api/health/ready"):
        assert (await client.get(path)).status_code == 200, path
    # 非 /api：静态资源 / SPA 路由不归本中间件管（测试里无前端挂载 ⇒ 404 而非 503/401）
    root = await client.get("/")
    assert root.status_code == 404, root.text


# ── 4. 豁免与预检 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("configured", [False, True], ids=["fail-closed", "token-configured"])
async def test_health_endpoints_exempt(api, monkeypatch, configured):
    _use_health_stub(monkeypatch)
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")
    if configured:
        monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)
    for path in ("/api/health", "/api/health/live", "/api/health/ready"):
        r = await client.get(path)
        assert r.status_code == 200, (path, r.status_code, r.text)
        assert DETAIL_401 not in r.text and DETAIL_503 not in r.text


async def test_exempt_paths_are_exactly_the_three_health_routes():
    """豁免清单**精确且仅这三条**：任何时候多一条都是未授权读面扩大。"""
    from app.read_auth import EXEMPT_PATHS

    assert EXEMPT_PATHS == {"/api/health", "/api/health/live", "/api/health/ready"}


async def test_exemption_is_exact_match_not_prefix(api, monkeypatch):
    """`/api/healthz` 不是健康端点 ⇒ 必须被管（fail-closed 下 503，不是 404/200）。"""
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")
    assert (await client.get("/api/healthz")).status_code == 503


async def test_options_preflight_not_blocked(api, monkeypatch):
    """CORS 预检（OPTIONS）不要求令牌：否则浏览器跨源读会被挡在预检上。"""
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")   # 故意不配 TRIDEA_TOKEN（最严情形）
    preflight = await client.options("/api/tasks", headers={
        "Origin": "null",
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "x-tridea-token",
    })
    assert preflight.status_code == 200, preflight.text
    assert "access-control-allow-origin" in preflight.headers


async def test_401_response_carries_cors_headers(api, monkeypatch):
    """中间件在 CORS **内层**：读鉴权失败的 401 也带 CORS 头。

    Electron file://（Origin: null）与 vite dev 跨源调用要靠这个头才读得到错误体；
    若把本中间件注册到 CORS 外层，这条会红。
    """
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)
    r = await client.get("/api/tasks", headers={"Origin": "null"})
    assert r.status_code == 401
    assert "access-control-allow-origin" in r.headers


def test_middleware_is_wired_into_the_registered_app():
    """接线机械断言：注册表里真的有它，而不是"写了模块没人用"。"""
    from app.main import app
    from app.read_auth import ReadTokenMiddleware

    assert any(mw.cls is ReadTokenMiddleware for mw in app.user_middleware)


def test_scope_with_root_path_prefix_is_still_guarded():
    """反向代理前缀（uvicorn `--root-path /vault`）下 scope["path"] 形如 `/vault/api/tasks`。

    uvicorn 会把 root_path 拼进 `scope["path"]`（Starlette 路由再剥掉）⇒ 本中间件必须同法，
    否则 `--root-path` 部署会把所有受保护读漏过去。纯函数级断言（httpx 的 ASGITransport
    不会模拟这种拼接）。
    """
    from app.read_auth import is_guarded_request

    def scope(method, path, root_path):
        return {"type": "http", "method": method, "path": path, "root_path": root_path}

    assert is_guarded_request(scope("GET", "/vault/api/tasks", "/vault")) is True
    assert is_guarded_request(scope("HEAD", "/vault/api/tasks", "/vault")) is True
    assert is_guarded_request(scope("GET", "/vault/api/health", "/vault")) is False
    assert is_guarded_request(scope("GET", "/vault/assets/app.js", "/vault")) is False
    assert is_guarded_request(scope("GET", "/tasks", "/vault")) is False
    # root_path 为空时（常规部署）行为不变
    assert is_guarded_request(scope("GET", "/api/tasks", "")) is True


# ── 5. HEAD 也被管；带对令牌则交回路由 ───────────────────────────────────────


async def test_head_requests_are_guarded(api, monkeypatch):
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)
    assert (await client.head("/api/tasks")).status_code == 401
    # 带对令牌 ⇒ 交回路由（本仓读端点是 GET-only，故 HEAD 得到 405，而不是被中间件拦）
    passed = await client.head("/api/tasks", headers=AUTH)
    assert passed.status_code == 405, passed.text


# ── 6. 写路径语义不变 ────────────────────────────────────────────────────────


async def test_write_path_semantics_unchanged(api, monkeypatch):
    client = api
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)

    # 开关关：写仍由 require_write_token 判 401
    assert (await client.post("/api/tasks", json={"title": "a"})).status_code == 401
    assert (await client.post("/api/tasks", json={"title": "b"}, headers=AUTH)).status_code == 201

    # 开关开：写路径不受读中间件影响（POST 不在本中间件作用域）
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")
    assert (await client.post("/api/tasks", json={"title": "c"})).status_code == 401
    created = await client.post("/api/tasks", json={"title": "d"}, headers=AUTH)
    assert created.status_code == 201
    # 同一把令牌读也通
    assert (await client.get("/api/tasks", headers=AUTH)).status_code == 200


# ── 7. 开关是"每次请求重读"，同一 app 实例可切换 ─────────────────────────────


async def test_switch_is_reread_per_request_without_rebuilding_app(api, monkeypatch):
    """卡面要求：不能只在 import 期读一次 env（否则测试无法切换、运维语义也不对）。"""
    client = api
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)

    assert (await client.get("/api/tasks")).status_code == 200       # off
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "1")
    assert (await client.get("/api/tasks")).status_code == 401       # on
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "0")
    assert (await client.get("/api/tasks")).status_code == 200       # off again
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "on")
    assert (await client.get("/api/tasks", headers=AUTH)).status_code == 200  # on + token


# ── 8. 不认识的字面量：按关闭 + 至少一条 warning（不许静默） ─────────────────


async def test_unrecognized_switch_value_stays_off_but_warns(api, monkeypatch, caplog):
    client = api
    monkeypatch.setenv("TRIDEA_REQUIRE_READ_TOKEN", "yes")
    caplog.set_level(logging.WARNING, logger="tridea.read_auth")

    assert (await client.get("/api/tasks")).status_code == 200
    warnings = [rec for rec in caplog.records
                if rec.name == "tridea.read_auth" and rec.levelno == logging.WARNING]
    assert len(warnings) == 1, [rec.getMessage() for rec in warnings]
    assert "TRIDEA_REQUIRE_READ_TOKEN" in warnings[0].getMessage()