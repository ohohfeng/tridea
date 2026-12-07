"""bec2588e: CLI 选项名与 DB 列名不一致（`--owner` vs `owner_hint`）。

背景（工作流规程 dogfood 实测，Lead 本人踩过）：库里列名是 `owner_hint`，
但 agent 按直觉写 `--owner-hint` ⇒ argparse 报 `unrecognized arguments`。
同一个坑还有第二个形态：`work claim`（工作项队列）与 `task claim`（任务卡）
语义相近但**对象不同**，把前者当后者用会「不报错但卡一点没动」。

本卡处置（分两半，都不破坏既有脚本）：
1. **收别名**：`task add` / `task update` 同时接受 `--owner` 与 `--owner-hint`
   （`--owner` 仍是真名，别名只是让「猜哪个都对」）；help 显式写「= DB 列 owner_hint」。
2. **概念区分**：`task --help` / `work claim --help` 的 help 文本已写明两者不同
   （那部分此前已落，本测试把它**钉住**，防止将来被改回去）。

为什么用 mock transport 而不是起真服务：CLI 是无状态薄客户端，
body 组装的正确性在主进程就能断言（与 test_cli_project_alias.py 同源策略）。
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

TASK_ID = "33333333-3333-3333-3333-333333333333"


def _transport(seen: dict) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen["requests"].append(f"{request.method} {request.url.path}")
        if request.content:
            seen["body"] = json.loads(request.content)
        if request.url.path == "/api/tasks":
            return httpx.Response(201, json={"id": TASK_ID, "status": "inbox", "title": "x"})
        if request.url.path.startswith("/api/tasks/"):
            # update 回读：把请求体里的 owner_hint 原样回显，便于断言「服务端确实收到」
            body = seen.get("body", {})
            return httpx.Response(200, json={"id": TASK_ID, "status": "inbox", "title": "x",
                                             "owner_hint": body.get("owner_hint")})
        return httpx.Response(404, json={"detail": "unexpected path"})
    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# 别名：三种写法都要能收，且**必须真的写进 body["owner_hint"]**
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("flag", ["--owner", "--owner-hint"])
def test_task_add_accepts_both_owner_flags(flag):
    """`task add` 收 `--owner` 与 `--owner-hint`，两者都落到 body["owner_hint"]。"""
    seen: dict = {"requests": []}
    with contextlib.redirect_stdout(io.StringIO()):
        cli_module.main(["task", "add", "T1", "--by", "agent:t", flag, "agent:who"],
                        transport=_transport(seen))
    assert seen["body"]["owner_hint"] == "agent:who"


@pytest.mark.parametrize("flag", ["--owner", "--owner-hint"])
def test_task_update_accepts_both_owner_flags(flag):
    """`task update` 收 `--owner` 与 `--owner-hint`，两者都落到 body["owner_hint"]。"""
    seen: dict = {"requests": []}
    with contextlib.redirect_stdout(io.StringIO()):
        cli_module.main(["task", "update", TASK_ID, "--by", "agent:t", flag, "agent:who"],
                        transport=_transport(seen))
    assert seen["body"]["owner_hint"] == "agent:who"


def test_add_without_owner_does_not_send_the_key():
    """不传归属时**不能**凭空塞 `owner_hint`（否则会覆盖后端的「谁领谁的」规则）。"""
    seen: dict = {"requests": []}
    with contextlib.redirect_stdout(io.StringIO()):
        cli_module.main(["task", "add", "T1", "--by", "agent:t"], transport=_transport(seen))
    assert "owner_hint" not in seen["body"]


def test_owner_alias_is_not_a_silent_typo_trap():
    """反向：**真拼错**的旗标仍必须报错（别名不能宽到把拼错也吞掉）。"""
    seen: dict = {"requests": []}
    with pytest.raises(SystemExit):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            cli_module.main(["task", "add", "T1", "--owner-hintt", "agent:who"],
                            transport=_transport(seen))


# ---------------------------------------------------------------------------
# 概念区分：task vs work 的 help 必须继续写明（防回退）
# ---------------------------------------------------------------------------

def test_task_claim_help_warns_not_work_claim():
    """`task claim` 的 help 必须写明它 ≠ `work claim`（真实困惑过的点）。"""
    buf = io.StringIO()
    with pytest.raises(SystemExit):
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            cli_module.main(["task", "claim", "--help"])
    out = buf.getvalue()
    assert "work claim" in out
    assert "work_items" in out  # 点明是另一套对象


def test_work_claim_help_warns_not_task_claim():
    """`work claim` 的 help 反向也要写明（两边都指路，只堵一边仍会走弯路）。"""
    buf = io.StringIO()
    with pytest.raises(SystemExit):
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            cli_module.main(["work", "claim", "--help"])
    out = buf.getvalue()
    assert "task claim" in out
    assert "work_items" in out
