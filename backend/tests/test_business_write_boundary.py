"""Business write boundary on the registered application, never a live server."""

import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TOKEN = "synthetic-business-write-token"
AUTH = {"X-Tridea-Token": TOKEN}

# One valid JSON shape per audited writer (None = no body). Path parameters are
# concretized to fixture IDs below. New endpoints must be classified explicitly.
WRITES = {
    ("POST", "/api/notes"): {"content": "new note", "embed_api_key": "fixture-key"},
    ("POST", "/api/notes/judge"): {"by": "human", "items": [{"note_id": "note", "priority": 1}]},
    ("PATCH", "/api/notes/{note_id}"): {"content": "revised note", "embed_api_key": "fixture-key"},
    ("DELETE", "/api/notes/{note_id}"): None,
    ("POST", "/api/notes/{note_id}/restore"): None,
    ("POST", "/api/combos/generate"): {"parent_ids": ["note", "other-note"]},
    ("POST", "/api/combos/auto-trigger"): None,
    ("PATCH", "/api/combos/{combo_id}"): {"category": "creative"},
    ("POST", "/api/ai/specs/ingest"): {"name": "fixture", "spec_markdown": "# Fixture", "by": "agent:fixture"},
    ("PUT", "/api/ai/specs/{spec_id}/ingest"): {"name": "fixture", "spec_markdown": "# Fixture", "by": "agent:fixture"},
    ("POST", "/api/ai/recommend"): {"prompt": "fixture recommendation"},
    ("POST", "/api/ai/test-llm"): {"target": "embed", "model": "fixture", "api_key": "fixture-key", "base_url": "https://provider.invalid/v1"},
    ("PATCH", "/api/ai/specs/{spec_id}"): {"user_prompt": "updated"},
    ("DELETE", "/api/ai/specs/{spec_id}"): None,
    ("POST", "/api/ai/specs/{spec_id}/regenerate"): {"prompt": "fixture regeneration"},
    ("POST", "/api/jobs/{job_id}/cancel"): None,
    ("POST", "/api/jobs/{job_id}/retry"): None,
    ("PUT", "/api/settings/schedule"): {"enabled": True, "search_engines": ["wikipedia"]},
    ("POST", "/api/projects"): {"name": "other project"},
    ("PATCH", "/api/projects/{project_id}"): {"direction": "updated"},
    ("POST", "/api/tasks"): {"title": "new task", "source": "agent:fixture"},
    ("PATCH", "/api/tasks/{task_id}"): {"title": "updated task"},
    ("POST", "/api/tasks/{task_id}/done"): {"note": "completed"},
    ("POST", "/api/tasks/{task_id}/note"): {"note": "progress"},
    ("POST", "/api/tasks/{task_id}/review"): {"checked_by": "agent:reviewer", "check_method": "test"},
    ("POST", "/api/tasks/{task_id}/steps"): {"title": "new step"},
    ("PATCH", "/api/tasks/steps/{step_id}"): {"status": "in_progress"},
    ("PATCH", "/api/lineage/{node_id}"): {"title": "new title"},
    ("POST", "/api/lineage/{node_id}/revive"): {"actor": "human", "note": "revive"},
    ("POST", "/api/lineage/{node_id}/merge"): {"actor": "human", "note": "merge"},
    ("POST", "/api/lineage/{node_id}/fork"): {"actor": "human", "note": "fork"},
    ("POST", "/api/insights"): {"title": "new insight", "writer": "human", "model": "fixture", "confidence": 0.8, "evidence": ["note"]},
    ("POST", "/api/insights/{insight_id}/adopt"): {"note": "adopt"},
    ("POST", "/api/insights/{insight_id}/to_task"): {"note": "plan"},
    ("POST", "/api/insights/{insight_id}/dismiss"): {"note": "dismiss"},
    ("POST", "/api/insights/{insight_id}/revise"): {"note": "revise", "title": "update"},
    ("POST", "/api/work/enqueue"): {"target_type": "note", "target_id": "note", "work_type": "triage"},
    ("POST", "/api/work/{work_id}/claim"): {"by": "agent:fixture"},
    ("POST", "/api/work/{work_id}/complete"): {"by": "agent:fixture", "result": "done"},
    ("POST", "/api/work/{work_id}/fail"): {"error": "fixture failure"},
    ("POST", "/api/agent/acquire"): {"name": "agent:fixture"},
    ("POST", "/api/agent/release"): {"name": "agent:fixture"},
    ("POST", "/api/projects/{pid}/requirements"): {"verbatim": "fixture", "source": "user-original", "by": "human"},
    ("PATCH", "/api/requirements/{entry_id}/status"): {"status": "sunk", "by": "human"},
    ("POST", "/api/files/scan"): None,
    ("POST", "/api/files/index-paths"): {"paths": [], "by": "agent:fixture"},
    ("POST", "/api/files/{location_id}/decide"): {"action": "keep"},
    ("POST", "/api/files/decide-batch"): {"ids": ["file"], "action": "keep"},
    ("POST", "/api/files/path-rules"): {"name_pattern": "fixture.txt", "verdict": "ask"},
    ("POST", "/api/files/roots"): {"host_root": "{temp_root}"},
    ("PATCH", "/api/files/roots/{root_id}"): {"enabled": False},
    ("DELETE", "/api/files/roots/{root_id}"): None,
    ("POST", "/api/files/{location_id}/vision"): {},
    ("POST", "/api/files/approval-batches"): {"location_ids": ["file"]},
    ("POST", "/api/files/approval-batches/{batch_id}/close"): None,
}

EXEMPTIONS = {
    ("POST", "/api/combos/demand"): "Existing semantic read: no writes/jobs/chat; up to one configured embedding call.",
    ("GET", "/api/ai/specs/reqpack"): "Existing CLI read handoff: only its mandatory reqpack_issued audit row is written.",
}

NEW_READS = {("GET", "/api/work/stats"), ("GET", "/api/health/live"), ("GET", "/api/health/ready")}


def test_registered_routes_classify_each_business_write():
    from app.api.tasks_ext import require_write_token
    from app.main import app

    def api_routes(router):
        for route in router.routes:
            if hasattr(route, "dependant"):
                yield route
            elif hasattr(route, "original_router"):
                # FastAPI's lazy include_router keeps APIRoutes in original_router.
                yield from api_routes(route.original_router)

    def has_gate(dep):
        return dep.call is require_write_token or any(has_gate(child) for child in dep.dependencies)

    registered = {(method, r.path): has_gate(r.dependant)
                  for r in api_routes(app) if r.path.startswith("/api/")
                  for method in r.methods}
    documented = {(method.upper(), path) for path, methods in app.openapi()["paths"].items()
                  if path.startswith("/api/") for method in methods}
    assert registered.keys() == documented  # independent check against the actual mounted operation list
    assert NEW_READS <= registered.keys()
    assert EXEMPTIONS.keys() <= registered.keys()
    unsafe_methods = {key for key in registered if key[0] not in {"GET", "HEAD", "OPTIONS"}}
    assert unsafe_methods - EXEMPTIONS.keys() == WRITES.keys()
    gated = {key for key, has_token in registered.items() if has_token}
    assert gated == WRITES.keys(), {"missing_gates": sorted(WRITES.keys() - gated),
                                    "unexpected_gates": sorted(gated - WRITES.keys())}


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def isolated_api(tmp_path, monkeypatch):
    from app import config
    from app.ai import llm
    from app.api import tasks_ext
    from app.database import Base, get_db
    from app.main import app

    fixture_root = tmp_path / "files"
    fixture_root.mkdir()
    monkeypatch.setenv("TRIDEA_FILE_SCAN_BASE", str(fixture_root))
    monkeypatch.setenv("TRIDEA_ISSUE_INDEX", str(tmp_path / "absent-index.json"))
    monkeypatch.setenv("TRIDEA_ACTOR_BINDING_MODE", "off")
    for name in ("TRIDEA_TOKEN", "TRIDEA_ACTOR_ALLOWLIST", "TRIDEA_TOKEN_ACTOR",
                 "TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config.settings, "TRIDEA_TOKEN", None)
    monkeypatch.setattr(config.settings, "OPENAI_API_KEY", None)
    monkeypatch.setattr(config.settings, "DOCS_OUTPUT_DIR", str(fixture_root))
    monkeypatch.setattr(config, "_SEARCH_ENGINES_CACHE", ["github"])
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)

    def fake_provider(request):
        outbound.append(request.url.path)
        return httpx.Response(200, json={"data": [{"embedding": [1.0, 0.0]}]})

    async def no_external_http(_transport, _request):
        pytest.fail("The write boundary fixture must not use a real outbound transport")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_external_http)
    outbound = []
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'business.sqlite').as_posix()}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def isolated_db():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, isolated_db)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(fake_provider), trust_env=False) as provider:
            monkeypatch.setattr(llm, "get_shared_http_client", lambda: provider)
            # ASGITransport does not run lifespan or start jobs, listeners, or an executor.
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://tridea.test", trust_env=False) as client:
                yield client, sessions, engine, fixture_root, outbound
    finally:
        await engine.dispose()


async def seed_writes(sessions, root):
    from app.models.app_spec import AppSpec
    from app.models.combo import Combo
    from app.models.file_scan import FileEntry, FileLocation, ScanRoot
    from app.models.insight import Insight
    from app.models.job import Job
    from app.models.lineage import LineageNode
    from app.models.note import Note
    from app.models.project import Project
    from app.models.requirement import RequirementEntry
    from app.models.task import Task
    from app.models.task_step import TaskStep
    from app.models.work import WorkItem

    text = root / "fixture.txt"
    text.write_bytes(b"fixture document")
    spec = root / "generated-spec.md"
    spec.write_bytes(b"# original fixture")
    async with sessions() as db:
        db.add_all([
            Project(id="project", name="fixture project", slug="fixture-project"),
            Note(id="note", content="fixture note"), Note(id="deleted-note", content="deleted fixture", is_active=False),
            Note(id="other-note", content="other fixture"), Combo(id="combo", content="fixture combo"),
            Task(id="task", title="fixture task"), TaskStep(id="step", task_id="task", seq=1, title="fixture step"),
            AppSpec(id="spec", name="fixture spec", spec_markdown="# fixture", doc_path=str(spec)),
            LineageNode(id="node", node_type="fork", note="fixture", actor="human", is_mainline=False),
            Insight(id="insight", title="fixture insight", evidence=["note"]),
            Job(id="queued-job", job_type="fixture"), Job(id="failed-job", job_type="fixture", status="failed"),
            RequirementEntry(id=1, project_id="project", source="user-original", verbatim="fixture text"),
            WorkItem(id="pending-work", work_type="triage", target_type="note", target_id="note"),
            WorkItem(id="running-work", work_type="triage", target_type="note", target_id="other-note",
                     status="running", lease_by="agent:fixture",
                     lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=2)),
            ScanRoot(id="root", host_root=str(root)),
            FileEntry(id="entry", sha256=hashlib.sha256(text.read_bytes()).hexdigest(),
                      size=text.stat().st_size, is_text=True, ext=".txt"),
            FileLocation(id="file", file_entry_id="entry", host_path=str(text), root_id="root",
                         rel_path=text.name, size=text.stat().st_size, mtime=text.stat().st_mtime,
                         origin_kind="user_file", status="indexed"),
        ])
        await db.commit()
    return spec


async def snapshot(sessions):
    from app.database import Base

    async with sessions() as db:
        return {table.name: (await db.execute(select(table).order_by(*table.primary_key))).all()
                for table in Base.metadata.sorted_tables}


def file_snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


async def test_missing_and_wrong_token_leave_no_side_effect(isolated_api, monkeypatch):
    client, sessions, engine, root, outbound = isolated_api
    await seed_writes(sessions, root)
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)
    before_rows, before_files = await snapshot(sessions), file_snapshot(root)
    data_changes = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_changes(_conn, _cur, statement, _params, _context, _many):
        verb = statement.lstrip().split()[0].upper()
        if verb in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            data_changes.append(verb)

    failures = []
    for (method, template), payload in WRITES.items():
        path = template.format(
            note_id="deleted-note" if template.endswith("/restore") else "note",
            combo_id="combo", spec_id="spec", job_id="failed-job" if template.endswith("/retry") else "queued-job",
            project_id="project", pid="project", task_id="task", step_id="step", node_id="node",
            insight_id="insight", entry_id=1, work_id="pending-work" if template.endswith("/claim") else "running-work",
            location_id="file", root_id="root", batch_id="fixture-batch",
        )
        if payload and payload.get("host_root") == "{temp_root}":
            payload = {"host_root": str(root / "new-root")}
        for headers in ({}, {"X-Tridea-Token": "wrong-fixture-token"}):
            r = await client.request(method, path, json=payload, headers=headers)
            if r.status_code != 401 or r.json() != {"detail": "Missing or invalid X-Tridea-Token"}:
                failures.append((method, template, "invalid" if headers else "missing", r.status_code))
    assert not failures, failures
    assert data_changes == []
    assert await snapshot(sessions) == before_rows
    assert file_snapshot(root) == before_files
    assert outbound == []


@pytest.mark.parametrize("configured", [False, True], ids=["local-open", "valid-token"])
async def test_writers_still_run_with_allowed_credentials(isolated_api, monkeypatch, configured):
    client, sessions, _, root, outbound = isolated_api
    spec = await seed_writes(sessions, root)
    if configured:
        monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)
        client.headers.update(AUTH)

    note = await client.post("/api/notes", json={"content": "fixture new note"})
    assert note.status_code == 201 and note.json()["content"] == "fixture new note"
    job = await client.post("/api/ai/recommend", json={"prompt": "fixture"})
    assert job.status_code == 202
    result = await client.get(f"/api/jobs/{job.json()['job_id']}", headers={"X-Tridea-Token": "wrong-fixture-token"})
    assert result.status_code == 200 and result.json()["status"] == "queued"
    req = await client.post("/api/projects/project/requirements", json=WRITES["POST", "/api/projects/{pid}/requirements"])
    assert req.status_code == 201
    write = await client.patch(f"/api/requirements/{req.json()['id']}/status", json={"status": "sunk", "by": "human"})
    assert write.status_code == 200 and write.json()["status"] == "sunk"
    llm = await client.post("/api/ai/test-llm", json=WRITES["POST", "/api/ai/test-llm"])
    assert llm.status_code == 200 and llm.json()["success"] is True
    assert outbound == ["/v1/embeddings"]
    deleted = await client.delete("/api/ai/specs/spec")
    assert deleted.json() == {"success": True, "deleted_file": True}
    assert not spec.exists()


async def test_audited_read_exceptions_and_widget_preflight(isolated_api, monkeypatch):
    client, sessions, _, root, outbound = isolated_api
    await seed_writes(sessions, root)
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)
    before = await snapshot(sessions)

    settings = await client.get("/api/settings/schedule")
    assert settings.status_code == 200 and not settings.json()["enabled"]
    demand = await client.post("/api/combos/demand", json={"demand": "fixture demand"})
    assert demand.status_code == 200 and demand.json()["budget"]["chat_calls"] == 0
    assert await snapshot(sessions) == before
    assert outbound == []  # fixture intentionally has no configured provider

    reqpack = await client.get("/api/ai/specs/reqpack", params={"project_id": "project"})
    assert reqpack.status_code == 200
    after = await snapshot(sessions)
    assert set(name for name in before if before[name] != after[name]) == {"activity_log"}
    assert len(after["activity_log"]) == len(before["activity_log"]) + 1
    audit = await client.get("/api/activity", params={"action": "reqpack_issued"})
    assert audit.json()["total"] == 1

    # Packaged Electron loads file://, whose browser Origin is opaque ('null').
    # The legacy CORS preflight must keep accepting its independent write header.
    preflight = await client.options("/api/notes", headers={
        "Origin": "null",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-tridea-token",
    })
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] in {"null", "*"}
    assert "x-tridea-token" in preflight.headers["access-control-allow-headers"].lower()
