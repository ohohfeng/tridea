"""上游更新 → 建议卡（老板 2026-09-18 拍板）回归测试。

背景：upstream_check 检出 has_update 过去只是 job result 里的一个 bool ——
前端零消费、known_version 恒空，导致「有更新」既看不见也消化不掉。
拍板口径：检出即落一张 insights 卡（信号可见），但**升级必须老板授权**，
AI/agent 不得据卡自行 pull/升级/重建。

harness 同 test_upstream_schedule.py：自建隔离 engine + create_all，
handler 的 session 来源与网络解析都被替换（不发真请求）。

覆盖：
1. 新版本 → 落 1 张建议卡，字段齐（writer/model/confidence/evidence/授权约束在正文）
2. 同版本重复检查 → 不重复落卡（去重按 evidence.latest_version）
3. 更新的版本 → 再落一张
4. dismissed 过的版本不再复活
5. version == known_version（无更新）→ 不落卡
6. 解析不到版本（None）→ 不落卡
7. 调度：新登记（upstream_checked_at is None）不等 6h 窗口；且不推进窗口时间戳
8. 方案 A（老板 2026-09-20 拍板）：新版本落卡时，同项目**未处置**的旧上游卡
   自动 ignored（dismissed + reject 谱系节点 + 决策快照，口径同 dismiss 端点）
9. 边界：终态（adopted）不碰；其他项目的旧卡不碰；snoozed 也算未处置要回收；
   人工已给过理由的卡不得被自动化的理由覆盖（谱系是人的账本）
"""

import asyncio
import tempfile
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: E402,F401
from app.database import Base  # noqa: E402
from app.engine.scheduler import enqueue_scheduled_upstream_check  # noqa: E402
from app.models.insight import Insight  # noqa: E402
from app.models.lineage import LineageNode  # noqa: E402
from app.models.job import Job  # noqa: E402
from app.models.project import Project  # noqa: E402
from app.models.settings import ScheduleConfig  # noqa: E402
from app.services import upstream_jobs  # noqa: E402


async def make_session():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "upstream-insight.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return tmp, engine, sessions


async def _seed(sessions, name="up-t-insight", known=None):
    """建一个跟踪类项目，返回 (project_id, config_id)。"""
    async with sessions() as db:
        proj = Project(
            name=name, slug=name, is_locked=False, tags=["开源"],
            upstream_url="https://github.com/o/r", upstream_known_version=known,
        )
        db.add(proj)
        await db.flush()
        pid = proj.id
        await db.commit()
    return pid


def _patch(monkeypatch, sessions, version):
    """把 handler 的 session 工厂与网络解析都替换掉（不发真请求）。"""
    monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

    async def _fake(url):
        return version
    monkeypatch.setattr(upstream_jobs, "_resolve_latest_version", _fake)


async def _insights(sessions):
    async with sessions() as db:
        return list((await db.execute(select(Insight))).scalars().all())


def test_new_version_creates_single_insight(monkeypatch):
    """① 新版本 → 落卡；② 同版本重跑 → 不重复。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await _seed(sessions, "up-t-new")
            _patch(monkeypatch, sessions, "v9.9.9")

            r1 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r1["has_update"] is True, r1
            assert r1["insight_id"], f"应落一张建议卡，实际 {r1}"

            cards = await _insights(sessions)
            assert len(cards) == 1, f"应恰好 1 张，实际 {len(cards)}"
            c = cards[0]
            assert c.target_project_id == pid
            assert c.kind == "optimize"
            assert c.state == "new"
            assert c.writer == "agent:upstream-check"
            assert c.model == "github-releases-api"
            assert c.confidence == 1.0
            assert "v9.9.9" in c.title
            # 授权约束必须写在卡面上，不能只靠标题
            assert "授权" in c.rationale and "不得" in c.rationale
            ev = c.evidence[0]
            assert ev["type"] == "upstream" and ev["latest_version"] == "v9.9.9"
            assert ev["url"] == "https://github.com/o/r"

            # 同版本再跑一轮：去重，卡数不变
            r2 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r2["insight_id"] is None, f"同版本不应再落卡，实际 {r2}"
            assert len(await _insights(sessions)) == 1
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_newer_version_supersedes_older_card(monkeypatch):
    """上游出了更新的版本 → 再落一张新卡，旧版**未处置**卡被自动忽略（方案 A）。

    旧卡不删（历史留档），只把状态改成 dismissed 并留痕 —— 口径与 dismiss 端点一致。
    """
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await _seed(sessions, "up-t-bump")
            _patch(monkeypatch, sessions, "v1.0.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})

            _patch(monkeypatch, sessions, "v1.1.0")
            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], f"更新版本应再落卡，实际 {r}"

            cards = await _insights(sessions)
            assert len(cards) == 2, f"应累计 2 张（旧卡留档不删），实际 {len(cards)}"
            new_card = next(c for c in cards if c.id == r["insight_id"])
            old_card = next(c for c in cards if c.id != r["insight_id"])
            assert new_card.state == "new"
            assert old_card.state == "dismissed", f"旧未处置卡应被自动忽略，实际 {old_card.state}"

            async with sessions() as db:
                nodes = list((await db.execute(
                    select(LineageNode).where(LineageNode.source_ref == old_card.id)
                )).scalars().all())
                assert len(nodes) == 1 and nodes[0].node_type == "reject", nodes
                assert nodes[0].actor == "agent:upstream-check", nodes[0].actor
                assert "v1.1.0" in nodes[0].note and r["insight_id"] in nodes[0].note, nodes[0].note
                fresh = await db.get(Insight, old_card.id)
                assert fresh.decision_note == nodes[0].note        # 快照与谱系同源
                assert fresh.decided_by == "agent:upstream-check"
                assert fresh.decided_at is not None
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_supersede_skips_adopted_terminal_card(monkeypatch):
    """终态保护：老板已采纳（adopted）的旧卡，新版本到来时一律不碰。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await _seed(sessions, "up-t-adopted")
            _patch(monkeypatch, sessions, "v1.0.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            async with sessions() as db:
                adopted = (await db.execute(select(Insight))).scalars().first()
                adopted.state = "adopted"
                await db.commit()
                adopted_id = adopted.id

            _patch(monkeypatch, sessions, "v1.1.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})

            async with sessions() as db:
                still = await db.get(Insight, adopted_id)
                assert still.state == "adopted", f"终态被改动了：{still.state}"
                assert still.decision_note is None, "不该给终态卡补决策快照"
                nodes = list((await db.execute(
                    select(LineageNode).where(LineageNode.source_ref == adopted_id)
                )).scalars().all())
                assert nodes == [], f"不该给终态卡写谱系节点：{nodes}"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_supersede_is_project_scoped(monkeypatch):
    """回收只在本项目内进行：别的项目的未处置上游卡不受影响。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid_a = await _seed(sessions, "up-t-scope-a")
            pid_b = await _seed(sessions, "up-t-scope-b")
            _patch(monkeypatch, sessions, "v1.0.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid_a})
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid_b})

            _patch(monkeypatch, sessions, "v1.1.0")
            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid_a})

            cards = await _insights(sessions)
            a_cards = [c for c in cards if c.target_project_id == pid_a]
            b_cards = [c for c in cards if c.target_project_id == pid_b]
            assert len(a_cards) == 2 and len(b_cards) == 1
            assert r["insight_id"] in [c.id for c in a_cards]
            assert [c.state for c in b_cards] == ["new"], \
                f"别的项目的卡被误动：{[c.state for c in b_cards]}"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_supersede_covers_snoozed_but_keeps_human_reason(monkeypatch):
    """snoozed 也算「未处置」要回收；但人工已给过理由的卡不得被自动化理由覆盖。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await _seed(sessions, "up-t-snooze")
            _patch(monkeypatch, sessions, "v1.0.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})

            # 模拟「老板先忽略过并写了理由，后来又改成稍后」：reject 节点已在
            async with sessions() as db:
                card = (await db.execute(select(Insight))).scalars().first()
                card_id = card.id
                card.state = "dismissed"
                await db.commit()
            from app.services.lineage import record_lineage
            async with sessions() as db:
                await record_lineage(
                    db, node_type="reject", source_ref=card_id, project_id=pid,
                    note="人工理由：先不动，等依赖稳定", actor="example-user",
                )
                card = await db.get(Insight, card_id)
                card.decision_note = "人工理由：先不动，等依赖稳定"
                card.decided_by = "example-user"
                card.state = "snoozed"
                await db.commit()

            _patch(monkeypatch, sessions, "v1.1.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})

            async with sessions() as db:
                after = await db.get(Insight, card_id)
                assert after.state == "dismissed", f"snoozed 也应被回收，实际 {after.state}"
                nodes = list((await db.execute(
                    select(LineageNode).where(LineageNode.source_ref == card_id)
                )).scalars().all())
                assert len(nodes) == 1, f"不得新增第二条 reject 节点：{len(nodes)}"
                assert nodes[0].note == "人工理由：先不动，等依赖稳定", nodes[0].note
                assert after.decision_note == "人工理由：先不动，等依赖稳定", after.decision_note
                assert after.decided_by == "example-user", after.decided_by
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_dismissed_version_not_revived(monkeypatch):
    """老板 dismiss 过的版本不复活；只有更新的版本才再提醒。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await _seed(sessions, "up-t-dismiss")
            _patch(monkeypatch, sessions, "v2.0.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            async with sessions() as db:
                card = (await db.execute(select(Insight))).scalars().first()
                card.state = "dismissed"
                await db.commit()

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"] is None, f"已 dismiss 的同版本不该复活，实际 {r}"
            assert len(await _insights(sessions)) == 1
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_no_insight_when_no_update_or_unresolved(monkeypatch):
    """③ 版本 == known（无更新）不落卡；④ 解析不到版本不落卡。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await _seed(sessions, "up-t-known", known="v3.0.0")
            _patch(monkeypatch, sessions, "v3.0.0")
            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["has_update"] is False and r["insight_id"] is None, r
            assert len(await _insights(sessions)) == 0

            _patch(monkeypatch, sessions, None)
            r2 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r2["latest_version"] is None and r2["insight_id"] is None, r2
            assert len(await _insights(sessions)) == 0
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_never_checked_project_bypasses_interval_gate():
    """新登记项目不等 6h 窗口；且这条路径不推进 upstream_last_run_at。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as db:
                fresh = Project(name="up-t-fresh", slug="up-t-fresh", is_locked=False,
                                tags=["开源"], upstream_url="https://github.com/o/fresh",
                                upstream_checked_at=None)
                old = Project(name="up-t-old", slug="up-t-old", is_locked=False,
                              tags=["开源"], upstream_url="https://github.com/o/old",
                              upstream_checked_at=upstream_jobs.utcnow())
                db.add_all([fresh, old])
                await db.flush()
                config = ScheduleConfig(upstream_check_enabled=True,
                                        upstream_check_interval_hours=6,
                                        upstream_last_run_at=upstream_jobs.utcnow())
                db.add(config)
                await db.commit()
                stamp_before = config.upstream_last_run_at

                # 窗口没到：只应放行 fresh 那一条
                queued = await enqueue_scheduled_upstream_check(db, config, now=upstream_jobs.utcnow())
                assert queued == 1, f"只应放行新登记项目，实际 {queued}"
                jobs = list((await db.execute(
                    select(Job).where(Job.job_type == "upstream_check")
                )).scalars().all())
                assert len(jobs) == 1 and jobs[0].payload["project_id"] == fresh.id
                assert config.upstream_last_run_at == stamp_before, \
                    "未到期路径不得推进窗口时间戳（否则 6h 周期被新项目无限推迟）"

                # 窗口到期：两条都应入队
                config.upstream_last_run_at = stamp_before - timedelta(hours=7)
                await db.commit()
                assert await enqueue_scheduled_upstream_check(db, config) == 2
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())

def test_never_checked_without_url_is_not_bypassed():
    """风暴防护：无 upstream_url 的新登记项目**不**走立即放行。

    无 url 时 handler 走 _try_search_fill（真网络搜索）且搜不到就提前 return、
    不写 upstream_checked_at —— 若放行它们，调度循环每 CHECK_INTERVAL 就会
    重新入队一次搜索（本模块开头明令要防的"重试风暴"）。
    """
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            async with sessions() as db:
                tagged_no_url = Project(name="up-t-nourl", slug="up-t-nourl", is_locked=False,
                                        tags=["开源"], upstream_url=None,
                                        upstream_checked_at=None)
                db.add(tagged_no_url)
                await db.flush()
                config = ScheduleConfig(upstream_check_enabled=True,
                                        upstream_check_interval_hours=6,
                                        upstream_last_run_at=upstream_jobs.utcnow())
                db.add(config)
                await db.commit()

                queued = await enqueue_scheduled_upstream_check(db, config, now=upstream_jobs.utcnow())
                assert queued == 0, f"无 url 的新项目不该被立即放行，实际 {queued}"
                jobs = list((await db.execute(
                    select(Job).where(Job.job_type == "upstream_check")
                )).scalars().all())
                assert jobs == [], f"不应入队，实际 {len(jobs)} 条"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())

def test_pick_version_priority_and_commit_fallback():
    """版本标识优先级：release → tag → commit 兜底；都没有则 None（不伪造）。"""
    from app.services.upstream_jobs import _pick_version

    # ① release 优先
    assert _pick_version({"tag_name": "v1.2.3"}, [{"name": "v1.0.0"}], [{"sha": "a" * 40}]) == "v1.2.3"
    # ② 无 release（404 时 _get 返回 None）→ 退 tags
    assert _pick_version(None, [{"name": "v0.9.0"}], [{"sha": "b" * 40}]) == "v0.9.0"
    # ③ 既无 release 也无 tag → commit 短哈希，且必须带前缀（不冒充版本号）
    picked = _pick_version(None, [], [{"sha": "c" * 40}])
    assert picked == "commit:" + "c" * 12, picked
    # ④ release 是 dict 但两个键都空 → 继续往下走，不得返回 None 短路
    assert _pick_version({"tag_name": "", "name": ""}, [{"name": "v2.0.0"}], None) == "v2.0.0"
    # ⑤ 三个都空 → None
    assert _pick_version(None, [], []) is None
    assert _pick_version(None, None, None) is None
    # ⑥ 脏数据（空列表元素）不得抛异常
    assert _pick_version(None, [None], [None]) is None
