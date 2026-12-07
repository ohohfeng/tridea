"""卡 cli-delete：CLI 的「删除/废弃」入口（老板 2026-09-27：「不能只有创建没有删除功能吧」）。

背景：审计发现 CLI **一个删除命令都没有** —— 而各实体语义本该不同：
  · task     -> status=dropped（无 DELETE 端点，走状态，保留审计）
  · project  -> status=archived（同上；且 CLI 原本**连 project 命令都没有**）
  · note     -> 唯一有真 DELETE 端点的（软删：is_active=false + 级联作废 combo）

本文件钉住：命令存在、打到对的端点、**actor 用对通道**、以及负向不静默成功。

⚠️ actor 通道差异是本卡实测踩到的真坑：
  任务端点收 body 的 `by`；**项目端点收 `X-Actor` 头**（`ProjectUpdate` 是 extra="forbid"，
  传 `{"by":...}` 直接 422）。用 mock transport 断言"发出去的头/体"就能钉死它。
"""

import contextlib
import io
import json
import sys
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_module  # noqa: E402

TID = "44444444-4444-4444-4444-444444444444"
PID = "55555555-5555-5555-5555-555555555555"


def _transport(seen: dict) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["headers"] = dict(request.headers)
        if request.content:
            try:
                seen["body"] = json.loads(request.content)
            except Exception:
                seen["body"] = None
        if request.url.path.startswith("/api/projects"):
            if request.method == "GET":
                return httpx.Response(200, json={"items": [{"id": PID, "name": "X",
                                                          "slug": "x", "status": "active"}],
                                                 "total": 1, "page": 1, "size": 100})
            return httpx.Response(200, json={"id": PID, "name": "X", "status": "archived"})
        if request.url.path.startswith("/api/tasks"):
            return httpx.Response(200, json={"id": TID, "status": "dropped", "title": "t"})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404, json={"detail": "unexpected"})
    return httpx.MockTransport(handler)


def _run(argv):
    seen: dict = {}
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        cli_module.main(argv, transport=_transport(seen))
    return seen


# ── task drop ─────────────────────────────────────────────────────────────

def test_task_drop_sets_status_dropped():
    seen = _run(["task", "drop", TID, "--by", "agent:t"])
    assert seen["method"] == "PATCH"
    assert seen["path"] == f"/api/tasks/{TID}"
    assert seen["body"]["status"] == "dropped"
    # 任务端点 actor 走 body（与项目不同 —— 见下）
    assert seen["body"]["by"] == "agent:t"


def test_task_drop_with_reason_records_it():
    seen = _run(["task", "drop", TID, "--by", "agent:t", "--reason", "不做了"])
    assert "不做了" in (seen["body"].get("detail") or "")


def test_task_drop_has_no_delete_semantics():
    """任务卡**没有** DELETE 端点 —— 不许有人"顺手"改成真删（会丢审计）。"""
    seen = _run(["task", "drop", TID, "--by", "agent:t"])
    assert seen["method"] == "PATCH", "drop 必须是状态变更，不是 DELETE"


# ── project archive ───────────────────────────────────────────────────────

def test_project_archive_uses_x_actor_header_not_body():
    """**本卡实测踩到的坑**：项目端点收 `X-Actor` 头，不收 body 的 `by`。

    传进 body 会 422（`ProjectUpdate` 是 extra="forbid"）。这条断言防回归。
    """
    seen = _run(["project", "archive", PID, "--by", "agent:t"])
    assert seen["method"] == "PATCH"
    assert seen["path"] == f"/api/projects/{PID}"
    assert seen["body"] == {"status": "archived"}, seen["body"]
    assert "by" not in seen["body"], "项目端点不收 body 的 by —— 会 422"
    # 头名大小写不敏感（httpx 归一化）
    h = {k.lower(): v for k, v in seen["headers"].items()}
    assert h.get("x-actor") == "agent:t", h


def test_project_archive_has_no_delete_semantics():
    seen = _run(["project", "archive", PID, "--by", "agent:t"])
    assert seen["method"] == "PATCH"


def test_project_ls_is_read_only():
    seen = _run(["project", "ls"])
    assert seen["method"] == "GET"
    assert seen["path"] == "/api/projects"


# ── note delete（唯一真 DELETE）────────────────────────────────────────────

def test_note_delete_calls_delete_endpoint():
    seen = _run(["note", "delete", "66666666-6666-6666-6666-666666666666"])
    assert seen["method"] == "DELETE"
    assert seen["path"] == "/api/notes/66666666-6666-6666-6666-666666666666"


def test_note_delete_path_is_the_real_one():
    """**前缀是复数 `notes`，不是 `note`。**

    2026-09-27 生产验收当场撞 405：我按「文件名叫 note.py」想当然写成单数，
    而 MockTransport 测试**不校验路径真实性**（它只比对字符串）⇒ 放过了。
    这条守卫的办法：从 **app 的真实路由表**里取出 note 的 DELETE 路径来比对，
    而不是再抄一遍字面量 —— 抄字面量等于把同一个错误写两遍。
    """
    from app.main import app as fastapi_app

    # ⚠️ 取路由表要读 **openapi()**，不要遍历 `app.routes` ——
    #   实测 `app.routes` 只有 19 条，子路由是 `_IncludedRouter` 包装（path 为 `?`），
    #   遍历它拿不到真实端点的 path（第一版就是这么写了、当场红）。
    paths = fastapi_app.openapi()["paths"]
    real = sorted(
        p for p, ops in paths.items()
        if "delete" in ops and "/note" in p
    )
    assert real, "app 里没有 note 的 DELETE 路由（端点在就不该为空）"
    nid = "77777777-7777-7777-7777-777777777777"
    seen = _run(["note", "delete", nid])
    # CLI 打出去的路径必须**逐字命中**真实路由（把 id 填回去）
    expected = {p.replace("{note_id}", nid) for p in real}
    assert seen["path"] in expected, (
        f"CLI 打了 {seen['path']}，而 app 的真实 DELETE 路由是 {real}"
    )


# ── 负向：不许静默成功 ────────────────────────────────────────────────────

def test_archive_unknown_project_fails_loud():
    """不存在的项目必须 fail-loud（不许静默当成功）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/projects":
            return httpx.Response(200, json={"items": [], "total": 0, "page": 1, "size": 50})
        return httpx.Response(404, json={"detail": "nope"})
    with pytest.raises(SystemExit) as ei:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            cli_module.main(["project", "archive", "no-such-xyz", "--by", "agent:t"],
                            transport=httpx.MockTransport(handler))
    assert ei.value.code != 0