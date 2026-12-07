"""外置复核公开链：真实 files router → decide → executor → GET 回执；仅 tiny 隔离文件。"""

import hashlib
import json
import os
import socket
import time
import uuid
from datetime import datetime, timedelta
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

RUNTIME_ROOT = Path(tempfile.mkdtemp(prefix="tridea-release-tests-"))
ACTOR = "agent:external-review-test"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def api(monkeypatch):
    root = RUNTIME_ROOT / uuid.uuid4().hex
    for name in ("tmp", "local", "roaming", "files", "pending"):
        (root / name).mkdir(parents=True)
    for name, value in {
        "TEMP": root / "tmp", "TMP": root / "tmp", "TMPDIR": root / "tmp",
        "HOME": root, "USERPROFILE": root, "LOCALAPPDATA": root / "local",
        "APPDATA": root / "roaming", "TRIDEA_DB_PATH": root / "unused-import.db",
        "TRIDEA_FILE_SCAN_BASE": root / "files", "TRIDEA_PENDING_DELETE_DIR": root / "pending",
        "TRIDEA_HOST_PREFIX": "", "TRIDEA_ACTOR_BINDING_MODE": "warn",
        "TRIDEA_TOKEN_ACTOR": ACTOR,
        "TRIDEA_ACTOR_ALLOWLIST": ACTOR + ",human",
    }.items():
        monkeypatch.setenv(name, str(value))
    for name in ("TRIDEA_SENSITIVE_TOKEN", "TRIDEA_PENDING_DELETE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)

    def no_network(*args, **kwargs):
        raise AssertionError("external review tests must not use network/LLM")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    import app.models  # noqa: F401
    from app.api import files, tasks_ext
    from app.config import settings
    from app.database import Base, get_db
    from app.services import file_executor

    monkeypatch.setattr(settings, "TRIDEA_TOKEN", "isolated-fixture-only")
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)
    engine = create_async_engine(f"sqlite+aiosqlite:///{(root / 'test.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def isolated_db():
        async with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(files.router)
    app.dependency_overrides[get_db] = isolated_db
    monkeypatch.setattr(file_executor, "async_session", sessions)
    monkeypatch.setattr(file_executor, "PENDING_DELETE_DIR", str(root / "pending"))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                    base_url="http://files.test", trust_env=False,
                                    headers={"X-Tridea-Token": "isolated-fixture-only"}) as client:
            yield client, sessions, root
    finally:
        await engine.dispose()


async def binary_review(api, name="reviewed.exe"):
    client, _, root = api
    source = root / "files" / name
    data = b"MZ\x00synthetic executable fixture\xff"
    source.write_bytes(data)
    old = time.time() - 20 * 86400
    os.utime(source, (old, old))
    result = await client.post("/api/files/index-paths", json={"paths": [str(source)], "by": ACTOR})
    assert result.status_code == 200, result.text
    item = result.json()["items"][0]
    sha = hashlib.sha256(data).hexdigest()
    review = {
        "version": 1,
        "items": [{
            "location_id": item["id"], "host_path": str(source).replace("\\", "/"),
            "sha256": sha, "size": len(data), "action": "delete",
            "reason": "已由现场版本与用户确认判定为过期无用备份",
            "evidence": [f"file:{item['id']}@{sha}", "note:isolated-version-check"],
            "source_evidence": "现场核对备份用途；用户确认当前版本长期正常；仅合成测试声明",
            "internal_analysis": {
                "basis": "not_applicable_binary",
                "reason": "外置静态复核核对可执行文件身份；无正文、非图注类型；不声明内置LLM初筛通过",
                "observed_evidence": "外置复核员声明已现场核对文件类型/版本并获用户确认（合成测试）",
                "type_evidence": "Windows VersionInfo: synthetic fixture; 服务端未验证 PE 头",
            },
        }],
        "user_authorization_ref": "req:1104",
    }
    return source, item["id"], {"location_ids": [item["id"]], "by": ACTOR, "external_review": review}


async def test_agent_review_creates_exact_batch_then_existing_executor_stages(api):
    client, _, root = api
    source, lid, body = await binary_review(api)
    created = await client.post("/api/files/approval-batches", json=body)
    assert created.status_code == 200, created.text
    batch = created.json()
    assert batch["created_by"] == ACTOR
    manifest = json.loads(batch["note"])
    assert manifest["schema"] == "tridea.file-external-review.v1"
    assert manifest["manifest"]["reviewer"] == ACTOR
    decided = await client.post(f"/api/files/{lid}/decide", json={"action": "delete", "by": ACTOR})
    assert decided.status_code == 200 and decided.json()["queued"], decided.text
    before = (await client.get("/api/files/dispose-queue")).json()["items"][0]
    assert before["payload"]["external_review"]["manifest_sha256"] == manifest["sha256"]
    from app.services.file_executor import run_once

    stats = await run_once()
    assert stats["ok"] == 1 and stats["rejected"] == stats["failed"] == 0, stats
    work = (await client.get("/api/files/dispose-queue")).json()["items"][0]
    receipt = json.loads(work["result"])
    target = Path(receipt["dst"])
    assert target.parent == root / "pending" and not source.exists()
    assert hashlib.sha256(target.read_bytes()).hexdigest() == body["external_review"]["items"][0]["sha256"]
    assert datetime.fromisoformat(receipt["delete_not_before"]) - datetime.fromisoformat(receipt["staged_at"]) == timedelta(days=7)
    assert work["status"] == "done"
    assert (await client.get(f"/api/files/{lid}")).json()["status"] == "executed"
    final = (await client.get("/api/files/approval-batches")).json()["items"][0]
    assert final["status"] == "exhausted" and final["processed"] == 1


async def test_external_review_missing_or_human_forged_marker_writes_nothing(api):
    client, sessions, _ = api
    _, lid, body = await binary_review(api, "negative-marker.exe")
    for payload, expected in (
        ({"location_ids": [lid], "by": ACTOR}, "agent_forbidden"),
        ({"location_ids": [lid], "by": ACTOR, "external_review": body["external_review"],
          "extra": "silently ignored fields are unsafe"}, "invalid_external_review"),
        ({"location_ids": [lid], "by": "human", "external_review": body["external_review"]},
         "actor_mismatch"),
    ):
        response = await client.post("/api/files/approval-batches", json=payload)
        assert response.status_code == 422 and response.json()["detail"]["error"] == expected, response.text
        assert (await client.get("/api/files/approval-batches")).json()["total"] == 0


async def test_not_applicable_binary_requires_declared_external_type_evidence(api):
    client, _, _ = api
    _, lid, body = await binary_review(api, "without-type-evidence.exe")
    body["external_review"]["items"][0]["internal_analysis"].pop("type_evidence")
    response = await client.post("/api/files/approval-batches", json=body)
    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "invalid_external_review"
    assert (await client.get("/api/files/approval-batches")).json()["total"] == 0


async def test_entire_batch_rejects_missing_duplicate_wrong_version_and_extra_fields(api):
    import copy

    client, sessions, _ = api
    sources = [await binary_review(api, f"member-{index}.exe") for index in range(2)]
    body = copy.deepcopy(sources[0][2])
    body["location_ids"].append(sources[1][1])
    body["external_review"]["items"].append(sources[1][2]["external_review"]["items"][0])
    from sqlalchemy import event

    dml = []

    def observe(_conn, _cursor, statement, *_args):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            dml.append(statement)

    event.listen(sessions.kw["bind"].sync_engine, "before_cursor_execute", observe)
    try:
        for mutation in ("missing", "duplicate", "path", "sha256", "size", "evidence", "extra", "no_source"):
            invalid = copy.deepcopy(body)
            items = invalid["external_review"]["items"]
            if mutation == "missing":
                items.pop()
            elif mutation == "duplicate":
                items[1] = copy.deepcopy(items[0])
            elif mutation == "path":
                items[1]["host_path"] += ".wrong"
            elif mutation == "sha256":
                items[1]["sha256"] = "0" * 64
            elif mutation == "size":
                items[1]["size"] += 1
            elif mutation == "evidence":
                items[1]["evidence"][0] = f"file:{sources[1][1]}@{'0' * 64}"
            elif mutation == "no_source":
                items[1]["source_evidence"] = ""
            else:
                items[1]["reviewer"] = "agent:somebody-else"
            response = await client.post("/api/files/approval-batches", json=invalid)
            assert response.status_code == 422, (mutation, response.text)
            assert (await client.get("/api/files/approval-batches")).json()["total"] == 0
            assert (await client.get("/api/files/dispose-queue")).json()["total"] == 0
        assert dml == [], dml
    finally:
        event.remove(sessions.kw["bind"].sync_engine, "before_cursor_execute", observe)
    for source, lid, _ in sources:
        assert source.exists() and (await client.get(f"/api/files/{lid}")).json()["decision"] is None
    print("NEGATIVE_BATCH_ZERO_DML=8 invalid complete requests, 0 writes")


async def test_text_image_missing_stale_or_deterministic_screening_is_not_llm_pass(api):
    client, sessions, _ = api
    from app.models.file_scan import FileEntry, FileLocation, FileNote

    for mode in ("text_missing", "image_missing", "summary_stale", "summary_fallback", "caption_stale"):
        ext = ".png" if "image" in mode or "caption" in mode else ".txt"
        _, lid, body = await binary_review(api, mode + ext)
        async with sessions() as db:
            loc = await db.get(FileLocation, lid)
            entry = await db.get(FileEntry, loc.file_entry_id)
            entry.ext = ext
            entry.is_text = ext == ".txt"
            entry.content_text = "actual text" if ext == ".txt" else None
            if mode.startswith("summary"):
                db.add(FileNote(file_location_id=lid, summary="synthetic initial result",
                                summary_model="deterministic-fallback" if "fallback" in mode else "fixture-model",
                                summary_input_sha256=hashlib.sha256(b"actual text").hexdigest()
                                if "fallback" in mode else "0" * 64))
            elif mode == "caption_stale":
                db.add(FileNote(file_location_id=lid, caption="synthetic image result",
                                caption_model="fixture-model", caption_input_sha256="0" * 64, vision_status="ok"))
            await db.commit()
        response = await client.post("/api/files/approval-batches", json=body)
        assert response.status_code == 422, (mode, response.text)
        assert response.json()["detail"]["error"] == "external_review_screening_required"
        # 即使自称 summary/caption，也不能把过时/确定性降级的结果说成 LLM 初筛。
        if mode.startswith("summary"):
            async with sessions() as db:
                note = await db.scalar(select(FileNote).where(FileNote.file_location_id == lid))
            values = [note.id, note.summary, note.summary_model, note.summary_input_sha256]
            literal_json = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            body["external_review"]["items"][0]["internal_analysis"] = {
                "basis": "summary", "snapshot_sha256": hashlib.sha256(literal_json.encode()).hexdigest()}
            response = await client.post("/api/files/approval-batches", json=body)
            assert response.status_code == 422, (mode, response.text)
    assert (await client.get("/api/files/approval-batches")).json()["total"] == 0


async def test_external_review_cannot_relax_seven_days_or_existing_decision(api):
    client, sessions, _ = api
    from app.models.file_scan import FileLocation

    for field, value in (("mtime", time.time()), ("status", "approved"), ("decision", "keep")):
        _, lid, body = await binary_review(api, "not-pending-" + field + ".exe")
        async with sessions() as db:
            loc = await db.get(FileLocation, lid)
            setattr(loc, field, value)
            await db.commit()
        response = await client.post("/api/files/approval-batches", json=body)
        assert response.status_code == 422, response.text
    assert (await client.get("/api/files/approval-batches")).json()["total"] == 0


async def test_decide_rejects_reviewed_entry_or_manifest_drift(api):
    client, sessions, _ = api
    from app.models.file_scan import DisposeApprovalBatch, FileEntry, FileLocation

    for mode in ("entry", "malformed", "unsupported"):
        source, lid, body = await binary_review(api, mode + ".exe")
        created = await client.post("/api/files/approval-batches", json=body)
        assert created.status_code == 200, created.text
        async with sessions() as db:
            if mode == "entry":
                loc = await db.get(FileLocation, lid)
                entry = await db.get(FileEntry, loc.file_entry_id)
                entry.sha256 = "1" * 64
            else:
                batch = await db.get(DisposeApprovalBatch, created.json()["id"])
                batch.note = "not valid JSON" if mode == "malformed" else '{"schema":"v999"}'
            await db.commit()
        response = await client.post(f"/api/files/{lid}/decide", json={"action": "delete", "by": ACTOR})
        assert response.status_code == 422, (mode, response.text)
        assert source.exists() and (await client.get(f"/api/files/{lid}")).json()["decision"] is None
    assert (await client.get("/api/files/dispose-queue")).json()["total"] == 0


async def test_executor_rejects_entry_payload_and_joint_manifest_digest_drift(api):
    client, sessions, _ = api
    from app.models.file_scan import DisposeApprovalBatch, FileEntry, FileLocation
    from app.models.work import WorkItem
    from app.services.file_executor import run_once

    for mode in ("entry", "payload", "joint_manifest", "actor", "stripped", "action"):
        source, lid, body = await binary_review(api, "after-enqueue-" + mode + ".exe")
        batch = await client.post("/api/files/approval-batches", json=body)
        assert batch.status_code == 200, batch.text
        decided = await client.post(f"/api/files/{lid}/decide", json={"action": "delete", "by": ACTOR})
        assert decided.status_code == 200, decided.text
        original = source.read_bytes()
        original_stat = source.stat()
        stage_before = set((api[2] / "pending").iterdir())
        async with sessions() as db:
            work = await db.get(WorkItem, decided.json()["work_id"])
            payload = dict(work.payload)
            if mode == "entry":
                loc = await db.get(FileLocation, lid)
                entry = await db.get(FileEntry, loc.file_entry_id)
                entry.sha256 = "2" * 64
            elif mode == "payload":
                payload["external_review"] = {**payload["external_review"], "size": 100000}
            elif mode == "actor":
                payload["by"] = "human"
            elif mode == "stripped":
                payload["by"] = "human"
                payload.pop("external_review")
                payload.pop("approval_batch_id")
            elif mode == "action":
                payload["action"] = "keep"
            else:
                stored = await db.get(DisposeApprovalBatch, batch.json()["id"])
                envelope = json.loads(stored.note)
                envelope["manifest"]["items"][0]["reason"] = "joint tamper still must fail fixed batch id"
                raw = json.dumps(envelope["manifest"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                envelope["sha256"] = hashlib.sha256(raw.encode()).hexdigest()
                stored.note = json.dumps(envelope)
                payload["external_review"] = {**payload["external_review"], "manifest_sha256": envelope["sha256"]}
            work.payload = payload
            await db.commit()
        stats = await run_once()
        assert stats["ok"] == 0 and stats["rejected"] == 1, (mode, stats)
        work = next(item for item in (await client.get("/api/files/dispose-queue")).json()["items"]
                    if item["id"] == decided.json()["work_id"])
        assert work["status"] == "failed" and source.exists(), (mode, work)
        after_stat = source.stat()
        assert source.read_bytes() == original
        assert (after_stat.st_dev, after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns,
                after_stat.st_ctime_ns) == (original_stat.st_dev, original_stat.st_ino,
                                          original_stat.st_size, original_stat.st_mtime_ns,
                                          original_stat.st_ctime_ns)  # atime 可因只读核验改变。
        assert set((api[2] / "pending").iterdir()) == stage_before
        assert (await client.get(f"/api/files/{lid}")).json()["status"] == "approved"


async def test_legacy_human_batch_keeps_note_fresh_file_and_unknown_origin_semantics(api, monkeypatch):
    client, _, _ = api
    from app.api import tasks_ext
    from app.config import settings
    from app.services.file_executor import run_once

    monkeypatch.setattr(settings, "TRIDEA_TOKEN", None)
    monkeypatch.setenv("TRIDEA_ACTOR_BINDING_MODE", "off")
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)
    source, lid, _ = await binary_review(api, "legacy-fresh.exe")
    # 重新登记不刷 mtime；这里只改变合成数据库，让 human 原覆盖≤7天的分支可观测。
    from app.models.file_scan import FileLocation
    async with api[1]() as db:
        loc = await db.get(FileLocation, lid)
        loc.mtime = time.time()
        await db.commit()
    note = '{"schema":"tridea.file-external-review.v1","broken":true}'
    batch = await client.post("/api/files/approval-batches", json={"location_ids": [lid], "by": "human", "note": note})
    assert batch.status_code == 200 and batch.json()["note"] == note, batch.text
    decided = await client.post(f"/api/files/{lid}/decide", json={"action": "delete", "by": ACTOR})
    assert decided.status_code == 200, decided.text
    payload = (await client.get("/api/files/dispose-queue")).json()["items"][0]["payload"]
    assert "external_review" not in payload
    assert (await run_once())["ok"] == 1 and not source.exists()


async def test_hidden_member_rejected_before_external_analysis_or_disk_read(api, monkeypatch):
    client, sessions, root = api
    from app.models.project import Project
    from app.services import file_external_review

    source, lid, body = await binary_review(api, "hidden.exe")
    async with sessions() as db:
        db.add(Project(name="sensitive-fixture", slug="sensitive-fixture", sensitive=True,
                       repo_path=str(root / "files")))
        await db.commit()

    def forbidden(*_args, **_kwargs):
        pytest.fail("hidden path reached analysis or disk read")

    monkeypatch.setattr(file_external_review, "create_manifest", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    response = await client.post("/api/files/approval-batches", json=body)
    assert response.status_code == 403 and "hidden.exe" not in response.text
    assert (await client.get("/api/files/approval-batches")).json()["total"] == 0
    assert (await client.get("/api/files/dispose-queue")).json()["total"] == 0
    assert source.exists()


async def test_human_cannot_bypass_current_or_stale_external_batch_in_off_and_warn_modes(api, monkeypatch):
    client, sessions, _ = api
    from sqlalchemy import func
    from app.api import tasks_ext
    from app.config import settings
    from app.models.file_scan import FileEntry, FileLocation
    from app.models.work import WorkItem

    for mode in ("warn", "off"):
        monkeypatch.setenv("TRIDEA_ACTOR_BINDING_MODE", mode)
        if mode == "off":
            monkeypatch.delenv("TRIDEA_TOKEN_ACTOR", raising=False)
        monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)
        source, lid, body = await binary_review(api, f"reviewer-cannot-be-overridden-{mode}.exe")
        async with sessions() as db:
            loc = await db.get(FileLocation, lid)
            loc.origin_kind = "user_file"
            loc.matched_rule_id = "known-origin-fixture"
            await db.commit()
        # Seed an unrelated open human batch while actor binding is off, then use
        # its id against the target's separate open external-review batch.
        _, legacy_lid, _ = await binary_review(api, f"unrelated-human-batch-{mode}.exe")
        async with sessions() as db:
            legacy_loc = await db.get(FileLocation, legacy_lid)
            legacy_loc.origin_kind = "user_file"
            legacy_loc.matched_rule_id = "known-origin-human-fixture"
            await db.commit()
        monkeypatch.setattr(settings, "TRIDEA_TOKEN", None)
        monkeypatch.setenv("TRIDEA_ACTOR_BINDING_MODE", "off")
        monkeypatch.delenv("TRIDEA_TOKEN_ACTOR", raising=False)
        monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)
        legacy = await client.post("/api/files/approval-batches", json={
            "location_ids": [legacy_lid], "by": "human", "note": "unrelated open legacy batch"})
        assert legacy.status_code == 200, legacy.text
        monkeypatch.setattr(settings, "TRIDEA_TOKEN", "isolated-fixture-only")
        monkeypatch.setenv("TRIDEA_ACTOR_BINDING_MODE", mode)
        if mode == "warn":
            monkeypatch.setenv("TRIDEA_TOKEN_ACTOR", ACTOR)
        monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)
        batch = await client.post("/api/files/approval-batches", json=body)
        assert batch.status_code == 200, batch.text
        for stale in (False, True):
            if stale:
                async with sessions() as db:
                    loc = await db.get(FileLocation, lid)
                    entry = await db.get(FileEntry, loc.file_entry_id)
                    entry.sha256 = hashlib.sha256((f"stale:{mode}:{lid}").encode()).hexdigest()
                    await db.commit()
            response = await client.post(f"/api/files/{lid}/decide", json={"action": "delete", "by": "human"})
            assert response.status_code == 422
            assert response.json()["detail"]["error"] == "external_review_reviewer_mismatch"
            assert source.exists() and (await client.get(f"/api/files/{lid}")).json()["decision"] is None
            assert (await client.get("/api/files/dispose-queue")).json()["total"] == 0
            for batch_id in ("not-the-open-batch", legacy.json()["id"]):
                explicit = await client.post(f"/api/files/{lid}/decide", json={
                    "action": "delete", "by": "human", "approval_batch_id": batch_id})
                assert explicit.status_code == 422, explicit.text
                assert explicit.json()["detail"]["error"] == "external_review_reviewer_mismatch"
                assert source.exists() and (await client.get(f"/api/files/{lid}")).json()["decision"] is None
                assert (await client.get("/api/files/dispose-queue")).json()["total"] == 0
        async with sessions() as db:
            assert await db.scalar(select(func.count()).select_from(WorkItem)) == 0


async def test_human_delete_with_only_legacy_batch_and_explicit_reference_still_works(api, monkeypatch):
    client, sessions, _ = api
    from app.api import tasks_ext
    from app.config import settings
    from app.models.file_scan import FileLocation
    from app.services.file_executor import run_once

    monkeypatch.setattr(settings, "TRIDEA_TOKEN", None)
    monkeypatch.setenv("TRIDEA_ACTOR_BINDING_MODE", "off")
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)
    source, lid, _ = await binary_review(api, "human-legacy-explicit.exe")
    async with sessions() as db:
        loc = await db.get(FileLocation, lid)
        loc.origin_kind = "user_file"
        loc.matched_rule_id = "known-origin-legacy-fixture"
        await db.commit()
    created = await client.post("/api/files/approval-batches", json={
        "location_ids": [lid], "by": "human", "note": "human legacy batch"})
    assert created.status_code == 200, created.text
    decision = await client.post(f"/api/files/{lid}/decide", json={
        "action": "delete", "by": "human", "approval_batch_id": created.json()["id"]})
    assert decision.status_code == 200 and decision.json()["queued"] is True, decision.text
    assert (await run_once())["ok"] == 1 and not source.exists()


async def test_vision_rejects_raw_bytes_not_matching_entry_before_model_or_note(api, monkeypatch):
    client, sessions, _ = api
    from sqlalchemy import event, func
    from app.api import files as files_api
    from app.models.file_scan import FileEntry, FileLocation, FileNote

    source, lid, _ = await binary_review(api, "vision-stale.png")
    expected_bytes = source.read_bytes()
    async with sessions() as db:
        loc = await db.get(FileLocation, lid)
        entry = await db.get(FileEntry, loc.file_entry_id)
        entry.ext = ".png"
        entry.sha256 = "0" * 64
        await db.commit()
    calls = []

    class FakeCompletion:
        async def create(self, **kwargs):
            calls.append(kwargs)
            return type("Response", (), {"choices": [type("Choice", (), {
                "message": type("Message", (), {"content": "合成图像说明"})()})()]})()

    fake = type("FakeVision", (), {"chat_model": "fixture-model"})()
    fake.chat_client = type("Chat", (), {})()
    fake.chat_client.chat = type("ChatApi", (), {})()
    fake.chat_client.chat.completions = FakeCompletion()

    async def fake_client():
        return fake

    monkeypatch.setattr(files_api, "_vision_client", fake_client)
    dml = []

    def observe(_conn, _cursor, statement, *_args):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            dml.append(statement)

    event.listen(sessions.kw["bind"].sync_engine, "before_cursor_execute", observe)
    try:
        response = await client.post(f"/api/files/{lid}/vision")
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["error"] == "sha_mismatch"
        assert calls == [] and dml == []
    finally:
        event.remove(sessions.kw["bind"].sync_engine, "before_cursor_execute", observe)
    assert source.read_bytes() == expected_bytes
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(FileNote)) == 0


async def test_vision_records_measured_bytes_hash_only_after_matching_raw_is_sent(api, monkeypatch):
    import base64
    client, sessions, _ = api
    from sqlalchemy import func
    from app.api import files as files_api
    from app.models.file_scan import FileEntry, FileLocation, FileNote

    source, lid, _ = await binary_review(api, "vision-current.png")
    raw = source.read_bytes()
    measured_sha = hashlib.sha256(raw).hexdigest()
    async with sessions() as db:
        loc = await db.get(FileLocation, lid)
        entry = await db.get(FileEntry, loc.file_entry_id)
        entry.ext = ".png"
        entry.sha256 = measured_sha
        entry.size = len(raw)
        loc.size = len(raw)
        await db.commit()
    calls = []

    class FakeCompletion:
        async def create(self, **kwargs):
            calls.append(kwargs)
            assert kwargs["messages"][1]["content"][1]["image_url"]["url"].endswith(
                base64.b64encode(raw).decode("ascii"))
            return type("Response", (), {"choices": [type("Choice", (), {
                "message": type("Message", (), {"content": "合成图像说明"})()})()]})()

    fake = type("FakeVision", (), {"chat_model": "fixture-model"})()
    fake.chat_client = type("Chat", (), {})()
    fake.chat_client.chat = type("ChatApi", (), {})()
    fake.chat_client.chat.completions = FakeCompletion()

    async def fake_client():
        return fake

    monkeypatch.setattr(files_api, "_vision_client", fake_client)
    response = await client.post(f"/api/files/{lid}/vision")
    assert response.status_code == 200, response.text
    assert len(calls) == 1 and response.json()["sha256"] == measured_sha
    async with sessions() as db:
        note = await db.scalar(select(FileNote).where(FileNote.file_location_id == lid))
        assert note.caption_input_sha256 == measured_sha
        assert await db.scalar(select(func.count()).select_from(FileNote)) == 1


async def test_identity_bound_mismatch_rejected_and_off_explicit_agent_executes(api, monkeypatch):
    client, _, _ = api
    from app.api import tasks_ext
    from app.services.file_executor import run_once

    source, lid, body = await binary_review(api, "identity-compatibility.exe")
    body["by"] = "agent:other-reviewer"
    mismatch = await client.post("/api/files/approval-batches", json=body)
    assert mismatch.status_code == 422 and mismatch.json()["detail"]["error"] == "actor_mismatch"
    assert (await client.get("/api/files/approval-batches")).json()["total"] == 0
    monkeypatch.setenv("TRIDEA_ACTOR_BINDING_MODE", "off")
    monkeypatch.delenv("TRIDEA_TOKEN_ACTOR")
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)
    body["by"] = ACTOR
    created = await client.post("/api/files/approval-batches", json=body)
    assert created.status_code == 200 and created.json()["created_by"] == ACTOR, created.text
    decided = await client.post(f"/api/files/{lid}/decide", json={"action": "delete", "by": ACTOR})
    assert decided.status_code == 200, decided.text
    assert (await run_once())["ok"] == 1 and not source.exists()


async def test_legacy_unapproved_agent_delete_keeps_reason_and_never_stages(api):
    client, sessions, root = api
    from app.models.file_scan import FileLocation
    from app.models.work import WorkItem
    from app.services.file_executor import run_once

    source, lid, _ = await binary_review(api, "legacy-unapproved-agent.exe")
    original = source.read_bytes()
    actual_sha = hashlib.sha256(original).hexdigest()
    async with sessions() as db:
        loc = await db.get(FileLocation, lid)
        db.add(WorkItem(
            work_type="file_delete", target_type="file_location", target_id=lid, status="pending",
            payload={"action": "delete", "host_path": loc.host_path, "sha256": actual_sha,
                     "size": loc.size, "by": ACTOR},
        ))
        await db.commit()
    assert list((root / "pending").iterdir()) == []
    stats = await run_once()
    assert stats["ok"] == 0 and stats["rejected"] == 1
    assert "delete_requires_human" in stats["reasons"], stats
    assert source.read_bytes() == original and list((root / "pending").iterdir()) == []
    item = (await client.get("/api/files/dispose-queue")).json()["items"][0]
    assert item["status"] == "failed" and "delete_requires_human" in item["result"]


async def test_duplicate_file_evidence_is_not_an_independent_fact_and_writes_nothing(api):
    client, sessions, _ = api
    _, _, body = await binary_review(api, "duplicate-evidence.exe")
    item = body["external_review"]["items"][0]
    expected, independent = item["evidence"]
    item["evidence"] = [expected, expected]
    from sqlalchemy import event

    dml = []

    def observe(_conn, _cursor, statement, *_args):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            dml.append(statement)

    event.listen(sessions.kw["bind"].sync_engine, "before_cursor_execute", observe)
    try:
        rejected = await client.post("/api/files/approval-batches", json=body)
        assert rejected.status_code == 422, rejected.text
        assert rejected.json()["detail"]["error"] == "external_review_evidence_mismatch"
        assert (await client.get("/api/files/approval-batches")).json()["total"] == 0
        assert dml == [], dml
    finally:
        event.remove(sessions.kw["bind"].sync_engine, "before_cursor_execute", observe)
    item["evidence"] = [expected, independent]
    valid = await client.post("/api/files/approval-batches", json=body)
    assert valid.status_code == 200, valid.text
    assert (await client.get("/api/files/approval-batches")).json()["total"] == 1


async def test_concurrent_same_location_review_creates_one_batch_no_orphans(api, monkeypatch):
    import asyncio
    from sqlalchemy import func
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.models.file_scan import DisposeApprovalBatch, DisposeApprovalBatchItem

    client, sessions, _ = api
    _, lid, body = await binary_review(api, "concurrent-review.exe")
    execute = AsyncSession.execute
    ready = asyncio.Event()
    begins, overlap_reads, request_sessions = 0, 0, set()

    async def scheduled_execute(session, statement, *args, **kwargs):
        nonlocal begins, overlap_reads
        sql = str(statement)
        # 数据库调度缝：无写锁时强制两份 overlap SELECT 都返回后才允许 INSERT；
        # 有写锁时等另一请求尝试 BEGIN 即可，不能等它也拿锁（那会造死锁）。
        if sql == "BEGIN IMMEDIATE":
            begins += 1
            if begins == 2:
                ready.set()
        result = await execute(session, statement, *args, **kwargs)
        if "FROM dispose_approval_batch_items JOIN dispose_approval_batches" in sql:
            request_sessions.add(id(session))
            overlap_reads += 1
            if overlap_reads == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=10)
        return result

    monkeypatch.setattr(AsyncSession, "execute", scheduled_execute)
    first, second = await asyncio.gather(
        client.post("/api/files/approval-batches", json=body),
        client.post("/api/files/approval-batches", json=body),
    )
    assert sorted([first.status_code, second.status_code]) == [200, 409], (first.text, second.text)
    loser = first if first.status_code == 409 else second
    assert loser.json()["detail"]["error"] == "already_in_open_batch"
    assert len(request_sessions) == 2  # 两个独立真实 DB session，不是顺序重放一个请求。
    listed = (await client.get("/api/files/approval-batches")).json()
    assert listed["total"] == listed["open_count"] == 1
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(DisposeApprovalBatch)) == 1
        assert await db.scalar(select(func.count()).select_from(DisposeApprovalBatchItem)) == 1
        member = await db.scalar(select(DisposeApprovalBatchItem))
        assert member.location_id == lid and member.batch_id == listed["items"][0]["id"]
