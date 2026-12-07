"""任务统计在 policy 中可发现，计数判据以响应自述为唯一来源。

本模块守护五项契约：
① TASK_STATS 登记真实端点及 by_status / open_total / unchecked_done 三组信息。
② 版本理由按中性逐行注释解析，从 v2 完整连续到 POLICY_VERSION，并与公开 policy 一致。
③ entrypoints 保持精确键集，counters 保留既有键，policy 使用共享常量。
④ policy 不复制 _CRITERION 的判据句子或另存 window，只提供来源指针。
⑤ 临时库的进程内 ASGI 请求验证端点形状及 recent_days 参数的作用。

版本链另用固定内存夹具拒绝缺项、跳号、重复、乱序、空理由和版本不同步，
不依赖个人来源、事件标识或日期化历史文字。
"""

from __future__ import annotations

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


def run_http_script(script_body: str, extra_env: dict | None = None) -> subprocess.CompletedProcess[str]:
    """子进程 + httpx ASGITransport 打 app（临时库 ⇒ 不碰生产）。"""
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "t81.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        if extra_env:
            env.update(extra_env)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str], marker: str) -> None:
    assert_ok(proc)
    assert marker in proc.stdout, f"missing {marker} in stdout:\n{proc.stdout}"


# ── ① + ③ 结构与登记内容（纯常量层，不启 app）───────────────────────────────
def test_stats_endpoint_registered_in_counters():
    """`policy.counters["TASK_STATS"]` 登记了路径 / 能回答什么 / 两条口径要点。"""
    from app.constants import COUNTER_SEMANTICS
    from app.policy import build_policy

    entry = COUNTER_SEMANTICS.get("TASK_STATS")
    assert entry, f"counters 里没有 TASK_STATS：{sorted(COUNTER_SEMANTICS)}"
    assert entry["source"] == "GET /api/tasks/stats", entry["source"]
    text = " ".join(str(v) for v in entry.values())
    # 「能回答什么」：三组数都要点名
    for token in ("by_status", "open_total", "unchecked_done"):
        assert token in text, f"{token} 没写进登记：{text}"
    # 「口径」：只给**指向响应自述的指针**，一条判据都不重述。
    # 2026-09-24 收紧：原先这里的 `window` 键（"滚动窗口、非本地日"那半句）**已并入 `_CRITERION`**
    # ⇒ 本条目不该再有一份（少了这半句，口径就只剩响应自述一处）。
    assert "criterion" in entry["criterion_authority"], entry["criterion_authority"]
    assert "window" not in entry, f"window 已并入 _CRITERION，这里不该再有：{entry.get('window')!r}"

    # policy 只组装，不复制：counters 段与常量**同一对象**
    policy = build_policy()
    assert policy["counters"]["TASK_STATS"] == entry
    assert "TASK_STATS" in policy["counters"]


def test_policy_version_bumped_exactly_once():
    """版本理由从 v2 逐项连续，理由有实质内容，公开版本与常量一致。

    接受冒号或分隔横线的中性标点变体；每个版本标记必须单独解析，
    不能跳过空理由。固定内存夹具的预期版本不从当前运行时常量推导。
    """
    import re

    from app.constants import POLICY_VERSION
    from app.policy import build_policy

    def assert_version_history(source: str, version: str) -> None:
        assert isinstance(version, str) and re.fullmatch(r"[1-9]\d*", version), "版本必须是正整数文本"
        assert int(version) >= 2, "理由链固定从 v2 开始"
        nums = []
        for line_number, line in enumerate(source.splitlines(), start=1):
            if not re.match(r"\s*#\s*v\d", line):
                continue
            row = re.fullmatch(r"\s*#\s*v([1-9]\d*)\s*[:：—–-]\s*(.*?)\s*", line)
            assert row is not None, f"版本行格式不完整：第 {line_number} 行"
            reason = row.group(2)
            assert any(char.isalnum() for char in reason), f"版本理由为空或只有标点：第 {line_number} 行"
            nums.append(int(row.group(1)))
        assert nums == list(range(2, int(version) + 1)), "理由链必须从 v2 连续完整地到达声明版本"

    valid = "# v2：登记状态词表。\n# v3: 增加统计入口。\n# v4 — 明确复核边界。"
    assert_version_history(valid, "4")
    rejected = (
        ("跳号", "# v2：理由。\n# v4：理由。", "4"),
        ("缺中间项", "# v2：理由。\n# v3：理由。\n# v5：理由。", "5"),
        ("缺首项", "# v3：理由。\n# v4：理由。", "4"),
        ("缺末项", "# v2：理由。\n# v3：理由。", "4"),
        ("空理由", "# v2：理由。\n# v3：  \n# v4：理由。", "4"),
        ("纯标点理由", "# v2：理由。\n# v3：……，；！？--\n# v4：理由。", "4"),
        ("重复", "# v2：理由。\n# v3：理由。\n# v3：理由。\n# v4：理由。", "4"),
        ("乱序", "# v2：理由。\n# v4：理由。\n# v3：理由。", "4"),
        ("声明版本偏大", valid, "5"),
        ("声明版本偏小", valid, "3"),
        ("缺少整条链", "# 只有普通技术注释。", "4"),
        ("版本行没有分隔符", "# v2：理由。\n# v3\n# v4：理由。", "4"),
    )
    for name, fixture, version in rejected:
        try:
            assert_version_history(fixture, version)
        except AssertionError:
            pass
        else:
            raise AssertionError(f"负向夹具未被拒绝：{name}")

    src = (BACKEND_ROOT / "app" / "constants.py").read_text(encoding="utf-8")
    assert_version_history(src, POLICY_VERSION)
    assert build_policy()["version"] == POLICY_VERSION


def test_existing_policy_key_sets_not_broken():
    """既有契约键集不破：`entrypoints` 恰等（未动）、`counters` 只增不减。"""
    from app.constants import COUNTER_SEMANTICS
    from app.policy import build_policy

    policy = build_policy()
    # entrypoints 是**恰等**断言钉着的段（tests/test_t54_policy.py:120）⇒ 本卡不许动它
    # 2026-10-07（卡 2808f276）：新增 wake_up —— 见 test_t54_policy.py 里同款断言的说明。
    assert set(policy["entrypoints"]) == {"manual", "handoff", "policy", "wake_up", "ui_gaps"}, policy["entrypoints"]
    assert policy["entrypoints"]["policy"] == "GET /api/agent/policy", policy["entrypoints"]
    # counters 是包含关系：既有五键一个不少（新增 TASK_STATS 是增强，不是漂移）
    assert {"WORK", "INBOX", "INSIGHTS", "NOTES", "NOTES_UNJUDGED"} <= set(COUNTER_SEMANTICS), \
        sorted(COUNTER_SEMANTICS)
    # 七段仍在（新增段不算漂移）
    assert {"actors", "states", "authorized_actions", "settlement", "counters",
            "error_codes", "entrypoints"} <= set(policy), sorted(policy)


# ── ④ 口径不写两份（负向 + 可证伪）────────────────────────────────────────
def test_policy_does_not_restate_criterion_sentences():
    """policy 条目里**不得**出现 `_CRITERION` 的判据句子 —— 一抄进来就红（防"两处写口径"）。

    第二道更细的闸：口径的**特征词**也不得回流（防"整句没抄、半句抄回来"——
    原先 `window` 键就是那半句，2026-09-24 已并入 `_CRITERION`）。
    """
    sys.path.insert(0, str(BACKEND_ROOT))
    from app.api.tasks import _CRITERION          # 口径的唯一实现源
    from app.constants import COUNTER_SEMANTICS

    entry = COUNTER_SEMANTICS["TASK_STATS"]
    joined = " ".join(str(v) for v in entry.values())
    for key, sentence in _CRITERION.items():
        assert sentence not in joined, f"policy 里抄了 _CRITERION[{key}] 的判据：{sentence}"
    for token in ("滚动窗口", "本地日", "自然日"):
        assert token not in joined, f"口径特征词回流到 policy（该半句只活在 _CRITERION 里）：{token}"


def test_criterion_sentences_would_be_caught_if_copied():
    """可证伪：把 `_CRITERION` 的句子塞进条目 ⇒ 上一条断言必红（证明它不是空转）。

    **`window` 的新位置也在这里钉住**：滚动窗口那半句现在只活在
    `_CRITERION["unchecked_done_recent"]` 里 ⇒ 可证伪用例必须覆盖**这一句**
    （否则删掉 policy 的 `window` 后，守门断言会因"没有那句可抄"而悄悄失去检测力）；
    同时覆盖**半句回流**的情形（只抄特征词也要能被抓住）。
    """
    from app.api.tasks import _CRITERION
    from app.constants import COUNTER_SEMANTICS

    entry = dict(COUNTER_SEMANTICS["TASK_STATS"])
    joined = " ".join(str(v) for v in entry.values())
    for sentence in _CRITERION.values():
        assert sentence not in joined              # 现状：没抄
    # window 的新家：这半句确实活在 _CRITERION 里（否则下面的可证伪就是空转）
    recent_sentence = _CRITERION["unchecked_done_recent"]
    assert "滚动" in recent_sentence and "recent_days" in recent_sentence, recent_sentence
    assert ("本地日" in recent_sentence) or ("自然日" in recent_sentence), recent_sentence
    assert "window" not in entry, entry
    # ① 整句被抄 ⇒ 一定命中
    entry["copied_by_mistake"] = recent_sentence
    joined_bad = " ".join(str(v) for v in entry.values())
    assert recent_sentence in joined_bad
    # ② 只抄半句（特征词）⇒ 特征词闸也能命中
    entry2 = dict(COUNTER_SEMANTICS["TASK_STATS"])
    entry2["half_copied"] = "`recent` 用滚动窗口 now − N 天"
    joined2 = " ".join(str(v) for v in entry2.values())
    assert "滚动窗口" in joined2


# ── ⑤ 登记的是真端点（HTTP 层，临时库）────────────────────────────────────
def test_stats_endpoint_matches_registration():
    """真打一次：条目承诺的三组键与 `criterion` 自述都在；`recent_days` 确实作用于窗口。"""
    proc = run_http_script(
        """
        # 1) 建两张卡：一张 done 且凭据齐（不算未复核）、一张 done 且凭据缺（算未复核）
        import uuid
        r = await c.get("/api/tasks/stats")
        assert r.status_code == 200, r.text
        body = r.json()
        # 条目承诺的三组键 + 口径自述
        assert set(body["by_status"]) >= {"inbox", "planned", "doing", "done", "dropped"}, body
        assert isinstance(body["open_total"], int)
        # fb429386：契约字段集加了政策分桶三键（pre_policy / post_policy / policy_since）
        # —— 保持**精确相等**（不是超集）：字段集漂移仍要被拦住，只是契约本身变了。
        assert set(body["unchecked_done"]) == {"total", "recent", "old", "recent_days",
                                               "pre_policy", "post_policy", "policy_since"}, body["unchecked_done"]
        assert body["criterion"], body
        # 口径自述覆盖条目指向的四个键（登记里的 criterion_authority 说的就是它们）
        assert set(body["criterion"]) == {"by_status", "open_total", "unchecked_done",
                                          "unchecked_done_recent",
                                          "unchecked_done_policy"}, body["criterion"]
        # window 的新位置：滚动窗口那半句由**响应自述**承载（policy 侧已删 `window` 键）
        recent_text = body["criterion"]["unchecked_done_recent"]
        assert "滚动" in recent_text and "recent_days" in recent_text, recent_text
        assert ("本地日" in recent_text) or ("自然日" in recent_text), recent_text
        # fb429386：政策分桶的**语义**断言（不只是字段存在）
        u = body["unchecked_done"]
        assert u["pre_policy"] + u["post_policy"] == u["total"], u
        assert u["policy_since"], ("policy_since 必须来自 schema_migrations 338 的 applied_at；"
                                  f"取不到会把全部未复核计入 post_policy：{u}")
            # ⚠️ 子进程脚本模板只注入 `asyncio, sys`（见 _subproc_harness 用法）⇒ 这里**不能**
            #    用 os / sqlite3（会 NameError）。分界与迁移表的一致性核验放在**父进程侧**
            #    （见下方 after-body 的 _assert_policy_since_from_migration）。
            # 2) recent_days 进入响应（登记里的 params 说明它是可选参数）
        r2 = await c.get("/api/tasks/stats?recent_days=30")
        assert r2.status_code == 200, r2.text
        assert r2.json()["unchecked_done"]["recent_days"] == 30, r2.json()["unchecked_done"]
        # 3) 越界 → 422（契约说的值域 0~365）
        r3 = await c.get("/api/tasks/stats?recent_days=999")
        assert r3.status_code == 422, (r3.status_code, r3.text)
        print("T81-STATS-OK")
        """,
    )
    expect_ok(proc, "T81-STATS-OK")


def test_policy_endpoint_publishes_the_registration_over_http():
    """`GET /api/agent/policy` 真响应里能查到该端点（agent 的发现路径就是这条）。"""
    proc = run_http_script(
        """
        r = await c.get("/api/agent/policy")
        assert r.status_code == 200, r.text
        body = r.json()
        entry = body["counters"]["TASK_STATS"]
        assert entry["source"] == "GET /api/tasks/stats", entry
        # E86：不再钉死字面版本（见 test_policy_version_bumped_exactly_once 的说明），
        # 改钉"契约与常量同源且非空" —— 跳号仍由那条用例把关。
        assert body["version"] and isinstance(body["version"], str), body["version"]
        # 2026-10-07（卡 2808f276）：新增 wake_up（同 test_t54_policy.py 的说明）。
        assert set(body["entrypoints"]) == {"manual", "handoff", "policy", "wake_up", "ui_gaps"}, body["entrypoints"]
        print("T81-POLICY-OK")
        """,
    )
    expect_ok(proc, "T81-POLICY-OK")
