"""`task add --source` 的身份通道契约（2026-10-20 · M2 配套）。

背景：`TaskCreate.source` 同时承载两件事 ——
  ① **身份通道**（`agent:<name>`，`activity.actor` 取它）
  ② **来源类型 / provenance**（`note:<id>` / `insight:<id>` / `issue:ISS-…`）
同一个字段被两种语义共用 ⇒ CLI 若允许 `--by` 与 `--source` 同给，必然有一方被静默吞掉。
`_resolve_creation_source` 的兜底是 `actor=human`（见 tasks_ext.py:229-231 的如实说明），
而「缺身份不许冒充 human」是既有铁律 ⇒ 本组用例守的就是**不许静默降级**。

判据全部落在**实际发出的请求体**（MockTransport 接住），不落 CLI 文案。
"""
from __future__ import annotations

import contextlib
import io

import httpx as _httpx
import pytest

from app import cli as cli_module

_OK_BODY = {
    "id": "00000000-0000-4000-8000-000000000000",
    "title": "probe",
    "status": "inbox",
    "priority": 3,
    "project_id": None,
    "source": "manual",
}


def _run(argv, *, handler=None, expect_code=0):
    """跑一次 CLI，返回 (exit_code, stderr/stdout, 捕获到的请求)。"""
    seen: dict = {}

    def _default(request: _httpx.Request) -> _httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = request.content.decode("utf-8") if request.content else ""
        return _httpx.Response(201, json=_OK_BODY)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = cli_module.main(argv, transport=_httpx.MockTransport(handler or _default))
    assert code == expect_code, f"exit={code} 期望 {expect_code}；输出：{buf.getvalue()[:600]}"
    return code, buf.getvalue(), seen


def test_source_flag_carries_provenance_into_the_request_body():
    """`--source issue:ISS-…` 必须原样进 body.source（provenance 不被降级、不被改写）。"""
    _, _, seen = _run([
        "task", "add", "probe", "--source", "issue:ISS-20261020-qoder-global-eof",
    ])
    assert seen["path"] == "/api/tasks", seen
    assert '"source":"issue:ISS-20261020-qoder-global-eof"' in seen["body"].replace(" ", ""), seen["body"]


def test_source_and_by_are_mutually_exclusive_and_do_not_post():
    """`--by` 与 `--source` 同给 ⇒ exit 2 且**零 POST**（宁可不做，不静默降级成 human）。

    说明：`CliError` 在 `main()` 内可能以异常形式冒出（由入口脚本翻译成 exit 2），
    也可能被 `main()` 直接转成退出码 —— 两种承载都合法，判据是**码=2 且零请求**。
    """
    seen: dict = {}

    def _handler(request: _httpx.Request) -> _httpx.Response:  # 不该被调用
        seen["path"] = request.url.path
        return _httpx.Response(201, json=_OK_BODY)

    buf = io.StringIO()
    code = None
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = cli_module.main(
                ["task", "add", "probe", "--by", "agent:lead",
                 "--source", "issue:ISS-20261020-x"],
                transport=_httpx.MockTransport(_handler),
            )
    except cli_module.CliError as exc:
        code = exc.code
    assert code == 2, f"期望 exit 2，实际 {code}；输出：{buf.getvalue()[:400]}"
    assert not seen, f"互斥时不应发出任何请求，实际：{seen}"


def test_by_alone_still_uses_source_as_identity_channel():
    """回归：只给 `--by` 时行为与改动前逐字一致（source=<by>，身份不丢）。"""
    _, _, seen = _run(["task", "add", "probe", "--by", "agent:lead"])
    assert '"source":"agent:lead"' in seen["body"].replace(" ", ""), seen["body"]


@pytest.mark.parametrize("bad", ["issue:garbage", "issue:", "issue:ISS-2026-abc"])
def test_invalid_issue_source_is_rejected_server_side(bad):
    """非法 issue: 形态由**服务端**拒（422），CLI 不自己造第二套校验口径。

    这里只断言 CLI 把值**原样透传**（不在客户端静默改写 / 静默丢弃）；
    422 的形态判据在 `test_m1_issue_source_form_is_validated` 里由 API 层守。
    """
    _, _, seen = _run(["task", "add", "probe", "--source", bad])
    assert f'"source":"{bad}"' in seen["body"].replace(" ", ""), seen["body"]
