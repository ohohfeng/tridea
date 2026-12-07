"""卡 3d3464b9 的 CR（自审角度 lease 的复核发现，2026-10-07）：**卡片永久冻结在旧基线**。

## 缺陷（实测，生产）

同一张上游卡上**两处口径分叉**：
```
latest_compare_url  → .../compare/dsh-v0.2.0-rc.2...dsh-v0.2.1-alpha.1   ← 活值 ✓
evidence.known_version → dsh-v0.1.7-alpha.2                              ← 冻结值 ✗
```
根因：`known_version` 全仓**只有一处写入**（落卡那刻），刷新函数**明确排除**它
（纪律：「绝不动的：known_version（人的决定）」）⇒ **人改了基线，卡片不跟随**。
老板看到「本机 0.2.0-rc.2 vs 基线 0.1.7-alpha.2」并排而困惑 —— 就是这个。

## 修法：**读时注入活值**（而不是写时同步）

那条纪律的**本意**是「自动化不该替人做判断」—— 而**读取时用当前档案值**不是替人做判断，
是**如实反映档案**（档案本身就是人写的）。且 `compare_url` **已经在用活值** ⇒ 本修法与既有行为一致。

## 判据（B1/B2/B3）

· **B1** 档案基线改了 ⇒ **读路径**报新值；
· **B2 ★ 成对**：**库里仍是冻结值**（只读注入，**不落库**）—— 防止"顺手写回"破坏那条纪律；
· **B3** 与 `compare_url` 的口径**一致**（同一张卡两处不再分叉）。

★ **B1 与 B2 必须成对**：只断言 B1（"读到新值"）的话，**写回库里**也能让它绿 ——
而写回正是那条纪律禁止的（会改人的决定）。B2 保证"显示用活值、存储留快照"。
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
    tmp = tempfile.mkdtemp(prefix="tridea-livebase-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "b.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY = r"""
from app.models.project import Project
from app.models.insight import Insight
from app.database import async_session
from sqlalchemy import select

AGENT = {"User-Agent": "python-httpx/0.28.1"}


# 造：项目（基线=old）+ 一张上游卡（evidence 里 frozen=old）
async with async_session() as db:
    p = Project(name="proj-x", slug="proj-x", upstream_known_version="v1.0.0")
    db.add(p); await db.flush()
    ins = Insight(kind="optimize", writer="agent:upstream-check", title="「proj-x」上游有新版本",
                  rationale="r", confidence=1.0, model="m", target_project_id=p.id,
                  evidence=[{"type": "upstream", "project_slug": "proj-x",
                             "known_version": "v1.0.0", "local_tag": "v1.0.0"}])
    db.add(ins); await db.commit()
    iid = ins.id

# ★ 人改了基线（这是"人的决定"）
async with async_session() as db:
    pr = (await db.execute(select(Project).where(Project.slug == "proj-x"))).scalar_one()
    pr.upstream_known_version = "v2.0.0"
    await db.commit()

# B1：读路径应报**新值**
j = (await c.get("/api/insights", params={"size": 50}, headers=AGENT)).json()
card = next(x for x in j["items"] if x["id"] == iid)
ev = [e for e in card["evidence"] if isinstance(e, dict) and e.get("type") == "upstream"][0]
print("B1-READ", ev.get("known_version"))

# B2 ★ 成对：库里**仍是冻结值**（只读注入，不落库）
async with async_session() as db:
    again = (await db.execute(select(Insight).where(Insight.id == iid))).scalar_one()
    ev2 = [e for e in again.evidence if isinstance(e, dict) and e.get("type") == "upstream"][0]
    print("B2-DB", ev2.get("known_version"))
"""


def test_live_baseline_is_injected_readonly():
    """B1 + B2（成对）—— 见文件头。"""
    proc = run_http(BODY)
    assert_ok(proc, ctx="活基线注入")
    out = proc.stdout
    assert "B1-READ v2.0.0" in out, ("★ 读路径必须报**当前**档案基线（修前报冻结的 v1.0.0）", out[-800:])
    assert "B2-DB v1.0.0" in out, (
        "★ 库里必须**仍是冻结值** —— 写回会破坏「绝不动的 known_version（人的决定）」那条纪律",
        out[-800:],
    )


# ── ★ CR-a（自审角度 3b 复核，2026-10-08）：**每个返回 InsightResponse 的端点都要注入** ──
#
# 修前只有列表端点注入了 ⇒ 同一张卡「列表里是活值、操作后响应是冻结值」，
# 而前端把该响应当场写回 state ⇒ **用户可见的基线跳变**（操作后回退、刷新又变回）。
#
# ⚠️ **本判据是"防漏"的**：它**静态扫源码**，断言每个 `response_model=InsightResponse`
#    的端点里都有 `_inject_live_baseline` 调用。
#    ⇒ 将来新增一个返回 InsightResponse 的端点而忘了注入，这条会红。
def test_every_insight_response_endpoint_injects_live_baseline():
    """★ 防漏：所有返回 `InsightResponse` 的端点都必须注入活基线。"""
    import re as _re

    src = (BACKEND_ROOT / "app" / "api" / "insights.py").read_text(encoding="utf-8")
    # 每个「装饰器 + async def」块里，是否出现 _inject_live_baseline
    # ⚠️ **必须按「函数体」切，不能按「@router 块」切**（我第一版就是按块切的）：
    #    按块切时，同一个块里**只要有一处注入**就算通过 ——
    #    实测：删掉其中一处注入，判据**照样绿**（空转）。
    #    ⇒ 改为：切出每个 `async def` 的函数体（到下一条 `@router` 或文件尾），逐个查。
    funcs = _re.split(r"\n(?=@router\.|async def )", src)
    missing = []
    for chunk in funcs:
        m = _re.search(r"async def (\w+)", chunk)
        if not m:
            continue
        name = m.group(1)
        # 只看**真正声明了响应模型**的函数（装饰器在它前面那个 chunk 里）
        head = src[: src.index(chunk)]
        deco = head[head.rfind("@router."):] if "@router." in head else ""
        # ⚠️ **`list_insights` 的装饰器是 `@router.get("")` —— 它没有 `response_model=`**
        #    （它 `return InsightList(...)`，靠返回注解/隐式推断）⇒
        #    我第一版按 `response_model=` 过滤，**把最重要的那个端点漏掉了**（实测：它不在检出名单里）。
        #    ⇒ 改为：**凡返回 InsightResponse/InsightList 的函数**（看函数体里有没有构造它们）都算。
        # ⚠️ **判据必须同时看两处**（我前两版各漏一半，实测发现）：
        #    · `list_insights` 装饰器是 `@router.get("")`，**没有 `response_model=`** ⇒ 只看装饰器会漏它；
        #    · `dismiss` / `create` 函数体里**没有字面 `InsightResponse`**（它们 `return insight`，
        #      靠 `response_model=` 序列化）⇒ 只看函数体会漏它们。
        #    ⇒ **取并集**：装饰器声明了 **或** 函数体里构造了。
        has_decl = ("response_model=InsightResponse" in deco) or ("response_model=InsightList" in deco)
        has_body = ("InsightResponse" in chunk) or ("InsightList" in chunk)
        if not (has_decl or has_body):
            continue
            continue
            continue
        if "_inject_live_baseline" not in chunk:
            missing.append(name)
    assert not missing, (
        "★ 以下返回 InsightResponse/InsightList 的端点没有注入活基线 —— 会造成「列表 vs 操作后响应」两处值不同",
        missing,
    )
    assert not missing, (
        "★ 以下返回 InsightResponse/InsightList 的端点没有注入活基线 —— 会造成「列表 vs 操作后响应」两处值不同",
        missing,
    )