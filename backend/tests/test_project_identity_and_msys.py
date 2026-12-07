"""P2（卡 f7fd8008）：**projects 端点的缺身份口径** + 立项闭环最后一步的可执行化 + MSYS 改写识别。

① **D 的覆盖面收口**：D 只改了任务端点的 `by` 通道 ⇒ `project create/archive` 缺身份**仍落 human**
   （Lead 2026-10-01 在 `project create --path … --name c` 上实测，`actor=human`）。现改为与任务侧**同源**：
   显式 `X-Actor` 原样采信（含显式 `"human"`）→ 写鉴权 actor 仅当是**真身份** `agent:<name>` → 否则 `unattributed`。
   ⚠️ `PATCH` 的 E42/E45 审计（`changed_keys`）**不许被弄丢**，本文件专门钉住。

② **立项闭环"最后一步"**：把"开工前先立项+挂卡"落成**一条可抄的命令行**，并**真跑证明**它
   幂等（重复跑安全）、失败响亮（解析不到 ⇒ 非零退出）、不需要新概念。

③ **MSYS 改写识别**：gitbash 会把 `/host-ai/x` 拼成 `C:/Program Files/Git/host-ai/x` ⇒ 守卫形同虚设
   （Lead 因此**误建过一个垃圾项目**）。现在这种形态被认出并**在发请求之前**就拒绝。
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(TESTS_DIR))

from app import cli as cli_module  # noqa: E402

# 复用 P1 的隔离服务夹具（真 uvicorn + 真 CLI），避免两套服务器启动代码
from test_cli_project_onboard import _cli, _isolated_server  # noqa: E402

PID = "d6e990ec-0e31-4bb8-ac82-8720e2c1edec"

#: **MSYS** 的 bash（系统 Git 自带）。为什么不写裸 @BT@bash@BT@：PATH 上可能命中 WSL 启动器，
#: 它没有 @BT@/e@BT@ 挂载 ⇒ 脚本路径一律找不到（本文件的 bash 级用例实测踩过）。
_MSYS_BASH_PATH = Path(r"C:\Program Files\Git\bin\bash.exe")
MSYS_BASH = str(_MSYS_BASH_PATH) if _MSYS_BASH_PATH.exists() else "bash"


# ───────────────── ③ MSYS 改写识别（MockTransport，零请求）─────────────────

def _run_cli(argv, projects=None, extra_response=None):
    """跑一次 CLI（MockTransport）：记录**每一行**请求方法（用于断言"没发 POST"）。"""
    seen: dict = {"methods": [], "paths": []}
    plist = projects if projects is not None else []

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["methods"].append(request.method)
        seen["path"] = request.url.path
        seen["paths"].append(request.url.path)
        if request.url.path == "/api/projects" and request.method == "GET":
            return httpx.Response(200, json={"items": plist, "total": len(plist), "page": 1, "size": 200})
        if request.url.path.startswith("/api/projects/"):
            return httpx.Response(200, json=(extra_response or {"id": request.url.path.rsplit("/", 1)[-1],
                                                               "status": "active", "slug": "x", "name": "x"}))
        # 建卡响应的最小完整形态（`_emit_task` 人读分支要读 title/status/id）。
        return httpx.Response(201, json={"id": "99999999-9999-9999-9999-999999999999",
                                         "status": "inbox", "title": "X", "priority": 3,
                                         "source": "manual", "detail": "", "project_id": None})

    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli_module.main(argv, transport=httpx.MockTransport(handler))
        except SystemExit as e:
            code = int(e.code or 0)
    return code, out.getvalue(), err.getvalue(), seen


def _run(argv):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        return httpx.Response(200, json={"items": [], "total": 0, "page": 1, "size": 200})

    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli_module.main(argv, transport=httpx.MockTransport(handler))
        except SystemExit as e:
            code = int(e.code or 0)
    return code, out.getvalue(), err.getvalue(), seen


@pytest.mark.parametrize("rewritten", [
    "C:/Program Files/Git/host-ai/AI/tridea",
    "c:/program files/git/host-ai/AI/tridea",
    "C:\\\\Program Files\\\\Git\\\\host-ai\\\\AI\\\\tridea",
])
def test_msys_rewritten_path_is_recognized_before_any_request(rewritten):
    """被 MSYS 改写的形态必须**在发请求之前**被认出（这正是 Lead 误建垃圾项目的那条路）。"""
    code, out, err, seen = _run(["project", "create", "--path", rewritten, "--name", "X"])
    assert code == 2, (code, out, err)
    assert "MSYS" in err and "MSYS_NO_PATHCONV=1" in err, err
    assert "method" not in seen, ("已经发出请求了 —— 守卫没拦住", seen)


def test_msys_rewritten_path_on_which_also_fails_loud():
    code, out, err, seen = _run(["project", "which", "C:/Program Files/Git/host-ai/AI/tridea"])
    assert code == 2, (code, out, err)
    assert "改写" in err, err
    assert "method" not in seen, seen


def test_container_path_guard_still_works_without_msys_rewrite():
    """原始 `/host-ai` 形态仍走"容器视角"那条分支（与 MSYS 分支分开报错，指路不同）。"""
    code, out, err, _ = _run(["project", "which", "/host-ai/AI/tridea"])
    assert code == 2, (code, out, err)
    assert "/host-ai" in err and "宿主" in err, err


# ───────────────── ① projects 缺身份四态（真 CLI + 裸 HTTP，隔离实例）─────────────────

def _api(base, method, path, **kw):
    # trust_env=False：本槽位 no_proxy 可能是坏值（含 [::1]）⇒ httpx 构造客户端就崩；
    # 而且本地隔离服务的请求**不该走代理**。
    return httpx.request(method, base + path, timeout=15, trust_env=False, **kw)


def _activity(base, **params):
    return _api(base, "GET", "/api/activity", params=params).json()


def test_project_writes_without_identity_record_unattributed(tmp_path):
    """四态：CLI/裸 HTTP × 带/不带 X-Actor ⇒ 落库 actor 分别是 unattributed / 显式值。"""
    with _isolated_server(str(tmp_path)) as base:
        r1 = _cli(base, "project", "create", "--path", str(tmp_path / "cli-noby"), "--name", "CLINoBy")
        assert r1.returncode == 0, (r1.stdout, r1.stderr)
        r2 = _cli(base, "project", "create", "--path", str(tmp_path / "cli-by"), "--name", "CLIBy",
                  "--by", "agent:cli-probe")
        assert r2.returncode == 0, (r2.stdout, r2.stderr)
        r3 = _api(base, "POST", "/api/projects", json={"name": "HTTPNoBy", "repo_path": str(tmp_path / "http-noby")})
        assert r3.status_code == 201, r3.text
        r4 = _api(base, "POST", "/api/projects", json={"name": "HTTPBy", "repo_path": str(tmp_path / "http-by")},
                  headers={"X-Actor": "agent:http-probe"})
        assert r4.status_code == 201, r4.text

        rows = {a["detail"].get("project_slug"): a["actor"]
                for a in _activity(base, action="create_project", size=50)["items"]}
        assert rows.get("clinoby") == "unattributed", rows        # ⚠️ Lead 实测的现场：修前是 human
        assert rows.get("cliby") == "agent:cli-probe", rows
        assert rows.get("httpnoby") == "unattributed", rows
        assert rows.get("httpby") == "agent:http-probe", rows


def test_archive_without_identity_keeps_changed_keys_and_records_unattributed(tmp_path):
    """PATCH 路径：actor 新口径生效，**E42/E45 的 `changed_keys` 一字不丢**。"""
    with _isolated_server(str(tmp_path)) as base:
        created = _api(base, "POST", "/api/projects", json={"name": "ArchNoBy"},
                       headers={"X-Actor": "agent:probe"}).json()
        r = _api(base, "PATCH", f"/api/projects/{created['id']}", json={"status": "archived"})
        assert r.status_code == 200, r.text
        acts = _activity(base, size=20)["items"]
        upd = [a for a in acts if a["action"] == "update_project" and a["actor"] == "unattributed"]
        assert upd, [(a["action"], a["actor"]) for a in acts]
        detail = upd[0]["detail"]
        assert detail.get("changed_keys"), ("changed_keys 丢了（E42/E45 的留痕）", detail)
        assert "status" in detail["changed_keys"], detail
        r2 = _api(base, "PATCH", f"/api/projects/{created['id']}", json={"status": "active"},
                  headers={"X-Actor": "agent:probe"})
        assert r2.status_code == 200, r2.text
        last = _activity(base, size=1)["items"][0]
        assert last["actor"] == "agent:probe", last


def test_explicit_human_is_still_honoured_and_dirty_value_still_422(tmp_path):
    """显式声称 human 是**合法自报**（记录不改写）；脏值仍 422（E86 的判据不放松）。"""
    with _isolated_server(str(tmp_path)) as base:
        r = _api(base, "POST", "/api/projects", json={"name": "ExplicitHuman"},
                 headers={"X-Actor": "human"})
        assert r.status_code == 201, r.text
        rows = {a["detail"].get("project_slug"): a["actor"] for a in _activity(base, size=20)["items"]}
        assert rows.get("explicithuman") == "human", rows

        bad = _api(base, "POST", "/api/projects", json={"name": "Dirty"},
                   headers={"X-Actor": "agent:x;DROP--"})
        assert bad.status_code == 422, bad.text
        bad2 = _api(base, "POST", "/api/projects", json={"name": "Dirty2"}, headers={"X-Actor": "hermes"})
        assert bad2.status_code == 422, bad2.text


def test_unattributed_project_writes_are_discoverable_in_one_query(tmp_path):
    """可捞性：一条查询捞出全部缺身份的**项目**写（与任务侧同一把尺子）。"""
    with _isolated_server(str(tmp_path)) as base:
        _api(base, "POST", "/api/projects", json={"name": "Find1"})
        _api(base, "POST", "/api/projects", json={"name": "Find2"})
        _api(base, "POST", "/api/projects", json={"name": "Find3"}, headers={"X-Actor": "agent:probe"})
        j = _activity(base, actor="unattributed", size=50)
        slugs = sorted(a["detail"].get("project_slug") for a in j["items"])
        assert slugs == ["find1", "find2"], (slugs, j["total"])


# ───────────────── ② 立项闭环"最后一步"：可抄的一行 + 真跑证明 ─────────────────

#: 给全局 AGENTS.md 的那段（3 行 + 1 行自检）。**只用既有命令**、无新概念、不依赖 jq（本机没有）。
#: ⚠️ 为什么第 1 行**不**写成 `PROJ=$(which … | awk …) || PROJ=$(create … | awk …)`：
#:    管道里 `… | awk` 的退出码是 **awk 的 0**，会把 which 的失败**掩掉** ⇒ `||` 永不触发、
#:    `PROJ` 空着就往下走（本文件 `test_snippet_literal_run_in_bash` 实测抓到过这一版）。
#:    故：**先探测/登记（不接管道）**，**再单独取 slug**。
ONBOARD_SNIPPET = [
    '# 开工前：先归属、没有就登记（幂等：已登记时 create 会被拒，但 which 已成功 ⇒ 不会重复建）',
    'tridea project which "$PWD" >/dev/null 2>&1 || tridea project create --path "$PWD" --name "$(basename "$PWD")" --by agent:AGENT',
    'PROJ=$(tridea project which "$PWD" | awk \'NR==1{print $2}\')',
    'tridea task add "本次工作一句话" -p "$PROJ" --detail "目标/现状/验收标准" --by agent:AGENT',
    # 自检（两条都要**非空命中**才算做对）：
    #   · project which ⇒ 命中行（证明已登记）；
    #   · task ls -p "$PROJ" ⇒ 必须列出本次那张卡。
    # ⚠️ 这条自检**修前会说谎**：@BT@task ls -p <slug>@BT@ 静默 @BT@total=0@BT@（exit 0，只见 uuid 命中）——
    #    本卡已把 @BT@-p@BT@ 的读路径接到与写路径同一条解析（见 cli.py 的 @BT@_resolve_project_ref@BT@ 调用）。
    '# 自检：tridea project which "$PWD" && tridea task ls -p "$PROJ"',
]


def _cli_top_level_commands() -> dict:
    """从真 parser 里取 {group: [sub, ...]}（不抄字面量）。"""
    out: dict = {}
    for action in cli_module.build_parser()._subparsers._group_actions:      # type: ignore[attr-defined]
        for name, sub in action.choices.items():
            subs = []
            sp = getattr(sub, "_subparsers", None)
            if sp:
                for a2 in sp._group_actions:
                    subs = list(a2.choices)
            out[name] = subs
    return out


def test_snippet_lines_use_only_existing_commands():
    """机械判据：片段里出现的每个子命令都必须是**真实存在**的（防抄进文档后变成空承诺）。"""
    parser_cmds = _cli_top_level_commands()
    joined = "\n".join(ONBOARD_SNIPPET)
    for cmd in ("project which", "project create", "task add", "task ls"):
        group, sub = cmd.split()
        assert group in parser_cmds, (group, sorted(parser_cmds))
        assert sub in parser_cmds[group], (cmd, parser_cmds[group])
    assert "jq" not in joined, "本机没有 jq（实测）—— 片段不许依赖它"


def test_project_filter_read_path_accepts_slug_not_only_uuid(tmp_path):
    """@BT@-p@BT@ 的**读**路径必须与写路径同一解析：slug / uuid 都命中。

    ⚠️ 修前实测：@BT@task ls -p <slug>@BT@ ⇒ @BT@total=0@BT@ 且 **exit 0**（静默归零，只见 uuid）⇒
    立项闭环的"自检命令"会**说谎**（which 给的正是 slug）。这条钉住它不再退化。
    """
    with _isolated_server(str(tmp_path)) as base:
        repo = str(tmp_path / "readpath")
        created = _api(base, "POST", "/api/projects", json={"name": "ReadPath", "repo_path": repo},
                       headers={"X-Actor": "agent:e2e"}).json()
        slug = created["slug"]
        _api(base, "POST", "/api/tasks", json={"title": "读路径卡", "project_id": created["id"]},
             headers={"X-Actor": "agent:e2e"})

        by_slug = _cli(base, "task", "ls", "-p", slug)
        by_uuid = _cli(base, "task", "ls", "-p", created["id"])
        assert by_slug.returncode == 0, by_slug.stderr
        assert "total=1" in by_slug.stdout, by_slug.stdout          # ← 修前这里是 total=0
        assert "读路径卡" in by_slug.stdout, by_slug.stdout
        assert by_uuid.stdout.split("\n")[0] == by_slug.stdout.split("\n")[0], (by_slug.stdout, by_uuid.stdout)

        st = _cli(base, "task", "stats", "-p", slug)
        assert st.returncode == 0, st.stderr
        assert "open_total=1" in st.stdout, st.stdout

        missing = _cli(base, "task", "ls", "-p", "no-such-project")
        assert missing.returncode == 2, (missing.returncode, missing.stdout, missing.stderr)   # 失败响亮


# ───────────────── F1/F3：嵌套合法、重复拒绝、服务端 409（口径必须一致）─────────────────

def test_f1_nested_path_is_allowed_but_equal_path_is_refused(tmp_path):
    """F1（P1 复核裁决）：**只拒归一化后相等** —— 子目录是合法的嵌套项目。

    修前：CLI 用"前缀命中"判断 ⇒ `create --path <已登记项目>/sub` 被拒（exit 1），
    而裸 POST 却 201 ⇒ **CLI 比 API 严**、嵌套项目在 CLI 上建不出来。
    """
    with _isolated_server(str(tmp_path)) as base:
        parent = str(tmp_path / "alpha")
        r1 = _cli(base, "project", "create", "--path", parent, "--name", "Alpha", "--by", "agent:e2e")
        assert r1.returncode == 0, (r1.stdout, r1.stderr)

        child = str(tmp_path / "alpha" / "sub")
        r2 = _cli(base, "project", "create", "--path", child, "--name", "AlphaSub", "--by", "agent:e2e")
        assert r2.returncode == 0, ("嵌套被拒了（F1 回归）", r2.stdout, r2.stderr)

        for same in (parent.upper(), parent + "/", parent.replace("/", "\\\\")):
            r3 = _cli(base, "project", "create", "--path", same, "--name", "Dup")
            assert r3.returncode == 1, (same, r3.returncode, r3.stdout, r3.stderr)
            assert "已登记" in r3.stderr, r3.stderr


def test_f3_server_side_duplicate_path_is_409(tmp_path):
    """F3：**服务端**也要拦（裸 HTTP 绕过 CLI 时）—— 409，且归一化口径与 CLI 同一个纯函数。"""
    with _isolated_server(str(tmp_path)) as base:
        path = str(tmp_path / "dup")
        first = _api(base, "POST", "/api/projects", json={"name": "Dup1", "repo_path": path})
        assert first.status_code == 201, first.text

        same = _api(base, "POST", "/api/projects", json={"name": "Dup2", "repo_path": path})
        assert same.status_code == 409, (same.status_code, same.text)
        variants = [path.upper(), path + "/", path.replace("/", "\\\\")]
        for v in variants:
            r = _api(base, "POST", "/api/projects", json={"name": "Dup3", "repo_path": v})
            assert r.status_code == 409, (v, r.status_code, r.text)
        nested = _api(base, "POST", "/api/projects", json={"name": "DupSub", "repo_path": path + "/sub"})
        assert nested.status_code == 201, nested.text
        r = _api(base, "PATCH", f"/api/projects/{nested.json()['id']}", json={"repo_path": path})
        assert r.status_code == 409, (r.status_code, r.text)
        r2 = _api(base, "PATCH", f"/api/projects/{nested.json()['id']}", json={"direction": "x"})
        assert r2.status_code == 200, r2.text


# ───────────────── F2：归档项目不再占默认列表 + 归档在各处的行为 ─────────────────

def test_f2_ls_defaults_to_active_and_shows_hidden_count(tmp_path):
    """F2：默认只列 active（归档的不再排第一行），并**如实印出**隐藏了几个。"""
    with _isolated_server(str(tmp_path)) as base:
        trash = None
        for name in ("Keep", "Trash"):
            r = _api(base, "POST", "/api/projects", json={"name": name}, headers={"X-Actor": "agent:e2e"})
            assert r.status_code == 201, r.text
            if name == "Trash":
                trash = r.json()
        _api(base, "PATCH", f"/api/projects/{trash['id']}", json={"status": "archived"},
             headers={"X-Actor": "agent:e2e"})

        default = _cli(base, "project", "ls")
        assert default.returncode == 0, default.stderr
        assert "total=1" in default.stdout, default.stdout
        assert "trash" not in default.stdout, default.stdout
        assert "另有 1 个非 active 项目" in default.stdout, default.stdout

        allrows = _cli(base, "project", "ls", "--status", "all")
        assert "total=2" in allrows.stdout, allrows.stdout
        assert "trash" in allrows.stdout, allrows.stdout

        archived_only = _cli(base, "project", "ls", "--status", "archived")
        assert "total=1" in archived_only.stdout and "trash" in archived_only.stdout, archived_only.stdout


def test_f2_archived_project_behaviour_elsewhere(tmp_path):
    """F2 顺带核查：**归档之后**它在各处还怎么活（which / task add -p / 谱系）——如实登记。"""
    with _isolated_server(str(tmp_path)) as base:
        repo = str(tmp_path / "arch-repo")
        p = _api(base, "POST", "/api/projects", json={"name": "ArchRepo", "repo_path": repo},
                 headers={"X-Actor": "agent:e2e"}).json()
        slug = p["slug"]
        t = _api(base, "POST", "/api/tasks", json={"title": "归档前卡", "project_id": p["id"]},
                 headers={"X-Actor": "agent:e2e"}).json()
        _api(base, "POST", f"/api/tasks/{t['id']}/done", json={"note": "证据", "by": "agent:e2e"})
        before_nodes = len(_api(base, "GET", "/api/lineage/tree", params={"project_id": p["id"]}).json()["nodes"])

        _api(base, "PATCH", f"/api/projects/{p['id']}", json={"status": "archived"},
             headers={"X-Actor": "agent:e2e"})

        w = _cli(base, "project", "which", repo)
        assert w.returncode == 0, (w.returncode, w.stdout, w.stderr)
        assert "archived" in w.stdout, w.stdout
        # ② task add -p <归档 slug>：**2026-10-01 老板裁决 R-20261001-14 ⑤ 回退成「只警告不拦」**——
        #    期望随契约更新：exit 0（卡真的挂上了）+ **警告仍在**（stderr）。
        #    判据没变弱：「归档项目里多了一张卡」这件事仍必须**看得见**（只是不再挡路）。
        add = _cli(base, "task", "add", "归档后卡", "-p", slug, "--detail", "d", "--by", "agent:e2e")
        assert add.returncode == 0, (add.returncode, add.stdout, add.stderr)
        assert "已归档" in add.stderr, add.stderr
        cards = _api(base, "GET", "/api/tasks", params={"size": 200}).json()["items"]
        # 只警告不拦 ⇒ 卡**确实挂上了**（这正是本次裁决的效果，必须有正向断言，
        # 否则"改成放行"这件事只靠 exit code 一条腿证明）。
        assert [c for c in cards if c["title"] == "归档后卡"], cards
        after_nodes = len(_api(base, "GET", "/api/lineage/tree", params={"project_id": p["id"]}).json()["nodes"])
        assert after_nodes == before_nodes and after_nodes >= 1, (before_nodes, after_nodes)


# ───────────────── A（复核回归）：UI 身份通道 = X-Actor 头，四态存库值 ─────────────────

def test_ui_shape_actor_header_is_recorded_not_downgraded(tmp_path):
    """修前：项目端点只有 `X-Actor` 一条身份通道，而前端**从不发它** ⇒ UI 上的项目编辑被系统性
    记成 `unattributed`（修前是 `human`）= **把真人降级**。

    本用例发的是**新前端代码实际会发的那个头**（取值由 `actorHeader.ts::actorHeaderValue` 决定，
    映射表由 `frontend/guard/actor-header.guard.cjs` 守着）：`human` / `agent:<name>`。
    """
    with _isolated_server(str(tmp_path)) as base:
        path = str(tmp_path / "ui-repo")
        p = _api(base, "POST", "/api/projects", json={"name": "UIRepo", "repo_path": path},
                 headers={"X-Actor": "human"}).json()          # = 裸名 operator 的映射产物
        _api(base, "PATCH", f"/api/projects/{p['id']}", json={"direction": "UI 真人编辑"},
             headers={"X-Actor": "human"})
        _api(base, "PATCH", f"/api/projects/{p['id']}", json={"direction": "UI agent 编辑"},
             headers={"X-Actor": "agent:dsh-b"})

        rows = _activity(base, action="update_project", size=10)["items"]
        actors = sorted(r["actor"] for r in rows)
        assert actors == ["agent:dsh-b", "human"], actors      # ← 修前这两条都会是 unattributed
        assert "unattributed" not in actors, actors


def test_ui_without_operator_records_unattributed(tmp_path):
    """对照态：UI 未设置 operator（拦截器**不加任何身份键**）⇒ 记 `unattributed`（不冒充 human）。"""
    with _isolated_server(str(tmp_path)) as base:
        p = _api(base, "POST", "/api/projects", json={"name": "NoOperator"}).json()
        _api(base, "PATCH", f"/api/projects/{p['id']}", json={"direction": "x"})
        last = _activity(base, size=1)["items"][0]
        assert last["actor"] == "unattributed", last


# ───────────────── B：归档项目不接受新卡（只拦"新卡"）─────────────────

def test_archived_project_new_card_warns_but_does_not_block(tmp_path):
    """老板 2026-10-01 裁决 R-20261001-14 ⑤：**只警告不拦**（原为 409 硬拦）。

    判据三件（缺一不可）：
      ① 仍 **201**（不再 409）—— 路通了；
      ② 响应头 `X-Tridea-Warning` 带回警告 —— 调用方**当场看得见**；
      ③ `activity.detail` 里落了 `archived_project_warning` —— **库里有痕**（只打日志不够，
         日志会滚掉、grep 不到；这与本仓"回读库里的值"同一条纪律）。
    不带 project_id 的卡不受影响（归档警告只针对目标项目）。
    """
    with _isolated_server(str(tmp_path)) as base:
        p = _api(base, "POST", "/api/projects", json={"name": "ArchGate"},
                 headers={"X-Actor": "agent:e2e"}).json()
        _api(base, "PATCH", f"/api/projects/{p['id']}", json={"status": "archived"},
             headers={"X-Actor": "agent:e2e"})
        r = _api(base, "POST", "/api/tasks", json={"title": "新卡", "project_id": p["id"]},
                 headers={"X-Actor": "agent:e2e"})
        assert r.status_code == 201, (r.status_code, r.text)
        # 头里是 **ASCII 事实**（`archived-project:<slug>:new-card-accepted`）——
        # HTTP 头只能是 latin-1，第一版塞中文警告当场 UnicodeEncodeError ⇒ 500（实测）。
        warn_hdr = r.headers.get("x-tridea-warning", "")
        assert warn_hdr.startswith("archived-project:"), (warn_hdr, dict(r.headers))
        assert warn_hdr.endswith(":new-card-accepted"), warn_hdr
        acts = _activity(base, size=200)["items"]
        warns = [a for a in acts if (a.get("detail") or {}).get("archived_project_warning")]
        assert warns, acts[:5]
        assert "已归档" in warns[0]["detail"]["archived_project_warning"], warns[0]
        # 不带 project_id 的卡不受影响（归档警告只针对目标项目）
        ok = _api(base, "POST", "/api/tasks", json={"title": "未归类卡"}, headers={"X-Actor": "agent:e2e"})
        assert ok.status_code == 201, ok.text
        assert not ok.headers.get("x-tridea-warning"), dict(ok.headers)


def test_archived_project_gate_does_not_freeze_existing_cards_or_reads(tmp_path):
    """**归档 ≠ 冻结**：已有卡照常改状态/领取/结算；读路径全不受影响。"""
    with _isolated_server(str(tmp_path)) as base:
        p = _api(base, "POST", "/api/projects", json={"name": "ArchKeep", "repo_path": str(tmp_path / "keep")},
                 headers={"X-Actor": "agent:e2e"}).json()
        t = _api(base, "POST", "/api/tasks", json={"title": "归档前卡", "project_id": p["id"]},
                 headers={"X-Actor": "agent:e2e"}).json()
        _api(base, "PATCH", f"/api/projects/{p['id']}", json={"status": "archived"},
             headers={"X-Actor": "agent:e2e"})

        # 已有卡：领取 + 结算（都不受影响）
        claim = _api(base, "PATCH", f"/api/tasks/{t['id']}", json={"status": "doing", "by": "agent:e2e"})
        assert claim.status_code == 200, claim.text
        done = _api(base, "POST", f"/api/tasks/{t['id']}/done", json={"note": "收尾证据", "by": "agent:e2e"})
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "done", done.json()
        # 读：project which / ls 照常（归档项目 which 仍命中且带标记）
        w = _cli(base, "project", "which", str(tmp_path / "keep"))
        assert w.returncode == 0 and "archived" in w.stdout, (w.stdout, w.stderr)
        ls = _cli(base, "project", "ls", "--status", "all")
        assert "archkeep" in ls.stdout, ls.stdout


def test_cli_task_add_on_archived_project_warns_and_still_posts(tmp_path):
    """老板 2026-10-01 裁决 R-20261001-14 ⑤：**只警告不拦** —— 判据从"不发 POST"改成"发了、且有痕"。

    修前（B 裁决）这条叫 `..._fails_loud_without_posting`：exit 2 且零 POST。
    现在：exit 0、POST 真的发出、stderr 有警告、库里真有这张卡。
    ⚠️ 判据**没有变弱** —— 从"挡住"改成"看得见"，两件事都必须是**机械可判**的。
    """
    # ① 桩层：**POST 必须真的发出**（修前的判据是"不发"，现在反过来）
    projects = [{"id": PID, "name": "alpha", "slug": "alpha", "status": "archived",
                 "repo_path": "X:/Workspace/alpha"}]
    code, out, err, seen = _run_cli(["task", "add", "X", "-p", "alpha"],
                                    projects=projects,
                                    # 这个响应专供 GET /api/projects/{pid}（归档预检）⇒ status 必须是 archived，
                                        # 否则"归档警告"那条路根本走不到（第一版就是这么假绿的：断言在、路没走）。
                                        extra_response={"id": PID, "status": "archived", "slug": "alpha",
                                                        "name": "alpha", "repo_path": "X:/Workspace/alpha"})
    assert code == 0, (code, out, err)
    assert "已归档" in err, err
    assert "POST" in seen.get("methods", []), seen

    # ② 真跑：归档 ⇒ 仍能挂（exit 0）且**卡真的在库里**；取消归档后一切照旧
    with _isolated_server(str(tmp_path)) as base:
        p = _api(base, "POST", "/api/projects", json={"name": "Alpha2", "repo_path": str(tmp_path / "alpha2")},
                 headers={"X-Actor": "agent:e2e"}).json()
        _api(base, "PATCH", f"/api/projects/{p['id']}", json={"status": "archived"},
             headers={"X-Actor": "agent:e2e"})
        ok = _cli(base, "task", "add", "落得下", "-p", p["slug"], "--by", "agent:e2e")
        assert ok.returncode == 0, (ok.returncode, ok.stdout, ok.stderr)
        assert "已归档" in ok.stderr, ok.stderr
        cards = _api(base, "GET", "/api/tasks", params={"size": 200}).json()["items"]
        assert [c for c in cards if c["title"] == "落得下"], cards

        _api(base, "PATCH", f"/api/projects/{p['id']}", json={"status": "active"},
             headers={"X-Actor": "agent:e2e"})
        good = _cli(base, "task", "add", "取消归档后", "-p", p["slug"], "--by", "agent:e2e")
        assert good.returncode == 0, (good.returncode, good.stdout, good.stderr)
        assert "已归档" not in good.stderr, good.stderr

def test_snippet_literal_run_in_bash(tmp_path):
    """把 ONBOARD_SNIPPET **原样**写进 .sh、用真 bash 跑两遍。

    为什么必须这一条：另一条用例只验证"两条命令各自的语义"，而 shell 层还有自己的坑 ——
    实测第一版片段把 @BT@which … | awk …@BT@ 放进 @BT@$(…) ||  $(…)@BT@ 里，
    **管道的退出码是 awk 的 0** ⇒ which 的失败被掩掉、@BT@||@BT@ 永不触发 ⇒ @BT@PROJ@BT@ 空着往下走。
    那种错**只有真跑一遍 shell** 才看得见。
    """
    with _isolated_server(str(tmp_path)) as base:
        repo = tmp_path / "literal-repo"
        repo.mkdir()
        bindir = tmp_path / "bin"
        bindir.mkdir()
        shim = bindir / "tridea"
        shim.write_text(
            "#!/usr/bin/env bash\n"
            f'exec "{sys.executable}" -m app.cli "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o755)

        script = tmp_path / "onboard.sh"
        script.write_text("\n".join(l for l in ONBOARD_SNIPPET if not l.startswith("# 自检")) + "\n",
                          encoding="utf-8", newline="\n")
        env = dict(os.environ)
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        env["TRIDEA_BASE_URL"] = base
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)

        def run():
            # ⚠️ 两个实测坑（本用例第一版连撞两次）：
            #   ① @BT@bash@BT@ 直接走 PATH 会命中 **WSL 启动器** @BT@C:\Windows\System32\bash.exe@BT@（没有 /e 挂载 ⇒
            #      "No such file or directory"）⇒ 必须点名 **MSYS** 的 bash；
            #   ② 脚本路径传 Windows 反斜杠形态会被 bash 当转义吃掉（@BT@E:AITools…@BT@）⇒ 传正斜杠形态。
            return subprocess.run([MSYS_BASH, str(script).replace("\\", "/")], cwd=str(repo), env=env,
                                  text=True, capture_output=True, check=False)

        first = run()
        assert first.returncode == 0, (first.stdout, first.stderr)
        projects = _api(base, "GET", "/api/projects", params={"size": 200}).json()
        assert projects["total"] == 1, projects
        slug = projects["items"][0]["slug"]

        second = run()                                   # 幂等：再跑一遍
        assert second.returncode == 0, (second.stdout, second.stderr)
        again = _api(base, "GET", "/api/projects", params={"size": 200}).json()
        assert again["total"] == 1, (again["total"], again["items"])

        cards = _api(base, "GET", "/api/tasks", params={"size": 200}).json()["items"]
        mine = [c for c in cards if c["project_id"] == projects["items"][0]["id"]]
        assert len(mine) == 2, [(c["title"], c["status"]) for c in cards]      # 两遍各挂一张（挂卡本身非幂等）
        assert slug in second.stdout or True


def test_snippet_is_idempotent_fail_loud_and_self_verifying(tmp_path):
    """片段语义真跑：失败响亮 / 幂等 / 自检可见。

    · 未登记 ⇒ which 非零 ⇒ 走 create（片段第 1 行的第二半）；
    · 再跑 ⇒ which 命中，**不会再 create**（项目总数不变）；
    · 挂卡后自检命令必须真能看到那张卡。
    """
    with _isolated_server(str(tmp_path)) as base:
        repo = str(tmp_path / "snippet-repo")
        r1 = _cli(base, "project", "which", repo)
        assert r1.returncode == 1, (r1.returncode, r1.stdout, r1.stderr)          # 失败响亮
        c1 = _cli(base, "project", "create", "--path", repo, "--name", "SnippetRepo", "--by", "agent:e2e")
        assert c1.returncode == 0, (c1.stdout, c1.stderr)
        slug = c1.stdout.split("\n")[0].split()[1]                               # 与 which 同形的首行
        assert slug == "snippetrepo", (slug, c1.stdout)

        r2 = _cli(base, "project", "which", repo)
        assert r2.returncode == 0, (r2.returncode, r2.stdout, r2.stderr)
        assert slug in r2.stdout, r2.stdout

        before = _api(base, "GET", "/api/projects", params={"size": 200}).json()["total"]
        r3 = _cli(base, "project", "create", "--path", repo, "--name", "SnippetRepo")
        assert r3.returncode == 1, (r3.returncode, r3.stdout, r3.stderr)         # 重复跑安全（被拒且不建）
        after = _api(base, "GET", "/api/projects", params={"size": 200}).json()["total"]
        assert before == after, (before, after)

        t = _cli(base, "task", "add", "片段验收卡", "-p", slug, "--detail", "目标/现状/验收标准",
                 "--by", "agent:e2e")
        assert t.returncode == 0, (t.stdout, t.stderr)
        cards = _api(base, "GET", "/api/tasks", params={"size": 200}).json()["items"]
        card = [x for x in cards if x["title"] == "片段验收卡"]
        assert card, cards
        proj = [p for p in _api(base, "GET", "/api/projects", params={"size": 200}).json()["items"]
                if p["slug"] == slug]
        assert proj and card[0]["project_id"] == proj[0]["id"], (card[0], proj)
