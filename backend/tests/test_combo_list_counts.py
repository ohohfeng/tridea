"""组合页六区扫描修复（S1 + S4）回归测试。

- S1（分类 chips 计数被自身过滤污染）：`GET /api/combos?category=X` 的
  `category_counts` / `combo_type_counts` 必须是无条件全量（只算 is_active），
  筛选条件只作用于 items 与 total —— 否则前端点「创意」后其余 chips 全部归零。
- S4（无 LLM 配置时报错误导）：`POST /api/combos/generate` 在 chat 未配置
  （no_client）时必须 400 + 明确「未配置」文案（与 auto-trigger 路径 400 取齐），
  不得再包成 422「组合评分无效」；422 只留给真正的评分无效（empty_content 等）。

子进程隔离 harness（同 test_v4_auto_fanout_gate.py 模式）：database.py 在
import 时绑定进程级引擎，进程内复用会撞库锁 —— 每个测试在子进程里
init_db + ASGITransport + 独立临时库。
"""

import sys
import textwrap
import subprocess
import tempfile
import os
from pathlib import Path
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "combo-counts.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        env.pop("OPENAI_API_KEY", None)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


# 直接灌库的公共片段：2 条 practical(auto) + 1 条 creative(manual) + 1 条 literary(auto, 软删)
SEED_COMBOS = """
        from app.database import async_session
        from app.models.combo import Combo

        async with async_session() as db:
            db.add_all([
                Combo(content="实用组合一", combo_type="auto", category="practical",
                      value_score=0.8, is_active=True),
                Combo(content="实用组合二", combo_type="auto", category="practical",
                      value_score=0.7, is_active=True),
                Combo(content="创意组合一", combo_type="manual", category="creative",
                      value_score=0.9, is_active=True),
                Combo(content="文学组合（已软删，不计入任何统计）", combo_type="auto",
                      category="literary", value_score=0.5, is_active=False),
            ])
            await db.commit()
"""


def test_category_counts_ignore_filters():
    proc = run_http_script(
        SEED_COMBOS
        + """
        # 带分类筛选：items/total 过滤，counts 必须仍是无条件全量
        r = await c.get("/api/combos", params={"category": "creative"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["total"] == 1, f"total 应只含 creative 过滤结果: {data['total']}"
        assert len(data["items"]) == 1
        assert data["items"][0]["category"] == "creative"
        assert data["category_counts"] == {"practical": 2, "creative": 1}, data["category_counts"]
        assert data["combo_type_counts"] == {"auto": 2, "manual": 1}, data["combo_type_counts"]

        # 不带筛选：counts 与上面完全一致（同一份全量统计）
        r2 = await c.get("/api/combos")
        assert r2.status_code == 200, r2.text
        data2 = r2.json()
        assert data2["total"] == 3, data2["total"]
        assert data2["category_counts"] == data["category_counts"]
        assert data2["combo_type_counts"] == data["combo_type_counts"]

        # 软删 combo 不得进入任何统计
        assert "literary" not in data["category_counts"], data["category_counts"]
        """
    )
    expect_ok(proc)


def test_generate_without_llm_config_returns_400_not_422():
    proc = run_http_script(
        """
        a = (await c.post("/api/notes", json={"content": "无配置组合原料 A"})).json()
        b = (await c.post("/api/notes", json={"content": "无配置组合原料 B"})).json()

        # 不带任何 chat 配置（且环境无 OPENAI_API_KEY）→ no_client 哨兵
        r = await c.post("/api/combos/generate", json={"parent_ids": [a["id"], b["id"]]})
        assert r.status_code == 400, f"应 400 未配置，实际 {r.status_code}: {r.text}"
        detail = r.json()["detail"]
        assert "未配置" in detail, detail
        # 误导文案不得再出现
        assert "评分无效" not in detail, detail
        """
    )
    expect_ok(proc)
