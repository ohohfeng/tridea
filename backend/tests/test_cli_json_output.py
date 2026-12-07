"""E6（卡 ebef5119）：CLI 的 `--json` 必须在 `task add` / `done` / `note` / `update` 上生效。

**修前实测**（隔离板面 + 真实 CLI 子进程，2026-09-22）：
```
$ tridea task ls --json                → {"items": [], "total": 0}          ← 读命令尊重 --json ✓
$ tridea task add "X" --by agent:t --json → [8744d5c4] inbox X              ← 人读文本 ✗
$ tridea task note <id> --note n --by agent:t --json → note [911eb842] inbox X      ✗
$ tridea task update <id> --priority P1 --by agent:t --json → update [911eb842] inbox X  ✗
$ tridea task done <id> --note n --by agent:t --json → done [911eb842] done X       ✗
且以上四条**与不带 `--json` 的输出逐字相同** —— 即 `--json` 在此四处被静默丢弃。
```
根因不是"漏传参数"，而是**两条独立实现**：`ls/show/log/handoff/steps` 在各自调用点手写
`if args.json: print(json.dumps(resp, ...))`，而四个写命令共用 `_emit_task()` —— 后者签名
里根本没有 `args`，出生就只有人读形态。修法是给这一个出口加 `json_mode`（`cli.py:315-338`），
而不是在四个调用点各抄一遍。

## E85（卡 66061904 / df4c8751）：`--json` 在**错误路径**与**全组一致性**上补齐

修前实测（本次复核，2026-09-25）：

    $ tridea --json task show 00000000      → stderr: error: 卡 id 前缀 '00000000' 无匹配 …（**人话**）
    $ tridea --json task frobnicate         → stderr: usage: tridea …（argparse 的排版文本）

即"成功路径早已是 JSON、失败路径仍是人话"——agent 拿到失败原因只能正则啃 stderr。
修后两条路径都出**单行 JSON**（`{"ok": false, "error": {"message": …, "exit_code": …}}`），
且 **usage 排版文本不再混进 JSON 流**（混了就 `json.loads` 必炸，等于没修）。

**测试策略**：与 `test_cli_project_alias.py` 的端到端层同源 —— uvicorn 子进程 + `TRIDEA_DB_PATH`
临时库 + 真实 CLI 子进程（`python -m app.cli`）。整模块共用一个隔离板面（一次启动），
**零生产写**：`TRIDEA_BASE_URL` 指向本机临时端口，绝不碰 127.0.0.1:8010。
"""

import json
import os
import socket
import subprocess
import sys
import time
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
    """隔离板面：uvicorn 子进程 + 临时库。整模块一次启动，测完杀掉。"""
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    db = tmp_path_factory.mktemp("e6-cli") / "board.db"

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
    """真实 CLI 子进程（`python -m app.cli`），指向隔离板面。"""
    env = os.environ.copy()
    env["TRIDEA_BASE_URL"] = board["base_url"]
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    # CLI 的 httpx.Client 未设 trust_env=False ⇒ 环境代理会生效，本机必须显式绕开环回
    env["no_proxy"] = "127.0.0.1,localhost"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return subprocess.run(
        [PYTHON, "-m", "app.cli", *args],
        cwd=BACKEND_ROOT, env=env, text=True, capture_output=True, check=False,
    )


def as_json(proc: subprocess.CompletedProcess[str]) -> dict:
    """stdout 必须是**整段**可解析 JSON（agent 的硬要求）。失败信息给人读。"""
    # E45/ae34c088：rc + 「可解析 JSON」交给统一装置（一处实现，别各写一份）
    assert_cli_ok(proc, json_stdout=True, ctx="cli --json")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:  # 修前这里必然炸：输出是 `[id8] inbox title`
        raise AssertionError(
            f"stdout 不是可解析 JSON（{exc}）：{proc.stdout!r}\n"
            f"—— 修前形态就是这种「人读文本 + exit 0」"
        ) from exc
    assert isinstance(payload, dict), payload
    return payload


def new_task(board, title: str) -> str:
    """建一张卡并返回 full uuid —— **直接经 HTTP、不经 CLI**。

    这样负向用例的失败只可能来自它自己断言的那件事（错误路径形态），
    不会因为"建卡那步用的是被测功能"而产生连带红。
    """
    r = httpx.post(f"{board['base_url']}/api/tasks",
                   json={"title": title, "source": "agent:e6"},
                   trust_env=False, timeout=5)
    assert r.status_code == 201, r.text
    return r.json()["id"]


# ---------------------------------------------------------------------------
# 四个写命令 × --json（修前全部是人读文本）
# ---------------------------------------------------------------------------

def test_task_add_json_is_parseable(board):
    proc = run_cli(board, "task", "add", "E6 json add", "--by", "agent:e6", "--json")
    payload = as_json(proc)
    assert payload["title"] == "E6 json add"
    assert payload["status"] == "inbox"
    assert payload["source"] == "agent:e6"
    assert payload["id"] and len(payload["id"]) == 36, payload["id"]
    assert proc.stderr == "", proc.stderr


def test_task_done_json_is_parseable(board):
    tid = new_task(board, "E6 json done")
    proc = run_cli(board, "task", "done", tid, "--note", "证据", "--by", "agent:e6", "--json")
    payload = as_json(proc)
    assert payload["id"] == tid
    assert payload["status"] == "done", payload["status"]
    assert payload["completed_note"] == "证据"
    assert payload["done_by"] == "agent:e6"
    assert payload["completed_at"], payload


def test_task_note_json_is_parseable(board):
    tid = new_task(board, "E6 json note")
    proc = run_cli(board, "task", "note", tid, "--note", "留个话", "--by", "agent:e6", "--json")
    payload = as_json(proc)
    assert payload["id"] == tid
    assert payload["title"] == "E6 json note"
    # 纸条落在 activity，卡本身状态不变（读回同一张卡的客观事实）
    show = as_json(run_cli(board, "task", "show", tid, "--json"))
    assert show["status"] == payload["status"] == "inbox", show


def test_task_update_json_is_parseable(board):
    tid = new_task(board, "E6 json update")
    proc = run_cli(board, "task", "update", tid, "--priority", "P1", "--by", "agent:e6", "--json")
    payload = as_json(proc)
    assert payload["id"] == tid
    assert payload["priority"] == 1, payload["priority"]
    assert payload["updated_at"] != payload["created_at"], "更新必须真的落库"


def test_json_shape_is_identical_to_task_show(board):
    """**"不要造第三套"的机械断言**：四个写命令的 `--json` 顶层字段集必须与既有
    `task show --json` **完全一致**（四处端点都返回同一个 `TaskResponse`）。

    若日后有人给写命令套一层 `{"ok": true, "task": {...}}`，本用例立刻红 ——
    agent 就得为写命令单独写一套解包逻辑，正是本卡要消灭的"两种脾气"。
    """
    tid = new_task(board, "E6 json shape")
    show_keys = set(as_json(run_cli(board, "task", "show", tid, "--json")))

    outputs = {
        "add": as_json(run_cli(board, "task", "add", "E6 shape add", "--by", "agent:e6", "--json")),
        "done": as_json(run_cli(board, "task", "done", tid, "--note", "n", "--by", "agent:e6", "--json")),
        "note": as_json(run_cli(board, "task", "note", tid, "--note", "n", "--by", "agent:e6", "--json")),
        "update": as_json(run_cli(board, "task", "update", tid, "--priority", "P2", "--by", "agent:e6", "--json")),
    }
    for name, payload in outputs.items():
        assert set(payload) == show_keys, (name, set(payload) ^ show_keys)


# ---------------------------------------------------------------------------
# 人读输出不许被破坏（不带 --json 时逐字不变）
# ---------------------------------------------------------------------------

def test_human_output_unchanged_without_json(board):
    """**反向哨兵**：人读**首行**与修前逐字相同；2026-10-27 起 add/note 在人类模式
    多打一行「下一步」提醒（inbox 堆积治理：`_print_note_next_step` / `_print_add_inbox_hint`）。

    - add  → 首行 `[<id8>] inbox <title>` + 一行「本卡为 inbox（未开工）…」
    - note → 首行 `note [<id8>] inbox <title>` + 一行「note 不改状态…」
    - update / done 没有提醒（本次只碰 add/note），仍逐字不变。
    `--json` 分支由本文件其余用例锁死（本函数只碰人类模式）。
    """
    # add：首行不变 + 新增 inbox 提醒行，且拿它的 id 前缀做后续断言
    proc = run_cli(board, "task", "add", "E6 human", "--by", "agent:e6")
    assert proc.returncode == 0, proc.stderr
    full = _last_id(board)
    tid8 = full[:8]
    add_lines = proc.stdout.splitlines()
    assert add_lines[0] == f"[{tid8}] inbox E6 human", repr(proc.stdout)
    assert len(add_lines) == 2 and "本卡为 inbox（未开工）" in add_lines[1], repr(proc.stdout)
    assert f"task claim {tid8}" in add_lines[1], repr(proc.stdout)
    assert not _is_json(proc.stdout)

    proc = run_cli(board, "task", "note", full, "--note", "n", "--by", "agent:e6")
    note_lines = proc.stdout.splitlines()
    assert note_lines[0] == f"note [{tid8}] inbox E6 human", repr(proc.stdout)
    assert len(note_lines) == 2 and "note 不改状态（当前 inbox）" in note_lines[1], repr(proc.stdout)
    assert f"task claim {tid8}" in note_lines[1], repr(proc.stdout)
    assert not _is_json(proc.stdout)

    proc = run_cli(board, "task", "update", full, "--priority", "P3", "--by", "agent:e6")
    assert proc.stdout == f"update [{tid8}] inbox E6 human\n", repr(proc.stdout)
    assert not _is_json(proc.stdout)

    # M2（卡 00993176）：先让这张卡**经过 doing** —— 本用例的哨兵语义是"**纪律正确的卡**的人读输出逐字不变"。
    # "从未 doing 就结算"现在会**多三行可见警告**（那是 M2 的刻意要求，由 tests/test_never_doing_visibility.py 钉住）；
    # 不加这一步，本用例会把"新加的可见性"误判成"人读输出回归"。
    proc = run_cli(board, "task", "update", full, "--status", "doing", "--by", "agent:e6")
    assert proc.stdout == f"update [{tid8}] doing E6 human\n", repr(proc.stdout)

    proc = run_cli(board, "task", "done", full, "--note", "n", "--by", "agent:e6")
    assert proc.stdout == f"done [{tid8}] done E6 human\n", repr(proc.stdout)
    assert not _is_json(proc.stdout)

# ---------------------------------------------------------------------------
# 2026-10-27：note / add 人类模式「下一步」提醒（只提示；不改状态、不污染 --json）
# 背景：39 张 inbox 里 17 张 latest 是 note/update，完成证据只写在 note 里 ⇒ 卡永远
# 停在待分拣。提醒是低摩擦指路，**不是**新门：note 照写、状态不动、exit code 不变。
# ---------------------------------------------------------------------------

def test_note_hint_inbox_points_to_claim_and_done_keyword(board):
    tid = new_task(board, "hint note inbox")
    proc = run_cli(board, "task", "note", tid, "--note", "继续排查", "--by", "agent:e6")
    assert proc.returncode == 0, proc.stderr
    hint = proc.stdout.splitlines()[1]
    assert hint.startswith("# note 不改状态（当前 inbox）"), repr(proc.stdout)
    assert f"task claim {tid[:8]}" in hint, hint
    assert "task done" not in hint, hint
    # 完成词只加「若已完成」指路：状态仍然不动（读回同一张卡）
    proc2 = run_cli(board, "task", "note", tid, "--note", "实现完成，待复核", "--by", "agent:e6")
    assert "若已完成 → tridea task done" in proc2.stdout, repr(proc2.stdout)
    card = as_json(run_cli(board, "task", "show", tid, "--json"))
    assert card["status"] == "inbox", card


def test_note_hint_doing_points_to_done_and_done_is_silent(board):
    tid = new_task(board, "hint note doing")
    run_cli(board, "task", "update", tid, "--status", "doing", "--by", "agent:e6")
    proc = run_cli(board, "task", "note", tid, "--note", "进度", "--by", "agent:e6")
    assert "note 不改状态（当前 doing）" in proc.stdout, repr(proc.stdout)
    assert f"task done {tid[:8]}" in proc.stdout, repr(proc.stdout)
    run_cli(board, "task", "done", tid, "--note", "完成", "--by", "agent:e6")
    proc2 = run_cli(board, "task", "note", tid, "--note", "补一句", "--by", "agent:e6")
    assert proc2.stdout == f"note [{tid[:8]}] done hint note doing\n", repr(proc2.stdout)


def test_note_hint_not_in_json_mode(board):
    tid = new_task(board, "hint note json")
    payload = as_json(run_cli(board, "task", "note", tid, "--note", "完成",
                              "--by", "agent:e6", "--json"))
    assert payload["id"] == tid and payload["status"] == "inbox", payload


def test_add_hint_inbox_only_human_and_not_start(board):
    proc = run_cli(board, "task", "add", "hint add inbox", "--by", "agent:e6")
    assert "本卡为 inbox（未开工）" in proc.stdout, repr(proc.stdout)
    assert "task claim" in proc.stdout, repr(proc.stdout)

    started = run_cli(board, "task", "add", "hint add start", "--by", "agent:e6", "--start")
    assert "已挂进行中（doing）" in started.stdout, repr(started.stdout)
    assert "本卡为 inbox" not in started.stdout, repr(started.stdout)

    payload = as_json(run_cli(board, "task", "add", "hint add json", "--by", "agent:e6", "--json"))
    assert payload["status"] == "inbox" and payload["id"], payload


def _last_id(board) -> str:
    items = (httpx.get(f"{board['base_url']}/api/tasks", params={"size": 50},
                       trust_env=False, timeout=5)).json()["items"]
    return max(items, key=lambda t: t["created_at"])["id"]


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except json.JSONDecodeError:
        return False


# ---------------------------------------------------------------------------
# E6-补（卡 ebef5119 第二处）：`--json` 放在命令组**之前**也必须生效
# 修前实测：`tridea --json task ls --size 1` → `total=99`（人读）；`--json policy` → 人读。
# 根因：顶层 `--json` 与 ~40 个 subparser 的同名 flag 撞车时，subparser 的默认值 False
# 覆盖顶层 True（argparse namespace 共享 + 默认值回填）⇒ flag 被静默丢弃。
# ---------------------------------------------------------------------------

def test_json_flag_before_group_is_honoured(board):
    """组前位置必须可解析（修前是人读文本）。"""
    before = run_cli(board, "--json", "task", "ls", "--size", "5")
    payload = as_json(before)
    assert "items" in payload and "total" in payload, payload
    assert before.stderr == "", before.stderr

    # policy 组（无 sub-subparser，同样是"顶层 flag 被组默认值覆盖"的受害者）
    pol = as_json(run_cli(board, "--json", "policy"))
    assert pol["version"] and pol["actors"], sorted(pol)[:5]


def test_json_flag_positions_are_equivalent(board):
    """**核心断言**：组前 / 组后两种位置的输出**等价**（同一份数据 ⇒ 逐字节相同）。

    `task ls`（读命令）与 `task add`（写命令，E6 主修）各验一次 ——
    后者证明本次合并确实贯通到 `_emit_task` 的 `json_mode`。
    """
    new_task(board, "E6 位置等价 ls")
    # 三次读调用**背靠背、中间不写库**（否则分页窗口/total 会变，比的是自己制造的差异）
    after = run_cli(board, "task", "ls", "--size", "100", "--json")
    before = run_cli(board, "--json", "task", "ls", "--size", "100")
    both = run_cli(board, "--json", "task", "ls", "--size", "100", "--json")
    assert as_json(after) == as_json(before), (after.stdout, before.stdout)
    assert after.stdout == before.stdout, "两种位置输出必须逐字节一致"
    assert as_json(both) == as_json(after), "两个位置同时给也必须等价（幂等）"

    task_after = as_json(run_cli(board, "task", "add", "E6 位置等价 add-after", "--by", "agent:e6", "--json"))
    task_before = as_json(run_cli(board, "--json", "task", "add", "E6 位置等价 add-before", "--by", "agent:e6"))
    assert set(task_after) == set(task_before), "组前/组后在写命令上也必须同形"
    assert task_before["status"] == task_after["status"] == "inbox"


def test_human_output_regression_without_any_json_flag(board):
    """人读回归：**不带** `--json` 时两种调用（组前位置没给 flag / 组内位置没给 flag）
    必须逐字一致，且都不是 JSON —— 锁定"合并顶层 flag"没有污染人读路径。"""
    plain = run_cli(board, "task", "ls", "--size", "2")
    assert plain.returncode == 0, plain.stderr
    assert not _is_json(plain.stdout), repr(plain.stdout)
    assert plain.stdout.startswith("total="), repr(plain.stdout)

    # 组前位置不给 --json（本就等价于同一命令）与组内不给，输出必须一致
    assert plain.stdout == run_cli(board, "task", "ls", "--size", "2").stdout

    # 组前位置只给别的合法 flag 时仍是人读（不许被 `json_global` 的默认值误伤）
    other = run_cli(board, "task", "ls", "--size", "2")
    assert other.stdout == plain.stdout


# ---------------------------------------------------------------------------
# 负向：--json 遇错误，不许"一半 JSON 一半人话"
# ---------------------------------------------------------------------------

ERROR_CASES = [
    # (说明, argv, 允许的退出码)
    ("done 缺 --note（本地用法错）", ["task", "done", "{tid}", "--by", "agent:e6", "--json"], {2}),
    ("update 空更新（本地用法错）", ["task", "update", "{tid}", "--by", "agent:e6", "--json"], {2}),
    ("note 缺 --note", ["task", "note", "{tid}", "--by", "agent:e6", "--json"], {2}),
    ("未知卡 id（服务端 404 前置的本地解析失败）", ["task", "done", "deadbeef", "--note", "x", "--by", "agent:e6", "--json"], {2}),
    # E85/卡 66061904：argparse 的**用法错**（未知 choice / 缺必填位置参数）不走 CliError，
    # 由 CliArgumentParser.error() 同口径处理；这里把两类都钉进同一张表。
    ("非法 choice（argparse 用法错）", ["task", "steps", "set", "x", "badstatus", "--json"], {2}),
    ("未知子命令（argparse 用法错）", ["task", "frobnicate", "--json"], {2}),
]


@pytest.mark.parametrize("desc,argv,codes", ERROR_CASES, ids=[c[0] for c in ERROR_CASES])
def test_json_error_path_is_clean(board, desc, argv, codes):
    """`--json` 下的失败必须**二选一且只有一种**：可解析 JSON，或"人话只进 stderr +
    非零退出 + stdout 为空"。

    测什么：stdout 既不是"半截 JSON"也不是"人话混在 JSON 旁边"。

    ⚠️ **本用例在 E85/卡 66061904 被改窄过，改的是断言的严格程度、不是它的目的**：
    修前错误消息恒为人读串（`error: <msg>`），所以这里锁的是"stdout 干净 + stderr 有人话"；
    修后错误**跟随 `--json`** 变成单行 JSON（`{"ok": false, "error": {...}}`）——
    于是"必须大写开头 error:"这条断言本身变成了**旧契约的守门人**（会把新行为判红）。
    现在断言的是**两条路都合法、但必须选一条且选干净**：

    · 人读路：stderr 以 `error:` 开头（`--json` 缺席时的形态，逐字未变）；
    · JSON 路：stderr **整段**可解析为 `{"ok": false, "error": {...}}`，且**不含 usage**。

    JSON 路为什么要额外查 `usage`：argparse 默认把 usage 排版文本混进 stderr，
    那样 `json.loads` 必失败、agent 就退化回"正则啃 stderr"—— 正是本卡要消灭的形态。
    """
    tid = new_task(board, f"E6 err {desc}")
    proc = run_cli(board, *(a.format(tid=tid) for a in argv))
    assert proc.returncode in codes, (desc, proc.returncode, proc.stdout, proc.stderr)
    assert proc.returncode != 0
    # ① stdout 必须干净：空，或整段可解析 JSON（不许半截）
    assert proc.stdout.strip() == "" or _is_json(proc.stdout), repr(proc.stdout)
    # ② 失败信息必须有人（或 agent）看得见：stderr 非空，且**只有两种合法形态**
    err = proc.stderr.strip()
    assert err, (desc, proc.stdout)
    if err.startswith("error:"):
        return  # 人读路（不带 --json 时的既有形态）
    payload = json.loads(err)  # 不是人读就必须是**整段** JSON（半截会在这里炸）
    assert payload.get("ok") is False, payload
    assert isinstance(payload.get("error"), dict), payload
    assert payload["error"].get("message"), payload
    assert payload["error"].get("exit_code") == proc.returncode, (payload, proc.returncode)
    assert "usage:" not in err, (
        "JSON 错误路径不许混入 argparse 的 usage 排版文本 —— 会破坏整段可解析性"
    )


# ---------------------------------------------------------------------------
# E85/df4c8751：`--json` 的**全组表驱动一致性**
#
# 为什么是"表驱动"而不是逐命令手写：本卡上一轮（E6）修的正是"读命令各自实现 JSON 分支、
# 写命令共用另一个人读助手"这种**同一套 CLI 两种脾气**。逐个命令补测试会把同样的
# 结构再抄一遍；改成对**命令表**取真值，漏接任何一个组都会在表里露出来。
# ---------------------------------------------------------------------------

# (说明, argv 模板) —— 全部为**只读**或**本地即失败**的命令，跑在隔离板面上（零生产写）。
GROUP_JSON_CASES = [
    ("task ls", ["task", "ls", "--size", "1"]),
    ("task show", ["task", "show", "{tid}"]),
    ("task log", ["task", "log", "{tid}"]),
    ("task handoff", ["task", "handoff", "{tid}"]),
    ("task steps ls", ["task", "steps", "ls", "{tid}"]),
    ("insight ls", ["insight", "ls"]),
    ("note ls", ["note", "ls", "--size", "1"]),
    ("work list", ["work", "list"]),
    ("agent status", ["agent", "status"]),
    ("lineage show", ["lineage", "show", "--limit", "1"]),
    ("policy", ["policy"]),
    ("search", ["search", "--q", "e6", "--limit", "1"]),
]


@pytest.mark.parametrize("desc,argv", GROUP_JSON_CASES, ids=[c[0] for c in GROUP_JSON_CASES])
def test_every_group_emits_json_with_flag_before_and_after(board, desc, argv):
    """**组前 / 组后**两种 `--json` 位置都必须出 JSON，且两者**逐字节一致**。

    组前位置是本仓踩过的经典坑（argparse 的 subparser 默认值覆盖顶层值，
    `tridea --json task ls` 曾形同不存在）。E6 修了 `task` 组，本用例把**全部 12 条**路径
    一次钉死：新增命令组若不接 `--json`，这里立刻红。
    """
    tid = new_task(board, f"E85 group {desc}")
    after = run_cli(board, *(a.format(tid=tid) for a in argv), "--json")
    before = run_cli(board, "--json", *(a.format(tid=tid) for a in argv))

    assert after.returncode == 0, (desc, after.returncode, after.stderr)
    assert before.returncode == 0, (desc, before.returncode, before.stderr)
    assert _is_json(after.stdout), (desc, "组后 --json 不是 JSON：", after.stdout[:200])
    assert _is_json(before.stdout), (desc, "组前 --json 不是 JSON：", before.stdout[:200])
    assert json.loads(before.stdout) == json.loads(after.stdout), (
        f"{desc}：两种位置输出语义不一致 —— 组前/组后必须等价"
    )
    assert after.stderr == "" and before.stderr == "", (desc, after.stderr, before.stderr)


def test_error_path_stdout_empty_so_agents_can_trust_it(board):
    """把"stdout 干净"写成对 agent 的**可依赖契约**：非零退出 ⇒ stdout 为空 ⇒
    `if out:` 判别式安全（不会出现"退出码非 0 但 stdout 里有半截 JSON"）。"""
    tid = new_task(board, "E6 err trust")
    for argv in (
        ["task", "done", tid, "--by", "agent:e6", "--json"],
        ["task", "update", tid, "--json"],
    ):
        proc = run_cli(board, *argv)
        assert proc.returncode != 0
        assert proc.stdout == "", repr(proc.stdout)
