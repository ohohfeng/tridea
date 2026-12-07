"""P2-1: activity_log + token 鉴权 + done/note 端点 + CLI 契约。

测试策略：
- HTTP 层：与 P1 同款子进程隔离（database.py 在 import 时绑定进程级 engine，
  进程内复用会撞库锁）——每个测试在子进程里以 httpx ASGITransport 打 app，
  TRIDEA_DB_PATH / TRIDEA_TOKEN 由子进程环境变量控制；
- CLI 层：httpx.MockTransport 假服务端，主进程直测（CLI 是无状态薄客户端，
  不触碰 engine，无需隔离）。

覆盖验收（P2-1 任务单）：
1. 空 note 的 done 被拒（422，双保险：CLI 端 + 服务端）；
2. 未带 token 的写操作被拒（401）；读免 token；
3. detail/note 脱敏（token/key/authorization 值不入痕 + Bearer 内联替换 + 体积超限降级）；
4. activity_log 全链路留痕（create/update/done/note/duplicate_complete）；
5. CAS --expect-status 冲突 409；重复 done 幂等记 duplicate_complete。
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
from app.services.activity import redact_detail, sanitize_note  # noqa: E402
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402


# ---------------------------------------------------------------------------
# HTTP 子进程 harness（P1 同款隔离模式）
# ---------------------------------------------------------------------------

def run_http_script(script_body: str, *, token: str | None = None) -> subprocess.CompletedProcess[str]:
    """子进程内：init_db → ASGITransport 起 app → 执行脚本（变量 c = AsyncClient）。"""
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"  # noqa: F401  (register all models)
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "p2.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        if token is None:
            env.pop("TRIDEA_TOKEN", None)
        else:
            env["TRIDEA_TOKEN"] = token
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


# ---------------------------------------------------------------------------
# HTTP 层：done 语义 + activity 留痕
# ---------------------------------------------------------------------------

def test_done_requires_note():
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "T1"})
        assert r.status_code == 201, r.text
        tid = r.json()["id"]

        # 空 note 拒绝（验收 1）
        r = await c.post(f"/api/tasks/{tid}/done", json={"note": "   "})
        assert r.status_code == 422, r.text
        r = await c.post(f"/api/tasks/{tid}/done", json={})
        assert r.status_code == 422

        # 状态未变
        r = await c.get(f"/api/tasks/{tid}")
        assert r.json()["status"] == "inbox"

        # 合法 done
        r = await c.post(f"/api/tasks/{tid}/done",
                         json={"note": "commit abc123", "by": "agent:hermes-coder"})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "done"
        assert r.json()["completed_at"] is not None
        """
    )
    expect_ok(proc)


def test_done_rejects_unknown_fields_and_echoes_done_by():
    proc = run_http_script(
        """
        tid = (await c.post("/api/tasks", json={"title": "T"})).json()["id"]

        # daf58aa6 验收②：错传字段名（done_by 别名）不再被 pydantic extra=ignore 静默丢弃 → 422
        r = await c.post(f"/api/tasks/{tid}/done",
                         json={"note": "x", "by": "agent:dsh-a", "done_by": "agent:dsh-a"})
        assert r.status_code == 422, r.text
        # note 端点同类缺陷一并封死（类级修复）
        r = await c.post(f"/api/tasks/{tid}/note",
                         json={"note": "x", "done_by": "agent:dsh-a"})
        assert r.status_code == 422, r.text

        # 验收①+③：省略 by 是合法语义（**回落 unattributed**，卡 bed2eb02 / D 取代 D 之前的
        # 'human' 回落 —— 缺身份不许冒充 human），响应回显实际落库值可自校验
        r = await c.post(f"/api/tasks/{tid}/done", json={"note": "ok"})
        assert r.status_code == 200, r.text
        assert r.json()["done_by"] == "unattributed"

        # 显式 agent 身份正常落库并回显
        tid2 = (await c.post("/api/tasks", json={"title": "T2"})).json()["id"]
        r = await c.post(f"/api/tasks/{tid2}/done",
                         json={"note": "ok", "by": "agent:dsh-a"})
        assert r.status_code == 200, r.text
        assert r.json()["done_by"] == "agent:dsh-a"
        """
    )
    expect_ok(proc)


def test_duplicate_done_records_duplicate_complete():
    proc = run_http_script(
        """
        tid = (await c.post("/api/tasks", json={"title": "T"})).json()["id"]
        await c.post(f"/api/tasks/{tid}/done", json={"note": "first"})
        # 重复 done：200 幂等 + activity 记 duplicate_complete
        r = await c.post(f"/api/tasks/{tid}/done", json={"note": "second", "by": "agent:x"})
        assert r.status_code == 200, r.text
        log = (await c.get("/api/activity", params={"task_id": tid})).json()
        actions = [i["action"] for i in log["items"]]
        assert actions.count("duplicate_complete") == 1
        assert "done" in actions
        """
    )
    expect_ok(proc)


def test_done_cas_expect_status_conflict():
    proc = run_http_script(
        """
        tid = (await c.post("/api/tasks", json={"title": "T"})).json()["id"]
        # agent 认为任务在 doing，实际还是 inbox → 409，不覆盖
        r = await c.post(f"/api/tasks/{tid}/done",
                         json={"note": "n", "by": "agent:x", "expect_status": "doing"})
        assert r.status_code == 409, r.text
        r = await c.get(f"/api/tasks/{tid}")
        assert r.json()["status"] == "inbox"  # 未被改
        """
    )
    expect_ok(proc)


def test_note_endpoint_no_status_change():
    proc = run_http_script(
        """
        tid = (await c.post("/api/tasks", json={"title": "T"})).json()["id"]
        r = await c.post(f"/api/tasks/{tid}/note",
                         json={"note": "please check deps", "by": "human"})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "inbox"  # 留言不改状态
        log = (await c.get("/api/activity", params={"task_id": tid})).json()
        note_rows = [i for i in log["items"] if i["action"] == "note"]
        assert len(note_rows) == 1 and note_rows[0]["note"] == "please check deps"
        """
    )
    expect_ok(proc)


def test_full_trail_create_update_done():
    proc = run_http_script(
        """
        tid = (await c.post("/api/tasks", json={"title": "T", "source": "agent:hermes"})).json()["id"]
        r = await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "priority": 1})
        assert r.status_code == 200, r.text
        r = await c.post(f"/api/tasks/{tid}/done", json={"note": "ok", "by": "agent:hermes"})
        assert r.status_code == 200, r.text
        log = (await c.get("/api/activity", params={"task_id": tid, "size": 100})).json()
        assert log["total"] == 3, log
        by_action = {i["action"]: i for i in log["items"]}
        assert by_action["create"]["actor"] == "agent:hermes"  # source 归因
        assert by_action["update"]["from_status"] == "inbox"
        assert by_action["update"]["to_status"] == "doing"
        assert by_action["done"]["to_status"] == "done"
        assert by_action["done"]["note"] == "ok"
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 鉴权：token 模式
# ---------------------------------------------------------------------------

def test_write_requires_token_when_configured():
    proc = run_http_script(
        """
        # 无 token 写 → 401（验收 2）
        r = await c.post("/api/tasks", json={"title": "T"})
        assert r.status_code == 401, r.text
        r = await c.patch("/api/tasks/whatever", json={"priority": 1})
        assert r.status_code == 401, r.text
        # 读仍然免 token（§7.2）
        r = await c.get("/api/tasks")
        assert r.status_code == 200, r.text
        r = await c.get("/api/activity")
        assert r.status_code == 200, r.text
        # 正确 token 写放行
        r = await c.post("/api/tasks", json={"title": "T"},
                         headers={"X-Tridea-Token": "test-secret-token"})
        assert r.status_code == 201, r.text
        """,
        token="test-secret-token",
    )
    expect_ok(proc)


def test_open_mode_allows_write_without_token():
    proc = run_http_script(
        """
        r = await c.post("/api/tasks", json={"title": "T"})
        assert r.status_code == 201, r.text  # 开放模式：本地 UI 不需要 token
        """
    )
    expect_ok(proc)


def test_detail_redaction_end_to_end():
    """done 的 note 里混入凭据也不入痕（穿透到 activity_log 落库值）。"""
    proc = run_http_script(
        """
        tid = (await c.post("/api/tasks", json={"title": "T"})).json()["id"]
        secret_note = "finished with token=super-secret-token-value-123 ok"
        r = await c.post(f"/api/tasks/{tid}/done", json={"note": secret_note})
        assert r.status_code == 200, r.text
        log = (await c.get("/api/activity", params={"task_id": tid})).json()
        row = log["items"][0]
        assert "super-secret-token-value-123" not in row["note"], row["note"]
        assert "[REDACTED]" in row["note"]
        """
    )
    expect_ok(proc)


# ---------------------------------------------------------------------------
# 脱敏与截断（纯函数级，主进程直测）
# ---------------------------------------------------------------------------

def test_redact_sensitive_keys():
    # 探针值运行时生成：redact 按「字段名」命中，值本身不参与断言
    probe = os.urandom(8).hex()
    detail = {
        "api_key": probe,
        "token": probe,
        "Authorization": f"Bearer {probe}",
        "nested": {"secret": probe, "plain": "hello"},
        "list": [{"password": probe}, "normal"],
    }
    out = redact_detail(detail)
    assert out["api_key"] == "[REDACTED]"
    assert out["token"] == "[REDACTED]"
    assert out["Authorization"] == "[REDACTED]"
    assert out["nested"]["secret"] == "[REDACTED]"
    assert out["nested"]["plain"] == "hello"
    assert out["list"][0]["password"] == "[REDACTED]"
    assert out["list"][1] == "normal"


def test_redact_inline_bearer_in_strings():
    out = redact_detail({"cmd": "curl -H 'Authorization: Bearer sk-verylongsecretvalue' http://x"})
    assert "sk-verylongsecretvalue" not in json.dumps(out)
    assert "[REDACTED]" in out["cmd"]


def test_redact_oversized_detail_degrades():
    big = {"blob": "x" * 100_000}
    out = redact_detail(big)
    assert out["redacted"] is True
    assert out["reason"] == "detail_too_large"
    assert out["original_bytes"] > 16 * 1024


def test_sanitize_note_clips_and_redacts():
    assert sanitize_note(None) == ""
    assert sanitize_note("ab") == "ab"
    assert len(sanitize_note("x" * 5000)) == 2000
    out = sanitize_note("run with token=super-long-secret-value-99 done")
    assert "super-long-secret-value-99" not in out
    assert "[REDACTED]" in out


# ---------------------------------------------------------------------------
# CLI 契约（MockTransport：CLI 与服务端解耦测，主进程直测）
# ---------------------------------------------------------------------------

def _mock_backend(handler):
    return httpx.MockTransport(handler)


def _run_cli(argv, transport):
    buf_out, buf_err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        try:
            cli_module.main(argv, transport=transport)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, buf_out.getvalue(), buf_err.getvalue()


def test_cli_done_requires_note_flag():
    """CLI 端空 --note 提前拒绝，不发请求。"""
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request should be sent")

    code, _, err = _run_cli(["task", "done", "tid-1", "--note", ""],
                            _mock_backend(handler))
    assert code == 2
    assert "--note" in err

    code, _, err = _run_cli(["task", "done", "tid-1"], _mock_backend(handler))
    assert code == 2


def test_cli_unauthorized_fail_loud(monkeypatch):
    """服务端 401 → CLI 非零退出 + stderr 明示（fail-loud 纪律）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Missing or invalid X-Tridea-Token"})

    code, _, err = _run_cli(
        ["task", "done", "tid-1", "--note", "n", "--by", "agent:x"],
        _mock_backend(handler),
    )
    assert code == 3
    assert "unauthorized" in err


def test_cli_json_output_contract(monkeypatch):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tasks" and request.method == "GET":
            return httpx.Response(200, json={
                "items": [{"id": "abc-1", "title": "T1", "status": "inbox",
                           "priority": 3, "due_at": None, "source": "manual",
                           "detail": "", "created_at": "2026-09-09T00:00:00"}],
                "total": 1,
            })
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    code, out, _ = _run_cli(["task", "ls", "--json"], _mock_backend(handler))
    assert code == 0
    data = json.loads(out)
    assert data["total"] == 1 and data["items"][0]["id"] == "abc-1"


def test_cli_done_sends_note_and_by(monkeypatch):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "tid-1", "title": "T", "status": "done", "priority": 3,
            "source": "agent:x", "detail": "", "created_at": "2026-09-09T00:00:00",
        })

    code, out, _ = _run_cli(
        ["task", "done", "tid-1", "--note", "commit abc", "--by", "agent:x",
         "--expect-status", "doing"],
        _mock_backend(handler),
    )
    assert code == 0
    assert captured["path"] == "/api/tasks/tid-1/done"
    assert captured["body"]["note"] == "commit abc"
    assert captured["body"]["by"] == "agent:x"
    assert captured["body"]["expect_status"] == "doing"


def test_cli_conflict_exit_code(monkeypatch):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": "status conflict: expect doing, actual inbox"})

    code, _, err = _run_cli(
        ["task", "done", "tid-1", "--note", "n", "--expect-status", "doing"],
        _mock_backend(handler),
    )
    assert code == 4
    assert "conflict" in err


def test_cli_sends_token_header_when_configured(monkeypatch):
    """agent.json/env 有 token 时写请求必须带 X-Tridea-Token 头。"""
    monkeypatch.setenv("TRIDEA_TOKEN", "cli-test-token")
    monkeypatch.setenv("TRIDEA_BASE_URL", "http://mock")
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("X-Tridea-Token")
        return httpx.Response(200, json={
            "id": "tid-1", "title": "T", "status": "done", "priority": 3,
            "source": "human", "detail": "", "created_at": "2026-09-09T00:00:00",
        })

    code, _, _ = _run_cli(["task", "done", "tid-1", "--note", "n"], _mock_backend(handler))
    assert code == 0
    assert captured["auth"] == "cli-test-token"
