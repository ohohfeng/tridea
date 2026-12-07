"""工作监控契约；仅用合成库和薄 ASGI 应用，不启动 lifespan 或访问在线服务。

独立运行示例：先把 TMP/TEMP、TRIDEA_DB_PATH、TRIDEA_DOCS_OUTPUT_DIR 指向隔离目录，
再用 pytest --basetemp <隔离目录>/pytest tests/test_work_monitor_status.py。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    # 在任何 app import 前设置路径。薄 app 不导入 app.main，不跑迁移/调度/文件巡检。
    monkeypatch.setenv("TRIDEA_DB_PATH", str(tmp_path / "unused-global.db"))
    monkeypatch.setenv("TRIDEA_DOCS_OUTPUT_DIR", str(tmp_path / "generated"))
    monkeypatch.setenv("TRIDEA_TOKEN", "")
    monkeypatch.setenv("TRIDEA_ACTOR_BINDING_MODE", "off")
    monkeypatch.delenv("TRIDEA_ACTOR_ALLOWLIST", raising=False)
    monkeypatch.delenv("TRIDEA_TOKEN_ACTOR", raising=False)

    import app.models  # noqa: F401
    from app.api import tasks_ext
    from app.api.work import agent_router, work_router
    from app.config import settings
    from app.database import Base, get_db

    monkeypatch.setattr(settings, "TRIDEA_TOKEN", None)
    tasks_ext.reset_actor_binding_cache()
    application = FastAPI()
    application.include_router(work_router)
    application.include_router(agent_router)

    @asynccontextmanager
    async def isolated():
        engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'monitor.db').as_posix()}")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async def get_isolated_db():
            async with sessions() as db:
                yield db

        application.dependency_overrides[get_db] = get_isolated_db
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application), base_url="http://isolated.test"
            ) as client:
                yield client, sessions, application
        finally:
            application.dependency_overrides.clear()
            await engine.dispose()
            tasks_ext.reset_actor_binding_cache()

    return isolated


async def snapshot(sessions):
    """所有业务表逐列回读；拒绝请求不能连带改变租约、结果或 activity。"""
    from app.database import Base

    async with sessions() as db:
        return {
            table.name: (await db.execute(select(table))).mappings().all()
            for table in Base.metadata.sorted_tables
        }


async def seed_guarded_work(sessions):
    from app.models.work import WorkItem, WriterLease
    from app.services.writer_lease import LEASE_ID

    async with sessions() as db:
        db.add_all([
            WorkItem(id="pending", work_type="triage", target_type="note", target_id="p"),
            WorkItem(id="running", work_type="triage", target_type="note", target_id="r",
                     status="running", lease_by="agent:owner",
                     lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)),
            WriterLease(id=LEASE_ID, holder="agent:owner", epoch="synthetic-epoch",
                        acquired_at=datetime.now(timezone.utc),
                        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5)),
        ])
        await db.commit()


WRITES = [
    ("/api/work/enqueue", {"target_type": "note", "target_id": "new", "work_type": "triage"}),
    ("/api/work/pending/claim", {"by": "agent:owner"}),
    ("/api/work/running/complete", {"by": "agent:owner", "result": "changed"}),
    ("/api/work/running/fail", {"error": "changed"}),
    ("/api/agent/acquire", {"name": "agent:owner", "ttl": 600}),
    ("/api/agent/release", {"name": "agent:owner"}),
]


def test_stats_group_full_database_beyond_200_and_preserve_list_contract(monitor):
    async def check():
        from app.constants import WORK_STATUSES
        from app.models.work import WorkItem

        async with monitor() as (client, sessions, _):
            expected = {status: 0 for status in WORK_STATUSES}
            expected.update(done=230, pending=23, running=4, legacy_unknown=7)
            async with sessions() as db:
                for status, count in expected.items():
                    db.add_all([
                        WorkItem(id=f"{status}-{i}", work_type="triage" if i % 2 else "advisor",
                                 target_type="note", target_id=f"synthetic-{i}", status=status,
                                 lease_by="agent:expired" if status == "running" else None,
                                 lease_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                                 result="private-payload-must-not-appear-in-stats")
                        for i in range(count)
                    ])
                await db.commit()
            before = await snapshot(sessions)
            stats = await client.get("/api/work/stats")
            assert stats.status_code == 200, stats.text
            assert stats.json() == {"by_status": expected, "total": 264}
            assert "private-payload" not in stats.text
            # 历史 total 仍指本批行数；全库数只能从 stats 取。
            bounded = (await client.get("/api/work", params={"limit": 9999})).json()
            assert bounded["total"] == len(bounded["items"]) == 200
            done = (await client.get("/api/work", params={"status": "done", "limit": 9999})).json()
            assert done["total"] == len(done["items"]) == 200
            assert all(item["status"] == "done" for item in done["items"])
            pending = (await client.get("/api/work", params={"status": "pending", "limit": 7})).json()
            assert pending["total"] == len(pending["items"]) == 7
            assert all(item["status"] == "pending" for item in pending["items"])
            typed = (await client.get("/api/work", params={"status": "pending", "type": "advisor"})).json()
            assert typed["total"] == 12
            assert all(item["status"] == "pending" and item["work_type"] == "advisor" for item in typed["items"])
            for params in ({"status": "unknown"}, {"status": ""}, {"limit": 0}, {"page": 2}):
                assert (await client.get("/api/work", params=params)).status_code == 422
            for params in ({"limit": 1}, {"status": "done"}, {"type": "triage"}):
                assert (await client.get("/api/work/stats", params=params)).status_code == 422
            assert await snapshot(sessions) == before  # GET 不回收过期租约，也不写 activity。

    asyncio.run(check())


def test_empty_stats_have_all_six_zeroes_and_reads_need_no_token(monitor, monkeypatch):
    async def check():
        from app.constants import WORK_STATUSES

        monkeypatch.setenv("TRIDEA_TOKEN", "synthetic-test-secret")
        async with monitor() as (client, sessions, _):
            # fixture 的开放模式重置之后再设置，仅为本进程合成请求。
            monkeypatch.setenv("TRIDEA_TOKEN", "synthetic-test-secret")
            before = await snapshot(sessions)
            result = await client.get("/api/work/stats")
            assert result.status_code == 200
            assert result.json() == {"by_status": {s: 0 for s in WORK_STATUSES}, "total": 0}
            assert (await client.get("/api/work")).json() == {"items": [], "total": 0}
            for url in ("/api/agent/status", "/api/agent/status?raw=true", "/api/agent/policy"):
                response = await client.get(url)
                assert response.status_code == 200, response.text
                if "status" in url:
                    assert "epoch" not in response.json()
            assert await snapshot(sessions) == before

    asyncio.run(check())


@pytest.mark.parametrize("header", [None, "wrong-synthetic-secret"])
def test_all_writes_reject_missing_or_wrong_token_without_any_mutation(monitor, monkeypatch, header):
    async def check():
        async with monitor() as (client, sessions, _):
            monkeypatch.setenv("TRIDEA_TOKEN", "synthetic-test-secret")
            await seed_guarded_work(sessions)
            before = await snapshot(sessions)
            headers = {} if header is None else {"X-Tridea-Token": header}
            for url, body in WRITES:
                response = await client.post(url, json=body, headers=headers)
                assert response.status_code == 401, (url, response.status_code, response.text)
                assert await snapshot(sessions) == before, url

    asyncio.run(check())


def test_each_actual_write_has_explicit_shared_dependency(monitor):
    async def check():
        from app.api.tasks_ext import require_write_token

        from app.api.work import agent_router, work_router

        async with monitor() as (_, __, application):
            # 新版 FastAPI include_router 可保留为路由组，直接检查实际注册源。
            writes = [route for router in (work_router, agent_router) for route in router.routes
                      if isinstance(route, APIRoute) and route.methods & {"POST", "PUT", "PATCH", "DELETE"}]
            assert {route.path for route in writes} == {
                "/api/work/enqueue", "/api/work/{work_id}/claim", "/api/work/{work_id}/complete",
                "/api/work/{work_id}/fail", "/api/agent/acquire", "/api/agent/release",
            }
            for route in writes:
                assert any(dep.call is require_write_token for dep in route.dependant.dependencies), route.path

    asyncio.run(check())


@pytest.mark.parametrize("mode,expected", [("enforce", 422), ("warn", 200), ("off", 200)])
def test_declared_identity_uses_existing_binding_modes(monitor, monkeypatch, mode, expected):
    async def check():
        from app.api.tasks_ext import reset_actor_binding_cache

        async with monitor() as (client, sessions, _):
            monkeypatch.setenv("TRIDEA_TOKEN", "synthetic-test-secret")
            monkeypatch.setenv("TRIDEA_ACTOR_BINDING_MODE", mode)
            monkeypatch.setenv("TRIDEA_ACTOR_ALLOWLIST", "agent:bound,agent:owner")
            monkeypatch.setenv("TRIDEA_TOKEN_ACTOR", "agent:bound")
            reset_actor_binding_cache()
            client.headers["X-Tridea-Token"] = "synthetic-test-secret"
            await seed_guarded_work(sessions)
            before = await snapshot(sessions)
            # name 不能旁路身份绑定；by 沿用共享依赖的现有校验。
            for url, body in (WRITES[4], WRITES[5], WRITES[1], WRITES[2]):
                response = await client.post(url, json=body)
                assert response.status_code == expected, (mode, url, response.status_code, response.text)
                if expected == 422:
                    assert response.json()["detail"]["error"] == "actor_mismatch", response.text
                    assert await snapshot(sessions) == before, url
            if mode == "enforce":
                matching = await client.post("/api/work/pending/claim", json={"by": "agent:bound"})
                assert matching.status_code == 200, matching.text
                done = await client.post("/api/work/pending/complete", json={"by": "agent:bound"})
                assert done.status_code == 200, done.text
                acq = await client.post("/api/agent/acquire", json={
                    "name": "agent:bound", "takeover_reason": "synthetic test"})
                assert acq.status_code == 200, acq.text
                assert acq.json()["acquired"] is True
                rel = await client.post("/api/agent/release", json={"name": "agent:bound"})
                assert rel.status_code == 200 and rel.json()["released"] is True

    asyncio.run(check())


@pytest.mark.parametrize("with_token", [False, True])
def test_open_or_authenticated_mode_preserves_write_contracts(monitor, monkeypatch, with_token):
    async def check():
        async with monitor() as (client, sessions, _):
            if with_token:
                monkeypatch.setenv("TRIDEA_TOKEN", "synthetic-test-secret")
                client.headers["X-Tridea-Token"] = "synthetic-test-secret"
            created = await client.post("/api/work/enqueue", json=WRITES[0][1])
            assert created.status_code == 201, created.text
            work_id = created.json()["id"]
            assert (await client.post(f"/api/work/{work_id}/claim", json={"by": "agent:owner"})).status_code == 200
            assert (await client.post(f"/api/work/{work_id}/fail", json={"error": "retry"})).status_code == 200
            assert (await client.post(f"/api/work/{work_id}/claim", json={"by": "agent:owner"})).status_code == 200
            result = await client.post(f"/api/work/{work_id}/complete", json={"by": "agent:owner", "result": "done"})
            assert result.status_code == 200 and result.json()["status"] == "done"
            acq = await client.post("/api/agent/acquire", json={"name": "agent:owner"})
            assert acq.status_code == 200 and acq.json()["epoch"]
            rel = await client.post("/api/agent/release", json={"name": "agent:owner"})
            assert rel.status_code == 200 and rel.json() == {"released": True}
            assert (await client.post("/api/work/missing/claim", json={"by": "agent:owner"})).status_code == 404
            assert (await client.post("/api/agent/release", json={"name": "agent:owner"})).status_code == 409

    asyncio.run(check())
