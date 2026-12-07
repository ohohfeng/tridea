"""卡 ee2f0427（入口面 D1–D13）：**`spec delete` 此前 CLI 零入口**。

## 缺陷（实测）

端点 `DELETE /api/ai/specs/{id}` **早就存在**（且带租约闸门），
但 `tridea spec` 只有 `{reqpack, create, write}` ⇒ **删方案只能走 UI 或裸 HTTP**。
而 AI 靠 CLI 干活 ⇒ 这是"入口面"上真实的断点。

## 判据（每条都能失败）

· **S1**：`spec` 子命令里**必须有 `delete`**（★ 修前没有 ⇒ 这条会红）；
· **S2**：它打的是**真实端点**（`DELETE /api/ai/specs/{id}`）—— 不是本地假动作；
· **S3** ★ **高风险写要有身份通道**：`--by` 必须**进 query**（`lease_gate._actor_from` 读 `?by=`）
  —— 否则当值者也用不了它（实测：不带 `--by` ⇒ 服务端 409）。

## 为什么不做"本地预检"

服务端按老板 2026-10-04 裁决「只拦高风险写」要求**持租约**（非持有人 ⇒ 409）。
CLI **只透传** —— 让服务端那段自带解释与修法的 409 原文到达用户，
而不是在客户端再实现一套判据（那会**两套判据**，迟早分叉）。
"""
from __future__ import annotations

import contextlib
import io
import sys
from pathlib import Path

import httpx

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_module  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"


def _run(argv, seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["query"] = dict(request.url.params)
        return httpx.Response(200, json={"deleted": True})

    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli_module.main(argv, transport=httpx.MockTransport(handler))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def test_spec_delete_exists_and_hits_the_real_endpoint():
    """S1 + S2：子命令存在，且打的是真实端点。"""
    seen = {}
    code, out, err = _run(["spec", "delete", SID], seen)
    assert code == 0, (code, err, out)
    assert seen.get("method") == "DELETE", seen
    assert seen.get("path") == f"/api/ai/specs/{SID}", seen


def test_spec_delete_sends_by_in_query():
    """S3 ★：`--by` 必须进 **query** —— 高风险写的身份通道。

    `lease_gate._actor_from` 读 `?by=`；若 CLI 把它放进 body（DELETE 无 body）或干脆不发，
    服务端会按"未带身份"处理 ⇒ **当值者也删不了**（实测 409）。
    """
    seen = {}
    code, _out, err = _run(["spec", "delete", SID, "--by", "agent:lead"], seen)
    assert code == 0, (code, err)
    assert seen.get("query", {}).get("by") == "agent:lead", seen


def test_spec_delete_without_by_sends_no_query():
    """不带 `--by` ⇒ **不发** `by`（不伪造身份）—— 由服务端决定拦不拦。"""
    seen = {}
    code, _out, _err = _run(["spec", "delete", SID], seen)
    assert code == 0
    assert "by" not in (seen.get("query") or {}), seen
