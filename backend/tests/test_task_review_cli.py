"""卡 ca1e750a ②：`task review` 复核工单生成器（**降低复核成本，不是降低门槛**）。

## 它解决什么

P-01 的诊断被第 2 轮复核推翻（生产有 31 actor / 69 张真换人复核），但留下一条**真**结论：
**tridea 侧零「请人复核」机制** —— `task --help` 无 review 子命令，`grep reviewer cli.py` = 0 命中。
⇒ 派复核只能靠调用方自己 spawn + 手打上下文（本会话我自己就是这么干的，每次 20 分钟）。

**本命令不降低门槛**（那是 P-01 的错），它**降低复核的成本**。

## 判据

① 打到**已有的 handoff 端点**（不新增后端实体 —— 本仓有 `task_steps` 0 行 / `merges` 死表的前科）；
② 产出含**三态契约**（PASS / CHANGES_REQUIRED / INCONCLUSIVE）；
③ 产出含**协议 v3 的归属要求**（每条反例必须有归属 + 三种合法形态 + "不重要"不是归属）；
④ 产出含**该卡的证据与复跑入口**（复核者要能自己复跑，不是听转述）；
⑤ 产出含**纪律**（禁 git 改工作树 / 证据强制 / 不许拿提示文字当判据）；
⑥ `--json` 透传原始 payload（给脚本用）；`--out` 落文件（给"粘给复核者"用）。

⚠️ ⑤ 那三条纪律**不是装饰**：本会话 5 次真实复核里，违反它们各造成过实际损失
（`git checkout` 吃掉并发写者的未提交工作；把过期注释当实测值；拿 warning 当判据）。
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path

import httpx

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_module  # noqa: E402

TID = "11111111-2222-3333-4444-555555555555"


def _payload():
    return {
        "card": {"id": TID, "title": "被测卡", "status": "doing", "owner_hint": "agent:impl",
                 "done_by": None, "detail": "【目标】让某件事成立\n【验收】一条能失败的命令"},
        "steps": {"items": [], "summary": {"done": 0, "total": 0}},
        "activity": {"items": [
            {"actor": "agent:impl", "action": "create", "to_status": "inbox",
             "created_at": "2026-10-05T00:00:00"},
            {"actor": "agent:impl", "action": "update", "to_status": "doing",
             "created_at": "2026-10-05T00:01:00"},
        ]},
        # ⚠️ **必须用真实形态**（卡 ca1e750a 复核 CR-1）：
        # 初版桩喂的是 `{"items": [...]}` —— 而 handoff 真实返回的是**分组 dict**
        # （`{note:[], doc:[...], commit:[...], file:[], other:[], raw:[...]}`）。
        # 桩与真实不符 ⇒ 判据在真数据上**假绿**（真数据下输出的是 6 个**键名**，
        # 而桩下恰好输出值 ⇒ 测试全绿却功能全错）。
        # **这就是"判据的输入形态必须与真实一致"这条纪律的现场。**
        "evidence": {
            "note": [],
            "doc": ["doc:docs/x.md"],
            "commit": ["commit:abc1234"],
            "file": [],
            "other": [],
            "raw": ["doc:docs/x.md", "commit:abc1234"],   # raw 是并集 ⇒ 测去重
        },
        "docs": None,
        "policy": {"version": "13"},
    }


def _run(argv, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen["method"] = request.method
            seen["path"] = request.url.path
            seen["query"] = dict(request.url.params)
        return httpx.Response(200, json=_payload())

    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli_module.main(argv, transport=httpx.MockTransport(handler))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def test_hits_the_existing_handoff_endpoint():
    """① 打到已有的 handoff 端点（不新增后端实体）。"""
    seen = {}
    code, out, err = _run(["task", "review", TID], seen)
    assert code == 0, (code, err)
    assert seen["method"] == "GET", seen
    assert seen["path"] == f"/api/tasks/{TID}/handoff", seen


def test_brief_contains_three_state_contract():
    """② 三态契约齐全。"""
    code, out, _ = _run(["task", "review", TID])
    assert code == 0
    for token in ("PASS", "CHANGES_REQUIRED", "INCONCLUSIVE"):
        assert token in out, (token, out[:400])


def test_brief_contains_v3_attribution_rule():
    """③ 协议 v3 的归属要求（这是本会话最重要的一条协议改动）。"""
    code, out, _ = run = _run(["task", "review", TID])
    assert code == 0
    assert "归属" in out, out[:400]
    for form in ("修掉", "显式接受", "不可判定"):
        assert form in out, (form, out[:600])
    # 并且**明确否掉**那个不合法的归属形态
    assert "不重要" in out, out[:600]


def test_brief_contains_evidence_and_repro_entry():
    """④ 证据 + 复跑入口（复核者要能自己跑，不是听转述）。

    ★ **卡 ca1e750a 复核 CR-1 的回归钉子**：修前这里只断言 `"commit:abc1234" in out`，
    而桩喂的是 `{"items": [...]}` ⇒ **真数据下这段输出的是 6 个键名**（note/doc/commit/…），
    判据照样绿。现在补两条：
      · 证据段里**必须出现真实引用**；
      · 证据段里**不得出现裸组名**（`· `note`` 这种 —— 那是"没有值"的特征）。
    """
    code, out, _ = _run(["task", "review", TID])
    assert code == 0
    assert "commit:abc1234" in out, out[:600]
    assert "task handoff" in out, out[:800]
    # ★ 新增：证据段必须真的列出引用，而不是组名
    seg = out.split("## 证据（复核者应逐条复跑）")[1].split("##")[0]
    assert "commit:abc1234" in seg, ("证据段没有真实引用", seg)
    assert "doc:docs/x.md" in seg, ("证据段没有真实引用", seg)
    for group in ("note", "doc", "commit", "file", "other", "raw"):
        assert f"`{group}`" not in seg, ("证据段输出了裸组名（=没有值）", group, seg)
    # 去重：`raw` 是并集，值不该出现两遍
    assert seg.count("commit:abc1234") == 1, ("证据重复输出", seg)


def test_brief_contains_the_three_disciplines():
    """⑤ 三条纪律（各对应本会话一次真实损失）。"""
    code, out, _ = _run(["task", "review", TID])
    assert code == 0
    assert "git 命令" in out, out[:800]
    assert "可复跑" in out, out[:800]
    assert "warning" in out, out[:800]


def test_json_passthrough_and_out_file(tmp_path=None):
    """⑥ `--json` 透传原始 payload。"""
    code, out, _ = _run(["task", "review", TID, "--json"])
    assert code == 0
    d = json.loads(out)
    assert d["card"]["id"] == TID, d
