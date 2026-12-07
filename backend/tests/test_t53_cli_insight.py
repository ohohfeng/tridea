"""T-53 CLI：`tridea insight revise` / `tridea insight revisions`（建议原地迭代）。

背景：建议（insights）此前只能「新建议 / 采纳 / 忽略」三态，改正一条已写出的建议只能
重新写一张卡，修订理由与版本无从追溯。T-53 给建议加了原地迭代（版本递增 + 历史可查 +
每次修订带理由 + 落谱系 revise 节点），本卡补上 agent 侧的两个入口。

测试策略（与 test_t52_cli_note.py / test_p2_activity_cli.py 同源）：
- httpx.MockTransport 假服务端，主进程直测 CLI（无状态薄客户端，不碰 engine、不碰真实库）；
- 断言「发出去的请求」而非「函数被调用」：URL、请求体、退出码、stdout 形态 ——
  agent 契约就是这些字节；
- 退出码语义沿用既有 _raise_for_status：2=用法错/422，3=401，4=409，1=其余（含 404）。

覆盖（规格 §3 / §2）：
1. revise 正常路径：请求体（note/by + 各可选字段）、退出码 0、人读输出含版本号与变更标记；
2. `--note` 缺失 / 空白 → 本地 code=2，**不发请求**；
3. `--by` 缺失 / 非白名单 → 本地 code=2，不发请求；
4. `--by agent:*` 传 `--resurface` → 本地 code=2（agent 不得重置别人的建议）；
5. 服务端 404/409/422 → 退出码 1/4/2；
6. revise 同内容重复提交（changed=false）在人读输出里可见；
7. `revisions` 倒序输出（版本号 + 时间 + 理由 + 该版正文片段）；
8. `revisions --json` 透传原始响应（裸数组与 {items} 两种外层形状都接）。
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

INSIGHT_ID = "22222222-2222-2222-2222-222222222222"

# POST /api/insights/{id}/revise 成功响应（InsightReviseResult + changed，见规格 §2）。
# ⚠️ 真机冒烟（2026-09-21，临时库 + 8027）确认：insight 是**包一层**的 —— `{changed, insight}`，
# 不是「flat InsightResponse + changed」。CLI 两种形状都接，这里以真机形状为准。
REVISE_CARD = {
    "id": INSIGHT_ID,
    "kind": "optimize",
    "target_project_id": None,
    "related_project_ids": [],
    "title": "把 缓存 换成 sub2api",
    "rationale": "旧方案已停更",
    "evidence": ["task:aaaa"],
    "risk": "切流期间可能中断",
    "risk_level": "medium",
    "state": "new",
    "writer": "agent:hermes-advisor",
    "model": "deepseek-v3",
    "confidence": 0.9,
    "decision_note": None,
    "decided_by": None,
    "decided_at": None,
    "revision": 3,
    "revised_by": "agent:hermes-advisor",
    "revised_at": "2026-09-21T12:00:00",
    "computed_at": "2026-09-21T11:59:00",
    "created_at": "2026-09-21T11:00:00",
}

REVISE_OK = {"changed": True, "insight": REVISE_CARD}

# GET /api/insights/{id}/revisions：**倒序**（最新在前，见规格 §2）
REVISIONS = [
    {
        "revision": 3, "note": "补上回滚步骤", "created_at": "2026-09-21T12:00:00",
        "title": "把 缓存 换成 sub2api", "rationale": "旧方案已停更",
        "risk": "切流期间可能中断", "evidence": ["task:aaaa"],
        "confidence": 0.9, "model": "deepseek-v3", "writer": "agent:hermes-advisor",
    },
    {
        "revision": 2, "note": "证据补成两条", "created_at": "2026-09-20T09:30:00",
        "title": "把缓存换成 sub2api", "rationale": "旧方案停更",
        "risk": "", "evidence": ["task:aaaa", "note:bbbb"],
        "confidence": 0.8, "model": "deepseek-v3", "writer": "agent:hermes-advisor",
    },
    {
        "revision": 1, "note": "初稿", "created_at": "2026-09-19T08:00:00",
        "title": "缓存方案待评估", "rationale": "", "risk": "",
        "evidence": [], "confidence": 0.6, "model": "deepseek-v3", "writer": "human",
    },
]


def _mock_backend(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _no_request_handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
    raise AssertionError(f"no request should be sent, got {request.method} {request.url}")


def _run_cli(argv, transport):
    """与 test_t52_cli_note 同款：CliError 继承 SystemExit，捕获后取其 code。"""
    buf_out, buf_err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        try:
            cli_module.main(argv, transport=transport)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, buf_out.getvalue(), buf_err.getvalue()


def _recording(seen: dict, *, revise: dict | None = None, revisions=None):
    """记录请求序列 / 请求体，按路径返回假响应。"""
    def handler(request: httpx.Request) -> httpx.Response:
        seen.setdefault("requests", []).append(f"{request.method} {request.url.path}")
        if request.content:
            seen["body"] = json.loads(request.content)
        path = request.url.path
        if path == f"/api/insights/{INSIGHT_ID}/revise" and request.method == "POST":
            return httpx.Response(200, json=revise if revise is not None else REVISE_OK)
        if path == f"/api/insights/{INSIGHT_ID}/revisions" and request.method == "GET":
            return httpx.Response(200, json=revisions if revisions is not None else {"items": REVISIONS})
        raise AssertionError(f"unexpected {request.method} {path}")

    return httpx.MockTransport(handler)


def _status_handler(status: int, detail: str):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"detail": detail})

    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# insight revise：正常路径
# ---------------------------------------------------------------------------

def test_revise_sends_note_by_and_optional_fields(monkeypatch):
    """规格 §3：命令行为 `insight revise <id> --note ... --by ...`；可选字段只在给了才进 body。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}

    code, out, err = _run_cli(
        ["insight", "revise", INSIGHT_ID,
         "--note", "  补上回滚步骤  ",          # 前后空白应被 trim（空白的 note 后端 422）
         "--title", "把 缓存 换成 sub2api",
         "--rationale", "旧方案已停更",
         "--risk", "切流期间可能中断",
         "--confidence", "0.9",
         "--evidence", "task:aaaa,note:bbbb",
         "--model", "deepseek-v3",
         "--by", "agent:hermes-advisor"],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["requests"] == [f"POST /api/insights/{INSIGHT_ID}/revise"]
    assert seen["body"] == {
        "note": "补上回滚步骤",
        "by": "agent:hermes-advisor",
        "title": "把 缓存 换成 sub2api",
        "rationale": "旧方案已停更",
        "risk": "切流期间可能中断",
        "model": "deepseek-v3",
        "confidence": 0.9,
        "evidence": ["task:aaaa", "note:bbbb"],
    }
    assert out.strip() == (
        f"revised insight [{INSIGHT_ID[:8]}] rev 3 (changed) 把 缓存 换成 sub2api"
    )


def test_revise_minimal_body_only_note_and_by(monkeypatch):
    """只给 --note/--by：不得凭空塞入可选字段（后端按「未传=保留原值」语义）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}

    code, _, err = _run_cli(
        ["insight", "revise", INSIGHT_ID, "--note", "只改理由", "--by", "human"],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["body"] == {"note": "只改理由", "by": "human"}


def test_revise_resurface_human_round_trips_true(monkeypatch):
    """--resurface 仅 human 可用；给了才进 body。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}

    code, _, err = _run_cli(
        ["insight", "revise", INSIGHT_ID, "--note", "内容已过时，重新排队", "--by", "human", "--resurface"],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["body"]["resurface"] is True
    assert seen["body"]["by"] == "human"


def test_revise_evidence_json_array_form(monkeypatch):
    """--evidence 与 insight add 同源：JSON 数组与逗号分隔两种写法都吃。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}

    code, _, err = _run_cli(
        ["insight", "revise", INSIGHT_ID, "--note", "n", "--by", "human",
         "--evidence", '["task:a", "note:b"]'],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["body"]["evidence"] == ["task:a", "note:b"]


def test_revise_json_passthrough(monkeypatch):
    """--json 原样打印响应（含 changed / insight.revision / revised_by / revised_at）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}

    code, out, err = _run_cli(
        ["insight", "revise", INSIGHT_ID, "--note", "n", "--by", "human", "--json"],
        _recording(seen),
    )
    assert code == 0, err
    data = json.loads(out)
    assert data["changed"] is True
    assert data["insight"]["revision"] == 3
    assert data["insight"]["revised_by"] == "agent:hermes-advisor"
    assert data["insight"]["revised_at"] == "2026-09-21T12:00:00"


def test_revise_accepts_flat_response_shape(monkeypatch):
    """契约只写「响应含 changed」，没规定是否包一层：flat InsightResponse + changed 同样要能读。

    真机冒烟实测过教训 —— 只认一层时成功会变成 KeyError 崩溃（写已落库却报失败）。
    """
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    flat = dict(REVISE_CARD, changed=True)

    code, out, err = _run_cli(
        ["insight", "revise", INSIGHT_ID, "--note", "n", "--by", "human"],
        _recording(seen, revise=flat),
    )
    assert code == 0, err
    assert out.strip() == (
        f"revised insight [{INSIGHT_ID[:8]}] rev 3 (changed) 把 缓存 换成 sub2api"
    )


def test_revise_changed_false_is_visible(monkeypatch):
    """规格 §2：同内容重复提交 = changed=false（不增版本）。人读输出必须能看出来，
    否则 agent 会以为改成功了。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    same = {"changed": False, "insight": REVISE_CARD}

    code, out, err = _run_cli(
        ["insight", "revise", INSIGHT_ID, "--note", "同上", "--by", "human"],
        _recording(seen, revise=same),
    )
    assert code == 0, err
    assert out.strip().endswith("(unchanged) 把 缓存 换成 sub2api")
    assert "(unchanged)" in out and "(changed)" not in out


# ---------------------------------------------------------------------------
# insight revise：本地校验（失败必须先于请求）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("note", [None, "", "   "])
def test_revise_note_required_locally(note, monkeypatch):
    """规格 §3：--note 必填（缺失/空白 → 本地 code=2，不发请求）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    argv = ["insight", "revise", INSIGHT_ID, "--by", "human"]
    if note is not None:
        argv += ["--note", note]

    code, _, err = _run_cli(argv, _mock_backend(_no_request_handler))
    assert code == 2
    assert "--note" in err


@pytest.mark.parametrize("by", [None, "", "robot", "agent:", "Agent:x"])
def test_revise_by_required_and_whitelisted(by, monkeypatch):
    """规格 §3：--by 必填且白名单（human | agent:<name>）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    argv = ["insight", "revise", INSIGHT_ID, "--note", "n"]
    if by is not None:
        argv += ["--by", by]

    code, _, err = _run_cli(argv, _mock_backend(_no_request_handler))
    assert code == 2
    assert "--by" in err


def test_revise_agent_cannot_resurface(monkeypatch):
    """agent 不得把别人的建议重置回待决策队列（服务端 422，CLI 提前拒且不往返）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["insight", "revise", INSIGHT_ID, "--note", "n", "--by", "agent:t", "--resurface"],
        _mock_backend(_no_request_handler),
    )
    assert code == 2
    assert "--resurface" in err


@pytest.mark.parametrize("confidence", ["high", "1.5", "-0.1"])
def test_revise_confidence_bounds(confidence, monkeypatch):
    """--confidence 与 note judge 同一条本地边界（0-1），越界 code=2 不发请求。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["insight", "revise", INSIGHT_ID, "--note", "n", "--by", "human",
         "--confidence", confidence],
        _mock_backend(_no_request_handler),
    )
    assert code == 2
    assert "--confidence" in err


# ---------------------------------------------------------------------------
# insight revise：服务端错误 → 退出码沿用 _raise_for_status
# ---------------------------------------------------------------------------

def test_revise_404_exit1(monkeypatch):
    """未知 id → 404（CLI 退出码 1，消息带 HTTP 状态）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["insight", "revise", "00000000-0000-0000-0000-000000000000", "--note", "n", "--by", "human"],
        _status_handler(404, "insight not found"),
    )
    assert code == 1
    assert "HTTP 404" in err and "insight not found" in err


def test_revise_409_exit4(monkeypatch):
    """终态（adopted/dismissed）→ 409。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["insight", "revise", INSIGHT_ID, "--note", "n", "--by", "human"],
        _status_handler(409, "insight is in terminal state"),
    )
    assert code == 4
    assert "conflict (409)" in err


def test_revise_422_exit2(monkeypatch):
    """服务端 422（无 note / actor 非法 / agent 传 resurface）→ 退出码 2。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["insight", "revise", INSIGHT_ID, "--note", "n", "--by", "human"],
        _status_handler(422, "note is required"),
    )
    assert code == 2
    assert "invalid arguments (422)" in err and "note is required" in err


# ---------------------------------------------------------------------------
# insight revisions：历史（倒序）
# ---------------------------------------------------------------------------

def test_revisions_human_desc_order(monkeypatch):
    """规格 §3：人读输出至少含版本号 + 时间 + 修订理由；顺序 = 端点给的倒序（最新在前）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}

    code, out, err = _run_cli(
        ["insight", "revisions", INSIGHT_ID], _recording(seen),
    )
    assert code == 0, err
    assert seen["requests"] == [f"GET /api/insights/{INSIGHT_ID}/revisions"]
    lines = out.strip().splitlines()
    assert lines[0] == "total=3"
    assert lines[1] == "rev 3 2026-09-21T12:00:00 [agent:hermes-advisor] 把 缓存 换成 sub2api"
    assert lines[2] == "    修订理由：补上回滚步骤"
    assert lines[3] == "    理由：旧方案已停更"
    assert lines[4] == "    风险：切流期间可能中断"
    assert lines[5] == "rev 2 2026-09-20T09:30:00 [agent:hermes-advisor] 把缓存换成 sub2api"
    assert lines[6] == "    修订理由：证据补成两条"
    assert lines[7] == "    理由：旧方案停更"
    assert lines[8] == "rev 1 2026-09-19T08:00:00 [human] 缓存方案待评估"
    assert lines[9] == "    修订理由：初稿"
    # 空字段不占行（rev 2 无 risk、rev 1 无 rationale/risk 时照样一个是「一版一块」，不打散）
    assert len(lines) == 10
    versions = [int(l.split()[1]) for l in lines if l.startswith("rev ")]
    assert versions == [3, 2, 1]


def test_revisions_json_passthrough_items_wrapper(monkeypatch):
    """--json 原样透传（agent 要的是稳定解析，不是 CLI 重排）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}

    code, out, err = _run_cli(
        ["insight", "revisions", INSIGHT_ID, "--json"], _recording(seen),
    )
    assert code == 0, err
    data = json.loads(out)
    assert [r["revision"] for r in data["items"]] == [3, 2, 1]
    assert data["items"][0]["note"] == "补上回滚步骤"


def test_revisions_accepts_bare_array(monkeypatch):
    """外层形状两种都接：契约只写「返回倒序列表」，裸数组同样能人读渲染。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}

    code, out, err = _run_cli(
        ["insight", "revisions", INSIGHT_ID],
        _recording(seen, revisions=list(REVISIONS)),
    )
    assert code == 0, err
    assert out.strip().splitlines()[0] == "total=3"
    assert "rev 3 " in out


def test_revisions_404_exit1(monkeypatch):
    """未知 id → 404。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["insight", "revisions", "00000000-0000-0000-0000-000000000000"],
        _status_handler(404, "insight not found"),
    )
    assert code == 1
    assert "HTTP 404" in err
