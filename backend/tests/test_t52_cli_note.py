"""T-52 CLI：`tridea note ls` / `tridea note judge`（纸条归属的 agent 主入口）。

背景：后端已实现纸条归属（notes 5 新列 + POST /api/notes/judge 批量写 +
GET /api/notes 的 unjudged/project 过滤），但 CLI 此前连纸条列表都没有 ——
agent 拿不到「哪些纸条还没归属」，判定链路等于断头。本卡补上两个子命令。

测试策略（与 test_p2_activity_cli.py / test_cli_project_alias.py 同源）：
- httpx.MockTransport 假服务端，主进程直测 CLI（无状态薄客户端，不碰 engine）；
- 断言「发出去的请求」而非「函数被调用」：URL 参数、请求体、退出码、stdout
  形态 —— agent 契约就是这些字节。
- 退出码语义沿用既有 _raise_for_status：2=用法错/422，3=401，4=409。

覆盖（规格 §2）：
1. note ls --unjudged 的 URL 参数（unjudged/active_only/project/size）+ 别名先解析项目；
2. note judge 单条 --id 的请求体（items/by/only_unassigned），退出码 0；
3. --by 缺失 / 非法 → code=2；--id 与 --project 都不给 → code=2；
4. 批量 --file（tmp_path）→ items 条数与「补齐缺项」语义；
5. 服务端 422/409/401 → 退出码沿用既有行为；
6. --priority 越界（P9 / 7）→ code=2。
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

ALPHA_ID = "11111111-1111-1111-1111-111111111111"

# GET /api/projects?size=200 返回形态（CLI 只取 id/name）
PROJECT_LIST = {
    "items": [{"id": ALPHA_ID, "name": "tridea", "slug": "tridea"}],
    "total": 1,
}


def _note(note_id: str, content: str = "x", *, project_id=None, priority=None) -> dict:
    return {
        "id": note_id,
        "content": content,
        "author": "anonymous",
        "tags": [],
        "is_active": True,
        "consumed_at": None,
        "consumed_reason": None,
        "project_id": project_id,
        "priority": priority,
        "judge_confidence": None,
        "judged_by": None,
        "judged_at": None,
        "created_at": "2026-09-21T00:00:00",
        "updated_at": "2026-09-21T00:00:00",
    }


def _mock_backend(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _no_request_handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
    raise AssertionError(f"no request should be sent, got {request.method} {request.url}")


def _run_cli(argv, transport):
    """与 test_p2_activity_cli 同款：CliError 继承 SystemExit，捕获后取其 code。"""
    buf_out, buf_err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        try:
            cli_module.main(argv, transport=transport)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, buf_out.getvalue(), buf_err.getvalue()


def _recording(seen: dict, *, notes: dict | None = None, judge: dict | None = None,
               projects: dict | None = None):
    """记录请求序列 / URL 参数 / 请求体，按路径返回假响应。"""
    def handler(request: httpx.Request) -> httpx.Response:
        seen.setdefault("requests", []).append(f"{request.method} {request.url.path}")
        seen.setdefault("params", {})[request.url.path] = dict(request.url.params)
        if request.content:
            seen["body"] = json.loads(request.content)
        if request.url.path == "/api/projects":
            return httpx.Response(200, json=projects if projects is not None else PROJECT_LIST)
        if request.url.path == "/api/notes" and request.method == "GET":
            return httpx.Response(200, json=notes if notes is not None else {"items": [], "total": 0})
        if request.url.path == "/api/notes/judge" and request.method == "POST":
            return httpx.Response(200, json=judge if judge is not None else {
                "updated": [], "skipped": [], "total": 0,
            })
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# note ls
# ---------------------------------------------------------------------------

def test_note_ls_unjudged_params_and_project_alias(monkeypatch):
    """规格 §2.1：--unjudged 必须变成 unjudged=true；别名先经 /api/projects 解析成 uuid。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    notes = {"items": [_note("aaaaaaaa-0000-0000-0000-000000000001", "hello", priority=1)],
             "total": 1}

    code, out, err = _run_cli(["note", "ls", "--unjudged", "--project", "tridea"],
                              _recording(seen, notes=notes))
    assert code == 0, err
    # 别名解析在前，列表请求在后（uuid 直传则只有一次请求）
    assert seen["requests"] == ["GET /api/projects", "GET /api/notes"]
    assert seen["params"]["/api/projects"]["q"] == "tridea"
    params = seen["params"]["/api/notes"]
    assert params["unjudged"] == "true"
    assert params["active_only"] == "true"
    assert params["project"] == ALPHA_ID          # 落的是 uuid，不是别名
    assert params["size"] == "200"                # 默认 200
    assert out.startswith("total=1")


def test_note_ls_human_lines(monkeypatch):
    """人读输出：`[id前8] P{priority 或 -} {项目名或 未归属} {content 前40字}`。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    long_content = "第一行" + "很长" * 25 + "\n第二行应当被压平"
    flat = " ".join(long_content.split())
    assert len(flat) > 40          # 截断确实被触发（否则断言退化成空转）
    notes = {
        "items": [
            _note("aaaaaaaa-1111", long_content, project_id=ALPHA_ID, priority=1),
            _note("bbbbbbbb-2222", "no project yet", project_id=None, priority=None),
        ],
        "total": 2,
    }

    code, out, err = _run_cli(["note", "ls"], _recording(seen, notes=notes))
    assert code == 0, err
    lines = out.strip().splitlines()
    assert len(lines) == 3                 # 一行一条：多行 content 不打散输出
    assert lines[0] == "total=2"
    assert lines[1] == f"[aaaaaaaa] P1 tridea {flat[:40]}"
    assert lines[2] == "[bbbbbbbb] P- 未归属 no project yet"
    assert "第二行" not in out              # 截断生效（第 41 字起不进人读输出）
    # 未归属列表不需要项目名映射之外的东西；这里恰有一条已归属 → 多打一次 /api/projects
    assert seen["requests"] == ["GET /api/notes", "GET /api/projects"]


def test_note_ls_unjudged_no_extra_project_roundtrip(monkeypatch):
    """全未归属时不打 /api/projects（不给 agent 的常规轮次加固定往返）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    notes = {"items": [_note("cccccccc", "x")], "total": 1}

    code, _, err = _run_cli(["note", "ls", "--unjudged"], _recording(seen, notes=notes))
    assert code == 0, err
    assert seen["requests"] == ["GET /api/notes"]


def test_note_ls_json_passthrough(monkeypatch):
    """--json 原样打印响应（含 T-52 五个新字段）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    row = _note("dddddddd", "x", project_id=ALPHA_ID, priority=0)
    row.update({"judge_confidence": 0.83, "judged_by": "agent:t",
                "judged_at": "2026-09-21T01:00:00"})

    code, out, err = _run_cli(["note", "ls", "--json"], _recording(seen, notes={"items": [row], "total": 1}))
    assert code == 0, err
    data = json.loads(out)
    assert data["total"] == 1
    assert data["items"][0]["project_id"] == ALPHA_ID
    assert data["items"][0]["judge_confidence"] == 0.83
    assert data["items"][0]["judged_by"] == "agent:t"


# ---------------------------------------------------------------------------
# note judge：单条
# ---------------------------------------------------------------------------

def test_note_judge_single_body(monkeypatch):
    """规格 §2.2：--id 单条 → items/by 正确，退出码 0。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    judge = {"updated": ["note-1"], "skipped": [], "total": 1}

    code, out, err = _run_cli(
        ["note", "judge", "--id", "note-1", "--by", "agent:t",
         "--project", "tridea", "--priority", "P1", "--confidence", "0.8"],
        _recording(seen, judge=judge),
    )
    assert code == 0, err
    assert seen["requests"] == ["GET /api/projects", "POST /api/notes/judge"]
    assert seen["body"] == {
        "items": [{"note_id": "note-1", "project_id": ALPHA_ID,
                   "priority": 1, "confidence": 0.8}],
        "by": "agent:t",
        "only_unassigned": True,
    }
    assert out.strip() == "updated=1 skipped=0"


def test_note_judge_priority_numeric_form_and_human_by(monkeypatch):
    """--priority 接受 0..3；--by human 原样落库。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, _, err = _run_cli(
        ["note", "judge", "--id", "n", "--by", "human", "--priority", "2"],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["body"]["items"] == [{"note_id": "n", "priority": 2}]
    assert seen["body"]["by"] == "human"


def test_note_judge_skipped_lines(monkeypatch):
    """人读输出逐条打印 skipped（agent 要靠它知道哪条没写进去）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    judge = {"updated": ["n1"],
             "skipped": [{"note_id": "n2-xxxx", "reason": "already_assigned"},
                         {"note_id": "n3-yyyy", "reason": "low_confidence"}],
             "total": 3}

    code, out, err = _run_cli(
        ["note", "judge", "--id", "n1", "--by", "agent:t", "--project", "tridea"],
        _recording(seen, judge=judge),
    )
    assert code == 0, err
    lines = out.strip().splitlines()
    assert lines[0] == "updated=1 skipped=2"
    assert lines[1] == "[n2-xxxx] already_assigned"
    assert lines[2] == "[n3-yyyy] low_confidence"


def test_note_judge_json_output(monkeypatch):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    judge = {"updated": [], "skipped": [{"note_id": "n", "reason": "not_found"}], "total": 1}
    code, out, err = _run_cli(
        ["note", "judge", "--id", "n", "--by", "agent:t", "--project", "tridea", "--json"],
        _recording(seen, judge=judge),
    )
    assert code == 0, err
    assert json.loads(out)["skipped"][0]["reason"] == "not_found"


# ---------------------------------------------------------------------------
# note judge：本地校验（失败必须先于请求）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    ["note", "judge", "--id", "n"],                          # --by 缺失
    ["note", "judge", "--id", "n", "--by", ""],              # --by 空
    ["note", "judge", "--id", "n", "--by", "robot"],         # 非白名单
    ["note", "judge", "--id", "n", "--by", "agent:"],        # 缺 name
])
def test_note_judge_by_required_and_whitelisted(argv, monkeypatch):
    """规格 §2.3：--by 缺失/非法 → code=2，且不发请求。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(argv, _mock_backend(_no_request_handler))
    assert code == 2
    assert "--by" in err


def test_note_judge_requires_id_or_project(monkeypatch):
    """--id / --project 都不给 → code=2（否则 items 无从构造）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(["note", "judge", "--by", "agent:t"],
                            _mock_backend(_no_request_handler))
    assert code == 2
    assert "--id" in err or "--project" in err


def test_note_judge_file_alone_still_requires_id_or_project(monkeypatch, tmp_path):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    f = tmp_path / "batch.json"
    f.write_text(json.dumps({"items": [{"note_id": "n1"}]}), encoding="utf-8")
    code, _, _ = _run_cli(["note", "judge", "--file", str(f), "--by", "agent:t"],
                          _mock_backend(_no_request_handler))
    assert code == 2


@pytest.mark.parametrize("priority", ["P9", "7", "-1", "abc"])
def test_note_judge_priority_out_of_range(priority, monkeypatch):
    """规格 §2.6：--priority 越界 → code=2，不发请求。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["note", "judge", "--id", "n", "--by", "agent:t", "--priority", priority],
        _mock_backend(_no_request_handler),
    )
    assert code == 2
    assert "priority" in err


@pytest.mark.parametrize("confidence", ["high", "1.5", "-0.1"])
def test_note_judge_confidence_bounds(confidence, monkeypatch):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["note", "judge", "--id", "n", "--by", "agent:t", "--confidence", confidence],
        _mock_backend(_no_request_handler),
    )
    assert code == 2
    assert "--confidence" in err


def test_note_judge_force_reassign_human_only(monkeypatch):
    """--force-reassign（only_unassigned=false）是改写既有归属 —— agent 不许。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["note", "judge", "--id", "n", "--by", "agent:t", "--project", "tridea", "--force-reassign"],
        _mock_backend(_no_request_handler),
    )
    assert code == 2
    assert "--force-reassign" in err

    seen: dict = {}
    code, _, err = _run_cli(
        ["note", "judge", "--id", "n", "--by", "human", "--force-reassign"],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["body"]["only_unassigned"] is False
    assert seen["body"]["by"] == "human"


# ---------------------------------------------------------------------------
# note judge：批量 --file
# ---------------------------------------------------------------------------

def test_note_judge_file_batch(monkeypatch, tmp_path):
    """规格 §2.4：--file（{"items":[...]}）→ items 条数正确；CLI 级参数只补缺项。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    f = tmp_path / "batch.json"
    f.write_text(json.dumps({"items": [
        {"note_id": "n1", "project_id": ALPHA_ID, "confidence": 0.9},
        {"note_id": "n2", "priority": 0},
        {"note_id": "n3"},
    ]}, ensure_ascii=False), encoding="utf-8")

    seen: dict = {}
    code, out, err = _run_cli(
        ["note", "judge", "--file", str(f), "--by", "agent:t",
         "--project", "tridea", "--priority", "P2", "--confidence", "0.5"],
        _recording(seen, judge={"updated": ["n1", "n2", "n3"], "skipped": [], "total": 3}),
    )
    assert code == 0, err
    items = seen["body"]["items"]
    assert len(items) == 3
    # 显式值不被 CLI 参数覆盖
    assert items[0]["confidence"] == 0.9
    assert items[0]["priority"] == 2
    assert items[1]["priority"] == 0
    # 缺项由 CLI 参数补齐
    assert items[1]["project_id"] == ALPHA_ID
    assert items[2] == {"note_id": "n3", "project_id": ALPHA_ID,
                        "priority": 2, "confidence": 0.5}
    assert seen["body"]["by"] == "agent:t"
    assert seen["body"]["only_unassigned"] is True
    assert out.strip() == "updated=3 skipped=0"


def test_note_judge_file_bare_array(monkeypatch, tmp_path):
    """--file 也接受裸数组。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    f = tmp_path / "bare.json"
    f.write_text(json.dumps([{"note_id": "a"}, {"note_id": "b"}]), encoding="utf-8")

    seen: dict = {}
    code, _, err = _run_cli(
        ["note", "judge", "--file", str(f), "--by", "agent:t", "--project", "tridea"],
        _recording(seen),
    )
    assert code == 0, err
    assert [i["note_id"] for i in seen["body"]["items"]] == ["a", "b"]


def test_note_judge_file_missing_or_bad(monkeypatch, tmp_path):
    """文件缺失 / JSON 坏 / 条目缺 note_id → code=2，不发请求。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["note", "judge", "--file", str(tmp_path / "nope.json"), "--by", "agent:t",
         "--project", "tridea"],
        _mock_backend(_no_request_handler),
    )
    assert code == 2
    assert "nope.json" in err

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    code, _, _ = _run_cli(
        ["note", "judge", "--file", str(bad), "--by", "agent:t", "--project", "tridea"],
        _mock_backend(_no_request_handler),
    )
    assert code == 2

    nokey = tmp_path / "nokey.json"
    nokey.write_text(json.dumps({"items": [{"project_id": ALPHA_ID}]}), encoding="utf-8")
    code, _, err = _run_cli(
        ["note", "judge", "--file", str(nokey), "--by", "agent:t", "--project", "tridea"],
        _mock_backend(_no_request_handler),
    )
    assert code == 2
    assert "note_id" in err


# ---------------------------------------------------------------------------
# note judge：服务端错误 → 退出码沿用 _raise_for_status
# ---------------------------------------------------------------------------

def _status_handler(status: int, detail: str):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"detail": detail})
    return httpx.MockTransport(handler)


def test_note_judge_422_exit2(monkeypatch):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["note", "judge", "--id", "n", "--by", "agent:t"],
        _status_handler(422, "items must not be empty"),
    )
    assert code == 2
    assert "invalid arguments (422)" in err
    assert "items must not be empty" in err


def test_note_judge_409_exit4(monkeypatch):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["note", "judge", "--id", "n", "--by", "agent:t"],
        _status_handler(409, "note attribution already settled"),
    )
    assert code == 4
    assert "conflict (409)" in err


def test_note_judge_401_exit3(monkeypatch):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["note", "judge", "--id", "n", "--by", "agent:t"],
        _status_handler(401, "Missing or invalid X-Tridea-Token"),
    )
    assert code == 3
    assert "unauthorized" in err


def test_note_ls_422_exit2(monkeypatch):
    """只读入口同样 fail-loud（非法 size 由后端 422 拦）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(["note", "ls", "--size", "-1"], _status_handler(422, "size invalid"))
    assert code == 2
    assert "invalid arguments (422)" in err
