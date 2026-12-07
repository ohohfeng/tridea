"""MAW task-2（builder-cli-docs）：`tridea task ready` 消费入口 + `--wait` 等待标记 + 建卡同源提示。

**后端契约**（MAW task-1 已交付，builder-api；本文件逐字遵守）：
- `GET /api/tasks?ready=1` → `{items, total}`；排序 P0 → 创建时间老在前 → id；
  只含 status∈{inbox,planned} ∧ 依赖全满足(done/dropped) ∧ waiting_on 为空。
- TaskResponse 带 `waiting_on`（所有任务端点）；建卡响应带 `similar_open`（其余恒 []）。
- 写入：body `waiting_on ∈ {"human","condition"} | null`（null=清空）；空串/空白 → 422。
- ready 与 status/status_in 同给 → 422（服务端拦；CLI 只发 ready=1，不拼这两个参数）。

**CLI 规格**（本卡要验的行为）：
- `task ready [-n N] [--json]`：人读输出 agent 与 human 都打（这是消费入口，必须触达 agent；
  仅 `--json` 不打）：每行 `<id8>  P<priority>  <age>  <title>`（age=created_at 相对天数，
  <1d 显示「今天」）；尾行固定提示 claim 指路；空集 `# ready 空：没有当前可执行的卡`。
- `task add --wait human|condition`（非法值本地 exit 2，不 POST，报合法值）；
  `task update --wait human|condition|none`（none ⇒ body **显式带** `"waiting_on": null` ——
  服务端 PATCH 是 exclude_unset 语义，省略键 = 不清空）。
- 建卡响应 `similar_open` 非空且非 --json ⇒ 逐条 `# 疑似同源：…勿重复立卡` 提示行。
- 建卡响应 `ledger_hints`（MAW task-8 卡 7522796d）非空且非 --json ⇒ 逐条
  `# 该项目已有挂账清单卡 <id8>「<title>」——同主题后续缺口请 task steps add <id8> 并入，勿新建散卡`。

**测试策略**：与 `tests/test_cli_json_output.py` 的 board 夹具同源 —— uvicorn 子进程 +
`TRIDEA_DB_PATH` 临时库 + 真实 CLI 子进程（`python -m app.cli`），整模块共用一个隔离板面
（一次启动），**零生产写**：`TRIDEA_BASE_URL` 指向本机临时端口，绝不碰 127.0.0.1:8010。
⚠️ 用例顺序敏感：`test_ready_empty_board_prints_empty_hint` 必须**第一个**跑
（board 刚起、一张卡都没有，之后任何用例都会往板上放卡）。
"""

import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from _subproc_harness import assert_cli_ok  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def board(tmp_path_factory):
    """隔离板面：uvicorn 子进程 + 临时库。整模块一次启动，测完杀掉（与 E6 夹具同源）。"""
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    db = tmp_path_factory.mktemp("maw-cli-ready") / "board.db"

    env = os.environ.copy()
    env["TRIDEA_DB_PATH"] = str(db)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)

    server = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=BACKEND_ROOT, env=env, text=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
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
        yield {"base_url": base_url, "db": db}
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


def run_cli(board, *args: str) -> subprocess.CompletedProcess[str]:
    """真实 CLI 子进程（`python -m app.cli`），指向隔离板面（与 E6 同源）。"""
    env = os.environ.copy()
    env["TRIDEA_BASE_URL"] = board["base_url"]
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    env["no_proxy"] = "127.0.0.1,localhost"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return subprocess.run(
        [PYTHON, "-m", "app.cli", *args],
        cwd=BACKEND_ROOT, env=env, text=True, capture_output=True, check=False,
    )


def as_json(proc: subprocess.CompletedProcess[str]) -> dict:
    """stdout 必须是**整段**可解析 JSON（agent 的硬要求）。失败信息给人读。"""
    assert_cli_ok(proc, json_stdout=True, ctx="cli --json")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"stdout 不是可解析 JSON（{exc}）：{proc.stdout!r}"
        ) from exc
    assert isinstance(payload, dict), payload
    return payload


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except json.JSONDecodeError:
        return False


def _http_create(board, title: str, **extra) -> dict:
    """直接经 HTTP 建卡（不经 CLI）：负向用例的失败只可能来自它自己断言的那件事。"""
    body = {"title": title, "source": "agent:maw"}
    body.update(extra)
    r = httpx.post(f"{board['base_url']}/api/tasks", json=body, trust_env=False, timeout=5)
    assert r.status_code == 201, r.text
    return r.json()


def _ready_ids(board) -> list[str]:
    payload = as_json(run_cli(board, "task", "ready", "--json"))
    assert set(payload) == {"items", "total"}, payload
    return [t["id"] for t in payload["items"]]


def _board_total(board) -> int:
    """全库任务数（零 POST 断言用：CLI 用法错不得让服务端多出一张卡）。"""
    r = httpx.get(f"{board['base_url']}/api/tasks", params={"size": 1},
                  trust_env=False, timeout=5)
    assert r.status_code == 200, r.text
    return r.json()["total"]


# ---------------------------------------------------------------------------
# ① 空板（本用例必须第一个跑 —— 之后所有用例都会往板上放卡）
# ---------------------------------------------------------------------------

def test_ready_empty_board_prints_empty_hint(board):
    """空集固定输出 `# ready 空：没有当前可执行的卡`（exit 0，不是错误）。"""
    proc = run_cli(board, "task", "ready")
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    assert proc.stdout.strip() == "# ready 空：没有当前可执行的卡", repr(proc.stdout)
    assert not _is_json(proc.stdout)


# ---------------------------------------------------------------------------
# ② ready 只列可执行卡（四类播种，断言只有可执行 inbox 在列）
# ---------------------------------------------------------------------------

def test_ready_lists_only_actionable_card(board):
    a = _http_create(board, "MAW ready 可执行卡")["id"]                    # inbox 无等待 → ready
    b = _http_create(board, "MAW ready 等拍板卡", waiting_on="human")["id"]  # waiting_on → 不进 ready
    _http_create(board, "MAW ready 进行中卡", status="doing")               # doing → 不进 ready
    _http_create(board, "MAW ready 依赖未满足卡", status="planned",
                 depends_on=[b])["id"]                                     # 依赖未满足 → 不进 ready

    # 人读形态（agent 与 human 都打）：每行 `<id8>  P<priority>  <age>  <title>` + 尾行 claim 指路
    proc = run_cli(board, "task", "ready")
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert len(lines) == 2, repr(proc.stdout)  # 1 张卡行 + 1 行提示
    assert lines[0] == f"{a[:8]}  P3  今天  MAW ready 可执行卡", repr(lines[0])
    assert lines[1].startswith("# 下一步：tridea task claim"), repr(lines[1])
    assert a[:8] in lines[1] and "--by agent:" in lines[1], repr(lines[1])
    assert "ready=现在可执行" in lines[1] and "task ls --status inbox" in lines[1], repr(lines[1])
    assert not _is_json(proc.stdout)

    # --json 形状：恰一张，就是可执行那张
    ids = _ready_ids(board)
    assert ids == [a], (ids, a, b)


# ---------------------------------------------------------------------------
# ③ -n 截断
# ---------------------------------------------------------------------------

def test_ready_n_truncates(board):
    # 三张 P0 卡：P0 排在默认 P3 的存量 ready 卡之前 ⇒ 全量前三必是这三张（同 P0 → created 老在前）
    t1 = _http_create(board, "MAW ready 截断甲", priority=0)["id"]
    t2 = _http_create(board, "MAW ready 截断乙", priority=0)["id"]
    t3 = _http_create(board, "MAW ready 截断丙", priority=0)["id"]

    full = _ready_ids(board)
    assert set(full[:3]) == {t1, t2, t3}, (full[:3], [t1, t2, t3])

    proc = run_cli(board, "task", "ready", "-n", "2")
    assert proc.returncode == 0, proc.stderr
    card_lines = [l for l in proc.stdout.splitlines() if not l.startswith("#")]
    assert len(card_lines) == 2, repr(proc.stdout)
    # 顺序不自己排 —— 以服务端全量序的前 2 张为准（CLI 只消费，不重述排序口径）
    assert [l.split("  ")[0] for l in card_lines] == [i[:8] for i in full[:2]], (
        proc.stdout, full[:2],
    )
    # 尾行提示指到首张（最该先做的）
    assert proc.stdout.splitlines()[-1].startswith("# 下一步：tridea task claim"), repr(proc.stdout)


def test_ready_rejects_bad_n(board):
    """非法 N 本地 exit 2（不发请求、stdout 干净）：0/负数走 CLI 校验，非整数走 argparse。"""
    for argv in (["task", "ready", "-n", "0"], ["task", "ready", "-n", "-3"],
                 ["task", "ready", "-n", "abc"]):
        proc = run_cli(board, *argv)
        assert proc.returncode == 2, (argv, proc.returncode, proc.stdout, proc.stderr)
        assert proc.stdout == "", (argv, proc.stdout)
        assert proc.stderr.strip() != "", argv


# ---------------------------------------------------------------------------
# ④ --json 形状：纯 JSON、无人读行
# ---------------------------------------------------------------------------

def test_ready_json_has_no_human_lines(board):
    proc = run_cli(board, "task", "ready", "--json")
    payload = as_json(proc)
    assert set(payload) == {"items", "total"}, sorted(payload)
    assert isinstance(payload["items"], list) and isinstance(payload["total"], int)
    # 无人读行：提示行（# 下一步 / # ready 空）不得混进 JSON 流
    assert "下一步" not in proc.stdout, repr(proc.stdout[:200])
    assert "ready 空" not in proc.stdout, repr(proc.stdout[:200])


# ---------------------------------------------------------------------------
# ⑤ add --wait human 挡住 ready；update --wait none 回 ready（none=显式 null 键）
# ---------------------------------------------------------------------------

def test_add_wait_human_blocks_then_update_none_restores(board):
    tid = as_json(run_cli(board, "task", "add", "MAW wait 流转卡",
                          "--by", "agent:maw", "--wait", "human", "--json"))["id"]
    show = as_json(run_cli(board, "task", "show", tid, "--json"))
    assert show["waiting_on"] == "human", show.get("waiting_on")
    assert tid not in _ready_ids(board), "等拍板的卡不得进 ready 面"

    proc = run_cli(board, "task", "update", tid, "--wait", "none", "--by", "agent:maw")
    assert proc.returncode == 0, proc.stderr
    show2 = as_json(run_cli(board, "task", "show", tid, "--json"))
    assert show2["waiting_on"] is None, show2.get("waiting_on")  # none ⇒ 显式 null ⇒ 清空
    assert tid in _ready_ids(board), "清掉等待标记后卡应回 ready 面"

    # update 也支持改值（human → condition）
    proc = run_cli(board, "task", "update", tid, "--wait", "condition", "--by", "agent:maw")
    assert proc.returncode == 0, proc.stderr
    assert as_json(run_cli(board, "task", "show", tid, "--json"))["waiting_on"] == "condition"
    # 收尾停在 condition（非 ready），不把脏 ready 面留给后续用例


# ---------------------------------------------------------------------------
# ⑥ 非法 --wait 值：本地 exit 2、零 POST / 零 PATCH
# ---------------------------------------------------------------------------

def test_add_wait_invalid_value_exits_2_zero_post(board):
    n0 = _board_total(board)
    proc = run_cli(board, "task", "add", "MAW wait 非法值卡", "--by", "agent:maw", "--wait", "bogus")
    assert proc.returncode == 2, (proc.returncode, proc.stdout, proc.stderr)
    assert proc.stdout == "", proc.stdout
    assert _board_total(board) == n0, "用法错不许发 POST（服务端卡数不得变）"
    # 报合法值（人/agent 都能照着改）
    assert "human" in proc.stderr and "condition" in proc.stderr, proc.stderr
    # add 不收 none（none 是 update 的清空语义）
    proc2 = run_cli(board, "task", "add", "MAW wait add-none 卡", "--by", "agent:maw", "--wait", "none")
    assert proc2.returncode == 2, (proc2.returncode, proc2.stderr)
    assert _board_total(board) == n0


def test_update_wait_invalid_value_leaves_card_untouched(board):
    tid = _http_create(board, "MAW wait 非法 update 卡", waiting_on="human")["id"]
    proc = run_cli(board, "task", "update", tid, "--wait", "bogus", "--by", "agent:maw")
    assert proc.returncode == 2, (proc.returncode, proc.stderr)
    assert "human" in proc.stderr and "condition" in proc.stderr and "none" in proc.stderr, proc.stderr
    # PATCH 没发生：卡面 waiting_on 原样
    assert as_json(run_cli(board, "task", "show", tid, "--json"))["waiting_on"] == "human"
    # 空白同样非法（服务端对空串 422；CLI 本地就拦，不消耗往返）
    proc2 = run_cli(board, "task", "update", tid, "--wait", " ", "--by", "agent:maw")
    assert proc2.returncode == 2, (proc2.returncode, proc2.stderr)


# ---------------------------------------------------------------------------
# ⑦ 建卡同源提示：重复标题打提示行；--json 时不打（stdout 纯 JSON）
# ---------------------------------------------------------------------------

_DUP_TITLE = "MAW 同源探针：收尾清点全部临时产物"


def test_add_duplicate_title_prints_similar_hint(board):
    existing = _http_create(board, _DUP_TITLE)["id"]
    proc = run_cli(board, "task", "add", _DUP_TITLE, "--by", "agent:maw")
    assert proc.returncode == 0, proc.stderr
    assert "# 疑似同源：" in proc.stdout, repr(proc.stdout)
    assert existing[:8] in proc.stdout and _DUP_TITLE in proc.stdout, repr(proc.stdout)
    assert "相似度" in proc.stdout and "勿重复立卡" in proc.stdout, repr(proc.stdout)

    # --json 时不打：stdout 纯 JSON（结构化数据在 similar_open 里，提示行不混流）
    jproc = run_cli(board, "task", "add", _DUP_TITLE, "--by", "agent:maw", "--json")
    payload = as_json(jproc)
    assert payload["similar_open"], "建卡响应必须带 similar_open（task-1 契约）"
    assert set(payload["similar_open"][0]) == {"id", "title", "ratio"}, payload["similar_open"]
    assert "疑似同源" not in jproc.stdout, repr(jproc.stdout[:200])


# ---------------------------------------------------------------------------
# ⑨ MAW task-8（卡 7522796d）：挂账清单并入提示 —— 人读逐条打 / --json 不打（stdout 纯 JSON）
# ---------------------------------------------------------------------------

_LEDGER_TITLE = "挂账清单：CLI 探针项目的散卡"


def test_add_ledger_hint_prints_merge_line_and_json_silent(board):
    led = _http_create(board, _LEDGER_TITLE)
    led8 = led["id"][:8]
    # 人读模式：同项目存在「挂账清单：」前缀 open 卡 ⇒ 打并入提示行（agent/human 同口径）
    proc = run_cli(board, "task", "add", "CLI 探针：同主题新缺口", "--by", "agent:maw")
    assert proc.returncode == 0, proc.stderr
    assert f"# 该项目已有挂账清单卡 {led8}「{_LEDGER_TITLE}」" in proc.stdout, repr(proc.stdout)
    assert f"task steps add {led8} 并入" in proc.stdout and "勿新建散卡" in proc.stdout, repr(proc.stdout)

    # --json 时不打：stdout 纯 JSON（结构化数据在 ledger_hints 里，提示行不混流）
    jproc = run_cli(board, "task", "add", "CLI 探针：json 模式建卡", "--by", "agent:maw", "--json")
    payload = as_json(jproc)
    assert payload["ledger_hints"], "建卡响应必须带 ledger_hints（task-8 契约）"
    assert set(payload["ledger_hints"][0]) == {"id", "title"}, payload["ledger_hints"]
    assert led8 in {h["id"][:8] for h in payload["ledger_hints"]}, payload["ledger_hints"]
    assert "挂账清单卡" not in jproc.stdout, repr(jproc.stdout[:200])


# ---------------------------------------------------------------------------
# ⑧ age 标签纯函数（进程内直测 —— 相对天数无法经 API 造出 >1d 的 created_at）
# ---------------------------------------------------------------------------

def test_age_label_unit():
    from app.cli import _age_label  # 延迟 import：子进程用例不依赖它
    now = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)
    assert _age_label("2026-11-15T04:00:00+00:00", now=now) == "今天"      # <1d
    assert _age_label("2026-11-12T12:00:00Z", now=now) == "3d"             # Z 后缀 + 整天
    assert _age_label("2026-11-12T12:00:01+00:00", now=now) == "2d"        # 差 1 秒不到 3 天 → 2d
    assert _age_label(now - timedelta(days=1, seconds=1), now=now) == "1d"  # 接受 datetime
    assert _age_label("garbage", now=now) == "?"                           # 解析不了不谎报
    assert _age_label(None, now=now) == "?"
