"""Schedule settings through the registered app, without lifespan or live DB."""

from collections import Counter

import httpx
import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

PATH = "/api/settings/schedule"
TOKEN = "settings-test-write-token-7cb2"
CHAT = "settings-test-chat-key-1234"
EMBED = "settings-test-embed-key-5678"
CHAT_URL = "https://chat-provider.invalid/v1"
EMBED_URL = "https://embed-provider.invalid/v1"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def settings_api(tmp_path, monkeypatch):
    from app import config
    from app.api import tasks_ext
    from app.database import get_db
    from app.main import app
    from app.models.activity import ActivityLog
    from app.models.settings import ScheduleConfig

    monkeypatch.setattr(config.settings, "TRIDEA_TOKEN", None)
    monkeypatch.setattr(config, "_SEARCH_ENGINES_CACHE", ["github"])
    monkeypatch.setattr(tasks_ext, "_actorbinding_cache", None)
    for key in ("TRIDEA_TOKEN", "TRIDEA_ACTOR_BINDING_MODE", "TRIDEA_ACTOR_ALLOWLIST", "TRIDEA_TOKEN_ACTOR"):
        monkeypatch.delenv(key, raising=False)
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'settings.sqlite').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(ScheduleConfig.__table__.create)
        await conn.run_sync(ActivityLog.__table__.create)
    commits = Counter()
    event.listen(engine.sync_engine, "commit", lambda _conn: commits.update(["commit"]))
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def isolated_db():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, isolated_db)
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://settings.test") as client:
            yield client, sessions, commits
    finally:
        await engine.dispose()


async def test_empty_get_matches_insert_defaults_without_a_row(settings_api):
    from app.models.settings import ScheduleConfig

    client, sessions, commits = settings_api
    first = await client.get(PATH)
    second = await client.get(PATH)
    assert first.status_code == second.status_code == 200
    assert commits["commit"] == 0
    defaults = first.json()
    assert defaults == second.json()
    transient = {"id", "created_at", "updated_at"}
    assert {key: defaults[key] for key in transient} == dict.fromkeys(transient)
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(ScheduleConfig)) == 0
        row = ScheduleConfig()
        db.add(row)
        await db.flush()
        mask = {"chat_api_key_hint", "embed_api_key_hint", "has_chat_api_key", "has_embed_api_key"}
        for field in defaults.keys() - transient - mask:
            assert defaults[field] == getattr(row, field), field
    for kind in ("chat", "embed"):
        assert defaults[f"has_{kind}_api_key"] is False
        assert defaults[f"{kind}_api_key_hint"] == ""


async def test_registered_write_auth_and_redacted_audit(settings_api, monkeypatch, caplog):
    from app.config import get_enabled_search_engines
    from app.models.activity import ActivityLog
    from app.models.settings import ScheduleConfig

    client, sessions, commits = settings_api
    monkeypatch.setenv("TRIDEA_TOKEN", TOKEN)
    monkeypatch.setenv("TRIDEA_ACTOR_BINDING_MODE", "enforce")
    monkeypatch.setenv("TRIDEA_ACTOR_ALLOWLIST", "agent:settings-test")
    monkeypatch.setenv("TRIDEA_TOKEN_ACTOR", "agent:settings-test")
    payload = {"enabled": True, "chat_api_key": CHAT, "embed_api_key": EMBED,
               "chat_base_url": CHAT_URL, "embed_base_url": EMBED_URL, "search_engines": ["wikipedia"]}
    caplog.set_level("INFO")
    for headers in ({}, {"X-Tridea-Token": "wrong", "X-Actor": "agent:settings-test"}):
        rejected = await client.put(PATH, json=payload, headers=headers)
        assert rejected.status_code == 401
        assert rejected.json() == {"detail": "Missing or invalid X-Tridea-Token"}
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(ScheduleConfig)) == 0
        assert await db.scalar(select(func.count()).select_from(ActivityLog)) == 0
    assert commits["commit"] == 0
    assert get_enabled_search_engines() == ["github"]

    saved = await client.put(PATH, json=payload, headers={"X-Tridea-Token": TOKEN, "X-Actor": "agent:unverified"})
    assert saved.status_code == 200, saved.text
    readback = await client.get(PATH)
    assert saved.json() == readback.json()
    assert saved.json()["id"] and saved.json()["created_at"] and saved.json()["updated_at"]
    for kind, url, hint in (("chat", CHAT_URL, "****1234"), ("embed", EMBED_URL, "****5678")):
        assert readback.json()[f"{kind}_base_url"] == url
        assert readback.json()[f"{kind}_api_key"] == ""
        assert readback.json()[f"{kind}_api_key_hint"] == hint
        assert readback.json()[f"has_{kind}_api_key"] is True
    assert commits["commit"] == 1
    assert get_enabled_search_engines() == ["wikipedia"]
    async with sessions() as db:
        record = (await db.scalars(select(ActivityLog))).one()
        assert (record.actor, record.action, record.note) == ("agent:settings-test", "settings_schedule_update", "")
        assert record.detail == {"changed_keys": sorted(payload)}
    for secret in (CHAT, EMBED, TOKEN):
        assert secret not in saved.text + readback.text + caplog.text
    for url in (CHAT_URL, EMBED_URL):
        assert url not in caplog.text
