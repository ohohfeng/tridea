"""Rechecking an unchanged upstream version refreshes current local evidence, preserves human decisions and revisions, records actual changes, and performs no extra write for unchanged values. Fixtures are synthetic and isolated."""

import os
import sys
import tempfile
from pathlib import Path

import pytest

TEMP_DIR = tempfile.TemporaryDirectory()
os.environ.setdefault("TRIDEA_DB_PATH", str(Path(TEMP_DIR.name) / "refresh-evidence.db"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.models  # noqa: E402,F401
from app.database import async_session, init_db  # noqa: E402
from app.models.insight import Insight  # noqa: E402
from app.models.project import Project  # noqa: E402
from sqlalchemy import select  # noqa: E402


def _upstream_node(ins):
    for e in (ins.evidence or []):
        if isinstance(e, dict) and e.get("type") == "upstream":
            return e
    return None


async def _make_card(db, tmp_repo: Path, *, local_version: str, known: str = "v1.0.0"):
    """造一张上游卡，其 evidence.local_version 是**陈旧值**（模拟落卡时的快照）。"""
    proj = Project(name=f"P{local_version}", slug=f"p-{abs(hash(local_version))}",
                   repo_path=str(tmp_repo),
                   upstream_url="https://github.com/x/y",
                   upstream_known_version=known)
    db.add(proj)
    await db.commit()
    ins = Insight(
        kind="optimize", target_project_id=proj.id,
        title="「P」上游有新版本 v2.0.0（升级需老板授权）",
        rationale="r", risk="r", risk_level="medium", effort="e",
        state="new", writer="agent:upstream-check",
        evidence=[{"type": "upstream", "latest_version": "v2.0.0",
                   "known_version": known, "checked_at": "2020-01-01T00:00:00",
                   "local_version": local_version, "local_version_source": "旧快照",
                   "local_tag": None,
                   "project_id": proj.id, "project_slug": proj.slug},
                  {"type": "constraint", "key": "k", "text": "t"}],
    )
    db.add(ins)
    await db.commit()
    return proj, ins


def _write_pkg(repo: Path, version: str):
    (repo / "package.json").write_text('{"name":"x","version":"%s"}' % version, encoding="utf-8")


async def _run():
    await init_db()
    from app.services.upstream_jobs import _ensure_update_insight

    repo = Path(TEMP_DIR.name) / "repo1"
    repo.mkdir(parents=True, exist_ok=True)
    _write_pkg(repo, "9.9.9")  # 现实 = 9.9.9；卡上仍写 1.0.0（陈旧）

    async with async_session() as db:
        proj, ins = await _make_card(db, repo, local_version="1.0.0")
        iid = ins.id

        # 首次：同版本 => 走刷新分支（不落新卡）
        r = await _ensure_update_insight(db, proj, "v2.0.0")
        await db.commit()
        assert r is None, "同版本不应落新卡"

    async with async_session() as db:
        ins2 = (await db.scalars(select(Insight).where(Insight.id == iid))).one()
        node = _upstream_node(ins2)
        assert node is not None
        # ① 核心：本机版本已跟上现实
        assert node["local_version"] == "9.9.9", node["local_version"]
        assert node["checked_at"] != "2020-01-01T00:00:00", node["checked_at"]
        # ② 人的痕迹一字不动
        assert ins2.state == "new"
        assert node["known_version"] == "v1.0.0", "人的决定（known）不许被刷新改掉"
        assert ins2.decision_note is None
        assert ins2.decided_by is None
        assert ins2.decided_at is None
        assert node["latest_version"] == "v2.0.0"

        # ③ 幂等：再跑一次（本机版本没变）=> 不应再写 activity
        from app.models.activity import ActivityLog
        from app.services.upstream_jobs import REFRESH_ACTION
        n_before = len((await db.scalars(select(ActivityLog).where(
            ActivityLog.action == REFRESH_ACTION))).all())

    async with async_session() as db:
        proj2 = (await db.scalars(select(Project).where(Project.id == proj.id))).one()
        await _ensure_update_insight(db, proj2, "v2.0.0")
        await db.commit()

    async with async_session() as db:
        from app.models.activity import ActivityLog
        from app.services.upstream_jobs import REFRESH_ACTION
        rows = (await db.scalars(select(ActivityLog).where(
            ActivityLog.action == REFRESH_ACTION))).all()
        assert len(rows) == n_before, (
            f"值没变却又写了 {len(rows) - n_before} 条刷新留痕 —— 制造无意义噪音"
        )

    # ④ 反向：本机版本**真的变了** => 必须写 activity，且记旧新值
    _write_pkg(repo, "10.0.0")
    async with async_session() as db:
        proj3 = (await db.scalars(select(Project).where(Project.id == proj.id))).one()
        await _ensure_update_insight(db, proj3, "v2.0.0")
        await db.commit()

    async with async_session() as db:
        from app.models.activity import ActivityLog
        from app.services.upstream_jobs import REFRESH_ACTION
        rows = (await db.scalars(select(ActivityLog).where(
            ActivityLog.action == REFRESH_ACTION))).all()
        assert rows, "本机版本真的变了却没留痕"
        last = rows[-1]
        d = last.detail or {}
        assert d.get("before", {}).get("local_version") == "9.9.9", d
        assert d.get("after", {}).get("local_version") == "10.0.0", d
        ins4 = (await db.scalars(select(Insight).where(Insight.id == iid))).one()
        assert _upstream_node(ins4)["local_version"] == "10.0.0"


def test_upstream_card_evidence_refreshes():
    import asyncio
    asyncio.run(_run())