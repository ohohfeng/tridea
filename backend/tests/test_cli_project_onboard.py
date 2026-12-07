"""P1 立项闭环最小集（卡 p1-onboard）：`project ls/which/create`。

背景（闭环审计 §3.2）：全球 AGENTS.md 已写「开工前先『立项 + 挂卡』」，但它在 CLI 上**不可执行**：
  ① `project` 只有 ls/archive、**没有 create**；
  ② `project ls` 不显示 `repo_path` ⇒ 人不知道"这个目录属于哪个项目"；
  ③ `POST /api/projects` 撞名**不 409**、而是**静默加后缀**（`projects.py::_unique_slug`）
     ⇒ 幂等**不能**建立在 create 上。
最小集把纪律落成三步：**`which`（查）→ `create --path`（登记）→ `task add -p <slug>`（挂卡）**。

⚠️ 本文件刻意**不**用 query 过滤实现 which：本仓有"未知 query 参数被静默忽略"的坑（F4，卡 d50be7be）——
`?repo_path=…` 实测返回全部 19 条。判据在客户端（纯函数 `_which_candidates`），有专门用例钉它。
"""

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_module  # noqa: E402

#: 夹具项目清单（形态照生产：18 条互不嵌套 + 1 条没有 repo_path）
P_TRIDEA = {"id": "d6e990ec-0e31-4bb8-ac82-8720e2c1edec", "name": "tridea", "slug": "tridea",
            "status": "active", "repo_path": "X:/Workspace/tridea"}
P_BILI = {"id": "aaaaaaaa-1111-2222-3333-444444444444", "name": "BiliVision", "slug": "bilivision",
          "status": "active", "repo_path": "X:\\Workspace\\BiliVision"}          # 反斜杠形态（库里真有）
P_NEST = {"id": "bbbbbbbb-1111-2222-3333-444444444444", "name": "AI-root", "slug": "ai-root",
          "status": "active", "repo_path": "X:/Workspace"}                        # 故意嵌套，测"取最长"
P_DUP = {"id": "cccccccc-1111-2222-3333-444444444444", "name": "tridea-dup", "slug": "tridea-dup",
         "status": "active", "repo_path": "X:/Workspace/TRIDEA/"}                 # 归一化后与 P_TRIDEA 等长 ⇒ 歧义
P_NOPATH = {"id": "dddddddd-1111-2222-3333-444444444444", "name": "CLIRepo", "slug": "clirepo",
            "status": "active", "repo_path": None}

NESTED_ONLY = [P_TRIDEA, P_BILI, P_NOPATH]                    # 无嵌套、无重复：常规匹配
WITH_NEST = [P_TRIDEA, P_BILI, P_NEST, P_NOPATH]              # 加一条父级目录 ⇒ 测最长前缀
WITH_DUP = [P_TRIDEA, P_DUP, P_NOPATH]                        # 归一化后等长 ⇒ 测歧义


def PID_OF(path: str) -> str:
    """从 /api/projects/{id} 里取 id（archive 的响应要带 id）。"""
    return path.rstrip("/").split("/")[-1]


def _run(argv, projects=None, post_response=None):
    """跑一次 CLI（MockTransport），返回 (exit_code, stdout, stderr, seen)。"""
    seen: dict = {}
    plist = NESTED_ONLY if projects is None else projects

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        seen["headers"] = dict(request.headers)
        if request.content:
            try:
                seen["body"] = json.loads(request.content)
            except Exception:
                seen["body"] = None
        if request.url.path == "/api/projects" and request.method == "GET":
            return httpx.Response(200, json={"items": plist, "total": len(plist), "page": 1, "size": 200})
        if request.url.path == "/api/projects" and request.method == "POST":
            body = json.loads(request.content) if request.content else {}
            return httpx.Response(201, json=dict((post_response or {}), **{
                "id": "eeeeeeee-1111-2222-3333-444444444444",
                "slug": body.get("slug") or "new-proj",
                "name": body.get("name"),
                "repo_path": body.get("repo_path"),
                "status": body.get("status") or "active",
            }))
        if request.url.path.startswith("/api/projects/"):
            # archive：PATCH /api/projects/{id}
            return httpx.Response(200, json={"id": PID_OF(request.url.path), "status": "archived", "name": "x"})
        if request.url.path.startswith("/api/tasks"):
            return httpx.Response(201, json={"id": "99999999-9999-9999-9999-999999999999", "status": "inbox"})
        return httpx.Response(404, json={"detail": "unexpected " + request.url.path})

    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli_module.main(argv, transport=httpx.MockTransport(handler))
        except SystemExit as e:                     # CliError 是 SystemExit 子类
            code = int(e.code or 0)
    return code, out.getvalue(), err.getvalue(), seen


# ───────────────────────── ① project ls 增列 repo_path ─────────────────────────

def test_ls_shows_repo_path_slug_and_stays_read_only():
    code, out, err, seen = _run(["project", "ls"])
    assert code == 0, err
    assert seen["method"] == "GET" and seen["path"] == "/api/projects"
    assert "X:/Workspace/tridea" in out, out                     # ← 本卡的核心：此前 CLI 从不显示它
    assert "X:\\Workspace\\BiliVision" in out, out                # 反斜杠形态原样显示（不猜、不改写）
    assert "tridea" in out and "total=" in out, out


def test_ls_json_passes_through_unchanged():
    code, out, err, _ = _run(["project", "ls", "--json"])
    assert code == 0, err
    data = json.loads(out)
    assert {p["slug"] for p in data["items"]} == {"tridea", "bilivision", "clirepo"}


# ───────────────────────── ② project which（纯读）─────────────────────────

@pytest.mark.parametrize("path", [
    "X:/Workspace/tridea",                 # 精确
    "X:/Workspace/tridea/",                # 尾斜杠
    "X:\\Workspace\\tridea",               # 反斜杠
    "X:/Workspace/TRIDEA",                 # 大小写混写
    "X:/Workspace/tridea/backend/app",     # **子目录**必须命中
])
def test_which_hits_各种写法(path):
    code, out, err, seen = _run(["project", "which", path])
    assert code == 0, (path, code, err)
    assert "d6e990ec" in out and "tridea" in out, out
    assert "tridea task add -p tridea" in out, out        # 闭环指路
    assert seen["path"] == "/api/projects"


def test_which_does_not_rely_on_query_filtering_f4():
    """F4 陷阱：本仓"未知 query 参数被静默忽略" ⇒ which **必须**在客户端匹配。

    判据（两条都要）：
      ① 请求里**不出现** `repo_path` 参数（不把正确性寄托在服务端过滤上）；
      ② 服务端**忽略一切过滤**、每次返回全集时，which 仍给出唯一正确命中。
    """
    code, out, _err, seen = _run(["project", "which", "X:/Workspace/tridea/backend"])
    assert code == 0, out
    assert "repo_path" not in seen["params"], seen["params"]
    assert set(seen["params"]) <= {"q", "status", "size", "page"}, seen["params"]


def test_which_sibling_directory_is_not_a_hit():
    """`X:/Workspace/tridea2` **不**能命中 `X:/Workspace/tridea`（前缀必须落在路径边界上）。"""
    code, out, err, _ = _run(["project", "which", "X:/Workspace/tridea2"])
    assert code == 1, (code, out, err)                   # 响亮失败，不是静默命中
    assert "没有匹配到任何已登记项目" in err, err


def test_which_prefers_longest_prefix_when_repos_nest():
    """嵌套登记时取**最长**前缀（今天生产 18 条不嵌套，但判据不能只对今天成立）。"""
    code, out, err, _ = _run(["project", "which", "X:/Workspace/tridea/backend"], projects=WITH_NEST)
    assert code == 0, err
    assert "d6e990ec" in out and "ai-root" not in out, out


def test_which_ambiguous_lists_candidates_and_fails_loud():
    """归一化后等长并列 ⇒ **列候选 + 非零退出**，绝不替用户猜。"""
    code, out, err, _ = _run(["project", "which", "X:/Workspace/tridea/x"], projects=WITH_DUP)
    assert code == 2, (code, out, err)
    assert "无法分出最长" in err, err
    assert "tridea-dup" in err and "tridea" in err, err      # 两个候选都列出来


def test_which_not_found_mentions_projects_without_repo_path():
    """无命中要**响亮失败**，并且把"没有 repo_path 的项目"说清楚（CLIRepo 形态）——不能让人以为是路径写错。"""
    code, out, err, _ = _run(["project", "which", "X:/Workspace/nope"])
    assert code == 1, (code, out, err)
    assert "clirepo" in err and "没有填 repo_path" in err, err
    assert "project create --path" in err, err               # 指路到第 3 步


def test_which_rejects_container_side_path():
    """只接**宿主侧**路径：容器视角 `/host-ai` 要响亮拒绝并给出映射关系。"""
    code, out, err, _ = _run(["project", "which", "/host-ai/AI/tridea"])
    assert code == 2, (code, out, err)
    assert "/host-ai" in err and "X:/Workspace" in err, err


# ───────────────────────── ③ project create --path ─────────────────────────

def test_create_posts_repo_path_and_prints_next_step():
    code, out, err, seen = _run(["project", "create", "--path", "X:/Workspace/newrepo", "--name", "NewRepo",
                                 "--by", "agent:e2e"])
    assert code == 0, err
    assert seen["method"] == "POST" and seen["path"] == "/api/projects"
    assert seen["body"] == {"name": "NewRepo", "repo_path": "X:/Workspace/newrepo"}, seen["body"]
    assert seen["headers"].get("x-actor") == "agent:e2e", seen["headers"]   # 项目端点身份走头
    assert "task add -p" in out, out


def test_create_defaults_name_to_path_basename_and_normalizes_separators():
    code, _out, err, seen = _run(["project", "create", "--path", "X:\\Workspace\\newrepo\\"])
    assert code == 0, err
    assert seen["body"] == {"name": "newrepo", "repo_path": "X:/Workspace/newrepo"}, seen["body"]


def test_create_refuses_when_path_already_registered_and_sends_no_post():
    """**幂等不能建立在 create 上**（撞名不 409、只静默加后缀）⇒ 命中即拒绝，且**一个 POST 都不许发**。

    ⚠️ P2-F1 之后判据收窄为「**归一化后相等**」：这里必须用**相等**路径（`X:/Workspace/TRIDEA/`），
    而不是子目录 —— 子目录是**合法嵌套**（见 `test_f1_nested_path_is_allowed_but_equal_path_is_refused`）。
    """
    code, out, err, seen = _run(["project", "create", "--path", "X:/Workspace/TRIDEA/", "--name", "X"])
    assert code == 1, (code, out, err)
    assert seen.get("method") == "GET", seen                 # 只有前置查询，没有写
    assert "已登记" in err and "tridea" in err, err
    assert "不重复建项目" in err, err


def test_create_ambiguous_path_sends_no_post():
    # P2-F1：歧义只在**归一化后相等**的多条登记上出现（同一路径被两个项目登记 = 存量脏数据）
    code, out, err, seen = _run(["project", "create", "--path", "X:/Workspace/tridea/", "--name", "X"],
                                projects=WITH_DUP)
    assert code == 2, (code, out, err)
    assert seen.get("method") == "GET", seen


def test_create_rejects_container_path():
    code, _out, err, seen = _run(["project", "create", "--path", "/host-ai/AI/x", "--name", "X"])
    assert code == 2, err
    assert "宿主侧" in err, err
    assert "method" not in seen or seen["method"] == "GET", seen


def test_create_requires_path_flag():
    with pytest.raises(SystemExit) as ei:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            cli_module.main(["project", "create", "--name", "X"], transport=httpx.MockTransport(
                lambda r: httpx.Response(500)))
    assert int(ei.value.code or 0) == 2


# ───────────────── ④ 项目引用的四态（slug / 前缀 / 完整 uuid / 不存在）─────────────────
# 三个命令里 `-p` 出现在闭环第 3 步（task add -p）与 archive；四态在这里钉死，
# 因为 **which 的输出就是给人复制的**（它打印 `[id[:8]]` 前缀）——复制粘贴必须能用。

@pytest.mark.parametrize("ref", [
    "tridea",                                       # slug
    "d6e990ec",                                     # 8 位 id 前缀（= project ls/which 打印的形态）
    "d6e990ec-0e31-4bb8-ac82-8720e2c1edec",         # 完整 uuid
])
def test_project_ref_three_positive_forms_resolve(ref):
    code, _out, err, seen = _run(["project", "archive", ref, "--by", "agent:e2e"])
    assert code == 0, (ref, code, err)
    assert seen["path"] == f"/api/projects/{P_TRIDEA['id']}", seen["path"]


def test_project_ref_unknown_fails_loud():
    code, _out, err, seen = _run(["project", "archive", "deadbeef"])
    assert code == 2, (code, err)
    assert "不存在" in err, err
    assert seen.get("method") == "GET", seen          # 解析失败 ⇒ 不发 PATCH


# ───────────────── ⑤ 三步闭环真跑（真 CLI → 真 app，独立库 + 真端口）─────────────────

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


_CLOSED_LOOP_SERVER = '''
    import uvicorn
    import app.models  # noqa: F401
    from app.database import init_db
    import asyncio
    asyncio.run(init_db())
    from app.main import app
    uvicorn.run(app, host="127.0.0.1", port=int(__import__("os").environ["PORT"]), log_level="warning")
'''


@contextlib.contextmanager
def _isolated_server(tmpdir: str):
    port = _free_port()
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(Path(tmpdir) / "loop.db")
    env["PORT"] = str(port)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    proc = subprocess.Popen([sys.executable, "-c", textwrap.dedent(_CLOSED_LOOP_SERVER)],
                            cwd=str(BACKEND_ROOT),
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    # ⚠️ **必须持续抽走子进程的输出**（实测踩过）：用 `PIPE` 却不读 ⇒ 管道缓冲区（~64KB）写满后
    # 子进程**阻塞在写日志上**、服务永远起不来（表现为"进程活着但 30s 没就绪"）。
    # 在 reject 模式（MISSING_ACTOR_POLICY=reject）下调度器会连续刷错误日志 ⇒ 光速撞上这个坑。
    out_lines: list[str] = []
    reader = threading.Thread(target=lambda: [out_lines.append(ln) for ln in proc.stdout], daemon=True)
    reader.start()
    tail = lambda: "".join(out_lines[-40:])          # noqa: E731
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            if proc.poll() is not None:
                raise AssertionError("服务起不来：" + tail())
            try:
                # ⚠️ trust_env=False：本槽位的 no_proxy 可能被还原成含 `[::1]` 的值，
                # 那会让 httpx 0.28.1 **构造客户端就崩**（InvalidURL），健康检查永远失败
                # ⇒ 表现为"服务 30s 内没就绪"（而进程其实好好的）。健康检查不该走代理，一律关掉。
                if httpx.get(base + "/api/health", timeout=2.0, trust_env=False).status_code == 200:
                    break
            except Exception:
                time.sleep(0.25)
        else:
            raise AssertionError("服务 30s 内没就绪；子进程输出尾部：\n" + tail())
        yield base
    finally:
        proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass


def _cli(base: str, *argv, **kw) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["TRIDEA_BASE_URL"] = base
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([sys.executable, "-m", "app.cli", *argv], cwd=str(BACKEND_ROOT),
                          env=env, text=True, capture_output=True, check=False, **kw)


def test_closed_loop_which_then_create_then_task_add(tmp_path):
    """纪律三步真跑：`which`（无 ⇒ 失败）→ `create --path` → `task add -p <slug>`。

    断言**结果**（卡真的挂到新项目上），不是"命令没报错"。
    """
    with _isolated_server(str(tmp_path)) as base:
        missing = str(tmp_path / "fresh-repo")
        # 第 1 步：which ⇒ 无命中（响亮失败，exit 1）
        r1 = _cli(base, "project", "which", missing)
        assert r1.returncode == 1, (r1.returncode, r1.stdout, r1.stderr)

        # 第 2 步：create
        r2 = _cli(base, "project", "create", "--path", missing, "--name", "FreshRepo", "--by", "agent:e2e")
        assert r2.returncode == 0, (r2.stdout, r2.stderr)
        created = json.loads(_cli(base, "project", "ls", "--json", "--size", "200").stdout)
        row = [p for p in created["items"] if p["repo_path"] and p["repo_path"].lower().endswith("fresh-repo")]
        assert row, created
        slug = row[0]["slug"]

        # 第 2 步幂等：再跑一次必须**拒绝**（且项目数不变）
        r2b = _cli(base, "project", "create", "--path", missing, "--name", "FreshRepo")
        assert r2b.returncode == 1, (r2b.returncode, r2b.stdout, r2b.stderr)
        again = json.loads(_cli(base, "project", "ls", "--json", "--size", "200").stdout)
        assert again["total"] == created["total"], (again["total"], created["total"])

        # which 现在命中（子目录也命中）
        r3 = _cli(base, "project", "which", missing + "/backend")
        assert r3.returncode == 0 and slug in r3.stdout, (r3.returncode, r3.stdout, r3.stderr)

        # 第 3 步：挂卡到该 slug（**闭环的落点**）
        r4 = _cli(base, "task", "add", "闭环验收卡", "-p", slug, "--detail", "目标/现状/验收标准",
                  "--by", "agent:e2e")
        assert r4.returncode == 0, (r4.stdout, r4.stderr)
        tasks = httpx.get(base + "/api/tasks", params={"size": 200}, timeout=10).json()
        card = [t for t in tasks["items"] if t["title"] == "闭环验收卡"]
        assert card and card[0]["project_id"] == row[0]["id"], card
