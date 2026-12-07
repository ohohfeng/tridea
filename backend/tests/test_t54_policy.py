"""T-54（后端 · 契约层）：GET /api/agent/policy —— 形状 / 内容 / parity / 只读。

规格 §3 第一个文件，覆盖：
① 端点 200 且七段齐全、version 存在；
② authorized_actions 非空且每条含 id/label/why；
③ settlement 含 who/method/on_fail/exceptions；
④ counters 键集合覆盖 WORK/INBOX/INSIGHTS/NOTES/NOTES_UNJUDGED；
⑤ parity：端点返回内容 == constants 常量值（防两处漂移）；
⑥ 只读：连调两次，库内计数不变（含 activity_log 不新增行）。

harness 同 test_t52_note_attribution.py：子进程 + httpx.ASGITransport + TRIDEA_DB_PATH 临时库
（database.py 在 import 时绑定进程级 engine，同进程复用会撞库锁；且**绝不碰真实库**）。
"""

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

# 规格 §2.2 的七段（+ version + check_methods）—— 必含即可，新增段不算漂移（断言在子进程脚本内，字面量同步）。


def run_http_script(script_body: str, extra_env: dict | None = None) -> subprocess.CompletedProcess[str]:
    """在子进程里以 httpx ASGITransport 打 app（临时库，HTTP 层语义）。"""
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "t54.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        env.pop("TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK", None)
        if extra_env:
            env.update(extra_env)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str], marker: str) -> None:
    assert_ok(proc)
    assert marker in proc.stdout, f"missing {marker} in stdout:\n{proc.stdout}"


def test_policy_shape_and_settlement_content():
    """① 七段齐全 + version；② authorized_actions 三键；③ settlement 四键；④ counters 覆盖。"""
    proc = run_http_script(
        """
        r = await c.get("/api/agent/policy")
        assert r.status_code == 200, r.text
        body = r.json()

        # ① 必含七段 + version（**不必恰等**：新增段是契约增强，不是漂移 —— 恰等会在每次加段时误红，T-53 踩过）
        segments = {"actors", "states", "authorized_actions", "settlement",
                    "counters", "error_codes", "entrypoints"}
        assert segments <= set(body.keys()), sorted(body.keys())
        assert "version" in body, sorted(body.keys())
        for seg in segments:
            assert body[seg], f"segment {seg} is empty"
        # 复核方法白名单必须在契约里：否则接入方只能从 422 文案猜合法值
        assert body.get("check_methods"), sorted(body.keys())
        assert "test" in body["check_methods"] and "manual" in body["check_methods"], body["check_methods"]
        assert isinstance(body["version"], str) and body["version"], body["version"]

        # ② 授权动作：非空 + 每条三键非空（机读 id / 人读 label / 为什么 why）
        acts = body["authorized_actions"]
        assert isinstance(acts, list) and acts, acts
        for a in acts:
            assert set(a.keys()) == {"id", "label", "why"}, a
            assert a["id"] and a["label"] and a["why"], a
        ids = [a["id"] for a in acts]
        assert len(ids) == len(set(ids)), ids
        # 老板口径点名的四类必须在内（其余由 contract.md §5 逐条补齐）
        assert {"prod_db_migration", "write_prod_data", "rebuild_container_image",
                "delete_data"} <= set(ids), ids

        # ③ 结算纪律：who / method / on_fail / exceptions
        st = body["settlement"]
        assert {"who", "method", "on_fail", "exceptions"} <= set(st.keys()), sorted(st.keys())
        assert st["who"] and st["on_fail"], st
        assert isinstance(st["method"], list) and st["method"], st
        assert st["exceptions"] == ids, (st["exceptions"], ids)

        # ④ 巡逻口径：五个计数维度全覆盖
        counters = body["counters"]
        assert {"WORK", "INBOX", "INSIGHTS", "NOTES", "NOTES_UNJUDGED"} <= set(counters.keys()), sorted(counters.keys())
        for key in ("WORK", "INBOX", "INSIGHTS", "NOTES", "NOTES_UNJUDGED", "NOTE_AGE", "NOTE_UNJUDGED_AGE"):
            assert counters[key].get("meaning"), counters[key]

        # 派生段：actor 判据 / 状态机 / 入口三键
        assert body["actors"]["valid_forms"] == ["human", "agent:<name>"], body["actors"]
        # v21（卡 40175b4c）：req-ledger 写入口径进契约 ⇒ states 键集 +1
        assert set(body["states"].keys()) == {"tasks", "insights", "notes", "lineage", "requirements"}, sorted(body["states"].keys())
        assert body["states"]["tasks"]["statuses"], body["states"]["tasks"]
        assert body["states"]["insights"]["statuses"], body["states"]["insights"]
        # ⚠️ **本断言在 2026-10-07 改过一次**（卡 2808f276）：新增 `wake_up`。
        #    它不是"随手加一个键" —— 老板裁决「不重启 cron，人工催进度」，
        #    而**"AI 是怎么被叫醒的"此前在契约里完全不可见**（实测唯一主动机制静默停摆 7 天）。
        #    这条恰等断言的作用正是"任何键集变化都必须被显式改一次" ⇒ 它按设计工作了。
        assert set(body["entrypoints"].keys()) == {"manual", "handoff", "policy", "wake_up", "ui_gaps"}, body["entrypoints"]
        assert body["entrypoints"]["policy"] == "GET /api/agent/policy", body["entrypoints"]

        # 错误码：四个码都有含义 + 处置建议（405 的语义必须是「部署未生效」而非故障）
        assert {"409", "422", "404", "405"} <= set(body["error_codes"].keys()), sorted(body["error_codes"].keys())
        for code, info in body["error_codes"].items():
            assert info.get("meaning") and info.get("action"), (code, info)
        assert "部署未生效" in body["error_codes"]["405"]["meaning"], body["error_codes"]["405"]
        print("T54-POLICY-SHAPE-OK")
        """
    )
    expect_ok(proc, "T54-POLICY-SHAPE-OK")


def test_policy_parity_with_constants():
    """⑤ parity：端点返回 == constants 常量（逐段相等），且 == build_policy()。"""
    proc = run_http_script(
        """
        from app.constants import (
            AUTHORIZED_ACTIONS, COUNTER_SEMANTICS, ERROR_CODES, POLICY_VERSION,
            SETTLEMENT_POLICY,
        )
        import app.policy as policy_mod

        body = (await c.get("/api/agent/policy")).json()

        # 常量段必须**逐字相等**（不是"看起来对"）—— 两处漂移即红
        assert body["version"] == POLICY_VERSION, (body["version"], POLICY_VERSION)
        assert body["authorized_actions"] == AUTHORIZED_ACTIONS, body["authorized_actions"]
        # 卡 e0753745（老板裁决 ②）：`settlement.enforcement` 多了两个**现测**键
        # （`effective` / `effective_source`）—— 那是"闸门此刻开没开"的读回值，
        # 不是常量（它会随 env 变）。所以这里改成：**剥掉这两个键后必须逐字相等**，
        # 并单独断言那两个键存在且类型正确 —— 判据强度不变（常量段仍然逐字比）。
        _settle_const = {k: v for k, v in body["settlement"].items() if k != "enforcement"}
        _settle_const["enforcement"] = {
            k: v for k, v in body["settlement"]["enforcement"].items()
            if k not in ("effective", "effective_source")
        }
        assert _settle_const == SETTLEMENT_POLICY, _settle_const
        _enf = body["settlement"]["enforcement"]
        assert isinstance(_enf["effective"], bool), _enf
        assert _enf["effective_source"] in (
            "env:TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK", "settings", "default"
        ), _enf
        # 枚举外键一个都不许有（防"又悄悄加了个没人知道的键"）
        assert set(_enf) - set(SETTLEMENT_POLICY["enforcement"]) == {"effective", "effective_source"}, _enf
        assert body["counters"] == COUNTER_SEMANTICS, body["counters"]
        assert body["error_codes"] == ERROR_CODES, body["error_codes"]
        # E1（task-14）：谱系写端点契约同样是**常量段**（原样引用，不是派生文案）
        from app.constants import LINEAGE_WRITE_CONTRACT
        assert body["states"]["lineage"]["write_contract"] == LINEAGE_WRITE_CONTRACT, \
            body["states"]["lineage"]["write_contract"]

        # 上限值防"只改一处"：契约里写的上限必须**就是**constants 里那个常量的值
        # （若有人日后把 constants 的 limits 写成字面量 20/200 而改了 BRANCH_LABEL_MAX，
        #  这条会红 —— 端点实现用的正是后者）
        from app.constants import BRANCH_LABEL_MAX, LINEAGE_TITLE_MAX
        limits = body["states"]["lineage"]["write_contract"]["limits"]
        assert limits["branch_label"] == BRANCH_LABEL_MAX, (limits, BRANCH_LABEL_MAX)
        assert limits["title"] == LINEAGE_TITLE_MAX, (limits, LINEAGE_TITLE_MAX)
        # 组装函数与端点同一份内容（端点薄封装，不存在第二条真相处）
        assert body == policy_mod.build_policy(), "endpoint payload != build_policy()"
        # 反向哨兵：把常量改一点点，parity 必须能发现（防"恒真断言"）
        tweaked = dict(body)
        tweaked["version"] = POLICY_VERSION + "-drift"
        assert tweaked != policy_mod.build_policy()
        print("T54-POLICY-PARITY-OK")
        """
    )
    expect_ok(proc, "T54-POLICY-PARITY-OK")


def test_policy_endpoint_is_readonly():
    """⑥ 只读：连调两次 + handoff 一次，库内所有表计数不变（activity_log 不新增行）。"""
    proc = run_http_script(
        """
        import sqlite3
        from app.database import DB_PATH

        def counts():
            with sqlite3.connect(DB_PATH) as conn:
                tables = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")]
                return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}

        before = counts()
        assert before["activity_log"] == 0, before
        for _ in range(2):
            r = await c.get("/api/agent/policy")
            assert r.status_code == 200, r.text
            assert r.json()["version"]
        after = counts()
        assert after == before, (before, after)
        # 表集合本身也没被端点改动（schema 未变）
        assert set(after) == set(before)
        print("T54-POLICY-READONLY-OK")
        """
    )
    expect_ok(proc, "T54-POLICY-READONLY-OK")
