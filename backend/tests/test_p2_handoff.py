"""P2 / L6：接手包端点 GET /api/tasks/{id}/handoff + CLI `task handoff`。

测试策略（同 T-51 / P2-1 范式）：
- HTTP 契约层：子进程隔离 harness（database.py 在 import 时绑定进程级 engine），
  TRIDEA_DB_PATH 指向临时库；服务端未配置 TRIDEA_TOKEN = 本机开放模式。
- CLI 层：httpx.MockTransport 假服务端，主进程直测（薄客户端，不碰 engine）。

覆盖：
①正常卡四顶层键齐全（card/steps/activity/evidence/docs）+ step_summary 是对象；
②未知 id → 404 detail="Task not found"；
③无 token 也 200（只读免 token；含服务端配了 TRIDEA_TOKEN 的情形）；
④无 steps/无 activity 的卡不报错、evidence 分组为空数组；
⑤doc:/commit:/file: 前缀 → 分组正确、other 不误收；
⑥activity_size 生效且被 PAGE_SIZE_MAX 夹住。
CLI：--json 带 docs 存在性；未知 id 退出码 1。
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_module  # noqa: E402
from app.api.tasks_ext import EVIDENCE_PREFIXES, group_evidence  # noqa: E402
from app.constants import PAGE_SIZE_MAX  # noqa: E402
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402


# ---------------------------------------------------------------------------
# HTTP 子进程 harness（T-51 同款隔离）
# ---------------------------------------------------------------------------

def run_http_script(script_body: str, *, token: str | None = None) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "p2_handoff.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        if token is not None:
            env["TRIDEA_TOKEN"] = token
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str]) -> None:
    assert_ok(proc)


TOP_LEVEL_KEYS = {"card", "steps", "activity", "evidence", "docs"}


# ---------------------------------------------------------------------------
# ①正常卡：四顶层键齐全 + step_summary 是对象 + activity[0] 字段集
# ---------------------------------------------------------------------------

def test_handoff_pack_shape_on_normal_card():
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={
            "title": "交接卡测试", "detail": "上下文说明",
            "evidence": ["doc:docs/agent/SKILL.md"],
        })
        assert r.status_code == 201, r.text
        tid = r.json()["id"]

        r = await c.post(f"/api/tasks/{tid}/steps", json={
            "steps": [{"title": "调研"}, {"title": "编码"}], "by": "agent:hermes-cron",
        })
        assert r.status_code == 200, r.text
        sid = r.json()["items"][0]["id"]
        r = await c.patch(f"/api/tasks/steps/{sid}", json={"status": "done", "by": "agent:hermes-cron"})
        assert r.status_code == 200, r.text

        r = await c.post(f"/api/tasks/{tid}/note", json={
            "note": "[hermes-cron|轮次1] 摘要\\n证据: 无\\n产物: 无\\n遗留: 无\\n下一步: 无",
            "by": "agent:hermes-cron",
        })
        assert r.status_code == 200, r.text

        r = await c.get(f"/api/tasks/{tid}/handoff")
        assert r.status_code == 200, r.text
        d = r.json()
        # T-54：policy 段是纯新增（既有五键结构不变），版本号来自 constants.POLICY_VERSION
        # T-54：改成「必含」而非「恰等」—— 恰等会在每次新增段时误红（T-53 已踩过）
        assert {"card", "steps", "activity", "evidence", "docs"} <= set(d), sorted(d)
        assert "policy" in d, sorted(d)
        assert d["docs"] is None                      # D2：容器不核实，返 null 不装 false
        assert d["card"]["id"] == tid
        assert isinstance(d["card"]["step_summary"], dict), d["card"]["step_summary"]
        assert d["card"]["step_summary"]["total"] == 2
        assert d["card"]["step_summary"]["done"] == 1
        assert [s["seq"] for s in d["steps"]["items"]] == [1, 2]
        assert d["steps"]["summary"]["total"] == 2
        assert d["steps"]["summary"]["done"] == 1
        assert d["activity"]["total"] >= 1
        assert d["activity"]["size"] == 20            # D2 默认 20
        first = d["activity"]["items"][0]
        assert first["actor"] == "agent:hermes-cron"
        assert first["created_at"]
        assert "轮次1" in first["note"]
        assert d["evidence"]["doc"] == ["doc:docs/agent/SKILL.md"]
        assert d["evidence"]["raw"] == ["doc:docs/agent/SKILL.md"]
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# ②未知 id → 404 且 detail 文案一致
# ---------------------------------------------------------------------------

def test_handoff_unknown_id_404():
    proc = run_http_script(
        """
        r = await c.get("/api/tasks/no-such-task-id/handoff")
        assert r.status_code == 404, (r.status_code, r.text)
        assert r.json()["detail"] == "Task not found", r.text
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# ③只读免 token（服务端配了 TRIDEA_TOKEN 也不拦读）
# ---------------------------------------------------------------------------

def test_handoff_read_is_token_free_even_when_token_configured():
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "免token读"})
        assert r.status_code == 201, r.text
        tid = r.json()["id"]

        r = await c.get(f"/api/tasks/{tid}/handoff")   # 不带 X-Tridea-Token
        assert r.status_code == 200, r.text
        d = r.json()
        assert {"card", "steps", "activity", "evidence", "docs"} <= set(d)
        assert d["card"]["id"] == tid
        """
    )
    expect_ok(proc)


def test_handoff_read_ok_without_token_when_server_enforces_writes():
    """服务端配了 TRIDEA_TOKEN：写 401，读（handoff）仍 200。"""
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "应被401"})
        assert r.status_code == 401, (r.status_code, r.text)

        r = await c.post("/api/tasks", json={"title": "带token建卡"},
                         headers={"X-Tridea-Token": "secret-token"})
        assert r.status_code == 201, r.text
        tid = r.json()["id"]

        r = await c.get(f"/api/tasks/{tid}/handoff")
        assert r.status_code == 200, r.text
        assert r.json()["card"]["title"] == "带token建卡"
        """,
        token="secret-token",
    )
    expect_ok(proc)

# ---------------------------------------------------------------------------
# ④空卡不报错：无 steps / 无 activity / evidence 空
# ---------------------------------------------------------------------------

def test_handoff_empty_card_does_not_raise():
    proc = run_http_script(
        """
        # 直接建卡（建卡本身会写一条 activity，故用 status 过滤不到 activity 的路径：
        # 这里只断言「无 steps、evidence 分组为空数组、不报错」）
        r = await c.post("/api/tasks", json={"title": "空卡"})
        assert r.status_code == 201, r.text
        tid = r.json()["id"]

        r = await c.get(f"/api/tasks/{tid}/handoff")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["steps"]["items"] == []
        assert d["steps"]["summary"]["total"] == 0
        assert d["card"]["step_summary"]["total"] == 0
        for k in ("note", "doc", "commit", "file", "other", "raw"):
            assert d["evidence"][k] == [], (k, d["evidence"][k])
        assert isinstance(d["activity"]["items"], list)
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# ⑤evidence 前缀分组：doc/commit/file 各归各位，other 不误收
# ---------------------------------------------------------------------------

def test_handoff_evidence_prefix_grouping():
    proc = run_http_script(
        """
        # note: 前缀是**引用完整性校验过的**（引用不存在的纸条直接 422，tasks.py:61）；
        # doc:/commit:/file: 是纯约定前缀，不校验存在性。
        r = await c.post("/api/notes", json={"content": "前缀分组测试纸条"})
        assert r.status_code == 201, r.text
        note_id = r.json()["id"]

        ev = [
            f"note:{note_id}",
            "doc:docs/taskboard/patrol-20260915-cron-silent-return.md",
            "commit:deadbeef",
            "file:docs/prototype/_verify/real-inbox.png",
        ]
        r = await c.post("/api/tasks", json={"title": "前缀分组卡", "evidence": ev})
        assert r.status_code == 201, r.text          # ⑤/⑥ 兼容：带前缀 evidence 不 422
        tid = r.json()["id"]

        r = await c.get(f"/api/tasks/{tid}/handoff")
        assert r.status_code == 200, r.text
        g = r.json()["evidence"]
        assert g["note"] == [ev[0]]
        assert g["doc"] == [ev[1]]
        assert g["commit"] == [ev[2]]
        assert g["file"] == [ev[3]]
        assert g["other"] == [], g["other"]          # 已知前缀绝不落 other
        assert g["raw"] == ev                        # 原样全量，一条不丢

        # 未知前缀/裸串/URL 落 other；raw 仍全量
        r = await c.patch(f"/api/tasks/{tid}", json={
            "evidence": ["bare-id", "http://example.com/x", "doc:docs/agent/SKILL.md"],
            "by": "agent:hermes-cron",
        })
        assert r.status_code == 200, r.text
        r = await c.get(f"/api/tasks/{tid}/handoff")
        g = r.json()["evidence"]
        assert sorted(g["other"]) == ["bare-id", "http://example.com/x"], g["other"]
        assert g["doc"] == ["doc:docs/agent/SKILL.md"]
        assert len(g["raw"]) == 3
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# ⑥activity_size 生效 + 被 PAGE_SIZE_MAX 夹住
# ---------------------------------------------------------------------------

def test_handoff_activity_size_effective_and_clamped():
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "activity条数夹取"})
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        for i in range(4):
            r = await c.post(f"/api/tasks/{tid}/note", json={
                "note": f"轮次备注 {i}", "by": "agent:hermes-cron",
            })
            assert r.status_code == 200, r.text

        r = await c.get(f"/api/tasks/{tid}/handoff", params={"activity_size": 2})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["activity"]["size"] == 2
        assert len(d["activity"]["items"]) == 2
        assert d["activity"]["total"] >= 5

        # 超上限 → 夹到 PAGE_SIZE_MAX，不是原样透传（也绝不 422）
        r = await c.get(f"/api/tasks/{tid}/handoff", params={"activity_size": 100000})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["activity"]["size"] == 200, d["activity"]["size"]
        assert len(d["activity"]["items"]) <= 200

        # 非法值（<1）→ 422（FastAPI Query ge=1），fail-loud 不静默取默认
        r = await c.get(f"/api/tasks/{tid}/handoff", params={"activity_size": 0})
        assert r.status_code == 422, (r.status_code, r.text)
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# CLI 层：MockTransport 假服务端（薄客户端，主进程直测）
# ---------------------------------------------------------------------------

def _handoff_payload():
    return {
        "card": {
            "id": "11111111-2222-3333-4444-555555555555",
            "title": "运行日志：agent 轮次记录",
            "detail": "常驻卡",
            "project_id": None,
            "status": "planned",
            "priority": 3,
            "source": "agent:hermes-cron",
            "evidence": [
                "doc:docs/agent/SKILL.md",
                "doc:docs/no-such-file-xyz.md",
                "commit:deadbeef",
                "note:aaaa",
                "bare-other",
            ],
            "completed_note": "",
            "step_summary": {"done": 1, "in_progress": 0, "pending": 1, "failed": 0, "total": 2},
        },
        "steps": {
            "items": [
                {"id": "s1", "task_id": "t", "seq": 1, "title": "调研",
                 "status": "done", "assignee": "agent:hermes-cron"},
                {"id": "s2", "task_id": "t", "seq": 2, "title": "编码",
                 "status": "pending", "assignee": None},
            ],
            "summary": {"done": 1, "in_progress": 0, "pending": 1, "failed": 0, "total": 2},
        },
        "activity": {
            "items": [{
                "id": "a1", "task_id": "t", "actor": "agent:hermes-cron",
                "action": "note", "from_status": "planned", "to_status": "planned",
                "note": "[hermes-cron|轮次1] 摘要", "detail": {},
                "created_at": "2026-09-20T10:00:00+00:00",
            }],
            "total": 1,
            "size": 20,
        },
        "evidence": group_evidence([
            "doc:docs/agent/SKILL.md",
            "doc:docs/no-such-file-xyz.md",
            "commit:deadbeef",
            "note:aaaa",
            "bare-other",
        ]),
        "docs": None,
    }


# 卡 id 必须是**完整 uuid**：CLI 现在会把「纯 16 进制短 id」当成板面抄下来的前缀
# 去解析（`_resolve_task_id` → 额外一次 GET /api/tasks?size=200），而本文件的 mock
# 只接受 /handoff 一个路径（见 `_cli_transport` 的断言）。用真 id 形状，才能让
# 「handoff 只打一个请求」这条隐式契约继续可判读；前缀解析本身另有用例覆盖
# （tests/test_card_trace_and_lineage_lookup.py）。
HANDOFF_TASK_ID = "11111111-1111-1111-1111-111111111111"


def _cli_transport(payload=None, status_code=200, body=None):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/handoff"), str(request.url)
        if body is not None:
            return httpx.Response(status_code, json=body)
        return httpx.Response(status_code, json=payload)
    return httpx.MockTransport(handler)


def test_cli_handoff_json_docs_existence():
    """--json 与端点 JSON 一致，且 docs 由 CLI 侧补齐存在性（HTTP 侧恒 null）。"""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli_module.main(["task", "handoff", HANDOFF_TASK_ID, "--json"],
                               transport=_cli_transport(_handoff_payload()))
    assert code == 0
    d = json.loads(out.getvalue())
    assert d["docs"] == {
        "doc:docs/agent/SKILL.md": True,
        "doc:docs/no-such-file-xyz.md": False,
    }
    # 除 docs 外与端点 JSON 同形
    for k in ("card", "steps", "activity", "evidence"):
        assert k in d
    assert d["activity"]["size"] == 20


def test_cli_handoff_human_output_sections():
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli_module.main(["task", "handoff", HANDOFF_TASK_ID, "--activity-size", "3"],
                               transport=_cli_transport(_handoff_payload()))
    assert code == 0
    text = out.getvalue()
    for needle in ("title: 运行日志：agent 轮次记录", "status: planned  priority: P3",
                   "steps: done=1/2", "activity: 1/1", "evidence: 5 条",
                   "doc (2)", "commit (1)", "note (1)",
                   "exists=True", "exists=False", "未识别前缀"):
        assert needle in text, f"missing {needle!r} in:\n{text}"
    assert "[x] #1 done 调研" in text


def test_cli_handoff_unknown_id_exit_code_1():
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        with pytest.raises(SystemExit) as ei:
            cli_module.main(["task", "handoff", "no-such-id"],
                            transport=_cli_transport(body={"detail": "Task not found"},
                                                     status_code=404))
    assert ei.value.code == 1, ei.value.code
    assert "Task not found" in err.getvalue()


def test_cli_handoff_activity_size_clamped_by_server():
    """--activity-size **原样透传**（CLI 不自己夹取），展示以服务端响应为准。

    挂账 e 补强：本用例原名就含 clamped，但旧断言只看 `/total 条`，
    根本没验证「用户给的值确实发出去了、夹取确实由服务端做」。
    """
    payload = _handoff_payload()
    # 造出「请求 100000 / 服务端只给 2 / 实际还有 5」的形状，数字差异才可判读
    only = payload["activity"]["items"][0]
    payload["activity"]["items"] = [only, only]
    payload["activity"]["size"] = 2                       # 服务端夹取后的生效上限
    payload["activity"]["total"] = 5
    captured: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["activity_size"] = request.url.params.get("activity_size")
        assert request.url.path.endswith("/handoff"), str(request.url)
        return httpx.Response(200, json=payload)

    with contextlib.redirect_stdout(io.StringIO()) as out:
        code = cli_module.main(["task", "handoff", HANDOFF_TASK_ID, "--activity-size", "100000"],
                               transport=httpx.MockTransport(handler))

    assert code == 0
    # ① 透传不加工：请求里带的是用户原值（100000 远超上限，夹取是服务端的职责）
    assert captured["activity_size"] == "100000", captured
    # ② 展示以响应为准：条数用服务端返回，CLI 不做二次加工
    text = out.getvalue()
    assert "activity: 2/5 条" in text, text
    assert f"activity: {PAGE_SIZE_MAX}/" not in text, "CLI 自己夹取了 —— 夹取是服务端职责"


# ---------------------------------------------------------------------------
# 纯函数：分组与存在性判定的边界
# ---------------------------------------------------------------------------

def test_group_evidence_edge_cases():
    # 2026-10-20（候选 G M1）：`issue` 加入前缀表 ⇒ 这里同步（写死四元组会当场红，
    # 红的意义就是"契约变了但你只改了真源" —— 三端必须同动）。
    assert EVIDENCE_PREFIXES == ("note", "issue", "doc", "commit", "file")
    g = group_evidence(None)
    assert g == {"note": [], "issue": [], "doc": [], "commit": [], "file": [],
                 "other": [], "raw": []}
    # 非字符串元素不炸，落 other 且保留在 raw
    g = group_evidence([42, None, {"a": 1}])
    assert g["other"] == [42, None, {"a": 1}]
    assert g["raw"] == [42, None, {"a": 1}]
    # 前缀大小写不敏感；空前缀（裸 ":"）落 other
    g = group_evidence(["DOC:docs/x.md", ":x"])
    assert g["doc"] == ["DOC:docs/x.md"]
    assert g["other"] == [":x"]


def test_cli_doc_exists_boundaries():
    assert cli_module._doc_exists("doc:docs/agent/SKILL.md") is True
    assert cli_module._doc_exists("doc:docs/definitely-missing-xyz.md") is False
    assert cli_module._doc_exists("doc:") is False
    # 越界/绝对路径不做探测 → None（判不了就说判不了，不谎报 false）
    assert cli_module._doc_exists("doc:/etc/passwd") is None
    assert cli_module._doc_exists("doc:C:/Windows/win.ini") is None
    assert cli_module._doc_exists("doc:../../escape.md") is None
