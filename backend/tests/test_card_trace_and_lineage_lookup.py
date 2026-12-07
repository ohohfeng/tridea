"""Regression coverage for lineage source_ref filtering, bounded and unambiguous task-id prefix lookup, and shared backend/frontend node-type values. The tests use temporary databases and in-process ASGI transport; no live service is queried."""

import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import httpx
import pytest
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_API_TS = BACKEND_ROOT.parent / "frontend" / "src" / "services" / "api.ts"
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))


# ---------------------------------------------------------------------------
# 1) /api/lineage/tree?source_ref= 过滤生效
# ---------------------------------------------------------------------------

def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    """子进程内：init_db → ASGITransport 起 app → 执行脚本（变量 c = AsyncClient）。"""
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"  # noqa: F401  (register all models)
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "trace.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def test_tree_source_ref_returns_that_card_tree_only():
    """两张卡各自 done（各写一个 complete 节点）后：tree?source_ref=A 不得掺进 B 的节点。"""
    proc = run_http_script(
        """
        async def mk(title):
            r = await c.post("/api/tasks", json={"title": title, "source": "agent:test"})
            assert r.status_code in (200, 201), r.text
            return r.json()["id"]

        a = await mk("guard-a")
        b = await mk("guard-b")
        for tid in (a, b):
            r = await c.post(f"/api/tasks/{tid}/done",
                             json={"note": "guard done", "by": "agent:test"})
            assert r.status_code == 200, r.text

        la = (await c.get("/api/lineage", params={"source_ref": a})).json()
        lb = (await c.get("/api/lineage", params={"source_ref": b})).json()
        assert la["total"] == 1 and lb["total"] == 1, (la, lb)
        node_a = la["items"][0]["id"]
        node_b = lb["items"][0]["id"]

        # 新能力：按卡拉「它所在的整棵树」
        ta = (await c.get("/api/lineage/tree", params={"source_ref": a})).json()
        ids = {n["id"] for n in ta["nodes"]}
        assert node_a in ids, ta
        assert node_b not in ids, "过滤失效：把别的卡的节点也带回来了"
        assert ta["roots"], "roots 为空会让前端画布没有主线锚点"
        # 该节点自身必须是它所在树的根（本次夹具里是单节点树）
        assert node_a in ta["roots"], ta["roots"]

        # 不存在的 source_ref → 空结果，不是全库
        empty = (await c.get("/api/lineage/tree", params={"source_ref": "nope-not-a-real-id"})).json()
        assert empty == {"roots": [], "nodes": []}, empty

        # 不传参数时行为不变（仍回全库、不因新参数退化成空）
        full = (await c.get("/api/lineage/tree")).json()
        assert len(full["nodes"]) >= 2, full
        print("OK tree-source-ref")
        """
    )
    assert_ok(proc)
    assert "OK tree-source-ref" in proc.stdout, proc.stdout + proc.stderr


# ---------------------------------------------------------------------------
# 2) CLI 卡 id 前缀解析（纯单元，用 stub client，不连服务端）
# ---------------------------------------------------------------------------

def _load_cli_module():
    """把 CLI 作为模块导入（它是自包含单文件；不依赖 httpx 网络）。"""
    sys.path.insert(0, str(BACKEND_ROOT))
    from app import cli  # type: ignore
    return cli


class _StubClient:
    """只实现 CLI 用到的列表查询（返回真 httpx.Response，_raise_for_status 认它）。

    卡 edac0cc8（2026-10-01）：`_resolve_task_id` 改成**翻页拉全**之后，本桩必须理解
    `page` 参数 —— 否则每一页都返回同一批 items，翻页循环会一直跑到页数上限。
    语义与真服务端一致：按 page/size 切片、`total` 是全量条数。
    """

    def __init__(self, items, total=None):
        self.items = items
        self.total = len(items) if total is None else total
        self.calls: list[tuple] = []

    def request(self, method, path, *, json_body=None, params=None):
        self.calls.append((method, path, params))
        p = dict(params or {})
        page = int(p.get("page", 1) or 1)
        size = int(p.get("size", 50) or 50)
        start = (page - 1) * size
        return httpx.Response(
            200,
            json={"items": self.items[start:start + size], "total": self.total},
        )


def _faketask_uuid(prefix: str) -> str:
    return prefix + "-e3ca-45e6-9c9e-32cbf6f0a17b"[: 36 - len(prefix)]


def test_cli_resolves_unique_task_id_prefix():
    cli = _load_cli_module()
    full = "9b3567e1-e3ca-45e6-9c9e-32cbf6f0a17b"
    other = "c4bea91d-4c1a-47f1-b5c1-b400776eb6a9"
    client = _StubClient([{"id": full}, {"id": other}])
    # 完整 uuid：原样返回，且不打额外查询
    assert cli._resolve_task_id(client, full) == full
    assert client.calls == []
    # 唯一前缀（板面显示的就是这 8 位）
    assert cli._resolve_task_id(client, "9b3567e1") == full
    # 大写/带空白也能用
    assert cli._resolve_task_id(client, "  9B3567E1 ") == full
    print("OK prefix-unique")


def test_cli_non_hex_ref_passes_through_untouched():
    """非 hex 形态（既有客户端传的 tid-1 / 别名）必须原样透传，不许变成额外列表查询。"""
    cli = _load_cli_module()
    client = _StubClient([])
    assert cli._resolve_task_id(client, "tid-1") == "tid-1"
    assert cli._resolve_task_id(client, "some-alias") == "some-alias"
    assert client.calls == []
    print("OK prefix-passthrough")


def test_cli_handoff_resolves_hex_prefix_then_calls_handoff():
    """接线级：`task handoff <8位前缀>` 必须先解析成完整 uuid，再打 /handoff。

    这条钉住的是「解析真的接在 handoff 入口上」——单元测只证明函数对，不证明接线对
    （此前 tests/test_p2_handoff.py 用 `11111111` 这种 hex 形状假 id，新前缀解析会
    多打一次 GET 而撞上它「只接受 /handoff」的 mock 断言；那三处已改用完整 uuid，
    前缀路径由本用例覆盖）。
    """
    cli = _load_cli_module()
    full = "11111111-1111-1111-1111-111111111111"
    seen: list[str] = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/api/tasks":
            return httpx.Response(200, json={"items": [{"id": full}], "total": 1})
        if request.url.path.endswith("/handoff"):
            return httpx.Response(200, json={"card": {"id": full, "title": "T"}, "steps": [],
                                             "activity": {"items": [], "total": 0, "size": 20},
                                             "evidence": {}, "docs": None})
        raise AssertionError(f"unexpected request: {request.url}")

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main(["task", "handoff", "11111111"], transport=httpx.MockTransport(handler))
    assert code == 0, buf.getvalue()
    assert seen == ["/api/tasks", f"/api/tasks/{full}/handoff"], seen
    print("OK handoff-prefix-wiring")


def test_cli_prefix_ambiguity_and_miss_fail_loud(capsys):
    """CliError 是 SystemExit 子类：消息走 stderr、退出码走 .code（str(e) 只有码）。"""
    cli = _load_cli_module()
    a = _faketask_uuid("9b3567e1")
    b = "9b3567e1-ffff-0000-0000-000000000000"

    with pytest.raises(cli.CliError) as ei:
        cli._resolve_task_id(_StubClient([{"id": a}, {"id": b}]), "9b3567e1")
    assert ei.value.code == 2
    assert "命中 2 张卡" in capsys.readouterr().err

    with pytest.raises(cli.CliError) as ei:
        cli._resolve_task_id(_StubClient([{"id": a}]), "deadbeef")
    assert ei.value.code == 2
    assert "无匹配" in capsys.readouterr().err

    # 列表**没拉全**（total > 实际取回条数）且无命中 → 必须明说「未拉全」，
    # 不许当「不存在」糊过去。
    #
    # 卡 edac0cc8（2026-10-01）：措辞由「被截断」改为「**列表未拉全**」—— 因为翻页拉全之后，
    # 「拉不全」有**两种**成因（达到页数上限 / 服务端 total 与实际条数不一致），
    # 而修前只有一个词能覆盖第一种。判据的**强度不变**：必须出现「未拉全」这一句。
    with pytest.raises(cli.CliError) as ei:
        cli._resolve_task_id(_StubClient([{"id": a}], total=500), "deadbeef")
    assert ei.value.code == 2
    err = capsys.readouterr().err
    assert "未拉全" in err, err
    # 负向对照：真·拉全了却没有命中 ⇒ **不许**出现「未拉全」（否则这句话会退化成噪声）
    with pytest.raises(cli.CliError) as ei:
        cli._resolve_task_id(_StubClient([{"id": a}]), "deadbeef")
    assert "未拉全" not in capsys.readouterr().err
    print("OK prefix-fail-loud")


# ---------------------------------------------------------------------------
# 3) 谱系枚举双份维护守卫
# ---------------------------------------------------------------------------

def _parse_ts_union(source: str, type_name: str) -> list[str]:
    m = re.search(
        r"export type %s\s*=\s*([^\n]+)" % re.escape(type_name), source
    )
    assert m, f"前端 api.ts 找不到 export type {type_name}"
    return re.findall(r"'([^']+)'", m.group(1))


def test_lineage_enums_parity_backend_frontend():
    from app.constants import LINEAGE_NODE_TYPES  # noqa: PLC0415
    from app.api.lineage import LINEAGE_STATUSES  # noqa: PLC0415

    assert FRONTEND_API_TS.is_file(), f"前端枚举文件不存在: {FRONTEND_API_TS}"
    src = FRONTEND_API_TS.read_text(encoding="utf-8")

    fe_types = _parse_ts_union(src, "LineageNodeType")
    fe_statuses = _parse_ts_union(src, "LineageStatus")

    assert sorted(fe_types) == sorted(LINEAGE_NODE_TYPES), (
        "lineage node_type 枚举两侧不一致："
        f"后端={LINEAGE_NODE_TYPES} 前端={fe_types} —— "
        "加值必须同步 backend/app/constants.py:37 与 frontend/src/services/api.ts:1021"
    )
    assert sorted(fe_statuses) == sorted(LINEAGE_STATUSES), (
        "lineage status 枚举两侧不一致："
        f"后端={sorted(LINEAGE_STATUSES)} 前端={fe_statuses} —— "
        "加值必须同步 backend/app/api/lineage.py:68 与 frontend/src/services/api.ts:1022"
    )
    print("OK enum-parity")
