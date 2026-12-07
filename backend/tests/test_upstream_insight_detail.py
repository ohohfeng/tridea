"""离线回归：上游版本、发布详情、本机只读探测、compare 基线、路径映射与失败原因。

    临时库与假 GitHub 客户端验证新卡正文/结构化 marker 同源、既有键保持、同版本去重。
    授权说明另有独立语义、单段与可失败变异验收。测试不查询真实服务或修改被跟踪项目。
"""

import asyncio
import json
import re
import shutil
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: E402,F401
from app.database import Base  # noqa: E402
from app.models.insight import Insight  # noqa: E402
from app.models.project import Project  # noqa: E402
from app.services import upstream_jobs  # noqa: E402


# ---------------------------------------------------------------------------
# 隔离库 + 离线 GitHub 夹具
# ---------------------------------------------------------------------------

async def make_session():
    tmp = tempfile.TemporaryDirectory()
    db_path = Path(tmp.name) / "upstream-detail.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return tmp, engine, sessions


async def seed_project(sessions, *, repo_path=None, known=None,
                       url="https://github.com/e10-fixture/widget", name="e10-fixture-project"):
    async with sessions() as db:
        proj = Project(
            name=name, slug=name, is_locked=False,
            tags=["开源"], upstream_url=url, upstream_known_version=known,
            repo_path=repo_path,
        )
        db.add(proj)
        await db.flush()
        pid = proj.id
        await db.commit()
    return pid


class _FakeResponse:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _FakeGitHub:
    """离线 GitHub：按 URL 后缀命中预置 JSON，记录全部请求 URL（用于"零真请求"断言）。

    `get()` 的签名与 **httpx.AsyncClient.get** 对齐（含 `headers`）—— E17 起上游请求会带
    `headers=` 参数（无 token 时为 `None`），假客户端签名不同会被当成异常静默吞掉、导致
    「所有取值变 None」这种假红。
    """

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[str] = []

    async def get(self, url, timeout=None, headers=None):  # 签名对齐 httpx.AsyncClient.get
        self.calls.append(url)
        for suffix, payload in self.routes.items():
            if url.endswith(suffix):
                return _FakeResponse(200, payload)
        return _FakeResponse(404, {"message": "Not Found"})

    def assert_offline(self):
        assert all(c.startswith("https://api.github.com/") for c in self.calls), self.calls
        assert all("e10-fixture" in c for c in self.calls), self.calls


def patch_llm_client(monkeypatch, fake: _FakeGitHub) -> None:
    """把 `_resolve_latest_version` 内部取客户端的钩子换成假客户端（函数内 import，故打模块属性）。"""
    import app.ai.llm as llm
    monkeypatch.setattr(llm, "get_shared_http_client", lambda: fake)


def _release(tag="v2.0.0", body=None, published="2026-09-20T10:00:00Z",
             html="https://github.com/e10-fixture/widget/releases/tag/v2.0.0"):
    return {
        "tag_name": tag,
        "published_at": published,
        "body": body if body is not None else f"{tag} 更新说明",
        "html_url": html,
    }


async def _cards(sessions):
    async with sessions() as db:
        return list((await db.execute(select(Insight))).scalars().all())


def _upstream_ev(card) -> dict:
    return next(e for e in card.evidence if e.get("type") == "upstream")


def _constraint_ev(card) -> dict:
    return next(e for e in card.evidence if e.get("type") == "constraint")


# ---------------------------------------------------------------------------
# ① 7 键齐全 + 截断标记
# ---------------------------------------------------------------------------

def test_full_response_seven_keys_and_truncation(monkeypatch, tmp_path):
    """① 假响应（5000 字符 body）→ 7 键齐全、截断到 4000 且 truncated=True。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            repo = tmp_path / "local-repo"
            repo.mkdir()
            (repo / "package.json").write_text(json.dumps({"name": "x", "version": "1.0.0"}), encoding="utf-8")
            pid = await seed_project(sessions, repo_path=str(repo))

            fake = _FakeGitHub({
                "releases/latest": _release(body="B" * 5000),
                "tags": [{"name": "v2.0.0"}, {"name": "1.0.0"}],   # 本机版本 1.0.0 是真 tag（E10-补4 校验）
            })
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], r
            card = (await _cards(sessions))[0]
            ev = _upstream_ev(card)

            # —— 新增 7 键齐全 ——
            for key in ("local_version", "local_version_source", "latest_published_at",
                        "latest_body", "latest_body_truncated", "latest_html_url",
                        "latest_compare_url"):
                assert key in ev, f"缺契约键 {key}: {sorted(ev)}"
            assert ev["local_version"] == "1.0.0"
            assert ev["local_version_source"] == "package.json:version"
            assert ev["latest_published_at"] == "2026-09-20T10:00:00Z"
            assert ev["latest_body_truncated"] is True
            assert len(ev["latest_body"]) == upstream_jobs.UPSTREAM_BODY_MAX == 4000
            assert ev["latest_html_url"].endswith("/releases/tag/v2.0.0")
            # compare 基线 = 本机版本（无人工基线时用它），head = release tag
            assert ev["latest_compare_url"] == (
                "https://github.com/e10-fixture/widget/compare/1.0.0...v2.0.0"
            ), ev["latest_compare_url"]
            fake.assert_offline()
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())

def _require_rc(proc):
    """E45/ae34c088：git 装配调用也要断言 rc —— 此前只有 init 那一处断言过。"""
    assert proc.returncode == 0, f"git 失败：{proc.stderr[-500:]}"
    return proc



def test_body_truncation_boundary_pair(monkeypatch):
    """截断标记的**边界对**（可证伪）：
    - 恰好 `UPSTREAM_BODY_MAX`(4000) → 原样保留、`truncated=False`
    - 4001 → 截到 4000、`truncated=True`（差 1 个字符也必须标出来，不许静默丢）
    另一侧：短 body 不许被标 True（否则前端显示"已截断"假信号）。
    """
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            cases = [
                ("boundary-short", "短说明", "v2.0.0", len("短说明"), False),
                ("boundary-exact", "x" * upstream_jobs.UPSTREAM_BODY_MAX, "v2.1.0",
                 upstream_jobs.UPSTREAM_BODY_MAX, False),
                ("boundary-over", "y" * (upstream_jobs.UPSTREAM_BODY_MAX + 1), "v2.2.0",
                 upstream_jobs.UPSTREAM_BODY_MAX, True),
            ]
            fake = _FakeGitHub({})  # 每个项目单独装一次假客户端（见循环内）
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            for name, body, tag, exp_len, exp_trunc in cases:
                pid = await seed_project(sessions, name=name)
                fake = _FakeGitHub({"releases/latest": _release(tag=tag, body=body),
                                    "tags": [{"name": tag}]})
                patch_llm_client(monkeypatch, fake)
                r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
                assert r["insight_id"], (name, r)

            # 逐卡断言（按 title 里的版本号定位，不依赖卡片顺序）
            seen = set()
            for card in await _cards(sessions):
                ev = _upstream_ev(card)
                for name, body, tag, exp_len, exp_trunc in cases:
                    if tag in card.title:
                        seen.add(name)
                        assert len(ev["latest_body"]) == exp_len, (name, len(ev["latest_body"]))
                        assert ev["latest_body_truncated"] is exp_trunc, (name, ev["latest_body_truncated"])
                        if exp_trunc:
                            assert ev["latest_body"] == body[:upstream_jobs.UPSTREAM_BODY_MAX], name
                        else:
                            assert ev["latest_body"] == body, (name, "未超限不许改动原文")
            assert seen == {c[0] for c in cases}, seen
            assert fake.calls, "夹具应至少被调用过"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# ② 只有 tag 无 release（其他字段如实 None，但仍落卡）
# ---------------------------------------------------------------------------

def test_tag_only_release_fields_are_none(monkeypatch):
    """② releases/latest 404（仓库只打 tag）→ body/published_at/html_url 为 None、仍落卡。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions)
            fake = _FakeGitHub({"tags": [{"name": "v3.1.4"}]})  # releases/latest → 404
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], f"只有 tag 也必须落卡：{r}"
            ev = _upstream_ev((await _cards(sessions))[0])
            assert ev["latest_version"] == "v3.1.4"
            assert ev["latest_body"] is None
            assert ev["latest_body_truncated"] is False
            assert ev["latest_published_at"] is None
            assert ev["latest_html_url"] is None
            # tags 里有 tag ⇒ compare 仍可拼（head 取 tags[0].name）
            assert ev["latest_compare_url"] is None or ev["latest_compare_url"].endswith("v3.1.4")
            fake.assert_offline()
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# E10-补2 ②：pre-release 仓库的详情回退（`/releases/latest` 404 → `/releases?per_page=10`）
# latest 跳过预发布时，只补一次 release 列表并精确匹配已选定 tag。
# ---------------------------------------------------------------------------

def test_prerelease_only_falls_back_to_release_list(monkeypatch):
    """latest 404 + tags 命中 → 回退列表并按 tag 匹配，详情取自**匹配到的那条**（不是第一条）。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions, name="e10-prerelease")
            decoy = _release(tag="demo-v4.2.7-alpha.2", body="诱饵：更早的 pre-release")
            target = _release(tag="demo-v4.2.8-alpha.3", body="真·目标版本说明 " + "Z" * 100,
                              published="2026-09-22T08:00:00Z",
                              html="https://github.com/e10-fixture/widget/releases/tag/demo-v4.2.8-alpha.3")
            fake = _FakeGitHub({
                "tags": [{"name": "demo-v4.2.8-alpha.3"}],           # latest → 404（不在 routes 里）
                "releases?per_page=10": [decoy, target],            # 列表第一条是**诱饵**
            })
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["latest_version"] == "demo-v4.2.8-alpha.3", r
            ev = _upstream_ev((await _cards(sessions))[0])
            assert ev["latest_version"] == "demo-v4.2.8-alpha.3"
            assert ev["latest_body"] and "真·目标版本说明" in ev["latest_body"], ev["latest_body"]
            assert "诱饵" not in (ev["latest_body"] or ""), "不许取列表第一条充数"
            assert ev["latest_published_at"] == "2026-09-22T08:00:00Z"
            assert ev["latest_html_url"].endswith("demo-v4.2.8-alpha.3"), ev["latest_html_url"]
            # 请求数语义：latest(404) + tags + releases 列表 = 3
            assert len(fake.calls) == 3, fake.calls
            assert fake.calls[-1].endswith("/releases?per_page=10"), fake.calls
            fake.assert_offline()
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_release_list_without_matching_tag_keeps_detail_none(monkeypatch):
    """列表里没有与选定版本匹配的条目 → **如实留空**（不编造、不拿别的版本顶替）。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions, name="e10-list-nomatch")
            fake = _FakeGitHub({
                "tags": [{"name": "v9.0.0"}],
                "releases?per_page=10": [_release(tag="v8.0.0", body="别的版本的说明")],
            })
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["latest_version"] == "v9.0.0", r
            ev = _upstream_ev((await _cards(sessions))[0])
            assert ev["latest_body"] is None and ev["latest_published_at"] is None, ev
            assert ev["latest_html_url"] is None and ev["latest_body_truncated"] is False
            assert len(fake.calls) == 3, fake.calls
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_success_path_does_not_fetch_release_list(monkeypatch):
    """**回归闸**：`releases/latest` 正常时**不发**列表请求（请求数仍 2）——
    回退只在拿不到详情时才走，不许变成"每次都打三次"。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions, name="e10-no-fallback")
            fake = _FakeGitHub({
                "releases/latest": _release(tag="v2.0.0", body="正常说明"),
                "tags": [{"name": "v2.0.0"}],
                "releases?per_page=10": [_release(tag="v2.0.0", body="不该被用到")],
            })
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            ev = _upstream_ev((await _cards(sessions))[0])
            assert ev["latest_body"] == "正常说明"
            assert len(fake.calls) == 2, fake.calls
            assert not any("?" in c for c in fake.calls), fake.calls
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_commit_fallback_skips_release_list(monkeypatch):
    """tagless 仓库（选定值 = `commit:<sha>`）：**没有 tag 可匹配**，故不打列表（避免白跑一次）。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions, name="e10-commit-nofallback")
            fake = _FakeGitHub({
                "commits?per_page=1": [{"sha": "b" * 40}],
                "releases?per_page=10": [_release(tag="v1.0.0", body="不该被用到")],
            })
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert str(r["latest_version"]).startswith("commit:"), r
            ev = _upstream_ev((await _cards(sessions))[0])
            assert ev["latest_body"] is None
            assert len(fake.calls) == 3, fake.calls           # latest + tags + commits
            assert not any("per_page=10" in c for c in fake.calls), fake.calls
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_pick_release_for_version_is_exact_match():
    """匹配器单元语义：只认精确相等；`name` 仅作次选；**跳过 draft**；非列表/畸形条目 → None。"""
    pick = upstream_jobs._pick_release_for_version
    assert pick([{"tag_name": "v1"}, {"tag_name": "v2"}], "v2") == {"tag_name": "v2"}
    assert pick([{"tag_name": "v1"}, {"tag_name": "v2"}], "v3") is None
    assert pick([{"name": "only-name"}], "only-name") == {"name": "only-name"}
    assert pick(None, "v1") is None
    assert pick([], "v1") is None
    assert pick(["junk", {"tag_name": "v1"}], "v1") == {"tag_name": "v1"}
    # draft 不许被当成已发布说明（无 token 时公开 API 不返回 draft，这是有 token 时的防御）
    assert pick([{"tag_name": "v9", "draft": True}], "v9") is None
    assert pick([{"tag_name": "v9", "draft": True}, {"tag_name": "v9"}], "v9") == {"tag_name": "v9"}


# ---------------------------------------------------------------------------
# E10-补3：compare 基线判据（放宽为"含 \d+\.\d+ 且非 describe 串"）
# compare 接受带前缀或命名空间的 ref，同时拒绝 describe 与裸 SHA。
# ---------------------------------------------------------------------------

# (基线, 是否接受, 说明)
COMPARE_BASELINE_TABLE = [
    # —— 正例：真 ref（含前缀 / 命名空间 / 预发布后缀）——
    ("demo-v4.2.4-alpha.2", True, "带前缀的真实 tag（本仓项目，旧判据误杀的那类）"),
    ("demo-v4.2.8-alpha.3", True, "同上"),
    ("v6.5.2", True, "常见 v 前缀语义化版本"),
    ("demo-tools/v0.1.1", True, "带命名空间前缀的真实 tag"),
    ("v1.0.0-rc.40", True, "预发布后缀"),
    ("4.2.6-rc.2", True, "package.json 形态（无 v）"),
    ("release-2026.09.01", True, "带日期的点号版本"),
    # —— 反例：拼出来会 404 的形态 ——
    ("v1.0.0-6-gabcdef4", False, "git describe 串（-<n>-g<sha> 尾巴）"),
    ("demo-v4.2.6-rc.2-4-gabcdef2", False, "describe 串（带前缀版本更常见）"),
    ("backup/intl-backend-deploy-20260912-8-g17582d2", False, "describe 串（tag 名带斜杠）"),
    ("v1.0.0-6-gabcdef4-dirty", False, "describe 串（dirty 工作区尾巴）"),
    ("ebc5043", False, "裸短 sha（无点号版本）"),
    ("334ccc0", False, "裸短 sha"),
    ("commit:abc1234567", False, "tagless 兜底值，不是 ref"),
    ("backup/intl-backend-deploy-20260912", False, "带日期但无 \\d+\\.\\d+"),
    ("", False, "空串"),
    ("   ", False, "空白"),
]


@pytest.mark.parametrize("baseline,accepted,why", COMPARE_BASELINE_TABLE)
def test_compare_baseline_predicate_table(baseline, accepted, why):
    """判据表格：正例全接受、反例全拒绝（含 describe 串负向）。"""
    assert upstream_jobs._looks_like_ref(baseline) is accepted, f"{baseline!r} — {why}"


@pytest.mark.parametrize("baseline,accepted,why", COMPARE_BASELINE_TABLE)
def test_compare_url_built_only_for_real_refs(baseline, accepted, why):
    """端到端语义：接受 → 拼出指向该基线的 compare；拒绝 → 如实 None（宁缺勿假）。

    这里 head 固定用 `v9.9.9`（与所有基线都不同），以便逐行独立验证判据；基线 == head
    的同版本守卫另有一条用例（见 `test_compare_url_none_when_baseline_equals_head`）。
    """
    upstream_jobs._remember_fetch_raw(
        "https://github.com/e10-fixture/widget",
        _release(tag="v9.9.9"),
        None,
        None,
    )
    detail = upstream_jobs._latest_detail("https://github.com/e10-fixture/widget", baseline)
    url = detail["latest_compare_url"]
    if accepted:
        assert url == (
            "https://github.com/e10-fixture/widget/compare/"
            f"{baseline.strip()}...v9.9.9"
        ), f"{baseline!r} — {why}"
    else:
        assert url is None, f"{baseline!r} 不该拼链接 — {why}"


def test_compare_url_none_when_baseline_equals_head():
    """基线 == 上游 tag（同一版本）→ 不拼（自己和自己对比无意义，且会 404）。"""
    upstream_jobs._remember_fetch_raw(
        "https://github.com/e10-fixture/widget",
        _release(tag="demo-v4.2.8-alpha.3"),
        None,
        None,
    )
    detail = upstream_jobs._latest_detail("https://github.com/e10-fixture/widget",
                                          "demo-v4.2.8-alpha.3")
    assert detail["latest_compare_url"] is None
    # 顺带证明"带前缀 tag 已被判据接受"：换个不同基线就拼得出来
    upstream_jobs._remember_fetch_raw(
        "https://github.com/e10-fixture/widget",
        _release(tag="demo-v4.2.8-alpha.3"),
        None,
        None,
    )
    ok = upstream_jobs._latest_detail("https://github.com/e10-fixture/widget", "demo-v4.2.4-alpha.2")
    assert ok["latest_compare_url"].endswith("compare/demo-v4.2.4-alpha.2...demo-v4.2.8-alpha.3")


# ---------------------------------------------------------------------------
# E10-补4（裁定 A+B）：compare 基线**取值** —— 人工基线优先且免 tags 校验；
# 本机版本作基线时**必须**在本次抓到的 tags 里精确命中同名；**前缀推断（C）不做**。
#
# 缺陷背景：判据放宽后，**本机版本文件的值**会通过格式门 —— demo 的 package.json 是
# `4.2.6-rc.2`，而该仓真实 tag 是带前缀的 `demo-v4.2.6-rc.2` ⇒ 拼出 `compare/4.2.6-rc.2...`
# 在 GitHub 上 404（容器内看不见宿主目录所以现在暴露不出来，**挂载一开就暴露**）。
# ---------------------------------------------------------------------------

def test_local_baseline_requires_exact_tag_match(monkeypatch, tmp_path):
    """B：本机版本基线在 tags 里**能精确命中** → 拼；**命中不了** → 不拼。

    第二个项目就是 demo 的真实形态：package.json `1.0.0`，而该仓 tag 是 `v1.0.0`（带前缀）。
    """
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            hit = tmp_path / "hit-repo"
            hit.mkdir()
            (hit / "package.json").write_text('{"name":"a","version":"1.0.0"}', encoding="utf-8")
            miss = tmp_path / "miss-repo"
            miss.mkdir()
            (miss / "package.json").write_text('{"name":"a","version":"1.0.0"}', encoding="utf-8")

            pid_hit = await seed_project(sessions, repo_path=str(hit), name="e10-tag-hit")
            pid_miss = await seed_project(sessions, repo_path=str(miss), name="e10-tag-miss")
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            # 命中：tags 里有个**同名** tag `1.0.0`
            patch_llm_client(monkeypatch, _FakeGitHub({
                "releases/latest": _release(tag="2.0.0"),
                "tags": [{"name": "2.0.0"}, {"name": "1.0.0"}],
            }))
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid_hit})

            # 命中不了：tags 里只有带前缀的 `v1.0.0`（不许前缀推断 → 不拼）
            patch_llm_client(monkeypatch, _FakeGitHub({
                "releases/latest": _release(tag="2.0.0"),
                "tags": [{"name": "2.0.0"}, {"name": "v1.0.0"}],
            }))
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid_miss})

            by_slug = {c.target_project_id: c for c in await _cards(sessions)}
            ev_hit = _upstream_ev(by_slug[pid_hit])
            ev_miss = _upstream_ev(by_slug[pid_miss])

            assert ev_hit["local_version"] == "1.0.0"
            assert ev_hit["latest_compare_url"] == (
                "https://github.com/e10-fixture/widget/compare/1.0.0...2.0.0"
            ), ev_hit["latest_compare_url"]

            assert ev_miss["local_version"] == "1.0.0"   # 值仍如实展示（只是不拼链接）
            assert ev_miss["latest_compare_url"] is None, (
                "本机版本不是该仓 tag 时不许拼（否则挂载一开就是 404 链接）"
            )
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_human_baseline_trusted_and_takes_priority(monkeypatch, tmp_path):
    """A + 口径裁定：人工基线（`upstream_known_version`）**信任人工**、**免 tags 校验**，
    且**优先于**本机版本 —— 两条都锁死。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            repo = tmp_path / "has-local"
            repo.mkdir()
            (repo / "package.json").write_text('{"version":"9.9.9"}', encoding="utf-8")

            # 人工基线是"假 ref"（既不在 tags 里、也不是任何 tag 的前缀形态）
            pid = await seed_project(sessions, repo_path=str(repo), name="e10-human-fake",
                                     known="4.2.6-rc.2")
            # 人工基线与本机版本并存 → 用人工基线
            pid2 = await seed_project(sessions, repo_path=str(repo), name="e10-human-priority",
                                      known="demo-v4.2.4-alpha.2")
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)
            patch_llm_client(monkeypatch, _FakeGitHub({
                "releases/latest": _release(tag="demo-v4.2.8-alpha.3"),
                "tags": [{"name": "demo-v4.2.8-alpha.3"}],   # 人工基线**不在**里面
            }))

            for _pid in (pid, pid2):
                await upstream_jobs.handle_upstream_check(None, {"project_id": _pid})
            by_slug = {c.target_project_id: c for c in await _cards(sessions)}

            # ① 人工基线 = 假 ref → 仍拼（信任人工；自动化不替人做判断）
            ev = _upstream_ev(by_slug[pid])
            assert ev["known_version"] == "4.2.6-rc.2"
            assert ev["local_version"] == "9.9.9"
            assert ev["latest_compare_url"] == (
                "https://github.com/e10-fixture/widget/compare/4.2.6-rc.2...demo-v4.2.8-alpha.3"
            ), ev["latest_compare_url"]

            # ② 人工基线优先于本机版本（不是 9.9.9，也不是 9.9.9 拼出来的链接）
            ev2 = _upstream_ev(by_slug[pid2])
            assert ev2["latest_compare_url"] == (
                "https://github.com/e10-fixture/widget/compare/"
                "demo-v4.2.4-alpha.2...demo-v4.2.8-alpha.3"
            ), ev2["latest_compare_url"]
            assert "9.9.9" not in (ev2["latest_compare_url"] or "")
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_human_baseline_still_passes_format_gate(monkeypatch):
    """人工基线**信任**不等于**免检**：连格式门都过不了的（describe 串）仍不拼 ——
    这不是替人做判断，而是那种值**在拼链接这件事上无意义**（必然 404）。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions, name="e10-human-describe",
                                     known="demo-v4.2.6-rc.2-4-gabcdef2")
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)
            patch_llm_client(monkeypatch, _FakeGitHub({
                "releases/latest": _release(tag="demo-v4.2.8-alpha.3"),
                "tags": [{"name": "demo-v4.2.8-alpha.3"}],
            }))
            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            ev = _upstream_ev((await _cards(sessions))[0])
            assert ev["known_version"] == "demo-v4.2.6-rc.2-4-gabcdef2"  # 值照常展示
            assert ev["latest_compare_url"] is None
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_compare_baseline_policy_table():
    """取值策略表格（A/B/C 三条线一次性锁定）——`_compare_baseline()` 纯函数级。"""
    import types

    def proj(**kw):
        base = {"upstream_known_version": None, "repo_path": None, "upstream_url": None}
        base.update(kw)
        return types.SimpleNamespace(**base)

    cases = [
        # (人工基线, 本机版本, 本机来源, 期望 baseline, 期望 must_match_tag, 说明)
        (None, None, None, None, True, "无任何基线 → 不拼（当前生产状态）"),
        ("demo-v4.2.4-alpha.2", None, None, "demo-v4.2.4-alpha.2", False, "A：人工基线免校验"),
        ("4.2.6-rc.2", "9.9.9", "package.json:version", "4.2.6-rc.2", False,
         "A：人工基线优先于本机版本，且免校验"),
        ("  demo-v4.2.4-alpha.2  ", None, None, "demo-v4.2.4-alpha.2", False, "人工基线去空白"),
        ("   ", "2.0.0", "package.json:version", "2.0.0", True, "人工基线是空白 → 退回本机版本（要校验）"),
        (None, "2.0.0", "package.json:version", "2.0.0", True, "B：本机版本 → 必须精确命中 tag"),
        (None, "v6.5.2", "VERSION", "v6.5.2", True, "B：VERSION 来源同样要校验"),
        (None, "2.0.0", "git describe", None, True, "describe 串不作基线（E10 原纪律）"),
        (None, "ebc5043", "git describe", None, True, "短 sha 不作基线"),
        (None, "1.0.0", "未采集（非 git 仓库，已跳过）", None, True, "未采集 → 无基线"),
    ]
    for known, local, source, exp_base, exp_flag, why in cases:
        got = upstream_jobs._compare_baseline(proj(upstream_known_version=known), local, source)
        assert got == (exp_base, exp_flag), f"{why}: {got!r} != {(exp_base, exp_flag)!r}"


def test_tag_names_helper():
    """`_tag_names()` 只认非空字符串 name；列表缺失/畸形 → 空集（= 校验不通过）。"""
    tags = upstream_jobs._tag_names
    assert tags([{"name": "v1"}, {"name": ""}, {"name": None}, "junk", {"x": 1}]) == {"v1"}
    assert tags(None) == set()
    assert tags([]) == set()
    assert tags("junk") == set()
    assert tags([{"name": "demo-v4.2.8-alpha.3"}]) == {"demo-v4.2.8-alpha.3"}


def test_declared_no_prefix_inference():
    """C 案明确不做：**没有任何前缀推断/模糊匹配逻辑** —— 断言精确相等的语义，
    并留一条"给带前缀名也不认"的反向证据（防止后人"顺手"加回来）。"""
    upstream_jobs._remember_fetch_raw(
        "https://github.com/e10-fixture/widget", _release(tag="demo-v4.2.8-alpha.3"), None, None)
    detail = upstream_jobs._latest_detail(
        "https://github.com/e10-fixture/widget", "4.2.6-rc.2", baseline_must_match_tag=True,
    )
    assert detail["latest_compare_url"] is None, "就算真实 tag 是 demo-v4.2.6-rc.2，也不许猜出来"


# ---------------------------------------------------------------------------
# E14：宿主路径 → 容器挂载路径映射（`TRIDEA_HOST_MOUNTS=X:\Workspace=/host-ai`）
# 宿主路径在容器命名空间中可能不可见，只有显式配置映射时才转换。
# 两条硬闸：① 未设变量 ⇒ 行为与改动前逐字一致；② 映射成功 ≠ 目录存在（仍走原四支）。
# ---------------------------------------------------------------------------

MOUNT_ENV = "TRIDEA_HOST_MOUNTS"


@pytest.fixture(autouse=True)
def _isolate_github_token(monkeypatch):
    """测试期间默认清掉 `GITHUB_TOKEN`（宿主/CI 里可能真设了 ⇒ 用例之间会串味、
    也会让"无 token 行为逐字不变"这条闸变得不可靠）；要测 token 的用例自己再 setenv。

    同时把 E19 的"已警告过"标志复位 —— 它本是**每进程一次**，不复位会让"恰好一次"
    的断言依赖测试执行顺序。
    """
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(upstream_jobs, "_anon_quota_warned", False)
    yield


# ---------------------------------------------------------------------------
# E17：上游采集支持 `GITHUB_TOKEN`（提额 60→5000/h）
# 三条铁律：① 有 token 才带头 ② 缺失/空串/空白 ⇒ **匿名行为逐字不变**
# ③ **token 绝不外泄**（不进返回值/evidence/rationale/source/日志/异常消息）。
# 为什么 ③ 是结构性的：evidence 会**落库**，凭据进数据库与 token 权限大小无关。
# ---------------------------------------------------------------------------

TOKEN_ENV = "GITHUB_TOKEN"
SENTINEL = "ghp_SENTINEL_E17_deadbeef_never_leak_me"


class _HeaderCapturingGitHub(_FakeGitHub):
    """在 `_FakeGitHub` 基础上记录每次请求收到的 `headers` 参数（证明头真的发出去了）。"""

    def __init__(self, routes: dict, *, boom: Exception | None = None):
        super().__init__(routes)
        self.headers_seen: list[object] = []
        self.boom = boom

    async def get(self, url, timeout=None, headers=None):
        self.headers_seen.append(headers)
        if self.boom is not None:
            raise self.boom
        return await super().get(url, timeout=timeout)


def test_github_headers_three_states(monkeypatch):
    """三态：有 token ⇒ Bearer；未设/空串/纯空白 ⇒ `{}`（空串必须当"没有"）。"""
    monkeypatch.setenv(TOKEN_ENV, SENTINEL)
    assert upstream_jobs._github_headers() == {"Authorization": f"Bearer {SENTINEL}"}

    monkeypatch.setenv(TOKEN_ENV, "")
    assert upstream_jobs._github_headers() == {}
    monkeypatch.setenv(TOKEN_ENV, "   \t ")
    assert upstream_jobs._github_headers() == {}
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    assert upstream_jobs._github_headers() == {}
    # 两侧空白会被去掉（粘贴进 compose/.env 时常见）
    monkeypatch.setenv(TOKEN_ENV, f"  {SENTINEL}\n")
    assert upstream_jobs._github_headers() == {"Authorization": f"Bearer {SENTINEL}"}


@pytest.mark.parametrize("token,expect_header", [
    (SENTINEL, f"Bearer {SENTINEL}"),
    (None, None),
    ("", None),
    ("   ", None),
])
def test_token_header_sent_only_when_configured(monkeypatch, token, expect_header):
    """态①/②：设 token ⇒ 请求带 `Authorization`；未设/空串/空白 ⇒ headers 参数为 None
    （None 就是 httpx 默认 ⇒ 与改动前的匿名请求**逐字一致**）。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            if token is None:
                monkeypatch.delenv(TOKEN_ENV, raising=False)
            else:
                monkeypatch.setenv(TOKEN_ENV, token)
            pid = await seed_project(sessions, name=f"e17-{abs(hash(str(token))) % 9999}")
            fake = _HeaderCapturingGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], r
            assert fake.headers_seen == [None, None] if expect_header is None else [None, None], \
                "成功路径请求数语义不变（2 次）"
            if expect_header is None:
                assert all(h is None for h in fake.headers_seen), fake.headers_seen
            else:
                assert all(isinstance(h, dict) and h.get("Authorization") == expect_header
                           for h in fake.headers_seen), fake.headers_seen
                # 只带这一个头：不额外改动静默行为（如 Accept/UA 由 client 默认负责）
                assert all(set(h) == {"Authorization"} for h in fake.headers_seen)
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_token_does_not_change_request_count_semantics(monkeypatch):
    """态③：带 token 时请求次数语义不变 —— 成功 2 / pre-release 回退 3 / tagless 3。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            monkeypatch.setenv(TOKEN_ENV, SENTINEL)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            cases = [
                ("e17-cnt-ok", {"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]}, 2),
                ("e17-cnt-fb", {"tags": [{"name": "v2.0.0"}],
                                "releases?per_page=10": [_release()]}, 3),
                ("e17-cnt-commit", {"commits?per_page=1": [{"sha": "c" * 40}]}, 3),
            ]
            for name, routes, expected in cases:
                pid = await seed_project(sessions, name=name)
                fake = _HeaderCapturingGitHub(routes)
                patch_llm_client(monkeypatch, fake)
                r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
                assert r["insight_id"], (name, r)
                assert len(fake.calls) == expected, (name, fake.calls)
                assert all(h and h.get("Authorization") for h in fake.headers_seen), (name, fake.headers_seen)
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_token_never_leaks_into_any_output(monkeypatch, caplog):
    """态④（可机械检验）：token 设成哨兵串 ⇒ **任何返回结构/落库结构/日志里都不含它**，
    同时证明它**确实**发出去了（否则本用例是空转）。"""
    import json
    import logging as _logging

    async def run():
        tmp, engine, sessions = await make_session()
        try:
            monkeypatch.setenv(TOKEN_ENV, SENTINEL)
            pid = await seed_project(sessions, name="e17-leak")
            fake = _HeaderCapturingGitHub({
                "releases/latest": _release(body="说明 " + "x" * 10),
                "tags": [{"name": "v2.0.0"}],
            })
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            with caplog.at_level(_logging.DEBUG):
                r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            cards = await _cards(sessions)
            card = cards[0]

            # —— 先证明头真的发出去了（否则"没泄漏"可能是空转）——
            assert any(h and h.get("Authorization") == f"Bearer {SENTINEL}"
                       for h in fake.headers_seen), fake.headers_seen

            # —— 机械扫描：所有会被返回/落库/打印的东西 —— 
            surfaces = {
                "job result": json.dumps(r, ensure_ascii=False, default=str),
                "card.evidence": json.dumps(card.evidence, ensure_ascii=False, default=str),
                "card.rationale": card.rationale or "",
                "card.title": card.title or "",
                "card.decision_note": card.decision_note or "",
                "evidence.upstream repr": repr(_upstream_ev(card)),
                "detail 5 键": repr(upstream_jobs._latest_detail("https://github.com/e10-fixture/widget",
                                                                 "v1.0.0")),
                "本地版本 source": str(_upstream_ev(card).get("local_version_source")),
                "模块级原始响应缓存": repr(upstream_jobs._LAST_FETCH_RAW),
                "captured logs": caplog.text,
            }
            leaked = [name for name, text in surfaces.items() if SENTINEL in text]
            assert not leaked, f"token 泄漏到：{leaked}"
            # 顺带把整个卡片的字符串表示也扫一遍（防止未来新增字段忘了扫）
            assert SENTINEL not in repr(card) and SENTINEL not in str(card.__dict__)
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_token_never_leaks_on_error_path(monkeypatch, caplog):
    """异常路径：假客户端抛**带 token 的异常**（模拟"库把请求上下文塞进异常"）⇒
    静默降级，token 不进日志、不进返回值、不落库。"""
    import json
    import logging as _logging

    async def run():
        tmp, engine, sessions = await make_session()
        try:
            monkeypatch.setenv(TOKEN_ENV, SENTINEL)
            pid = await seed_project(sessions, name="e17-leak-err")
            fake = _HeaderCapturingGitHub({}, boom=RuntimeError(f"http error, headers=Bearer {SENTINEL}"))
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            with caplog.at_level(_logging.DEBUG):
                r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"] is None and r["latest_version"] is None, r
            assert fake.headers_seen and SENTINEL not in json.dumps(r, default=str)
            assert SENTINEL not in caplog.text
            assert await _cards(sessions) == []
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_anonymous_quota_warning_fires_once_and_says_how_to_fix(monkeypatch, caplog):
    """E19 ①：无 token + 真抓取 ⇒ warning **恰好一次**，且内容含 `60` 与 `GITHUB_TOKEN`
    以及"怎么修"（.env / CREDENTIALS / 重启）。"""
    import logging as _logging

    async def run():
        tmp, engine, sessions = await make_session()
        try:
            monkeypatch.delenv(TOKEN_ENV, raising=False)
            pid = await seed_project(sessions, name="e19-warn-once")
            fake = _FakeGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            with caplog.at_level(_logging.WARNING):
                r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], r
            assert len(fake.calls) >= 2, fake.calls          # 确实发了请求

            hits = [rec for rec in caplog.records
                    if rec.levelno == _logging.WARNING and "GITHUB_TOKEN" in rec.getMessage()]
            assert len(hits) == 1, f"应恰好一次，实际 {len(hits)}：{[h.getMessage() for h in hits]}"
            msg = hits[0].getMessage()
            for token_fragment in ("60", "GITHUB_TOKEN", ".env", "CREDENTIALS.md"):
                assert token_fragment in msg, msg
            assert hits[0].name == upstream_jobs.logger.name, hits[0].name

            # 同进程再跑一轮（多项目场景）也不会重复刷屏
            pid2 = await seed_project(sessions, name="e19-warn-once-2")
            with caplog.at_level(_logging.WARNING):
                await upstream_jobs.handle_upstream_check(None, {"project_id": pid2})
            hits2 = [rec for rec in caplog.records
                     if rec.levelno == _logging.WARNING and "GITHUB_TOKEN" in rec.getMessage()]
            assert len(hits2) == 1, "每进程只报一次，不许刷日志"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_no_anonymous_quota_warning_when_token_configured(monkeypatch, caplog):
    """E19 ②：有 token ⇒ 不出现该 warning。"""
    import logging as _logging

    async def run():
        tmp, engine, sessions = await make_session()
        try:
            monkeypatch.setenv(TOKEN_ENV, SENTINEL)
            pid = await seed_project(sessions, name="e19-warn-off")
            fake = _HeaderCapturingGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            with caplog.at_level(_logging.WARNING):
                r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], r
            assert not [rec for rec in caplog.records if "GITHUB_TOKEN" in rec.getMessage()], \
                [rec.getMessage() for rec in caplog.records]
            # 且 token 确实发了（不是"没请求所以没 warn"）
            assert any(h and h.get("Authorization") for h in fake.headers_seen)
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


@pytest.mark.parametrize("blank", ["", "   ", "\t\n "])
def test_blank_token_counts_as_absent_for_warning(monkeypatch, caplog, blank):
    """E19 ③：空串 / 纯空白 ⇒ 视同无 token，warning 照常出现（`:-` 兜底就是喂进来空串的）。"""
    import logging as _logging

    async def run():
        tmp, engine, sessions = await make_session()
        try:
            monkeypatch.setenv(TOKEN_ENV, blank)
            pid = await seed_project(sessions, name=f"e19-blank-{len(blank)}")
            fake = _FakeGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            with caplog.at_level(_logging.WARNING):
                await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            hits = [rec for rec in caplog.records if "GITHUB_TOKEN" in rec.getMessage()]
            assert len(hits) == 1, f"{blank!r} 应视同无 token：{len(hits)}"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_no_warning_when_no_request_is_sent(monkeypatch, caplog):
    """E19 ④（防误报）：**一条请求都不发**时不许打这条 warning。

    三种"不发请求"的路径：非 GitHub URL / 版本入口被替换（缓存命中式复用）/ 已警告过后
    的新调用。再补一条"`--no-network` 同款"：直接断言 `_get` 从未被触达。
    """
    import logging as _logging

    async def run():
        tmp, engine, sessions = await make_session()
        try:
            monkeypatch.delenv(TOKEN_ENV, raising=False)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            # ① 非 GitHub URL：`_resolve_latest_version` 早退，不发任何请求
            fake = _FakeGitHub({"releases/latest": _release()})
            patch_llm_client(monkeypatch, fake)
            pid = await seed_project(sessions, url="https://gitlab.com/o/r", name="e19-nonet")
            with caplog.at_level(_logging.WARNING):
                r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["latest_version"] is None and fake.calls == []
            assert not [rec for rec in caplog.records if "GITHUB_TOKEN" in rec.getMessage()], \
                "没发请求就不该报匿名额度（误报会让人以为在匿名抓取）"

            # ② 版本入口被替换（不发请求的复用路径）
            async def _fake_version(url):
                return "v9.9.9"
            monkeypatch.setattr(upstream_jobs, "_resolve_latest_version", _fake_version)
            pid2 = await seed_project(sessions, name="e19-nonet-2")
            with caplog.at_level(_logging.WARNING):
                r2 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid2})
            assert r2["insight_id"] and fake.calls == []
            assert not [rec for rec in caplog.records if "GITHUB_TOKEN" in rec.getMessage()]
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_health_exposes_token_state_as_boolean_only(monkeypatch):
    """E19 ④（可选加分）：`/api/health` 只加**布尔**，不暴露值；外部一条 curl 就能查匿名模式。"""
    import json

    from app.main import health
    import app.main as main_mod
    # R3：本用例只测 token 布尔与值不外泄；DB 活性不是它的被测维度。
    # 固定前置为 ok，避免隔离夹具的 db.state 影响派生 status（既有断言不动）。
    monkeypatch.setattr(main_mod, "_db_liveness", lambda: {"state": "ok", "why": "ok"})

    monkeypatch.delenv(TOKEN_ENV, raising=False)
    payload = asyncio.run(health())
    assert payload["github_token_configured"] is False
    assert payload["status"] == "ok" and payload["app"]        # 既有字段不动

    monkeypatch.setenv(TOKEN_ENV, SENTINEL)
    payload2 = asyncio.run(health())
    assert payload2["github_token_configured"] is True
    assert SENTINEL not in json.dumps(payload2, ensure_ascii=False), "只暴露布尔，不暴露 token 值"
    # ⚠️ **本断言在 2026-10-07 改过一次**（P0 事故：库被替换时 health 恒报 ok）：
    #    新增 `db` 字段（DB 活性探测）⇒ 键集多一个。
    #    **原意完全保留**：仍然断言「**只**暴露布尔，不暴露 token 值」——
    #    下面那条 `SENTINEL not in json.dumps(...)` 才是它的主旨，未动。
    assert set(payload2) == {"status", "app", "github_token_configured", "db"}, sorted(payload2)


def test_backfill_budget_advisory_only_without_token(monkeypatch):
    """E19 ②（回填脚本）：无 token ⇒ 预算行附「匿名桶 60/h，建议配置 token」；有 token ⇒ 空串."""
    import sys
    from pathlib import Path as _Path

    sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
    import scripts.backfill_upstream_evidence as B

    monkeypatch.delenv(TOKEN_ENV, raising=False)
    advisory = B.bucket_advisory()
    assert "匿名桶 60/h" in advisory and "GITHUB_TOKEN" in advisory, advisory
    assert ".env" in advisory and "CREDENTIALS.md" in advisory, advisory

    monkeypatch.setenv(TOKEN_ENV, SENTINEL)
    assert B.bucket_advisory() == "", "有 token 时保持 E17-补 的 token 桶文案，一字不加"
    monkeypatch.setenv(TOKEN_ENV, "   ")
    assert "匿名桶 60/h" in B.bucket_advisory(), "空白 token 视同无 token"


def test_no_warning_when_token_absent_and_no_crash_import(monkeypatch):
    """E19 ⑤：warning 文本**不含任何凭据**（无 token 时更不该有），且措辞可机器校验。"""
    text = upstream_jobs._ANON_QUOTA_WARNING
    assert "60" in text and "GITHUB_TOKEN" in text
    assert "Authorization" not in text and "Bearer" not in text
    assert SENTINEL not in text


def test_map_host_path_table(monkeypatch):
    """① 映射表格：命中 / 脏数据双反斜杠 / 大小写 / 正反斜杠 / 结尾分隔符 / 根本身 / 未命中。"""
    monkeypatch.setenv(MOUNT_ENV, r"X:\Workspace=/host-ai")
    cases = [
        (r"X:\Workspace\demo-beta", "/host-ai/demo-beta", "经挂载映射 X:\\Workspace → /host-ai"),
        (r"X:\\Workspace\\demo-media-tool", "/host-ai/demo-media-tool",
         "经挂载映射 X:\\Workspace → /host-ai"),                      # 合成重复分隔符输入
        ("X:/Workspace/x", "/host-ai/x", "经挂载映射 X:\\Workspace → /host-ai"),   # 小写盘符 + 正斜杠
        ("X:/Workspace/x/", "/host-ai/x", "经挂载映射 X:\\Workspace → /host-ai"),  # 结尾分隔符
        ("X:/Workspace", "/host-ai", "经挂载映射 X:\\Workspace → /host-ai"),       # 根本身
        ("X:/Workspace/", "/host-ai", "经挂载映射 X:\\Workspace → /host-ai"),
        (r"X:\Workspace", "/host-ai", "经挂载映射 X:\\Workspace → /host-ai"),
        (r"X:\Workspace\a\\b\\\c", "/host-ai/a/b/c", "经挂载映射 X:\\Workspace → /host-ai"),  # 内部重复分隔符
    ]
    for given, exp_path, exp_note in cases:
        got = upstream_jobs.map_host_path(given)
        assert got == (exp_path, exp_note), f"{given!r} → {got!r}"


def test_map_host_path_misses_are_honest(monkeypatch):
    """④ 不命中不乱猜：原样返回 + 说明未命中（含已配置项，便于排障）。"""
    monkeypatch.setenv(MOUNT_ENV, r"X:\Workspace=/host-ai")
    for given in (r"D:\other", "relative/path", "X:/Workspace-other/x", "/host-ai/x", "E:/A", ""):
        path, note = upstream_jobs.map_host_path(given)
        assert path == given, f"{given!r} 不该被改写（不命中）"
        if given == "":
            assert note == "未命中宿主挂载映射（repo_path 为空）", note
        else:
            assert note == r"未命中宿主挂载映射（已配置：X:\Workspace → /host-ai）", note


def test_map_host_path_multiple_and_longest_prefix(monkeypatch):
    """多条配置 + **最长前缀优先**；畸形条目跳过而不抛错。"""
    monkeypatch.setenv(MOUNT_ENV, r"X:\Workspace=/host-ai;X:\Workspace\deep=/deep-root;;bogus;=x;E:\=empty")
    assert upstream_jobs.map_host_path(r"X:\Workspace\deep\p") == ("/deep-root/p", r"经挂载映射 X:\Workspace\deep → /deep-root")
    assert upstream_jobs.map_host_path(r"X:\Workspace\other\p") == ("/host-ai/other/p", r"经挂载映射 X:\Workspace → /host-ai")
    assert upstream_jobs.map_host_path("D:/else")[0] == "D:/else"
    # 全是畸形条目 ⇒ 等价于没配（零行为变化）
    monkeypatch.setenv(MOUNT_ENV, ";;bogus;=x")
    assert upstream_jobs.map_host_path(r"X:\Workspace\x") == (r"X:\Workspace\x", None)


def test_map_host_path_unset_is_zero_change(monkeypatch):
    """② 回归闸：未设 / 空环境变量 ⇒ 原样返回 + note 为 None（宿主机行为零变化）。"""
    monkeypatch.delenv(MOUNT_ENV, raising=False)
    for given in (r"X:\Workspace\demo-beta", "X:/Workspace/x/", r"X:\\Workspace\\demo-media", r"D:\other", "", None):
        assert upstream_jobs.map_host_path(given) == (given, None), given
    monkeypatch.setenv(MOUNT_ENV, "   ")
    assert upstream_jobs.map_host_path(r"X:\Workspace\x") == (r"X:\Workspace\x", None)


def test_read_local_version_unset_env_is_byte_identical(monkeypatch, tmp_path):
    """② **逐字一致**回归闸：未设变量时，四支 reason 与成功路径的输出与改动前完全相同。"""
    monkeypatch.delenv(MOUNT_ENV, raising=False)
    assert upstream_jobs._read_local_version(None) == (None, "未采集（项目档案未填 repo_path）")
    assert upstream_jobs._read_local_version("   ") == (None, "未采集（项目档案未填 repo_path）")
    missing = "E:/definitely/not/here"
    assert upstream_jobs._read_local_version(missing) == (None, f"未采集（路径不存在：{missing}）")
    assert upstream_jobs._read_local_version(__file__) == (
        None, f"未采集（路径不是目录：{__file__}）")
    only_placeholder = tmp_path / "only-ph"
    only_placeholder.mkdir()
    (only_placeholder / "package.json").write_text('{"version":"0.0.0"}', encoding="utf-8")
    version, source = upstream_jobs._read_local_version(str(only_placeholder))
    assert version is None
    assert source.startswith("未采集（package.json 为占位值 0.0.0，已跳过；")
    assert "经挂载映射" not in source and "未命中宿主挂载映射" not in source
    ok = tmp_path / "ok-proj"
    ok.mkdir()
    (ok / "package.json").write_text('{"version":"1.2.3"}', encoding="utf-8")
    assert upstream_jobs._read_local_version(str(ok)) == ("1.2.3", "package.json:version")


def test_mount_root_hit_but_subdir_missing(monkeypatch, tmp_path):
    """③ 硬闸：命中宿主根但子目录不存在 ⇒ **仍走"路径不存在"支**（不假装有版本），
    且文案里给出**实际探测的容器路径** + 映射说明。"""
    mount_root = tmp_path / "host-ai"
    mount_root.mkdir()
    monkeypatch.setenv(MOUNT_ENV, f"{r'X:\Workspace'}={mount_root}")
    version, source = upstream_jobs._read_local_version(r"X:\Workspace\no-such-project")
    assert version is None
    assert source == (
        f"未采集（路径不存在：{mount_root.as_posix()}/no-such-project"
        f"；经挂载映射 X:\\Workspace → {mount_root}）"
    ), source
    assert (mount_root / "no-such-project").exists() is False


def test_mount_maps_into_temp_root_end_to_end(monkeypatch, tmp_path):
    """④ 端到端：用**临时目录**模拟挂载根（绝不依赖真实 `/host-ai`）→ 探测到版本，
    source 里带映射说明。"""
    mount_root = tmp_path / "host-ai"
    proj = mount_root / "demo-beta"
    proj.mkdir(parents=True)
    (proj / "package.json").write_text('{"name":"demo","version":"4.2.6-rc.2"}', encoding="utf-8")
    monkeypatch.setenv(MOUNT_ENV, f"{r'X:\Workspace'}={mount_root}")

    # 宿主写法（含脏数据双反斜杠）都能读到同一份
    assert upstream_jobs._read_local_version(r"X:\Workspace\demo-beta") == (
        "4.2.6-rc.2", f"package.json:version（经挂载映射 X:\\Workspace → {mount_root}）")
    assert upstream_jobs._read_local_version(r"X:\\Workspace\\demo-beta") == (
        "4.2.6-rc.2", f"package.json:version（经挂载映射 X:\\Workspace → {mount_root}）")
    # 占位值仍会降档，且映射说明与降档原因**同时**出现在 source 里
    proj2 = mount_root / "demo-media"
    proj2.mkdir()
    (proj2 / "package.json").write_text('{"version":"0.0.0"}', encoding="utf-8")
    version, source = upstream_jobs._read_local_version(r"X:\Workspace\demo-media")
    assert version is None
    assert source.startswith(f"未采集（经挂载映射 X:\\Workspace → {mount_root}；package.json 为占位值 0.0.0，已跳过")
    # 映射未命中（即便配了变量）：仍是宿主文案，**不加**映射说明（卡面明文要求）
    miss_version, miss_source = upstream_jobs._read_local_version("D:/other/x")
    assert miss_version is None
    assert "未采集（路径不存在：D:/other/x）" == miss_source, miss_source
    assert "经挂载映射" not in miss_source


def test_mount_note_in_insight_evidence(monkeypatch, tmp_path):
    """端到端（落卡）：`evidence.local_version` 来自映射后的目录，且 source 写明映射事实。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            mount_root = tmp_path / "host-ai"
            proj_dir = mount_root / "e10-mapped"
            proj_dir.mkdir(parents=True)
            (proj_dir / "package.json").write_text('{"version":"3.4.5"}', encoding="utf-8")
            monkeypatch.setenv(MOUNT_ENV, f"{r'X:\Workspace'}={mount_root}")

            pid = await seed_project(sessions, repo_path=r"X:\Workspace\e10-mapped", name="e10-mapped-proj")
            patch_llm_client(monkeypatch, _FakeGitHub({
                "releases/latest": _release(tag="4.0.0"),
                "tags": [{"name": "4.0.0"}],
            }))
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], r
            ev = _upstream_ev((await _cards(sessions))[0])
            assert ev["local_version"] == "3.4.5"
            assert ev["local_version_source"] == (
                f"package.json:version（经挂载映射 X:\\Workspace → {mount_root}）"), ev["local_version_source"]
            # 本机版本基线不是该仓 tag（tags 只有 4.0.0）⇒ 按 E10-补4 不拼 compare
            assert ev["latest_compare_url"] is None, ev["latest_compare_url"]
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_compare_baseline_prefixed_tag_end_to_end(monkeypatch):
    """合成前缀 tag 的人工基线与上游 tag 生成精确 compare 链接；缺基线时不编造链接。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions, known="demo-v4.2.4-alpha.2", name="e10-compare-demo")
            fake = _FakeGitHub({
                "tags": [{"name": "demo-v4.2.8-alpha.3"}],             # latest → 404（pre-release 仓库）
                "releases?per_page=10": [_release(tag="demo-v4.2.8-alpha.3", body="demo 预发布说明")],
            })
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["latest_version"] == "demo-v4.2.8-alpha.3", r
            ev = _upstream_ev((await _cards(sessions))[0])
            assert ev["known_version"] == "demo-v4.2.4-alpha.2"
            assert ev["latest_compare_url"] == (
                "https://github.com/e10-fixture/widget/compare/"
                "demo-v4.2.4-alpha.2...demo-v4.2.8-alpha.3"
            ), ev["latest_compare_url"]
            assert ev["latest_body"] == "demo 预发布说明"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# ③ 非 GitHub URL → 全 None、不抛错、**零请求**
# ---------------------------------------------------------------------------

def test_non_github_url_all_none_and_no_request(monkeypatch):
    """③ 非 GitHub：版本解析返回 None（不落卡），详情构造全 None —— 且**一个请求都不发**。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions, url="https://gitlab.com/o/r")
            fake = _FakeGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["latest_version"] is None and r["insight_id"] is None, r
            assert fake.calls == [], f"非 GitHub 不该发任何请求：{fake.calls}"
            assert await _cards(sessions) == []

            # 直接调详情构造：没抓到过任何东西 → 全 None（不猜、不伪造）
            detail = upstream_jobs._latest_detail("https://gitlab.com/o/r", "v1.0.0")
            # 已有字段集合逐键固定；提交时间字段也必须显式登记，防止隐式扩展证据形状。
            # 同时确认：新增后**仍然是全 None**（非 GitHub ⇒ 一个字段都没被伪造）。
            assert set(detail) == {"latest_published_at", "latest_body", "latest_body_truncated",
                                   "latest_html_url", "latest_compare_url",
                                   "upstream_last_commit_at"}, detail
            assert detail["upstream_last_commit_at"] is None, "非 GitHub 不许伪造提交时间"
            assert all(v in (None, False) for v in detail.values()), detail
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# ④ 回归闸：同版本二次检查不重复落卡
# ---------------------------------------------------------------------------

def test_same_version_second_check_does_not_duplicate(monkeypatch, tmp_path):
    """④ 同版本跑两轮 → 仍只有 1 张卡，且 `_upstream_version()` 判重仍成立（新增键没有干扰判据）。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions)
            fake = _FakeGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r1 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            r2 = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r1["insight_id"], r1
            assert r2["insight_id"] is None, f"同版本不该再落卡：{r2}"
            cards = await _cards(sessions)
            assert len(cards) == 1, len(cards)
            assert upstream_jobs._upstream_version(cards[0]) == "v2.0.0"
            # 判据只认 type=upstream 那条（新增的 constraint 元素不许被当版本来源）
            assert upstream_jobs._upstream_version(
                type("C", (), {"evidence": [{"type": "constraint", "key": "upstream_auth_note", "text": "x"}]})
            ) is None
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# ⑤ 本机版本采集（只读）
# ---------------------------------------------------------------------------

def test_local_version_from_package_json(tmp_path):
    """⑤ package.json → version + source。"""
    repo = tmp_path / "pkg-repo"
    repo.mkdir()
    (repo / "package.json").write_text('{"name":"a","version":"2.7.3"}', encoding="utf-8")
    assert upstream_jobs._read_local_version(str(repo)) == ("2.7.3", "package.json:version")


def test_local_version_priority_and_fallbacks(tmp_path):
    """优先级与各档来源（优先级 package.json → pyproject → VERSION/VERSION.md → git describe）。"""
    # 三者都在 → package.json 赢
    all_three = tmp_path / "all-three"
    all_three.mkdir()
    (all_three / "package.json").write_text('{"version":"9.9.9"}', encoding="utf-8")
    (all_three / "pyproject.toml").write_text('[project]\nname="x"\nversion = "8.8.8"\n', encoding="utf-8")
    (all_three / "VERSION").write_text("7.7.7\n", encoding="utf-8")
    assert upstream_jobs._read_local_version(str(all_three)) == ("9.9.9", "package.json:version")

    # pyproject（字面量 version）
    py = tmp_path / "py-repo"
    py.mkdir()
    (py / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "1.4.2"\n', encoding="utf-8")
    assert upstream_jobs._read_local_version(str(py)) == ("1.4.2", "pyproject.toml:version")

    # dynamic version 的 pyproject 不猜 → 落到下一档，并**说明跳过了 pyproject**
    dyn = tmp_path / "dyn-repo"
    dyn.mkdir()
    (dyn / "pyproject.toml").write_text('[project]\nname = "x"\ndynamic = ["version"]\n', encoding="utf-8")
    (dyn / "VERSION.md").write_text("# 版本\n当前 3.2.1（2026-09-01）\n", encoding="utf-8")
    assert upstream_jobs._read_local_version(str(dyn)) == (
        "3.2.1", "VERSION.md（pyproject.toml 无字面量 version，已跳过）")

    # 合法 json 但无 version 字段 → 不猜；**说清为什么跳过**（E10-补：不许静默跳过）
    no_ver = tmp_path / "no-ver"
    no_ver.mkdir()
    (no_ver / "package.json").write_text('{"name":"a"}', encoding="utf-8")
    assert upstream_jobs._read_local_version(str(no_ver)) == (
        None, "未采集（package.json 无 version 字段，已跳过；非 git 仓库，已跳过）")

    # 坏 JSON → fail-soft（不抛错）+ 说明原因
    bad = tmp_path / "bad-json"
    bad.mkdir()
    (bad / "package.json").write_text('{"version": ', encoding="utf-8")
    assert upstream_jobs._read_local_version(str(bad)) == (
        None, "未采集（package.json 非法 JSON，已跳过；非 git 仓库，已跳过）")


def test_placeholder_guard_skips_to_next_source(tmp_path):
    """E10-补 ①：`0.0.0` 不算命中 → 继续降档，且来源字段**说清跳过了什么**。

    真实案例：`X:\\Workspace\\demo-media-tool` 的 package.json 是 `0.0.0`（脚手架占位），
    该项目真正有意义的是 `git describe` 的短 sha。
    """
    # 占位值 + 下一档 pyproject 有效 → 取 pyproject，并记录跳过
    repo = tmp_path / "placeholder-pkg"
    repo.mkdir()
    (repo / "package.json").write_text('{"name":"a","version":"0.0.0"}', encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname = "a"\nversion = "2.3.4"\n', encoding="utf-8")
    assert upstream_jobs._read_local_version(str(repo)) == (
        "2.3.4", "pyproject.toml:version（package.json 为占位值 0.0.0，已跳过）")

    # 占位值 + 空 VERSION 文件 → 继续降档到 VERSION.md 的有效值，两处跳过都记下
    repo2 = tmp_path / "placeholder-chain"
    repo2.mkdir()
    (repo2 / "package.json").write_text('{"version":"0.0.0.0"}', encoding="utf-8")
    (repo2 / "VERSION").write_text("   \n", encoding="utf-8")
    (repo2 / "VERSION.md").write_text("v5.6.7\n", encoding="utf-8")
    assert upstream_jobs._read_local_version(str(repo2)) == (
        "v5.6.7",
        "VERSION.md（package.json 为占位值 0.0.0.0，已跳过；VERSION 为空文件，已跳过）")

    # 全部来源都不可用 → version 为 None，但**原因要在 source 里**
    repo3 = tmp_path / "only-placeholder"
    repo3.mkdir()
    (repo3 / "package.json").write_text('{"version":"0.0.0"}', encoding="utf-8")
    assert upstream_jobs._read_local_version(str(repo3)) == (
        None, "未采集（package.json 为占位值 0.0.0，已跳过；非 git 仓库，已跳过）")


def test_placeholder_guard_variants_and_negatives():
    """守卫的边界：大小写/空白无关；**有效值不许被误伤**（对照线上的 4.2.6-rc.2）。"""
    guard = upstream_jobs._is_placeholder_version
    # 命中（忽略大小写与首尾空白）
    for raw in ("", "   ", "0.0.0", " 0.0.0 ", "0.0.0.0", "\t0.0.0.0\n", None):
        assert guard(raw) is True, repr(raw)
    # 不命中：真实版本号（含线上两个真值）与"看起来像但不是占位"的形态
    for raw in ("0.0.1", "0", "0.0", "1.0.0", "4.2.6-rc.2", "4.2.8-alpha.3",
                "demo-v4.2.6-rc.3", "ebc5043", "demo-tools/v0.1.1-18-g9d1a21b",
                "v1.0.0-6-gabcdef4", "backup/intl-backend-deploy-20260912"):
        assert guard(raw) is False, repr(raw)


@pytest.mark.skipif(shutil.which("git") is None, reason="本机无 git")
def test_placeholder_guard_falls_through_to_git_describe(tmp_path):
    """E10-补 ① 的核心断言：package.json 是占位值时，落到 `git describe` 并说明原因。"""
    import subprocess

    repo = tmp_path / "demo-media-like"
    repo.mkdir()
    (repo / "package.json").write_text('{"name":"demo-media","version":"0.0.0"}', encoding="utf-8")
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=False)
    assert run("init", "-q").returncode == 0
    (repo / "f.txt").write_text("x", encoding="utf-8")
    _require_rc(run("-c", "user.email=maintainer@example.test", "-c", "user.name=t", "add", "-A"))
    if run("-c", "user.email=maintainer@example.test", "-c", "user.name=t", "commit", "-q", "-m", "init").returncode != 0:
        pytest.skip("git commit 不可用")

    version, source = upstream_jobs._read_local_version(str(repo))
    assert re.match(r"^[0-9a-f]{7,40}$", version or ""), (version, source)  # 无 tag → 短 sha
    assert source == "git describe（package.json 为占位值 0.0.0，已跳过）", source

    # 有 tag 时落到完整 describe；有效 package.json 仍优先（不被守卫误伤）
    run("tag", "v1.2.3")
    (repo / "package.json").write_text('{"name":"demo-media","version":"1.2.3"}', encoding="utf-8")
    assert upstream_jobs._read_local_version(str(repo)) == ("1.2.3", "package.json:version")


def test_placeholder_guard_end_to_end(monkeypatch):
    """E10-补：占位值项目落卡时 `evidence.local_version` 是有意义的下一档值 + 说明。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions, name="e10-placeholder")
            fake = _FakeGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            # 直接替换探测结果：只验证"值进了 evidence"这一跳（探测本身由上面的用例覆盖）
            monkeypatch.setattr(upstream_jobs, "_read_local_version",
                                lambda path: ("abc1234", "git describe（package.json 为占位值 0.0.0，已跳过）"))
            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], r
            ev = _upstream_ev((await _cards(sessions))[0])
            assert ev["local_version"] == "abc1234"
            assert ev["local_version_source"] == "git describe（package.json 为占位值 0.0.0，已跳过）"
            # 说明串里的来源不是版本文件 ⇒ 不作 compare 基线（不会被当成 ref）
            assert ev["latest_compare_url"] is None, ev["latest_compare_url"]
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


@pytest.mark.skipif(shutil.which("git") is None, reason="本机无 git")
def test_local_version_from_git_describe(tmp_path):
    """第四档：版本文件都没有时用 `git describe --tags --always`（**只读**命令）。"""
    import subprocess

    repo = tmp_path / "git-repo"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=False)
    assert run("init", "-q").returncode == 0
    (repo / "README.md").write_text("x", encoding="utf-8")
    _require_rc(run("-c", "user.email=maintainer@example.test", "-c", "user.name=t", "add", "-A"))
    r = run("-c", "user.email=maintainer@example.test", "-c", "user.name=t", "commit", "-q", "-m", "init")
    if r.returncode != 0:  # 环境里 git 无法提交（缺身份等）→ 跳过而非假绿
        pytest.skip(f"git commit 不可用：{r.stderr.strip()[:80]}")
    run("tag", "v4.5.6")

    version, source = upstream_jobs._read_local_version(str(repo))
    assert source == "git describe"
    assert version and version.startswith("v4.5.6"), (version, source)

    # 无 tag 的仓库 → `--always` 退化成短 sha（仍是一个可辨识的来源值，不是版本号冒充）
    plain = tmp_path / "plain-repo"
    plain.mkdir()
    run2 = lambda *a: subprocess.run(["git", "-C", str(plain), *a], capture_output=True, text=True, check=False)
    _require_rc(run2("init", "-q"))
    (plain / "f.txt").write_text("x", encoding="utf-8")
    _require_rc(run2("-c", "user.email=maintainer@example.test", "-c", "user.name=t", "add", "-A"))
    _require_rc(run2("-c", "user.email=maintainer@example.test", "-c", "user.name=t", "commit", "-q", "-m", "init"))
    v2, s2 = upstream_jobs._read_local_version(str(plain))
    assert (v2, s2) == (None, None) or s2 == "git describe", (v2, s2)


def test_read_local_version_does_not_write_repo_files(tmp_path):
    """**只读纪律的可证伪断言**：探测前后，仓库目录的文件集合与内容指纹都不变。"""
    import hashlib

    repo = tmp_path / "frozen-repo"
    repo.mkdir()
    (repo / "package.json").write_text('{"version":"1.0.0"}', encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n', encoding="utf-8")

    def fingerprint():
        out = {}
        for p in sorted(repo.rglob("*")):
            if p.is_file():
                out[str(p.relative_to(repo))] = hashlib.sha256(p.read_bytes()).hexdigest()
        return out

    before = fingerprint()
    assert upstream_jobs._read_local_version(str(repo))[0] == "1.0.0"
    assert fingerprint() == before, "只读探测不得改动被跟踪项目里的任何文件"


# ---------------------------------------------------------------------------
# ⑥ repo_path 缺失/不存在 → None，且落卡主流程不受影响
# ---------------------------------------------------------------------------

def test_missing_or_bad_repo_path_fails_soft(monkeypatch, tmp_path):
    """⑥ repo_path 空 / 不存在 → local_version 全 None；卡照落、其它键照旧。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid_a = await seed_project(sessions, repo_path=None, name="e10-no-repo")
            pid_b = await seed_project(sessions, repo_path=str(tmp_path / "nope-does-not-exist"),
                                       name="e10-bad-repo")
            fake = _FakeGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            for pid in (pid_a, pid_b):
                r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
                assert r["insight_id"], (pid, r)
            expected_reason_a = "未采集（项目档案未填 repo_path）"
            expected_reason_b = f"未采集（路径不存在：{tmp_path / 'nope-does-not-exist'}）"
            for card in await _cards(sessions):
                ev = _upstream_ev(card)
                assert ev["local_version"] is None, ev
                # E10-补2 ①：没有值不算完 —— 必须说明"为什么没有"
                assert ev["local_version_source"] in (expected_reason_a, expected_reason_b), \
                    ev["local_version_source"]
                assert ev["latest_version"] == "v2.0.0"      # 主流程不受影响
                assert ev["latest_body"] == "v2.0.0 更新说明"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_missing_path_reports_reason():
    """缺路径、路径不存在或不是目录时都要给出可解释原因，不让未采集状态隐藏失败原因。"""
    missing = "E:/definitely/not/here"
    version, source = upstream_jobs._read_local_version(missing)
    assert version is None
    assert source == f"未采集（路径不存在：{missing}）", source

    # 容器内的视角（Linux 风格路径）同样如实说明
    v2, s2 = upstream_jobs._read_local_version("/data/ai/demo-beta")
    assert v2 is None and s2 == "未采集（路径不存在：/data/ai/demo-beta）", s2

    # 未填 repo_path：原因也要能看见
    assert upstream_jobs._read_local_version(None) == (None, "未采集（项目档案未填 repo_path）")
    assert upstream_jobs._read_local_version("   ") == (None, "未采集（项目档案未填 repo_path）")

    # 路径指向文件（不是目录）：说清是"不是目录"
    version3, source3 = upstream_jobs._read_local_version(__file__)
    assert version3 is None and source3 == f"未采集（路径不是目录：{__file__}）", source3


def test_local_version_unit_edges():
    """单元边界：None / 空串 / 空白 / 不存在路径 / 指向文件而非目录 —— 一律 fail-soft 且带原因。"""
    assert upstream_jobs._read_local_version(None)[0] is None
    assert upstream_jobs._read_local_version("   ")[0] is None
    assert upstream_jobs._read_local_version("E:/definitely/not/here") == (
        None, "未采集（路径不存在：E:/definitely/not/here）")
    assert upstream_jobs._read_local_version(__file__)[0] is None
    # 任何一支都不许抛错
    for probe in (None, "", "  ", "E:/nope", __file__, "\\\\server\\share\\nope"):
        assert upstream_jobs._read_local_version(probe)[0] is None


# ---------------------------------------------------------------------------
# ⑦ 防漂移闸：约束文案逐字相等
# ---------------------------------------------------------------------------

def test_rationale_constraint_verbatim_and_marker(monkeypatch):
    """⑦ `rationale` 里的约束文案与常量**逐字相等**；evidence 里额外有结构化标记。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions)
            fake = _FakeGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            card = (await _cards(sessions))[0]

            # ① 正文里**逐字保留**（agent 通过 CLI/API 读正文时必须仍看得到 —— 原设计意图）
            assert upstream_jobs.UPSTREAM_AUTH_NOTE in card.rationale
            assert card.rationale.rstrip().endswith(upstream_jobs.UPSTREAM_AUTH_NOTE), \
                "约束文案必须仍在正文里可被定位"
            # ② 额外一条机读元素，前端按精确文本匹配剥除（不许前后端各写魔法前缀）
            con = _constraint_ev(card)
            assert con["key"] == "upstream_auth_note"
            assert con["text"] == upstream_jobs.UPSTREAM_AUTH_NOTE, "标记文本必须与常量逐字相等"
            # ③ 措辞没被悄悄改写（抽查两个关键承诺词）
            assert "不得" in con["text"] and "授权" in con["text"]
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# G1 既有键不动 / G2 patch 栅栏仍离线
# ---------------------------------------------------------------------------

def test_existing_upstream_keys_untouched(monkeypatch):
    """G1 契约"既有键一个不动"：老 8 键仍在且语义未变。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions, known="v1.0.0")
            fake = _FakeGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            ev = _upstream_ev((await _cards(sessions))[0])
            assert {"type", "source", "url", "latest_version", "known_version",
                    "checked_at", "project_id", "project_slug"} <= set(ev), sorted(ev)
            assert ev["type"] == "upstream" and ev["source"] == "github_releases_api"
            assert ev["url"] == "https://github.com/e10-fixture/widget"
            assert ev["known_version"] == "v1.0.0"        # 人工基线语义未变（不被本机版本覆盖）
            assert ev["local_version"] is None            # 没有 repo_path → 如实 None（不拿上游版本冒充）
            assert ev["latest_compare_url"] == (
                "https://github.com/e10-fixture/widget/compare/v1.0.0...v2.0.0"
            ), "有人工基线时 compare 用它，而不是本机版本"
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_version_seam_patch_stays_offline(monkeypatch):
    """G2 回归：既有测试替换 `_resolve_latest_version` 时**不发任何请求**（本卡没新开网络入口）。

    若日后有人把详情采集写成"第二个网络入口"，本用例会红（`fake.calls` 非空）。
    """
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions)
            fake = _FakeGitHub({"releases/latest": _release(), "tags": [{"name": "v2.0.0"}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            async def _fake_version(url):
                return "v9.9.9"
            monkeypatch.setattr(upstream_jobs, "_resolve_latest_version", _fake_version)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], r
            assert fake.calls == [], f"版本入口被替换后不该再发请求：{fake.calls}"
            ev = _upstream_ev((await _cards(sessions))[0])
            assert ev["latest_version"] == "v9.9.9"
            # 没抓到过 → 详情如实 None（不猜）
            assert ev["latest_body"] is None and ev["latest_published_at"] is None
            assert ev["latest_html_url"] is None and ev["latest_compare_url"] is None
            assert ev["latest_body_truncated"] is False
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def test_no_release_and_no_tag_commit_fallback_detail_none(monkeypatch):
    """边界：既无 release 也无 tag → 第三档 commit 兜底（`commit:` 前缀），详情全 None。"""
    async def run():
        tmp, engine, sessions = await make_session()
        try:
            pid = await seed_project(sessions)
            fake = _FakeGitHub({"commits?per_page=1": [{"sha": "a" * 40}]})
            patch_llm_client(monkeypatch, fake)
            monkeypatch.setattr(upstream_jobs, "get_async_session", lambda: sessions)

            r = await upstream_jobs.handle_upstream_check(None, {"project_id": pid})
            assert r["insight_id"], r
            ev = _upstream_ev((await _cards(sessions))[0])
            assert re.match(r"^commit:[0-9a-f]{12}$", ev["latest_version"]), ev["latest_version"]
            assert ev["latest_body"] is None and ev["latest_html_url"] is None
            # `commit:` 形态不做 compare 基线（不是可解析 ref）
            assert ev["latest_compare_url"] is None, ev["latest_compare_url"]
            fake.assert_offline()
        finally:
            await engine.dispose()
            tmp.cleanup()

    asyncio.run(run())


def _assert_upstream_authorization_contract(note: str) -> None:
    """Check each authorization promise independently from producer/consumer parity."""
    assert isinstance(note, str) and note.strip(), "authorization note must contain text"
    assert "\n" not in note and "\r" not in note, "authorization note must remain one paragraph"
    assert note.startswith("⚠️ 处置约束："), "authorization note needs a neutral heading"
    assert not re.search(r"\d{4}-\d{2}-\d{2}|R-\d{8}-\d+", note), "authorization note must not cite a dated incident"
    promises = {
        "upgrade scope": ("修改依赖", "拉取代码", "重建部署"),
        "human authorization": ("人类负责人", "明确授权"),
        "no execution from a suggestion": ("AI 与 agent 不得仅凭本建议执行 pull、升级、改版本号或重建容器",),
        "investigate before deciding": ("先调查上游差异与影响面，再由人类负责人决策",),
        "adoption does not execute": ("采纳（adopt）本建议只表示「值得做」", "不建任务", "不授予执行权"),
        "explicit task creation": ("只有显式调用 `POST /api/insights/{id}/to_task` 才创建任务卡",),
    }
    for meaning, fragments in promises.items():
        assert all(fragment in note for fragment in fragments), "missing or reversed promise: " + meaning


def test_upstream_auth_note_has_independent_neutral_semantics():
    _assert_upstream_authorization_contract(upstream_jobs.UPSTREAM_AUTH_NOTE)


@pytest.mark.parametrize("fragment,replacement", [
    ("修改依赖", ""),
    ("拉取代码", ""),
    ("重建部署", ""),
    ("明确授权", "默认同意"),
    ("不得仅凭本建议", "可以仅凭本建议"),
    ("pull、升级、改版本号或重建容器", "升级"),
    ("先调查上游差异与影响面", "先执行升级"),
    ("再由人类负责人决策", "由 agent 自行决定"),
    ("只表示「值得做」", "表示已批准执行"),
    ("不建任务", "自动建任务"),
    ("不授予执行权", "授予执行权"),
    ("只有显式调用", "自动调用"),
    ("POST /api/insights/{id}/to_task", "POST /api/insights/{id}/adopt"),
])
def test_upstream_auth_note_rejects_deleted_or_reversed_promises(fragment, replacement):
    control = upstream_jobs.UPSTREAM_AUTH_NOTE
    _assert_upstream_authorization_contract(control)
    assert control.count(fragment) == 1, "mutation must target one actual promise"
    mutant = control.replace(fragment, replacement)
    assert mutant != control, "mutation must change the authorization contract"
    with pytest.raises(AssertionError):
        _assert_upstream_authorization_contract(mutant)


@pytest.mark.parametrize("suffix", ["\nextra", "\n\nextra", " 2099-01-02", " R-20990102-01"])
def test_upstream_auth_note_rejects_extra_paragraphs_and_incident_citations(suffix):
    _assert_upstream_authorization_contract(upstream_jobs.UPSTREAM_AUTH_NOTE)
    with pytest.raises(AssertionError):
        _assert_upstream_authorization_contract(upstream_jobs.UPSTREAM_AUTH_NOTE + suffix)
