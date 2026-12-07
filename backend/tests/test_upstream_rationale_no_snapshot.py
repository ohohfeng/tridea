"""卡 138a2dd7（老板 2026-10-05 截图反馈）：**`rationale` 不得承载「世界现在的样子」**。

## 缺陷（实测，不是推测）

同一张卡（`b15a6a6b`）上有**三个互不一致的「检测时间」**：
```
卡面「检测于」            2026-10-06 02:53
rationale（详情里的）     2026-10-03T06:51:31   ← 与卡同生，之后再不更新
evidence.checked_at       2026-10-05T18:53:24   ← 每次巡检刷新
```
**根因**：同一事实存了两份，只有 `evidence` 那份会更新
（`_refresh_upstream_insight_evidence`，卡 a4b11383）。
⇒ **详情里那个检测时间是过期的** —— 不是显示问题，是数据模型问题。

## 判据（设计约束，不是风格偏好）

`rationale` 只承载「**为什么落这张卡**」（人写的判断，不随时间变）；
「**世界现在的样子**」（版本 / 时间 / URL / 项目名）一律只存 `evidence`（可刷新的那份）。

本文件钉住两件事：
· **R1**：`rationale` 里**不得出现**那几个会变的事实；
· **R2**：`evidence` **必须仍带着**它们（删干净了才算对 —— 否则是"把信息删了"而不是"去重"）。

★ **R2 是这条判据的关键**：只断言 R1 的话，把整段 rationale 删空、连 evidence 也删掉，
照样绿 —— 那等于把功能删了。两条必须成对。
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
    "import asyncio, sys\n"
    "sys.path.insert(0, r'@@BACKEND@@')\n"
    "import app.models\n"
    "from app.database import init_db, async_session\n"
    "async def main():\n"
    "    await init_db()\n"
    "    async with async_session() as db:\n"
    "@@BODY@@"
    "\nasyncio.run(main())\n"
)


def run_script(body: str) -> subprocess.CompletedProcess[str]:
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-rationale-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "r.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY = r"""
from app.models.project import Project
from app.models.insight import Insight
from app.services import upstream_jobs as uj
from sqlalchemy import select

p = Project(name="demo", slug="demo", repo_path="X:/Workspace/tridea",
            upstream_url="https://example.test/demo-upstream",
            upstream_known_version="dsh-v0.1.7-alpha.2")
db.add(p); await db.commit(); await db.refresh(p)
await uj._ensure_update_insight(db, p, "dsh-v9.9.9-test")
ins = (await db.execute(select(Insight))).scalars().first()
rat = ins.rationale or ""

# R1：rationale 不得承载会变的事实
# ⚠️ **探测与断言必须同集合**（复核者 CR-1 实测）：
#    修前这里探测 5 个 token，而父进程只断言其中 3 个 ⇒
#    把「· 项目：demo（demo）」「· 上游：https://…」塞回 rationale，
#    子进程明明打印 `R1 · 项目 PRESENT`，**测试仍 GREEN**（全量 1226 条也无人拦）。
#    ⇒ 那两个 token 此前**全仓无一条测试守着**。
R1_TOKENS = ("检测时间", "最新版本", "当前已知版本", "· 项目：", "· 上游：")
for bad in R1_TOKENS:
    print("R1", bad, "ABSENT" if bad not in rat else "PRESENT")

# R2：evidence 必须仍带着它们（否则是把信息删了，不是去重）
ev = [e for e in (ins.evidence or []) if isinstance(e, dict) and e.get("type") == "upstream"]
print("R2-COUNT", len(ev))
# ⚠️ **已知限界（复核者 #8 实测）**：本夹具是 **happy path** —— 生产上
#    39/62 张 `known_version` 为空、8/62 张 `local_version` 为空（**键在、值为 None**）。
#    本判据只验「键还在且非空」，**不验 None 值的形态**。要覆盖那种得另加夹具（未做）。
node = ev[0] if ev else {}
for key in ("checked_at", "latest_version", "known_version", "url", "local_version"):
    v = node.get(key)
    print("R2", key, "OK" if v else "MISSING")
"""


def test_rationale_has_no_mutable_facts_and_evidence_still_has_them():
    """R1（rationale 不带会变的事实）+ R2（evidence 仍带着）—— 两条必须成对。"""
    proc = run_script(BODY)
    assert_ok(proc, ctx="rationale/evidence 分工")
    out = proc.stdout
    # ★ 断言**逐字用同一个元组**（与 BODY 里的 R1_TOKENS 同集合）——
    #    两边各写一份就会再次漂移（CR-1 正是这么来的）。
    for bad in ("检测时间", "最新版本", "当前已知版本", "· 项目：", "· 上游："):
        assert f"R1 {bad} ABSENT" in out, (f"★ rationale 里仍有「{bad}」（会腐烂的快照）", out[-700:])
    assert "R2-COUNT 1" in out, ("evidence 里应有 1 个 upstream 节点", out[-700:])
    for key in ("checked_at", "latest_version", "known_version", "url", "local_version"):
        assert f"R2 {key} OK" in out, (f"★ evidence 丢了 {key} —— 这是「删信息」不是「去重」", out[-700:])