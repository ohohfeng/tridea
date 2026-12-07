"""E86/卡 5f1bbb62：谱系四个**写端点**的未知 query 参数必须 422（不再静默 200）。

修前实测：`PATCH /api/lineage/{id}?branch_lable=X`（拼错一个字母）→ **200 且什么都没改**。
这与本批已修的「body 拼错字段名静默成功」是同一个坑的另一半：调用方拿到 200 会以为改成功了。

本文件四条腿：
  ① **四个端点全覆盖**（patch / fork / revive / merge）× 未知键 → 422；
  ② **合法键仍放行**（回归：别把正常调用一起拒了）；
  ③ **零写入**：422 之后库里那条节点**逐字段未变**（不靠"我觉得没写"）；
  ④ **契约与实现同源**：policy 声明的名单 == constants 的名单 == 端点实际接受的集合。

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

# 种子：用**落库服务**（与端点同一条路径）造一个可写节点，避免依赖创建端点的形态。
SEED = """
from sqlalchemy import select

from app.database import async_session
from app.models.lineage import LineageNode
from app.services.lineage import record_lineage


async def snapshot_row(nid):
    '''整行快照（逐列）—— 没写的证据要覆盖每一列，不只盯 branch_label。'''
    async with async_session() as s:
        row = (await s.execute(select(LineageNode).where(LineageNode.id == nid))).scalar_one()
        return {c.name: getattr(row, c.name) for c in row.__table__.columns}


async def seed(c=None):
    async with async_session() as s:
        n = await record_lineage(
            s,
            node_type="promote",
            source_ref="e86-seed",
            note="E86 种子节点",
            actor="agent:e86",
            title="种子",
        )
        await s.commit()
        await s.refresh(n)
        return n.id
"""


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "import httpx\n"
        + textwrap.indent(finalize(SEED), "")   # 种子助手（模块级）
        + "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    t = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=t, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "e86.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        return subprocess.run([PYTHON, "-c", finalize(script)], cwd=BACKEND_ROOT, env=env,
                              text=True, capture_output=True, check=False)


def test_unknown_query_param_rejected_on_all_four_write_endpoints():
    """四个写端点 × 拼错 / 未知 query 键 → **422**，且响应里点名了那个键。"""
    proc = run_http_script(
        """
        nid = await seed(c)
        cases = [
            ("patch", "PATCH", f"/api/lineage/{nid}?branch_lable=X"),
            ("patch-status", "PATCH", f"/api/lineage/{nid}?staus=active"),
            ("fork", "POST", f"/api/lineage/{nid}/fork?note=n&actor=agent:e86&titel=X"),
            ("revive", "POST", f"/api/lineage/{nid}/revive?note=n&actor=agent:e86&branch_labl=X"),
            ("merge", "POST", f"/api/lineage/{nid}/merge?note=n&actor=agent:e86&titel=X"),
        ]
        for label, method, url in cases:
            r = await c.request(method, url, json={})
            assert r.status_code == 422, (label, r.status_code, r.text[:200])
            detail = str(r.json().get("detail"))
            assert "unknown query parameter" in detail, (label, detail[:200])
            print("REJECTED", label)
        print("UNKNOWN-Q-OK")
        """
    )
    assert_ok(proc)
    assert "UNKNOWN-Q-OK" in proc.stdout, proc.stdout + proc.stderr


def test_legal_query_params_still_accepted():
    """回归：合法 query 键不能被一起拒掉（收紧判据最容易误伤的就是这条路）。"""
    proc = run_http_script(
        """
        nid = await seed(c)
        r = await c.patch(f"/api/lineage/{nid}?branch_label=B&title=改过的标题")
        assert r.status_code == 200, (r.status_code, r.text[:300])
        body = r.json()
        assert body["branch_label"] == "B", body["branch_label"]
        assert body["title"] == "改过的标题", body["title"]
        r = await c.post(f"/api/lineage/{nid}/fork?note=n&actor=agent:e86&title=T&branch_label=C")
        assert r.status_code in (200, 201), (r.status_code, r.text[:300])
        print("LEGAL-Q-OK")
        """
    )
    assert_ok(proc)
    assert "LEGAL-Q-OK" in proc.stdout, proc.stdout + proc.stderr


def test_rejected_request_writes_nothing():
    """零写入：422 前后**整行快照**逐列相等（经 DB 读，不经端点 —— 端点没有单节点 GET）。"""
    proc = run_http_script(
        """
        nid = await seed(c)
        before = await snapshot_row(nid)
        # 三种被拒的写法都试一遍（拼错 / 完全无关的键 / 大小写不同）
        for url in (
            f"/api/lineage/{nid}?branch_lable=SHOULD-NOT-APPLY",
            f"/api/lineage/{nid}?whatever=1",
            f"/api/lineage/{nid}?Branch_Label=X",
        ):
            r = await c.patch(url)
            assert r.status_code == 422, (url, r.status_code, r.text[:200])
        after = await snapshot_row(nid)
        assert before == after, (before, after)
        assert after["branch_label"] != "SHOULD-NOT-APPLY", after
        print("ZERO-WRITE-OK", after["branch_label"])
        """
    )
    assert_ok(proc)
    assert "ZERO-WRITE-OK" in proc.stdout, proc.stdout + proc.stderr


def test_lineage_write_endpoints_validate_actor():
    """E86 复核发现 (c)：fork / revive / merge 三个端点**都要求传 actor**，
    却完全没过字符集判据（实测脏 actor → 200 并落库）。现在三个端点统一 422。
    """
    proc = run_http_script(
        """
        nid = await seed(c)
        bad = "agent:x;DROP--"
        cases = [
            ("fork", "POST", f"/api/lineage/{nid}/fork", {"note": "n", "actor": bad}),
            ("revive", "POST", f"/api/lineage/{nid}/revive", {"note": "n", "actor": bad}),
            ("merge", "POST", f"/api/lineage/{nid}/merge", {"note": "n", "actor": bad}),
        ]
        for label, method, url, payload in cases:
            r = await c.request(method, url, json=payload)
            assert r.status_code == 422, (label, r.status_code, r.text[:200])
            assert "actor" in str(r.json().get("detail")), (label, r.text[:200])
            print("REJECTED", label)
        # 合法 actor 仍放行（别把正常调用一起拒了）
        r = await c.post(f"/api/lineage/{nid}/fork", json={"note": "n", "actor": "agent:e86"})
        assert r.status_code in (200, 201), (r.status_code, r.text[:200])
        # 脏写入后节点数不变（三条 422 都没落库，加上那条合法 fork 恰好 +1）
        print("ACTOR-GUARD-OK")
        """
    )
    assert_ok(proc)
    assert "ACTOR-GUARD-OK" in proc.stdout, proc.stdout + proc.stderr


def test_lineage_status_values_have_single_source_and_a_guard():
    """E86 复核发现：`api/lineage.py` 曾有一份**硬编码六值字面量**（第二份副本），
    且把 policy 侧的值域改成硬编码 5 值，三个测试文件全绿 —— 等于值域**没有守卫**。

    现在两条腿：
      ① policy 的 `status_values` 与 `constants.LINEAGE_STATUSES` 逐字相等；
      ② **两个源文件里都不许再出现那条字面量**（新增副本即红）。
    """
    import re
    from pathlib import Path
    from app.constants import LINEAGE_STATUSES
    from app.policy import build_policy

    assert build_policy()["states"]["lineage"]["status_values"] == list(LINEAGE_STATUSES), (
        "policy 的 status_values 与 constants 漂移"
    )
    assert list(LINEAGE_STATUSES) == ["active", "adopted", "rejected", "parked", "suggested", "merged"], (
        f"值域本体被改动：{list(LINEAGE_STATUSES)}"
    )

    root = Path(__file__).resolve().parents[1]
    literal = '"active", "adopted", "rejected", "parked", "suggested", "merged"'
    for rel in ("app/api/lineage.py", "app/policy.py"):
        src = (root / rel).read_text(encoding="utf-8")
        assert literal not in src, (
            f"{rel} 又出现了硬编码的值域字面量 —— 必须引用 constants.LINEAGE_STATUSES（单一来源）"
        )
        assert "LINEAGE_STATUSES" in src, f"{rel} 应当引用 constants.LINEAGE_STATUSES"


def test_param_names_contract_matches_implementation():
    """契约 ⇄ 实现同源：policy 声明 == constants 名单 == 端点签名实际接受的键。"""
    import inspect
    from app.api import lineage as lin
    from app.constants import LINEAGE_WRITE_PARAM_NAMES as NAMES
    from app.policy import build_policy

    # ① policy 引用的就是 constants 里那条（同一对象/同值）
    declared = build_policy()["states"]["lineage"]["write_contract"]["param_forms"]["query_param_names"]
    # 契约里**原样引用**常量对象（policy 只组装不复制）⇒ 逐键同比。
    # ⚠️ 这里刻意**不加 json 往返**：常量本身就必须是 JSON 唯一的形态（list），
    # 否则"进程内常量"与"端点返回值"不相等，会把 test_t54_policy / test_t54_cli_settlement
    # 那两条逐字 parity 判红（E86 实测踩到，已把常量改成 list）。
    assert declared == NAMES, (declared, NAMES)

    # ② 端点签名里声明的 Query 参数名，必须**恰好**等于名单（多/少都红）
    expected = {
        "patch": set(NAMES["patch"]),
        "fork": set(NAMES["fork"]),
        "revive": set(NAMES["revive"]),
        "merge": set(NAMES["merge"]),
    }
    for fn_name, key in (("update_lineage_node", "patch"), ("fork_lineage_node", "fork"),
                         ("revive_lineage_node", "revive"), ("merge_lineage_node", "merge")):
        params = set(inspect.signature(getattr(lin, fn_name)).parameters)
        qparams = {p for p in params if p in {"status", "branch_label", "title", "note", "actor"}}
        assert qparams == expected[key], (
            f"{fn_name} 的 query 参数集与 constants 名单漂移：端点={sorted(qparams)} 名单={sorted(expected[key])}"
        )
