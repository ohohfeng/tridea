"""人工基线陈旧度统计的只读契约。

合成项目 demo-app 的本机 tag 为 v2.0.0、人工基线为 v1.0.0 时，
统计应提示基线与本机 tag 不一致，供人工复核。

判据：
· B1：baseline_stale.total 等于人工基线与本机 tag 不同的项目数。
· B2：items 同时包含两个值，以便定位并复核差异。
· B3：只度量、不改数据；端点不得改写任何 upstream_known_version。

隔离实例 + 真 HTTP。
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
    tmp = tempfile.mkdtemp(prefix="tridea-baseline-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "b.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY = r"""
AGENT = {"User-Agent": "python-httpx/0.28.1"}
from app.models.project import Project
from app.models.insight import Insight
from app.database import async_session
from sqlalchemy import select


async def mk(slug, known, tag):
    # 造一个项目 + 一张带 upstream evidence 的建议卡（含 known/local_tag）
    async with async_session() as db:
        p = Project(name=slug, slug=slug, upstream_known_version=known)
        db.add(p); await db.flush()
        # ⚠️ **evidence 里的 known_version 故意写成一个"冻结的旧值"**（`__STALE_EVIDENCE__`）——
        #    因为真实数据就是这样：`_refresh_upstream_insight_evidence` **不刷新它**
        #    （它是"人的决定"，只由人改）。
        #    ★ 这一条是**关键夹具**：若实现去读 evidence 而不是 project 表，
        #    下面 B1 会算出 3 个而不是 1 个 —— **我自己第一版就是这么错的**（实测：
        #    把 A 的基线改对了，体检仍报它过期）。
        db.add(Insight(kind="optimize", writer="agent:upstream-check", title=f"「{slug}」上游有新版本",
                       rationale="r", confidence=1.0, model="m",
                       evidence=[{"type": "upstream", "project_slug": slug,
                                  "known_version": "__STALE_EVIDENCE__", "local_tag": tag}]))
        await db.commit()


# ① 落后（known != tag）② 一致 ③ 无 local_tag（不可判定，不该计入）
await mk("proj-stale", "v1.0.0", "v2.0.0")
await mk("proj-ok", "v1.0.0", "v1.0.0")
await mk("proj-unknown", "v1.0.0", "")

j = (await c.get("/api/tasks/stats")).json()
b = j["baseline_stale"]
print("B1-TOTAL", b["total"])
print("B2-SLUGS", [it["project"] for it in b["items"]])
print("B2-HAS-BOTH", all(it.get("known_version") and it.get("local_tag") for it in b["items"]))

# B3：只度量、不改数据
async with async_session() as db:
    rows = (await db.execute(select(Project))).scalars().all()
    print("B3-KNOWN", sorted(p.upstream_known_version for p in rows))
"""


def test_baseline_stale_is_measured_and_never_rewritten():
    """B1/B2/B3 —— 见文件头。"""
    proc = run_http(BODY)
    assert_ok(proc, ctx="基线过期体检")
    out = proc.stdout
    assert "B1-TOTAL 1" in out, ("★ 只该报「proj-stale」一个（一致的不算、不可判定的不算）", out[-800:])
    assert "B2-SLUGS ['proj-stale']" in out, ("items 应含具体项目", out[-800:])
    assert "B2-HAS-BOTH True" in out, ("每项两个值都要在（否则看不出该复核哪个）", out[-800:])
    # ★ B3：基线是人的决定，软件不得改写
    assert "B3-KNOWN ['v1.0.0', 'v1.0.0', 'v1.0.0']" in out, (
        "★ 端点改动了 upstream_known_version（基线是人的决定，不许自动改写）", out[-800:]
    )
