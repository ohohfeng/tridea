"""卡 cf0dbd86（入口面 F-09）：**纸条软删此前不可恢复**。

## 缺陷（实测）

`NoteUpdate`（`schemas/note.py`）**没有 `is_active`**、**没有 restore 端点**；
全库 **25 条软删，其中 23 条从未被消费**。口径是它们**能读回**（`?active_only=false`）
但**不能复活** —— 而默认读路径 `active_only=true` 让它们等于消失。

**影响**：纸条是"进料口"：误删/误判后无法恢复，只能重投 —— 而重投**丢原 id 与判定痕迹**。

## 判据（R1-R7，全部走真 HTTP）

| # | 判据 | 期望 |
| R1 | 未删就恢复（不许静默成功） | 409 |
| R2 | 删除 | 204 |
| R3 | 删除后默认读路径看不到 | 不可见 |
| R4 | 恢复 | 200 |
| R5 | 恢复后回到默认读路径（active_only=true 可见） | 可见 |
| R6 | 再恢复（幂等语义：不是"成功"） | 409 |
| R7 | 不存在的 id（不是 500/静默） | 404 |

R3 与 R5 必须成对：只断言 R5（恢复后可见）的话，
把 restore 实现成"什么都不做"照样绿 —— 因为纸条从来没消失过（R3 会红）。
R3 保证确实消失了，R5 保证确实回来了。

## 与 delete 的对称性

`restore_note` 也进 `HIGH_RISK_ACTIONS`（把已消失的数据放回可见面，与删数据同量级）
⇒ 服务端要求持租约。但级联作废的 combo 不自动复活 —— 那是另一个决定（刻意不对称）。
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

_TEMPLATE = (
    "import asyncio, os, sys\n"
    "sys.path.insert(0, r'@@BACKEND@@')\n"
    "import app.models\n"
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


def run_http(script_body: str) -> subprocess.CompletedProcess[str]:
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(script_body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-restore-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "r.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}


async def visible(nid):
    lst = (await c.get("/api/notes", params={"active_only": "true"})).json()
    return any(x["id"] == nid for x in lst["items"])


n = (await c.post("/api/notes", json={"content": "恢复测试", "author": "human"}, headers=AGENT)).json()
nid = n["id"]

# R1：未删就恢复 -> 409
r = await c.post(f"/api/notes/{nid}/restore", headers=AGENT)
print("R1", r.status_code)

# R2/R3：删掉，且默认读路径确实看不到
r = await c.delete(f"/api/notes/{nid}", headers=AGENT)
print("R2", r.status_code)
print("R3-VISIBLE", await visible(nid))

# R4/R5：恢复，且回到默认读路径
r = await c.post(f"/api/notes/{nid}/restore", headers=AGENT)
print("R4", r.status_code)
print("R5-VISIBLE", await visible(nid))
print("R5-IS-ACTIVE", r.json().get("is_active"))

# R6：再恢复 -> 409
r = await c.post(f"/api/notes/{nid}/restore", headers=AGENT)
print("R6", r.status_code)

# R7：不存在的 id -> 404
r = await c.post("/api/notes/00000000-0000-0000-0000-000000000000/restore", headers=AGENT)
print("R7", r.status_code)
"""


def test_soft_deleted_note_can_be_restored():
    """R1-R7 —— 见文件头（R3 与 R5 必须成对）。"""
    proc = run_http(BODY)
    assert_ok(proc, ctx="纸条软删恢复")
    out = proc.stdout
    assert "R1 409" in out, ("未删就恢复必须 409（不许静默成功）", out[-800:])
    assert "R2 204" in out, ("删除应 204", out[-800:])
    assert "R3-VISIBLE False" in out, ("删掉后默认读路径不该还能看到（否则 R5 是空转）", out[-800:])
    assert "R4 200" in out, ("恢复应 200", out[-800:])
    assert "R5-VISIBLE True" in out, ("恢复后必须回到默认读路径", out[-800:])
    assert "R5-IS-ACTIVE True" in out, ("恢复后 is_active 应为 true", out[-800:])
    assert "R6 409" in out, ("重复恢复应 409（不是静默成功）", out[-800:])
    assert "R7 404" in out, ("不存在的 id 应 404", out[-800:])
