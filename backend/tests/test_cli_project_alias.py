"""fa8fe32b: CLI 项目别名 → uuid 解析。

背景（P3.5 实测）：CLI 接受 --project 的写入口若直接透传名称别名，
后端仅做存在性/锁校验 —— insight add 甚至不校验引用存在性，别名原样落库，
adopt 时引用完整性校验（insights.py "target project not found"）才 400，
属于「写入成功、下游爆炸」的陷阱。

修复：CLI 侧 `_resolve_project_ref`（T-33b 引入，本卡补齐 task add 入口）
把非 uuid 形态的 --project 解析为真实项目 uuid（按 name/slug 精确匹配，
不存在则 fail-loud exit 2）。后端 API 语义不动。

测试策略（双路径，与 test_p2_activity_cli.py 同源）：
- 单元层：httpx.MockTransport 假服务端，主进程直测 CLI（无状态薄客户端）；
- 端到端：uvicorn 子进程 + 隔离库（TRIDEA_DB_PATH）+ 真实 CLI 子进程，
  复现验收链路：别名 task add / insight add → adopt 不再 400。
  同时兑现 p4-p5-pending-checklist.md R-挂账5（下次动 CLI 补 subprocess 冒烟）。
"""

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_module  # noqa: E402
from _subproc_harness import assert_cli_ok  # noqa: E402

ALPHA_ID = "11111111-1111-1111-1111-111111111111"
BETA_ID = "22222222-2222-2222-2222-222222222222"

# GET /api/projects?q=... 返回形态（ProjectList.items 子集字段即可）
PROJECT_LIST = {
    "items": [
        {"id": ALPHA_ID, "name": "alpha", "slug": "alpha"},
        {"id": BETA_ID, "name": "Beta Project", "slug": "beta-project"},
    ],
    "total": 2,
    "page": 1,
    "size": 50,
}


def _fake_transport(seen: dict, *, projects: dict | None = None, project_status: str = "active"):
    """MockTransport：/api/projects 返回固定列表，写请求记录 body 供断言。

    ⚠️ **@BT@GET /api/projects/{id}@BT@ 也必须回答**：P2 的 B（归档闸门）之后，@BT@task add -p@BT@ 会先打这一问
    做预检（归档项目 ⇒ 建卡前就拒）⇒ 桩只桩别名列表的话，这条预检会 404 ⇒ 建卡失败（**fail-closed**）。
    """
    listing = projects or PROJECT_LIST

    def handler(request: httpx.Request) -> httpx.Response:
        seen["requests"].append(f"{request.method} {request.url.path}")
        if request.url.path == "/api/projects":
            return httpx.Response(200, json=listing)
        if request.method == "GET" and request.url.path.startswith("/api/projects/"):
            # B 的归档预检：默认 active；传 project_status="archived" 可造"归档项目"场景
            return httpx.Response(200, json={"id": ALPHA_ID, "name": "alpha", "slug": "alpha",
                                             "status": project_status, "repo_path": None})
        if request.content:
            seen["body"] = json.loads(request.content)
        # 写端点返回最小合法响应（CLI 只取 id/state/title/writer 等展示字段）
        if request.url.path == "/api/tasks":
            return httpx.Response(201, json={"id": ALPHA_ID, "status": "inbox", "title": "x"})
        if request.url.path == "/api/insights":
            return httpx.Response(201, json={
                "id": ALPHA_ID, "state": "new", "title": "x", "writer": "agent:t",
            })
        return httpx.Response(404, json={"detail": "unexpected path"})

    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# 单元层：_resolve_project_ref 解析语义
# ---------------------------------------------------------------------------

def _client(transport) -> cli_module.Client:
    return cli_module.Client(transport=transport)


def test_uuid_passthrough_no_http_call():
    seen: dict = {"requests": []}
    c = _client(_fake_transport(seen))
    assert cli_module._resolve_project_ref(c, ALPHA_ID) == ALPHA_ID
    # 大写 uuid 同样原样返回（正则 re.I）
    assert cli_module._resolve_project_ref(c, ALPHA_ID.upper()) == ALPHA_ID.upper()
    assert seen["requests"] == []  # uuid 形态不多打一次查询


def test_resolve_by_exact_name_and_slug():
    seen: dict = {"requests": []}
    c = _client(_fake_transport(seen))
    assert cli_module._resolve_project_ref(c, "alpha") == ALPHA_ID
    assert cli_module._resolve_project_ref(c, "beta-project") == BETA_ID  # slug
    assert any("/api/projects" in r for r in seen["requests"])


def test_resolve_unknown_alias_fails_loud_exit2(capsys):
    seen: dict = {"requests": []}
    c = _client(_fake_transport(seen))
    with pytest.raises(cli_module.CliError) as ei:
        cli_module._resolve_project_ref(c, "no-such-project")
    assert ei.value.code == 2
    # CliError 继承 SystemExit：消息走 stderr，str() 只是退出码
    assert "no-such-project" in capsys.readouterr().err


def test_resolve_empty_ref_returns_as_is():
    seen: dict = {"requests": []}
    c = _client(_fake_transport(seen))
    assert cli_module._resolve_project_ref(c, "") == ""
    assert cli_module._resolve_project_ref(c, "  ") == "  "
    assert seen["requests"] == []


# ---------------------------------------------------------------------------
# 单元层：task add / insight add 落库 body 断言（别名不得透传）
# ---------------------------------------------------------------------------

def test_task_add_resolves_alias_in_body():
    seen: dict = {"requests": []}
    transport = _fake_transport(seen)
    with contextlib.redirect_stdout(io.StringIO()):
        cli_module.main(["task", "add", "T1", "--project", "alpha"], transport=transport)
    assert seen["body"]["project_id"] == ALPHA_ID


def test_task_add_on_archived_project_warns_and_posts():
    """老板 2026-10-01 裁决 R-20261001-14 ⑤：**只警告不拦**。

    修前（B 裁决）这条叫 `..._makes_no_post`：exit 2 且零 POST。
    现在反过来 —— **POST 必须真的发出**（判据方向调转，强度不变：两件事都机械可判）。
    """
    seen: dict = {"requests": []}
    transport = _fake_transport(seen, project_status="archived")
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_module.main(["task", "add", "T1", "--project", "alpha"], transport=transport)
    assert code == 0, (code, out.getvalue(), err.getvalue())
    assert "已归档" in err.getvalue(), err.getvalue()
    assert any(r.startswith("POST /api/tasks") for r in seen["requests"]), seen["requests"]
    assert any(r.startswith("GET /api/projects/") for r in seen["requests"]), seen["requests"]

def test_insight_add_resolves_alias_and_related():
    seen: dict = {"requests": []}
    transport = _fake_transport(seen)
    argv = [
        "insight", "add", "--title", "t", "--writer", "agent:t", "--model", "m",
        "--confidence", "0.9", "--evidence", "note:abc",
        "--project", "alpha", "--related", "alpha,beta-project",
    ]
    with contextlib.redirect_stdout(io.StringIO()):
        cli_module.main(argv, transport=transport)
    assert seen["body"]["target_project_id"] == ALPHA_ID
    assert seen["body"]["related_project_ids"] == [ALPHA_ID, BETA_ID]


# ---------------------------------------------------------------------------
# 端到端：uvicorn 子进程 + 隔离库 + 真实 CLI 子进程（验收链路冒烟）
# ---------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_cli(args: list[str], base_url: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["TRIDEA_BASE_URL"] = base_url
    env.pop("TRIDEA_TOKEN", None)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    return subprocess.run(
        [PYTHON, "-m", "app.cli", *args],
        cwd=BACKEND_ROOT, env=env, text=True, capture_output=True, check=False,
    )


def test_e2e_alias_add_then_adopt_no_400(tmp_path):
    """验收链路：项目别名 → task add / insight add → adopt 全程 0/201，落库为 uuid。"""
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["TRIDEA_DB_PATH"] = str(tmp_path / "alias-e2e.db")
    env.pop("TRIDEA_TOKEN", None)
    env["PYTHONPATH"] = str(BACKEND_ROOT)

    server = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=BACKEND_ROOT, env=env, text=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        # 等就绪（health 探针，最多 30s）
        deadline = time.time() + 30
        ready = False
        while time.time() < deadline and not ready:
            try:
                with httpx.Client(trust_env=False, timeout=2) as hc:
                    if hc.get(f"{base_url}/api/health").status_code == 200:
                        ready = True
            except httpx.HTTPError:
                time.sleep(0.3)
        assert ready, "isolated uvicorn failed to start"

        # 0) 建项目（CLI 无 project 组命令，走 API；名称即别名）
        with httpx.Client(trust_env=False, timeout=5) as hc:
            r = hc.post(f"{base_url}/api/projects", json={"name": "alias-e2e-proj"})
            assert r.status_code == 201, r.text
            project_uuid = r.json()["id"]

        # 1) task add --project <别名>（修复前：400 Project not found）
        proc = _run_cli(["task", "add", "alias task", "--project", "alias-e2e-proj"], base_url)
        assert_cli_ok(proc, contains=("alias task",), ctx="task add --project 别名")

        # 2) insight add --project <别名>（别名必须解析为 uuid 落库）
        proc = _run_cli([
            "insight", "add", "--title", "alias insight", "--writer", "agent:e2e",
            "--model", "test-model", "--confidence", "0.9", "--evidence", "note:e2e",
            "--project", "alias-e2e-proj",
        ], base_url)
        assert_cli_ok(proc, contains=("alias insight",), ctx="insight add --project 别名")

        # 落库值核对：target_project_id 是真实 uuid 而非别名
        with httpx.Client(trust_env=False, timeout=5) as hc:
            items = hc.get(f"{base_url}/api/insights").json()["items"]
            insight = next(i for i in items if i["title"] == "alias insight")
            assert insight["target_project_id"] == project_uuid

        # 3) adopt（验收点：不再 400 target project not found）
        # ⚠️ **2026-10-06 契约变更**：adopt 只记决策**不建卡** ⇒ 本用例的验收链路要多走一步
        #    `insight to-task`。**原验收点（项目别名解析、不再 400）完全保留**。
        proc = _run_cli(["insight", "adopt", insight["id"], "--note", "e2e"], base_url)
        assert_cli_ok(proc, contains=("alias insight",), ctx="insight adopt")
        proc = _run_cli(["insight", "to-task", insight["id"]], base_url)
        assert_cli_ok(proc, contains=("alias insight",), ctx="insight to-task")

        # 4) adopt 产出的任务归属该项目 uuid
        with httpx.Client(trust_env=False, timeout=5) as hc:
            tasks = hc.get(f"{base_url}/api/tasks").json()["items"]
            adopted = next(t for t in tasks if t["title"] == "alias insight")
            assert adopted["project_id"] == project_uuid
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
