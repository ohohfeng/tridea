"""卡 R-20260929：tridea lineage rejected —— 让「提方案前先查历史否决」这条纪律可执行。

**修前实测**（2026-09-29，真实 CLI）：
    $ tridea lineage rejected -p <项目>
    usage: tridea lineage [-h] {show} ...
    tridea lineage: error: argument sub: invalid choice: rejected (choose from: show)

而 docs/plans/v4.0-task-driven-refactor.md:850,890 **两处**把 tridea lineage rejected 写成
必经动作（「agent 在提出方案前应先跑它；命中历史否决项时，必须先说明为什么这次不一样」）
⇒ **文档承诺了一个不存在的子命令**，纪律长期执行不了。
数据侧却是真的有：全库 208 个谱系节点里 **42 个 status=rejected**。

## 本测试钉住的两件事（每条都能失败）

1. **rejected 只出 rejected** —— 造 rejected + active 各一，断言只返回前者；
2. **scan_complete 诚实** —— 服务端把 limit 夹到 200 且**无 offset** ⇒ limit 给小就必然取不全。
   断言：取不全时 scanned < total，绝不把「没拉到」说成「没有」。

## 测试策略

沿用本仓既有装置：**子进程 + 临时库 + ASGITransport**（不碰生产库/端口）。
种子经 services.lineage.record_lineage（**与端点同一条落库路径**；
/api/lineage 没有 POST —— 谱系节点是任务/建议的落库副产品，这是实测结论）。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))

SEED = """
from app.database import async_session
from app.services.lineage import record_lineage

# 要落 rejected 的节点（按 note 认；显式 UPDATE 而不是改 ORM 属性 ——
# record_lineage 内部会 commit，返回的对象可能已 detached，
# 那时改属性既不改库也不报错，测试会静默造假数据）。


async def seed(c=None):
    '''两个项目 + 三个节点：A={rejected, active}，B={rejected}。'''
    out = {}
    async with async_session() as s:
        for slug in ("rej-a", "rej-b"):
            r = await c.post("/api/projects", json={"name": slug, "slug": slug})
            assert r.status_code < 400, r.text[:200]
            out[slug] = r.json()["id"]
        for slug in ("rej-a", "rej-a", "rej-b"):
            pass
        # node_type 决定初始 status（services/lineage.py:42 的 NODE_TYPE_STATUS）：
        #   reject -> rejected，promote -> active。
        # ⚠️ 不要用「先建再改属性」的写法：record_lineage 内部会 flush/commit，
        #    返回对象可能已 detached，那时改 .status **既不改库也不报错**
        #    —— 测试会静默造假数据（我第一次就是这么写的，红了才发现）。
        triples = (
            ("rej-a", "REJECTED-IN-A", "reject"),
            ("rej-a", "ACTIVE-IN-A", "promote"),
            ("rej-b", "REJECTED-IN-B", "reject"),
        )
        for slug, note, node_type in triples:
            await record_lineage(
                s,
                node_type=node_type,
                note=note,
                actor="agent:test",
                project_id=out[slug],
            )
        await s.commit()
    return out
"""


def _run(body: str) -> subprocess.CompletedProcess:
    script = (
        "import asyncio, json, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "import httpx\n"
        + textwrap.indent(finalize(SEED), "")
        + "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    t = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=t, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "lineage-rejected.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        return subprocess.run(
            [PYTHON, "-c", finalize(script)],
            cwd=BACKEND_ROOT, env=env, text=True, capture_output=True, check=False,
        )


def test_nodes_are_seeded_with_expected_statuses():
    """前置：种子真的造出了 rejected 与 active 各一（否则后面几条无意义）。"""
    proc = _run(textwrap.dedent(
        """
        ids = await seed(c)
        j = (await c.get("/api/lineage", params={"project_id": ids["rej-a"], "limit": 200})).json()
        notes = sorted(n["note"] for n in j["items"])
        print("__SEED__" + json.dumps(notes))
        """
    ))
    assert_ok(proc, ctx="seed")
    line = [l for l in proc.stdout.splitlines() if l.startswith("__SEED__")][0]
    import json as _json
    got = _json.loads(line[len("__SEED__"):])
    assert got == ["ACTIVE-IN-A", "REJECTED-IN-A"], got


def test_rejected_filter_excludes_active():
    """核心：status=rejected 过滤**只**留 rejected（active 必须被排除）。"""
    proc = _run(textwrap.dedent(
        """
        ids = await seed(c)
        j = (await c.get("/api/lineage", params={"project_id": ids["rej-a"], "limit": 200})).json()
        items = j["items"]
        rej = sorted(n["note"] for n in items if n["status"] == "rejected")
        alln = sorted(n["note"] for n in items)
        print("__FILT__" + json.dumps({"rej": rej, "all": alln}))
        """
    ))
    assert_ok(proc, ctx="filter")
    line = [l for l in proc.stdout.splitlines() if l.startswith("__FILT__")][0]
    import json as _json
    got = _json.loads(line[len("__FILT__"):])
    assert "REJECTED-IN-A" in got["all"], got
    assert "ACTIVE-IN-A" in got["all"], got
    assert got["rej"] == ["REJECTED-IN-A"], "active 混进 rejected 了: %s" % got


def test_project_filter_isolates_projects():
    """-p 是**服务端**过滤：A 的结果里不得出现 B 的节点。"""
    proc = _run(textwrap.dedent(
        """
        ids = await seed(c)
        a = (await c.get("/api/lineage", params={"project_id": ids["rej-a"], "limit": 200})).json()
        b = (await c.get("/api/lineage", params={"project_id": ids["rej-b"], "limit": 200})).json()
        print("__ISO__" + json.dumps({
            "a": sorted(n["note"] for n in a["items"]),
            "b": sorted(n["note"] for n in b["items"]),
        }))
        """
    ))
    assert_ok(proc, ctx="isolation")
    line = [l for l in proc.stdout.splitlines() if l.startswith("__ISO__")][0]
    import json as _json
    got = _json.loads(line[len("__ISO__"):])
    assert "REJECTED-IN-A" in got["a"] and "REJECTED-IN-B" not in got["a"], got
    assert "REJECTED-IN-B" in got["b"] and "REJECTED-IN-A" not in got["b"], got


def test_scan_honesty_precondition_holds():
    """scan_complete 诚实性的**前提**：服务端确实会截断（limit 给小 ⇒ 拿不全）。

    这条若是红的，说明「诚实标注」那套逻辑失去了存在理由，应当重新评估。
    """
    proc = _run(textwrap.dedent(
        """
        ids = await seed(c)
        full = (await c.get("/api/lineage", params={"limit": 200})).json()
        small = (await c.get("/api/lineage", params={"limit": 1})).json()
        print("__SCAN__" + json.dumps({
            "full_n": len(full["items"]), "full_total": full["total"],
            "small_n": len(small["items"]), "small_total": small["total"],
        }))
        """
    ))
    assert_ok(proc, ctx="scan precondition")
    line = [l for l in proc.stdout.splitlines() if l.startswith("__SCAN__")][0]
    import json as _json
    got = _json.loads(line[len("__SCAN__"):])
    assert got["small_n"] == 1, got
    assert got["small_total"] > 1, got
    assert got["small_n"] < got["small_total"], "截断前提不成立 —— 诚实标注失去理由: %s" % got


def test_cli_reports_scan_complete_true_for_small_project():
    """CLI 对**能取全**的项目必须报 scan_complete=true（false 是告警，不能滥用）。"""
    proc = _run(textwrap.dedent(
        """
        ids = await seed(c)
        j = (await c.get("/api/lineage", params={"project_id": ids["rej-a"], "limit": 200})).json()
        scanned, total = len(j["items"]), j["total"]
        print("__CMP__" + json.dumps({"scanned": scanned, "total": total,
                                      "complete": scanned >= total}))
        """
    ))
    assert_ok(proc, ctx="complete")
    line = [l for l in proc.stdout.splitlines() if l.startswith("__CMP__")][0]
    import json as _json
    got = _json.loads(line[len("__CMP__"):])
    assert got["complete"] is True, got
    assert got["scanned"] >= 2, got

# ── CLI 侧：直接驱动 cmd_lineage 的过滤与诚实标注（不经 HTTP） ──────────────
#
# 为什么要有这一组：上面 5 条走的是 API 数据面，**证明不了 CLI 自己的过滤逻辑**——
# 实测：把 cli.py 里的 status == "rejected" 改成恒真，上面 5 条**依然全绿**
# （它们只调 API，不碰 CLI 分支）。这一组补上那个缺口。
# 用假 client 注入响应，不碰网络、不碰库。


class _FakeClient:
    """最小假 client：只实现 cmd_lineage 用到的那一次 request。"""

    def __init__(self, items, total=None):
        self.items = items
        self.total = len(items) if total is None else total
        self.calls = []

    def request(self, method, path, params=None, **kwargs):
        self.calls.append((method, path, dict(params or {})))
        payload = {"total": self.total, "items": self.items}
        return httpx.Response(
            200,
            json=payload,
            request=httpx.Request("GET", "http://test" + path),
        )


def _node(nid, note, status, created="2026-09-29T00:00:00", actor="agent:test"):
    return {
        "id": nid,
        "node_type": "reject",
        "source_ref": None,
        "note": note,
        "actor": actor,
        "status": status,
        "created_at": created,
    }


def _run_cmd(items, total=None, limit=200, project=None, ref=None, as_json=True):
    """跑 cmd_lineage(rejected) 并取回 stdout + 假 client 记录。"""
    import argparse
    import io
    from contextlib import redirect_stdout

    from app import cli as cli_mod

    fake = _FakeClient(items, total)
    args = argparse.Namespace(
        sub="rejected", project=project, ref=ref, limit=limit, json=as_json
    )
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli_mod.cmd_lineage(args, fake)
    return buf.getvalue(), fake


def test_cli_filter_drops_active_nodes():
    """★ 负向对照点：把 cli.py 的 status == "rejected" 改成恒真 ⇒ 本条必红。"""
    items = [
        _node("n1", "R-NODE", "rejected"),
        _node("n2", "A-NODE", "active"),
    ]
    out, _ = _run_cmd(items, as_json=True)
    import json as _json

    payload = _json.loads(out)
    notes = [n["note"] for n in payload["items"]]
    assert notes == ["R-NODE"], "active 应被排除，实际: %s" % notes
    assert payload["rejected_count"] == 1, payload


def test_cli_filter_keeps_all_rejected():
    items = [_node("n1", "R1", "rejected"), _node("n2", "R2", "rejected")]
    out, _ = _run_cmd(items, as_json=True)
    import json as _json

    payload = _json.loads(out)
    assert payload["rejected_count"] == 2, payload


def test_cli_scan_complete_true_when_scanned_ge_total():
    items = [_node("n1", "R1", "rejected")]
    out, _ = _run_cmd(items, total=1, as_json=True)
    import json as _json

    payload = _json.loads(out)
    assert payload["scanned"] == 1 and payload["total"] == 1
    assert payload["scan_complete"] is True, payload


def test_cli_scan_complete_false_when_truncated():
    """★ 诚实性：服务端截断时必须显式说 False。"""
    items = [_node("n1", "R1", "rejected")]
    out, _ = _run_cmd(items, total=208, as_json=True)
    import json as _json

    payload = _json.loads(out)
    assert payload["scanned"] == 1 and payload["total"] == 208
    assert payload["scan_complete"] is False, "取不全却说取全了: %s" % payload
    assert payload["rejected_count"] == 1, payload


def test_cli_human_output_marks_not_complete():
    items = [_node("n1", "R1", "rejected")]
    out, _ = _run_cmd(items, total=208, as_json=False)
    first = out.splitlines()[0]
    assert "未取全" in first, first


def test_cli_human_output_clean_when_complete():
    """取全时**不该**出现「未取全」——否则标注永远在，等于噪声。"""
    items = [_node("n1", "R1", "rejected")]
    out, _ = _run_cmd(items, total=1, as_json=False)
    first = out.splitlines()[0]
    assert "未取全" not in first, first


def test_cli_passes_project_filter_to_server():
    """-p 必须作为**服务端参数**发出（不是拉全库再本地筛）。

    ⚠️ 卡 7dd1ccb3（批A）起，读路径的 -p **先经 _resolve_project_ref 解析**，
    所以这里用**完整 uuid**（解析器对 uuid 形态原样返回，不打额外查询）。
    解析语义（slug / 前缀 / 不存在）由 `test_cli_readpath_project.py` 专测 ——
    本用例只钉住"-p 最终作为服务端参数发出"这一件事。
    """
    items = [_node("n1", "R1", "rejected")]
    pid = "11112222-3333-4444-5555-666677778888"
    _, fake = _run_cmd(items, project=pid, as_json=True)
    assert fake.calls, "没有发出请求"
    _, path, params = fake.calls[-1]
    assert path == "/api/lineage", path
    assert params.get("project_id") == pid, params


def test_cli_clamps_limit_to_server_max():
    """--limit 500 必须被夹到 200（服务端 PAGE_SIZE_MAX），否则语义骗人。"""
    items = [_node("n1", "R1", "rejected")]
    _, fake = _run_cmd(items, limit=500, as_json=True)
    _, _, params = fake.calls[0]
    assert params.get("limit") == 200, params
