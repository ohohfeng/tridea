"""卡 2a942477 / B2（老板 2026-10-04 授权）：把"能算出来的"改成**派生**。

## 实测（生产 23 个项目，逐列非 NULL 计数 + distinct）

| 列 | 非 NULL | distinct | 定性 |
|---|---|---|---|
| `completion` | 23/23 | **1** | **不是空，是恒定值**（全 0.0）—— 已有 `completion_derived` 替代 |
| `is_locked` | 23/23 | **1** | 同上，但**恒 0 是真实正确的状态**（没锁就是没锁）⇒ **保留** |
| `last_activity_at` | **0/23** | 0 | 真"全空"——**但 activity 表里本来就有这个事实** |
| `last_review_at` | 0/23 | 0 | 真"全空"（无派生源，属"没人会填"） |
| `last_incident_at` | 0/23 | 0 | 真"全空"（同上） |
| `stability_days` | 0/23 | 0 | 真"全空"——**而 `models/project.py:31` 的注释自己就写着"由 last_incident_at 推算"** |
| `pain_points` | 0/23 | 0 | 真"全空"（纯人工、无派生源） |

## 处置（与 T-33 对 `upstream_has_update` 同一条纪律：「只存事实、读取时现算」）

新增两个**派生**字段（原存储列保留，不删数据 —— 与 `completion`/`completion_derived` 同款）：

· `stability_days_derived`：距上次事故的天数，**由 `last_incident_at` 推算**。
  无事故记录 ⇒ `None`（UI 显示「—」，**不是假的 0**）。
· `last_activity_at_derived`：该项目**最近一次 activity**（从 `activity_log` join `tasks` 聚合）。

前端 `ProjectsPage` 改用派生值（4 处）。

## ⚠️ 途中实测抓到一个"想当然"的列名错误
我第一版写 `ActivityLog.project_id` —— **该列不存在**（实测 `AttributeError` ⇒ 端点 **500**）。
`activity_log` 只挂 `task_id`（项目级事件 `task_id` 为 NULL）⇒ 必须 **join `tasks`** 才能按项目聚合。
⇒ 这正是"不实测就会写错"的地方：列名想当然。已修 + 在代码里留注释。

## 判据

① `last_activity_at_derived` **在存储列为 None 时仍有值**（证明它真是算出来的）；
② `stability_days_derived`：有 `last_incident_at` ⇒ 有值且**非负**；无 ⇒ `None`（**不是 0**）；
③ 存储列**保持不动**（不删列、不改存量 —— 这是"保留数据"的机械判据）；
④ 端点 200（防再次 500 —— 那次是列名写错）；
⑤ 前端**只用派生值**（`stability_days` 不应再被 ProjectsPage 引用）。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))

_TEMPLATE = (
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


def run_http(body: str) -> subprocess.CompletedProcess[str]:
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        "@@BODY@@", textwrap.indent(bodyscript(body), "        ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-b2-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / "b2.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


def test_endpoint_is_200_and_derived_fields_present():
    """④ 端点 200（防再次 500 —— 我第一版把 `ActivityLog.project_id` 写错了列名）；
    且两个派生字段出现在响应里。"""
    body = r"""
r = await c.post("/api/projects", json={"name": "p1", "repo_path": "E:/tmp/p1"}, headers=UA)
assert r.status_code == 201, r.text
r2 = await c.get("/api/projects", params={"size": 5})
assert r2.status_code == 200, ("端点 500 —— 很可能是列名写错（如 ActivityLog.project_id）", r2.text[:300])
p = r2.json()["items"][0]
for k in ("stability_days_derived", "last_activity_at_derived"):
    assert k in p, (k, sorted(p.keys()))
print("SHAPE-OK")
"""
    # 需要一个 UA 变量
    r = run_http("UA = {'User-Agent': 'python-httpx/0.28.1'}\n" + body)
    assert_ok(r)
    assert "SHAPE-OK" in r.stdout, r.stdout[-1500:]


def test_last_activity_derived_has_value_while_stored_column_is_null():
    """★ ① `last_activity_at_derived` **在存储列为 None 时仍有值**（证明它真是算出来的）。

    构造：建项目 → 建一张属于它的卡（建卡会落 activity）→ 查列表。
    """
    body = r"""
UA = {"User-Agent": "python-httpx/0.28.1"}
r = await c.post("/api/projects", json={"name": "p2", "repo_path": "E:/tmp/p2"}, headers=UA)
pid = r.json()["id"]
t = await c.post("/api/tasks", json={"title": "卡", "source": "agent:x", "project_id": pid}, headers=UA)
assert t.status_code == 201, t.text
p = [x for x in (await c.get("/api/projects", params={"size": 5})).json()["items"] if x["id"] == pid][0]
assert p["last_activity_at"] is None, ("存储列本来就是空的（0/23）", p["last_activity_at"])
assert p["last_activity_at_derived"] is not None, ("派生值必须算出来", p)
print("DERIVED-ACTIVITY-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "DERIVED-ACTIVITY-OK" in r.stdout, r.stdout[-1500:]


def test_stability_days_derived_none_without_incident():
    """② 无 `last_incident_at` ⇒ `stability_days_derived` 为 **None**（**不是 0**）。

    这条防的是"把没数据渲染成 0" —— 那会让 UI 显示"稳定 0 天"，
    读者会以为"昨天刚出过事故"，而事实是**从未记录过事故**。
    """
    body = r"""
UA = {"User-Agent": "python-httpx/0.28.1"}
await c.post("/api/projects", json={"name": "p3", "repo_path": "E:/tmp/p3"}, headers=UA)
p = (await c.get("/api/projects", params={"size": 5})).json()["items"][0]
assert p["last_incident_at"] is None, p["last_incident_at"]
assert p["stability_days_derived"] is None, ("无事故记录必须 None，不能是 0", p["stability_days_derived"])
print("STABILITY-NONE-OK")
"""
    r = run_http(body)
    assert_ok(r)
    assert "STABILITY-NONE-OK" in r.stdout, r.stdout[-1500:]


def test_stored_columns_are_untouched():
    """③ 存储列**保留**（不删列、不改存量）—— 这是"保留数据"的机械判据。

    与 A1 `merges`（死表下车）**处置相反**：那些列是**事实的存储位置**，
    只是"没人填"；删它们会连**历史数据**一起丢（哪怕今天是空的）。
    """
    src = (BACKEND_ROOT / "app" / "models" / "project.py").read_text(encoding="utf-8")
    for col in ("completion", "pain_points", "last_activity_at", "last_review_at",
                "last_incident_at", "stability_days"):
        assert re.search(rf"^\s+{col}:\s*Mapped", src, re.M), f"存储列 {col} 被删了"


def test_frontend_uses_only_the_derived_field():
    """⑤ 前端**只用派生值**（`stability_days` 不应再被 ProjectsPage 引用）。

    若前端还在读存储列 ⇒ 它会恒为空 ⇒ 那个 UI 位**依然不可达**（等于没修）。
    """
    src = (REPO_ROOT / "frontend" / "src" / "pages" / "ProjectsPage.tsx").read_text(encoding="utf-8")
    # 去掉注释行再查
    code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("//"))
    assert "stability_days_derived" in code, "前端没用派生值"
    assert not re.search(r"p\.stability_days\b(?!_derived)", code), \
        "ProjectsPage 仍在读存储列 p.stability_days（它会恒为空）"
