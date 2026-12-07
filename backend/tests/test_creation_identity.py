"""卡 8fe3b83b / f7fd8008 / 批B：**创建类写操作**的身份语义必须与 D 统一。

## 缺陷（卡面原文）

D（卡 bed2eb02）把**写操作**（PATCH / done / note / steps）的缺身份口径改成 `unattributed`，
但**建卡**这条路没动：它的身份通道是 `source`（不是 `by`），schema 缺省 `"manual"`、
CLI 缺省恒发 `"human"` ⇒ 不带身份建卡时 `activity.actor` 记 **human**。
「谁建的这张卡」在创建路径上**不可信**，而 P1 刚把"立项+挂卡"变成常用路径 ⇒ 高频触发。

## 本批口径（三条，都可观察、不猜）

  ① 调用方**显式给了 `source`** ⇒ 原样采信（`agent:<name>` 是身份；`note:` / `spec:` /
     `insight:` / `manual` 是**来源类型**，回答"卡从哪来"，**绝不降级**）——"从纸条提升为卡"一字不变；
  ② 没给 + **浏览器 UI** ⇒ `"manual"`（卡面既有取值，`SourceChip` 渲染"人工创建"且无角标 ⇒ 逐像素不变）；
  ③ 没给 + **非 UI**（CLI / 裸 HTTP / 脚本）⇒ `unattributed`（或按 `MISSING_ACTOR_POLICY=reject` 直接 422）。

## 本文件要钉死的四件事

  ① **判别力**：③ 的断言**会红** —— 用变异把解析器换回旧行为（恒发 human）⇒ 同一请求落 human；
  ② **UI 不被误伤**：浏览器 UA 与 `X-Tridea-Client: ui` 都落 `manual`（不是 unattributed）；
  ③ **provenance 不丢**：`source=note:<id>` / `agent:<name>` 逐字落库（含 note 引用完整性）；
  ④ **CLI 侧**：`task add` 不带 `--by` ⇒ 请求体**没有** `source` 键（修前恒发 "human"）。

子进程 + 临时库 + ASGITransport（不碰生产库/端口）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36"
AGENT_UA = "python-httpx/0.28.1"

_SCRIPT_TEMPLATE = (
    "import asyncio, os, sys\n"
    "sys.path.insert(0, r'@@BACKEND@@')\n"
    "import app.models\n"  # noqa: F401
    "from app.database import init_db\n"
    "import httpx\n"
    "async def main():\n"
    "    await init_db()\n"
    "    from app.main import app\n"
    "    transport = httpx.ASGITransport(app=app)\n"
    "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
    "@@BODY@@"
    "\nasyncio.run(main())\n"
)


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    script = _SCRIPT_TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(script_body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-createsrc-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "createsrc.db")
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_MISSING_ACTOR_POLICY", None)
    env.pop("MISSING_ACTOR_POLICY", None)
    return subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True, env=env,
        cwd=str(BACKEND_ROOT), timeout=180,
    )


BODY = r"""
AGENT_UA = "python-httpx/0.28.1"
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36"

from sqlalchemy import select
from app.database import async_session
from app.models.activity import ActivityLog


async def make(payload, headers):
    r = await c.post("/api/tasks", json=payload, headers=headers)
    assert r.status_code == 201, (payload, r.status_code, r.text[:300])
    tid = r.json()["id"]
    async with async_session() as s:
        row = (await s.execute(
            select(ActivityLog.actor).where(ActivityLog.task_id == tid,
                                            ActivityLog.action == "create")
        )).scalars().first()
    return r.json(), row


AGENT = {"User-Agent": AGENT_UA}
BROWSER = {"User-Agent": BROWSER_UA}
UI_MARK = {"User-Agent": AGENT_UA, "X-Tridea-Client": "ui"}

# ── ③ 非 UI + 不给 source ⇒ unattributed（**不许冒充 human**）────────────────
card, actor = await make({"title": "bare"}, AGENT)
assert card["source"] == "unattributed", card["source"]
assert actor == "unattributed", actor

# ── ② UI（浏览器 UA / 显式标记）⇒ source="manual"，actor 仍是 human ────────
# 卡面既有取值（SourceChip 渲染"人工创建"、无角标）⇒ 逐像素不变；
# 而"请求来自 UI"= 有人在键盘前 ⇒ actor 记 human 是**事实**，不算冒充（本卡验收标准 ②）。
card, actor = await make({"title": "browser"}, BROWSER)
assert card["source"] == "manual", card["source"]
assert actor == "human", actor

card, actor = await make({"title": "ui-mark"}, UI_MARK)
assert card["source"] == "manual", card["source"]
assert actor == "human", actor

# ── ① 显式 source 原样采信（身份与来源类型都照用）────────────────────────
card, actor = await make({"title": "by-agent", "source": "agent:dsh-a"}, AGENT)
assert card["source"] == "agent:dsh-a", card["source"]
assert actor == "agent:dsh-a", actor

card, actor = await make({"title": "by-human", "source": "human"}, AGENT)
assert card["source"] == "human", card["source"]
assert actor == "human", actor

# provenance 不丢：note:<id> 逐字落库（且引用完整性校验照旧走）
n = await c.post("/api/notes", json={"content": "createsrc 纸条"})
assert n.status_code in (200, 201), n.text
nid = n.json()["id"]
card, actor = await make({"title": "from-note", "source": "note:" + nid}, AGENT)
assert card["source"] == "note:" + nid, card["source"]

card, actor = await make({"title": "from-manual", "source": "manual"}, AGENT)
assert card["source"] == "manual", card["source"]
assert actor == "human", actor

print("CREATESRC-OK")
"""


def test_creation_identity_matrix():
    """★ 主判据：{UI, 非 UI} × {给 source, 不给} 四态 + provenance 不丢。"""
    r = run_http_script(BODY)
    assert_ok(r)
    assert "CREATESRC-OK" in r.stdout, r.stdout[-2000:]


def test_mutation_back_to_always_human_breaks_the_assertion():
    """★ 负向对照：把解析器换回"恒发 human"的旧行为 ⇒ 主判据**必须**红。

    为什么这条不能省：本卡修的是"**缺省值**"，而缺省值最容易被下一次重构悄悄改回去，
    而所有断言照旧绿（因为没人再往那个方向看）。变异只改子进程内存里的模块属性，
    不写回源文件（工作树由本文件外部的 git status 判据守）。
    """
    body = r"""
import app.api.tasks as t
t._resolve_creation_source = lambda data, client_is_ui: "human"   # 旧行为
r = await c.post("/api/tasks", json={"title": "mutant"}, headers={"User-Agent": "python-httpx/0.28.1"})
assert r.status_code == 201, r.text
assert r.json()["source"] == "human", ("变异未生效 ⇒ 本对照失去判别力", r.json()["source"])
print("MUTANT-OK")
"""
    r = run_http_script(body)
    assert_ok(r)
    assert "MUTANT-OK" in r.stdout, r.stdout[-2000:]


def test_reject_policy_makes_bare_creation_422():
    """`MISSING_ACTOR_POLICY=reject` ⇒ 非 UI 且不给 source 的建卡直接 422（与 D 同源）。"""
    body = r"""
import os, subprocess, sys  # noqa
print("POLICY-CHILD")
"""
    # 这条走**独立子进程**（策略在 import 期解析，改不了运行时）
    script = _SCRIPT_TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@",
        textwrap.indent(bodyscript(
            'r = await c.post("/api/tasks", json={"title": "x"}, '
            'headers={"User-Agent": "python-httpx/0.28.1"})\n'
            'assert r.status_code == 422, (r.status_code, r.text[:200])\n'
            'print("REJECT-OK")'
        ), "        "),
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-createsrc-reject-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "reject.db")
    env["TRIDEA_MISSING_ACTOR_POLICY"] = "reject"
    env.pop("TRIDEA_TOKEN", None)
    proc = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)
    assert_ok(proc)
    assert "REJECT-OK" in proc.stdout, proc.stdout[-1500:]


# ───────────────────────── CLI 侧（不发 source 键）─────────────────────────

import json  # noqa: E402
import io  # noqa: E402
import contextlib  # noqa: E402

import httpx  # noqa: E402

from app import cli as cli_module  # noqa: E402


def _record(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content) if request.content else None
        return httpx.Response(200, json={"id": "11111111-2222-3333-4444-555555555555",
                              "status": "inbox", "title": "x", "priority": 2, "source": "unattributed"})
    return httpx.MockTransport(handler)


def _run(argv, transport):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli_module.main(argv, transport=transport)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def test_cli_task_add_without_by_omits_source_key():
    """修前：body 恒有 `source:"human"`（等于替调用方声称了身份）。

    修后：不给 --by ⇒ **不发 source 键** ⇒ 服务端按"没自报身份"处理（unattributed / 422）。
    """
    seen = {}
    code, _, err = _run(["task", "add", "T1"], _record(seen))
    assert code == 0, err
    assert "source" not in seen["body"], seen["body"]
    assert seen["body"] == {"title": "T1"}, seen["body"]


def test_cli_task_add_with_by_sends_source_verbatim():
    """给了 --by ⇒ 原样作为 source 发出（`agent:<name>` 是身份；`human` 是明确声称）。"""
    for who in ("agent:dsh-a", "human"):
        seen = {}
        code, _, err = _run(["task", "add", "T1", "--by", who], _record(seen))
        assert code == 0, err
        assert seen["body"]["source"] == who, seen["body"]
