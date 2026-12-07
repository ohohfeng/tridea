"""`tridea note status` 的 id 解析契约（2026-10-22）。

**背景**：`note status` 此前只认 36 位 UUID —— `note status cc554856 fixed` 直接 404，
而同一天 `task update/done` 早就能收 8 位前缀。于是「改个 issue 状态」要先 curl 取全 id。

**本组守的三件事**（判据全部落在**实际发出的请求**上，不看 CLI 文案）：
1. 完整 UUID ⇒ **不查、直通**（一次 PATCH，零 GET）
2. 8 位前缀唯一命中 ⇒ 先 GET 解析，再用**完整 id** 发 PATCH（不是拿前缀去发）
3. 0 命中 / 多命中 ⇒ **exit 2 且一条 PATCH 都不发**（禁止"猜一条"）
4. 空前缀 ⇒ 必须当"没找到"，**绝不能变成全表匹配**（否决测试）

第 4 条是防"改宽了也照样绿"：`_escape_like` 之前，`_` 会被 LIKE 当通配符 ——
`cc_54856` 会匹配到 `cc554856`，看起来"找到了"，其实匹配错了行。
"""
from __future__ import annotations

import contextlib
import io

import httpx as _httpx

from app import cli as cli_module

FULL = "cc554856-163c-43b8-a334-15c6ea0fb849"
OTHER = "c2394ce3-1111-4222-8333-444455556666"


def _note(nid: str, content: str) -> dict:
    return {"id": nid, "content": content, "kind": "issue", "status": "open",
            "is_active": True, "project_id": None, "tags": []}


def _run(argv, *, items=None, expect_code=0):
    """跑一次 CLI。`items` 是 GET /api/notes 的返回列表（None ⇒ 不返回任何条）。"""
    calls: list[dict] = []

    def handler(request: _httpx.Request) -> _httpx.Response:
        calls.append({
            "method": request.method,
            "path": request.url.path,
            "params": dict(request.url.params),
            "body": request.content.decode("utf-8") if request.content else "",
        })
        if request.method == "GET" and request.url.path == "/api/notes":
            return _httpx.Response(200, json={"items": items or [], "total": len(items or [])})
        if request.method == "PATCH" and request.url.path.startswith("/api/notes/"):
            return _httpx.Response(200, json={**_note(FULL, "x"), "status": "fixed"})
        return _httpx.Response(404, json={"detail": "unexpected"})

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        # ⚠️ `CliError` 继承 `SystemExit`（app/cli.py:187）—— 它是 raise 出去的，
        # 不是 return 回来的。测试里必须接住 SystemExit 再读 `.code`，
        # 否则每条"应当 exit 2"的用例都会变成"未捕获异常"（假红/假绿都见过）。
        try:
            code = cli_module.main(
                ["note", "status", *argv], transport=_httpx.MockTransport(handler)
            )
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    assert code == expect_code, f"exit={code} 期望 {expect_code}；输出：{buf.getvalue()[:500]}"
    return code, buf.getvalue(), calls


def _patches(calls):
    return [c for c in calls if c["method"] == "PATCH"]


def test_full_uuid_goes_straight_through_without_any_lookup():
    """完整 UUID ⇒ 不查、直通（回归：原行为逐字不变）。"""
    code, _, calls = _run([FULL, "fixed", "--by", "agent:probe"])
    assert code == 0
    assert [c["method"] for c in calls] == ["PATCH"], f"完整 id 不该先 GET：{calls}"
    assert calls[0]["path"] == f"/api/notes/{FULL}"


def test_unique_prefix_resolves_then_patches_with_the_full_id():
    """唯一命中 ⇒ PATCH 必须打**完整 id**（拿前缀去发就是 404）。"""
    _, _, calls = _run(["cc554856", "fixed", "--by", "agent:probe"],
                       items=[_note(FULL, "probe")])
    gets = [c for c in calls if c["method"] == "GET"]
    assert len(gets) == 1, calls
    assert gets[0]["params"].get("id_prefix") == "cc554856"
    assert gets[0]["params"].get("active_only") == "false", "软删的也要能解析"
    p = _patches(calls)
    assert len(p) == 1 and p[0]["path"] == f"/api/notes/{FULL}"


def test_zero_hits_exits_2_and_sends_no_patch():
    """0 命中 ⇒ exit 2，**一条 PATCH 都不发**（不许裸 404、不许盲写）。"""
    code, out, calls = _run(["zzzzzzzz", "fixed"], items=[], expect_code=2)
    assert _patches(calls) == [], calls
    assert "没找到" in out


def test_multiple_hits_exits_2_with_candidates_and_sends_no_patch():
    """多命中 ⇒ exit 2 + 列候选，**禁止替调用方挑一条**。"""
    items = [_note(FULL, "第一条"), _note(OTHER, "第二条")]
    code, out, calls = _run(["c", "fixed"], items=items, expect_code=2)
    assert _patches(calls) == [], calls
    assert FULL[:8] in out and OTHER[:8] in out, out
    assert "命中 2 条" in out


def test_blank_prefix_must_not_match_everything():
    """否决测试：空前缀/纯空白必须当"没找到"，绝不能退化成全表匹配。

    若有人把过滤条件写成 `if id_prefix:`→`if True:`（或把空白 strip 掉后当通配），
    这条会立刻变红 —— 因为那时会去发 PATCH。
    """
    for raw in ("", "   "):
        code, out, calls = _run([raw, "fixed"], items=[], expect_code=2)
        assert _patches(calls) == [], f"空白前缀 {raw!r} 竟然发了 PATCH：{calls}"


def test_prefix_is_forwarded_verbatim_so_server_side_escaping_owns_wildcards():
    """`%` / `_` 必须原样送到服务端（转义由端点层的 `_escape_like` 负责）。

    这条守的是分工：CLI 不做转义、也不做"清洗"，否则两边各转一次就变成双重转义。
    服务端转义是否真的生效，由 `test_note_id_prefix_like_escape` 守。
    """
    _, _, calls = _run(["cc_54856", "fixed"], items=[], expect_code=2)
    gets = [c for c in calls if c["method"] == "GET"]
    assert gets and gets[0]["params"].get("id_prefix") == "cc_54856"


def test_note_id_prefix_like_escape():
    """服务端转义：`\\` / `%` / `_` 必须字面量化。

    实证（2026-10-22 生产库）：不转义时 `note status cc_54856 fixed` 会**命中 `cc554856`**
    —— `_` 被 LIKE 当单字符通配，看起来"找到了"，其实匹配错了行。转义后返回"没找到"。
    """
    from app.api.note import _escape_like

    assert _escape_like("cc_54856") == r"cc\_54856"
    assert _escape_like("50%") == r"50\%"
    assert _escape_like(r"a\b") == r"a\\b"
