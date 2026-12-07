"""治本口径回归（老板 2026-09-23 拍板 (c)）：**同项目上游升级只保留一张活卡**。

被覆盖的实现（都在 `app/services/upstream_jobs.py`）：
- `ACTIVE_INSIGHT_STATES` —— 活卡界定（new / snoozed = 活；adopted / dismissed 不动）；
- `plan_upstream_dedup()` —— 留哪张 / 关哪张（纯函数，job 与脚本共用）；
- `close_superseded_insight()` —— 唯一的关闭实现（状态 + 谱系 reject 节点 + 状态账 activity）；
- `scripts/dedup_upstream_insights.py` —— 存量清理（dry-run 零写入自证 / apply 列纪律自证）。

八类断言（卡 task-48 的验收清单）+ 可证伪性：
① 新卡产生 ⇒ 同项目老活卡被关闭且 decision_note 指明指向新卡；
② adopted **不动**（负例：关掉它等于暗示"已建的那张待办卡被撤销"）；
③ 同版本重复检查 ⇒ **零关闭、零 churn**（幂等）；
④ 无上游变化 ⇒ 零动作（不落卡、不关任何卡、不写任何 activity / 谱系节点）；
⑤ 每张被关闭卡都有 activity（from→to + 被关卡 id + 接管卡 id），与谱系节点 1:1；
⑥ 脚本 dry-run **零写入**（指纹 / 计数 / revision 前后一致）；
⑦ 脚本 apply **只改允许列**（state / decision_note / decided_by / decided_at），其余列逐列不变；
⑧ 可证伪性：把关闭实现置空 ⇒ ① 的断言必须变红（证明它不是空断言）。

harness 同 `test_upstream_insight.py`：自建隔离 engine + `create_all`，job 的 session 来源与
网络解析都被替换（不发真请求）；脚本用 `--db <临时文件>` 直跑。**绝不碰生产库**。
"""

import asyncio
import json
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: E402,F401
from app.database import Base  # noqa: E402
from app.models.activity import ActivityLog  # noqa: E402
from app.models.insight import Insight  # noqa: E402
from app.models.lineage import LineageNode  # noqa: E402
from app.models.project import Project  # noqa: E402
from app.services import upstream_jobs  # noqa: E402
from app.services.upstream_jobs import (  # noqa: E402
    ACTIVE_INSIGHT_STATES,
    SUPERSEDE_ACTION,
    plan_upstream_dedup,
)

from scripts import dedup_upstream_insights as dedup  # noqa: E402


# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------

def _url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path.as_posix()}"


async def _make_db(path: Path):
    """建隔离库（create_all）+ 返回 session 工厂。"""
    engine = create_async_engine(_url(path))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _patch_network(monkeypatch, sessions, version):
    """替换 handler 的 session 工厂与网络版本解析（不发真请求）。"""
    monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

    async def _fake(url):
        return version
    monkeypatch.setattr(upstream_jobs, "_resolve_latest_version", _fake)


async def _seed_project(sessions, slug, *, known=None, latest=None) -> str:
    async with sessions() as db:
        proj = Project(
            name=slug, slug=slug, is_locked=False, tags=["开源"],
            upstream_url="https://github.com/o/r",
            upstream_known_version=known, upstream_latest_version=latest,
        )
        db.add(proj)
        await db.flush()
        pid = proj.id
        await db.commit()
    return pid


async def _seed_card(sessions, pid, version, state, *, title=None, evidence_extra=None):
    """直接落一张上游卡（给负例/存量场景造数，不经过 job）。"""
    async with sessions() as db:
        card = Insight(
            kind="optimize",
            target_project_id=pid,
            title=title or f"「{pid[:8]}」上游有新版本 {version}（升级需老板授权）",
            rationale="测试造数",
            evidence=[{
                "type": "upstream", "latest_version": version,
                "url": "https://github.com/o/r", "project_id": pid,
                **(evidence_extra or {}),
            }],
            state=state,
            writer="agent:upstream-check",
            model="github-releases-api",
            confidence=1.0,
        )
        db.add(card)
        await db.flush()
        cid = card.id
        await db.commit()
    return cid


async def _cards(sessions, pid=None):
    async with sessions() as db:
        q = select(Insight)
        if pid:
            q = q.where(Insight.target_project_id == pid)
        return list((await db.execute(q)).scalars().all())


async def _activities(sessions, action=SUPERSEDE_ACTION):
    async with sessions() as db:
        return list((await db.execute(
            select(ActivityLog).where(ActivityLog.action == action)
        )).scalars().all())


async def _state_rows(sessions):
    """(id, state, decision_note, decided_by, revision) 快照 —— 零写入判据用。"""
    async with sessions() as db:
        return sorted(
            (await db.execute(text(
                "SELECT id, state, IFNULL(decision_note,''), IFNULL(decided_by,''), revision "
                "FROM insights"
            ))).fetchall()
        )


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 纯函数：留哪张 / 关哪张
# ---------------------------------------------------------------------------

def test_plan_keeps_one_active_card_and_is_deterministic(tmp_path):
    """判据本身：活卡只留一张；keeper 优先取版本 == 项目最新；结果与输入顺序无关。"""
    async def run():
        engine, sessions = await _make_db(tmp_path / "plan.db")
        try:
            pid = await _seed_project(sessions, "plan-proj", latest="v2.0.0")
            old_id = await _seed_card(sessions, pid, "v1.0.0", "new")
            new_id = await _seed_card(sessions, pid, "v2.0.0", "new")
            adopted_id = await _seed_card(sessions, pid, "v0.9.0", "adopted")
            hist_id = await _seed_card(sessions, pid, "v0.5.0", "dismissed")
            cards = await _cards(sessions, pid)

            keeper, to_close = plan_upstream_dedup(cards, latest_version="v2.0.0")
            assert keeper.id == new_id, (keeper.id, new_id)
            assert [c.id for c in to_close] == [old_id], [c.id for c in to_close]
            # adopted / dismissed 既不是 keeper 也不在待关里（不动作）
            assert adopted_id not in [c.id for c in to_close]
            assert hist_id not in [c.id for c in to_close]

            # 顺序无关：打乱输入得到同一个 keeper
            by_id = {c.id: c for c in cards}
            for shuffled in (
                [by_id[hist_id], by_id[adopted_id], by_id[new_id], by_id[old_id]],
                [by_id[old_id], by_id[new_id]],
                [by_id[new_id], by_id[old_id]],
            ):
                k2, _ = plan_upstream_dedup(shuffled, latest_version="v2.0.0")
                assert k2.id == new_id, shuffled

            # latest_version 命不中（脏值）→ 退到"最新一张"，不猜、不报错
            k3, c3 = plan_upstream_dedup(cards, latest_version="v9.9.9")
            assert k3.id == new_id, (k3.id, new_id)  # created_at 最新的活卡
            assert len(c3) == 1 and c3[0].id == old_id, [c.id for c in c3]
        finally:
            await engine.dispose()

    _run(run())


def test_active_states_definition_is_pinned():
    """活卡界定是**显式常量**（不是散在各处的字面量）：new/snoozed 活，adopted/dismissed 不活。"""
    assert set(ACTIVE_INSIGHT_STATES) == {"new", "snoozed"}
    assert SUPERSEDE_ACTION == "insight_supersede"


def test_policy_publishes_the_supersede_rule_and_bumps_version():
    """契约可见性（task-48 ⑥）：policy 的 insights.rules 必须写明"系统会自动改状态"。

    agent 只会照着 policy 理解板面；不写这条，它就会把"卡自己变成 dismissed"当异常。
    version 断言一并钉住：改契约内容必须递增（`constants.py` 该行既有规则）。
    """
    from app.constants import POLICY_VERSION
    from app.policy import build_policy

    body = build_policy()
    rules = " ".join(body["states"]["insights"]["rules"])
    assert "系统自动取代" in rules, rules
    assert "insight_supersede" in rules, rules
    assert "adopted 不碰" in rules, rules
    assert body["version"] == POLICY_VERSION
    # v2（谱系写端点契约）之后本批又动了一次口径 ⇒ 必须是 v3 及以上。
    # ⚠️ E81/task-81 修正：这里原来写死 `== "3"`，把契约版本**冻在本卡**了 —— 任何后续契约增强
    # （如已登记的 `/api/tasks/stats`）都会把它误红。本卡要守的是"task-48 的口径确实进过契约、
    # 且当时递增过"，故改成**下界断言**；当前值由 `constants.py` 的版本注释链（v2/v3/v4…）负责。
    assert int(POLICY_VERSION) >= 3, POLICY_VERSION


# ---------------------------------------------------------------------------
# ① 新卡产生 ⇒ 老活卡被关闭且指明指向
# ---------------------------------------------------------------------------

def test_new_version_closes_old_active_card_and_points_to_new(tmp_path, monkeypatch):
    """① 三个版本连续到来 ⇒ 始终只剩一张活卡，两张老卡被关且各自指向后一张。"""
    async def run():
        engine, sessions = await _make_db(tmp_path / "lifecycle.db")
        try:
            pid = await _seed_project(sessions, "life-proj")

            _patch_network(monkeypatch, sessions, "v1.0.0")
            r1 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            _patch_network(monkeypatch, sessions, "v2.0.0")
            r2 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            _patch_network(monkeypatch, sessions, "v3.0.0")
            r3 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r1["insight_id"] and r2["insight_id"] and r3["insight_id"], (r1, r2, r3)

            cards = {c.id: c for c in await _cards(sessions, pid)}
            assert len(cards) == 3, "旧卡不删（版本历史留档）"
            active = [c for c in cards.values() if c.state in ACTIVE_INSIGHT_STATES]
            assert [c.id for c in active] == [r3["insight_id"]], [c.id for c in active]
            assert cards[r1["insight_id"]].state == "dismissed"
            assert cards[r2["insight_id"]].state == "dismissed"
            # 被关卡的理由必须**指明指向哪张新卡**（可读、可回查）
            note1 = cards[r1["insight_id"]].decision_note or ""
            assert r2["insight_id"] in note1 and "v2.0.0" in note1, note1
            note2 = cards[r2["insight_id"]].decision_note or ""
            assert r3["insight_id"] in note2 and "v3.0.0" in note2, note2
            # 保留卡与接管链一致：同项目活卡恰好一张 = 项目最新版本那张
            assert active[0].evidence[0]["latest_version"] == "v3.0.0"
        finally:
            await engine.dispose()

    _run(run())


# ---------------------------------------------------------------------------
# ② adopted 不动（负例）
# ---------------------------------------------------------------------------

def test_adopted_card_is_never_touched(tmp_path, monkeypatch):
    """② adopted = 已采纳 → 已建待办卡：关闭它会暗示那张待办卡被撤销 ⇒ 一律不碰。"""
    async def run():
        engine, sessions = await _make_db(tmp_path / "adopted.db")
        try:
            pid = await _seed_project(sessions, "adopt-proj")
            adopted_id = await _seed_card(sessions, pid, "v1.0.0", "adopted")

            _patch_network(monkeypatch, sessions, "v2.0.0")
            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], r

            cards = {c.id: c for c in await _cards(sessions, pid)}
            assert cards[adopted_id].state == "adopted", cards[adopted_id].state
            assert cards[adopted_id].decision_note is None, "不该给 adopted 卡补决策快照"
            async with sessions() as db:
                nodes = list((await db.execute(
                    select(LineageNode).where(LineageNode.source_ref == adopted_id)
                )).scalars().all())
            assert nodes == [], f"不该给 adopted 卡写谱系节点：{nodes}"
            assert await _activities(sessions) == [], "不该对 adopted 卡写关闭留痕"
        finally:
            await engine.dispose()

    _run(run())


# ---------------------------------------------------------------------------
# ③ 同版本 ⇒ 零 churn（幂等）
# ---------------------------------------------------------------------------

def test_same_version_recheck_is_zero_churn(tmp_path, monkeypatch):
    """③ 同版本重复检查：不新开、不关闭、不写新 activity（两次重跑计数都不变）。"""
    async def run():
        engine, sessions = await _make_db(tmp_path / "churn.db")
        try:
            pid = await _seed_project(sessions, "churn-proj")
            _patch_network(monkeypatch, sessions, "v1.0.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            _patch_network(monkeypatch, sessions, "v2.0.0")
            r2 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})  # 同版本重跑

            after_first = await _state_rows(sessions)
            acts_first = len(await _activities(sessions))
            assert acts_first == 1, "只有一次真实的取代，才允许一条状态账"

            for _ in range(2):  # 再跑两轮，必须完全安静
                r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
                assert r["insight_id"] is None, r
            assert await _state_rows(sessions) == after_first, "同版本重跑不得改动任何卡"
            assert len(await _activities(sessions)) == acts_first, "同版本重跑不得新增留痕"
            assert len(await _cards(sessions, pid)) == 2, "同版本重跑不得新增卡"
            assert r2["insight_id"] is not None
        finally:
            await engine.dispose()

    _run(run())


# ---------------------------------------------------------------------------
# ④ 无上游变化 ⇒ 零动作
# ---------------------------------------------------------------------------

def test_no_upstream_change_means_no_action(tmp_path, monkeypatch):
    """④ 版本 == known_version（无更新）⇒ 不落卡；且 **snoozed 卡绝不被自动关**。

    ⚠️ **本用例在 2026-09-26 之后守护的东西变了，理由句必须照此读**（独立复核裁定）：
      原docstring 的理由是"无变化 ⇒ 零动作"，那**不再是**本用例的真正保护点 ——
      现在 `known == latest` 时会走**收敛路径**（卡 83669bc0），它是**会**关了卡的。
      它之所以仍然全绿，是因为收敛**只关 `new`、绝不碰 `snoozed`**。三条证据：
        ① snooze **按设计不留理由**（`api/insights.py`：snoozed 非终态 → 不写节点、不写决策快照），
           生产两张 snoozed 卡的 decision_note/decided_by **全是 None** ⇒ 关上时没有人的意图可保；
        ② **解铃只有人**：`resurface` 只在 `by=human` 时放行 ⇒ 机器关掉、只有人能复原；
        ③ 全库跑触发条件，**唯一命中的就是 workbuddy2api 的一张 snoozed 卡** ——
           若不过滤，本功能今天唯一的实际效果就是静默关掉一张人说过"稍后"的卡。
      ⇒ 这条**不是防 churn，是防越权**。改它之前先读上面三条。
    """
    async def run():
        engine, sessions = await _make_db(tmp_path / "noop.db")
        try:
            pid = await _seed_project(sessions, "noop-proj", known="v1.0.0")
            snoozed_id = await _seed_card(sessions, pid, "v0.9.0", "snoozed")

            _patch_network(monkeypatch, sessions, "v1.0.0")
            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["has_update"] is False and r["insight_id"] is None, r

            cards = {c.id: c for c in await _cards(sessions, pid)}
            assert cards[snoozed_id].state == "snoozed", "无变化时 snoozed 卡也不该被关"
            assert await _activities(sessions) == []
            async with sessions() as db:
                nodes = list((await db.execute(select(LineageNode))).scalars().all())
            assert nodes == []
        finally:
            await engine.dispose()

    _run(run())


# ---------------------------------------------------------------------------
# ⑤ 留痕：activity 与谱系 1:1，字段齐
# ---------------------------------------------------------------------------

def test_each_closed_card_has_activity_with_from_to_and_target(tmp_path, monkeypatch):
    """⑤ 每张被关的卡：一条 activity（from→to + 被关卡 id + 接管卡 id）+ 一个 reject 谱系节点。"""
    async def run():
        engine, sessions = await _make_db(tmp_path / "trace.db")
        try:
            pid = await _seed_project(sessions, "trace-proj")
            # 一张 snoozed 活卡 + 一张 new 活卡（存量脏数据的形态）
            snoozed_id = await _seed_card(sessions, pid, "v1.0.0", "snoozed")
            _patch_network(monkeypatch, sessions, "v2.0.0")
            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            new_id = r["insight_id"]
            assert new_id, r

            acts = await _activities(sessions)
            assert len(acts) == 1, acts
            act = acts[0]
            assert act.actor == "agent:upstream-check", act.actor
            assert act.from_status == "snoozed" and act.to_status == "dismissed", \
                (act.from_status, act.to_status)
            detail = act.detail or {}
            assert detail.get("closed_insight_id") == snoozed_id, detail
            assert detail.get("superseded_by") == new_id, detail
            assert detail.get("old_version") == "v1.0.0", detail
            assert detail.get("new_version") == "v2.0.0", detail
            assert detail.get("reason") == "superseded", detail
            assert detail.get("via") == "job:upstream_check", detail
            assert snoozed_id in (act.note or "") or new_id in (act.note or ""), act.note

            async with sessions() as db:
                nodes = list((await db.execute(
                    select(LineageNode).where(LineageNode.source_ref == snoozed_id)
                )).scalars().all())
            assert len(nodes) == 1 and nodes[0].node_type == "reject", nodes
            assert nodes[0].actor == "agent:upstream-check", nodes[0].actor
            # 状态账与决策账**一一对应**（不重复、不漏）
            assert {a.detail["closed_insight_id"] for a in acts} == {n.source_ref for n in nodes}
        finally:
            await engine.dispose()

    _run(run())


def test_duplicate_same_version_cards_are_closed_by_cleanup_reason(tmp_path):
    """⑤-补（存量形态）：同版本多张活卡 ⇒ 脚本关掉多余的那张，reason=duplicate。"""
    async def run():
        engine, sessions = await _make_db(tmp_path / "dup.db")
        try:
            pid = await _seed_project(sessions, "dup-proj", latest="v1.0.0")
            first = await _seed_card(sessions, pid, "v1.0.0", "new")
            second = await _seed_card(sessions, pid, "v1.0.0", "snoozed")

            rc = await dedup.run(dedup.build_parser().parse_args(
                ["--apply", "--by", "agent:dsh-b", "--db", str(tmp_path / "dup.db")]
            ))
            assert rc == 0, rc

            cards = {c.id: c for c in await _cards(sessions, pid)}
            assert cards[second].state in ACTIVE_INSIGHT_STATES, "created_at 最新的活卡应被保留"
            assert cards[first].state == "dismissed", cards[first].state
            acts = await _activities(sessions)
            assert len(acts) == 1 and acts[0].detail["reason"] == "duplicate", acts
            assert acts[0].detail["closed_insight_id"] == first, acts[0].detail
            assert acts[0].detail["superseded_by"] == second, acts[0].detail
            assert acts[0].actor == "agent:dsh-b", acts[0].actor
            assert acts[0].detail["via"] == dedup.VIA, acts[0].detail
            assert acts[0].from_status == "new" and acts[0].to_status == "dismissed", \
                (acts[0].from_status, acts[0].to_status)
        finally:
            await engine.dispose()

    _run(run())


# ---------------------------------------------------------------------------
# ⑥ 脚本 dry-run 零写入
# ---------------------------------------------------------------------------

def test_script_dry_run_is_zero_write(tmp_path, capsys):
    """⑥ dry-run：打印逐卡表格 + 自证零写入；库内一切逐位不变（含 revision）。"""
    async def run():
        engine, sessions = await _make_db(tmp_path / "dryrun.db")
        try:
            pid = await _seed_project(sessions, "dry-proj", latest="v2.0.0")
            await _seed_card(sessions, pid, "v1.0.0", "new")
            await _seed_card(sessions, pid, "v2.0.0", "snoozed")
            before = await _state_rows(sessions)

            rc = await dedup.run(dedup.build_parser().parse_args(
                ["--dry-run", "--db", str(tmp_path / "dryrun.db")]
            ))
            out = capsys.readouterr().out
            assert rc == 0, rc
            assert "零写入复核：PASS" in out, out
            # 表格逐卡可见：哪张留、哪张关、指向谁
            assert "留·活卡" in out and "关" in out, out
            assert "指向保留卡" in out, out

            after = await _state_rows(sessions)
            assert after == before, "dry-run 不得改动任何一行"
            assert await _activities(sessions) == [], "dry-run 不得写留痕"
            async with sessions() as db:
                assert list((await db.execute(select(LineageNode))).scalars().all()) == []
            # 幂等：dry-run 之后仍是同一个计划（同一份数据算出同一个 keeper）
            async with sessions() as db:
                plan2 = await dedup.build_plan(db, project_slug="dry-proj")
            assert dedup._plan_summary(plan2)["to_close"] == 1, plan2
        finally:
            await engine.dispose()

    _run(run())


def test_script_fails_closed_without_mode(tmp_path):
    """⑥-补 fail-closed：不给 --dry-run/--apply ⇒ 退出码 2，绝不默认写库。"""
    async def run():
        engine, sessions = await _make_db(tmp_path / "closed.db")
        try:
            pid = await _seed_project(sessions, "closed-proj")
            await _seed_card(sessions, pid, "v1.0.0", "new")
            before = await _state_rows(sessions)

            rc = await dedup.run(dedup.build_parser().parse_args(
                ["--db", str(tmp_path / "closed.db")]
            ))
            assert rc == dedup.EXIT_USAGE, rc
            assert await _state_rows(sessions) == before
            # 非法 actor 同样 fail-closed
            rc2 = await dedup.run(dedup.build_parser().parse_args(
                ["--apply", "--by", "robot", "--db", str(tmp_path / "closed.db")]
            ))
            assert rc2 == dedup.EXIT_USAGE, rc2
            assert await _state_rows(sessions) == before
        finally:
            await engine.dispose()

    _run(run())


# ---------------------------------------------------------------------------
# ⑦ 脚本 apply 只改允许列
# ---------------------------------------------------------------------------

def test_script_apply_touches_only_allowed_columns(tmp_path, capsys):
    """⑦ apply：只改 state/decision_note/decided_by/decided_at，其余列逐列不变。"""
    async def run():
        engine, sessions = await _make_db(tmp_path / "apply.db")
        try:
            pid = await _seed_project(sessions, "apply-proj", latest="v2.0.0")
            old_id = await _seed_card(sessions, pid, "v1.0.0", "new",
                                      evidence_extra={"local_version": "1.0.0"})
            keep_id = await _seed_card(sessions, pid, "v2.0.0", "new")
            bystander = await _seed_card(sessions, pid, "v0.1.0", "adopted")

            before_rows, cols = await _snapshot(tmp_path / "apply.db")
            rc = await dedup.run(dedup.build_parser().parse_args(
                ["--apply", "--by", "agent:dsh-b", "--db", str(tmp_path / "apply.db")]
            ))
            out = capsys.readouterr().out
            assert rc == 0, rc
            assert "列纪律复核：PASS" in out, out
            assert "幂等复核：PASS" in out, out

            after_rows, _ = await _snapshot(tmp_path / "apply.db")
            assert set(before_rows) == set(after_rows), "行集合不得变化"
            allowed = set(dedup.ALLOWED_CHANGED_COLUMNS)
            for iid, row_before in before_rows.items():
                row_after = after_rows[iid]
                changed = {cols[i] for i in range(len(cols)) if row_before[i] != row_after[i]}
                if iid == old_id:
                    assert changed and changed <= allowed, changed
                else:
                    assert not changed, (iid, changed)
            # revision 明确不变（属于 revise 的域，本脚本不碰）
            idx = cols.index("revision")
            assert before_rows[old_id][idx] == after_rows[old_id][idx]

            cards = {c.id: c for c in await _cards(sessions, pid)}
            assert cards[old_id].state == "dismissed"
            assert cards[old_id].decided_by == "agent:dsh-b"
            assert cards[old_id].decided_at is not None
            assert keep_id in (cards[old_id].decision_note or ""), cards[old_id].decision_note
            assert cards[keep_id].state == "new" and cards[bystander].state == "adopted"

            # 幂等：立刻再 apply 一次 ⇒ 0 张待关、0 条新留痕、逐行不变
            acts_before = len(await _activities(sessions))
            rows_before_second = await _state_rows(sessions)
            rc2 = await dedup.run(dedup.build_parser().parse_args(
                ["--apply", "--by", "agent:dsh-b", "--db", str(tmp_path / "apply.db")]
            ))
            assert rc2 == 0, rc2
            assert len(await _activities(sessions)) == acts_before, "第二次 apply 不得新开留痕"
            assert await _state_rows(sessions) == rows_before_second, "第二次 apply 不得改动任何行"
        finally:
            await engine.dispose()

    _run(run())


async def _snapshot(db_file: Path):
    engine, sessions = await _make_db(db_file)
    try:
        async with sessions() as db:
            return await dedup.snapshot_all_columns(db)
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# ⑧ 可证伪性：把关闭实现置空 ⇒ ① 的断言必须变红
# ---------------------------------------------------------------------------

def test_falsifiability_disabling_close_breaks_the_core_assertion(tmp_path, monkeypatch):
    """⑧ 可证伪性自证：若把 `close_superseded_insight` 换成 no-op，① 的核心断言必须失败。

    做法：同一场景跑两遍 —— 真实实现下断言成立；置空实现下**同样的断言**必须抛 AssertionError。
    这条测试的价值不在"通过"，而在证明 ① 的断言**真的在检查行为**（不是恒真）。
    """
    async def scenario(monkeypatch_active: bool) -> tuple[str, str]:
        engine, sessions = await _make_db(tmp_path / f"falsify-{monkeypatch_active}.db")
        try:
            pid = await _seed_project(sessions, f"falsify-{monkeypatch_active}")
            if not monkeypatch_active:
                async def _noop(db, ins, **kwargs):
                    return False
                monkeypatch.setattr(upstream_jobs, "close_superseded_insight", _noop)
            _patch_network(monkeypatch, sessions, "v1.0.0")
            r1 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            _patch_network(monkeypatch, sessions, "v2.0.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            cards = {c.id: c for c in await _cards(sessions, pid)}
            return r1["insight_id"], cards[r1["insight_id"]].state
        finally:
            await engine.dispose()

    old_id, state_real = _run(scenario(True))
    assert state_real == "dismissed", (old_id, state_real)

    old_id2, state_off = _run(scenario(False))
    assert old_id2 and state_off == "new", "置空后老卡应保持 new（场景本身是有效的）"
    # 同一条断言在置空实现下必须变红 —— 证明它承载了真实行为
    try:
        assert state_off == "dismissed", f"老卡 {old_id2[:8]} 未被关闭：{state_off}"
    except AssertionError:
        pass
    else:  # pragma: no cover
        raise AssertionError("可证伪性失败：关掉实现后断言仍然通过，说明断言是空的")


# ---------------------------------------------------------------------------
# 交付自证：计划可机读（给 Lead 打表用）
# ---------------------------------------------------------------------------

def test_plan_json_shape_is_machine_readable(tmp_path, capsys):
    """计划里逐卡带 (id / state / version / decision / note)，`--json` 可直接喂给复核脚本。"""
    async def run():
        engine, sessions = await _make_db(tmp_path / "json.db")
        try:
            pid = await _seed_project(sessions, "json-proj", latest="v3.0.0")
            await _seed_card(sessions, pid, "v1.0.0", "dismissed")
            await _seed_card(sessions, pid, "v2.0.0", "new")
            await _seed_card(sessions, pid, "v3.0.0", "new")
            rc = await dedup.run(dedup.build_parser().parse_args(
                ["--dry-run", "--json", "--db", str(tmp_path / "json.db")]
            ))
            out = capsys.readouterr().out
            assert rc == 0, rc
            # 脚本在 JSON 之后还打印自证行 ⇒ 用 raw_decode 只吃第一个 JSON 文档
            payload, _end = json.JSONDecoder().raw_decode(out[out.index("{"):])
            entry = payload["plan"][0]
            assert entry["slug"] == "json-proj" and entry["keeper_version"] == "v3.0.0", entry
            assert payload["summary"]["to_close"] == 1, payload["summary"]
            decisions = {r["id8"]: r["decision"] for r in entry["rows"]}
            assert sorted(decisions.values()) == sorted(["留·历史", "留·活卡", "关"]), decisions
        finally:
            await engine.dispose()

    _run(run())

def test_converged_closes_new_cards_only(tmp_path, monkeypatch):
    """卡 83669bc0 收敛路径：`known == latest` 时**只关 new**，snoozed 原样不动。

    独立复核裁定（2026-09-26）：只关 new。证据见 test_no_upstream_change_means_no_action 的 docstring。
    本用例把"只关 new"钉死，并验证收敛走的是**唯一关闭实现**（reason=converged、恰好 1 条 activity、
    1 个 reject 节点）。
    """
    async def run():
        engine, sessions = await _make_db(tmp_path / "conv.db")
        try:
            # known == latest ⇒ 触发收敛
            pid = await _seed_project(sessions, "conv-proj", known="v1.0.0")
            new_id = await _seed_card(sessions, pid, "v1.0.0", "new")
            snz_id = await _seed_card(sessions, pid, "v0.9.0", "snoozed")

            _patch_network(monkeypatch, sessions, "v1.0.0")
            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["has_update"] is False, r
            assert r["insight_id"] is None, "追平时不该落新卡"
            assert r["converged_insight_ids"] == [new_id], ("只该关 new 那一张", r)

            cards = {c.id: c for c in await _cards(sessions, pid)}
            assert cards[new_id].state == "dismissed", "new 卡应被收敛关闭"
            assert cards[snz_id].state == "snoozed", "**snoozed 绝不能被自动关**（防越权）"
            assert cards[snz_id].decision_note is None, "snoozed 的快照不该被碰"
            assert cards[snz_id].decided_by is None, "snoozed 的署名不该被碰"

            # 走的是唯一关闭实现 ⇒ activity 1 条、reject 节点 1 个（不是自己写的第二份）
            acts = await _activities(sessions)
            assert len(acts) == 1, ("恰好一条状态账", [a.action for a in acts])
            async with sessions() as db:
                nodes = list((await db.execute(select(LineageNode))).scalars().all())
            assert len(nodes) == 1, "恰好一个 reject 节点"
            assert nodes[0].node_type == "reject"
        finally:
            await engine.dispose()

    _run(run())


def test_convergence_preserves_human_decision_note(tmp_path, monkeypatch):
    """收敛**不得覆盖人已写下的理由**（复核者实测出的反例，钉住它）。

    背景：我第一版自己在收敛里写了一份关闭逻辑（复制了 state/decision_note/reject/activity），
    复核者实测后果 ——「**谱系**保住了人的理由（reject 节点不覆盖），但**卡面** decision_note
    被系统文案顶掉」= 一半守纪律一半没守。
    现在收敛改为调用唯一实现 `close_superseded_insight`，快照规则由它统一管。
    """
    async def run():
        engine, sessions = await _make_db(tmp_path / "convhuman.db")
        try:
            pid = await _seed_project(sessions, "conv-h", known="v1.0.0")
            cid = await _seed_card(sessions, pid, "v1.0.0", "new")
            # 人先给过理由（+ 已有 reject 节点 ⇒ 走"人工理由已在"分支）
            human_note = "HUMAN DECISION: 已人工确认无需升级，理由 A"
            async with sessions() as db:
                ins = await db.get(Insight, cid)
                ins.decision_note = human_note
                ins.decided_by = "human"
                await db.commit()
                from app.services.lineage import record_lineage
                await record_lineage(
                    db, node_type="reject", source_ref=cid, project_id=pid,
                    note=human_note, actor="human",
                )
                await db.commit()

            _patch_network(monkeypatch, sessions, "v1.0.0")
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})

            async with sessions() as db:
                ins = await db.get(Insight, cid)
                assert ins.state == "dismissed"
                assert ins.decision_note == human_note, (
                    "人的理由**不得**被系统文案覆盖（谱系是人的账本）", ins.decision_note)
                assert ins.decided_by == "human", ins.decided_by
        finally:
            await engine.dispose()

    _run(run())