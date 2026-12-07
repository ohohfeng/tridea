"""卡 2a942477 / A7（老板 2026-10-04 授权）：`app_specs.status` 词表统一 + 白名单。

## 修前的问题（实测，非推测）

```
生产 app_specs 状态分布：{draft: 4, superseded: 5, verified: 9}    ← done 0 条
代码里的两条写入路径用了**两套互不重叠的词表**：
  services/spec_generation.py:234  _status_for_score() => needs_revision/draft/verified
  api/spec_ingest.py:373           **硬编码 status="done"**
grep APP_SPEC_STATUS backend/app => 0 命中        ← 完全没有任何白名单
前端 SpecPage.statusLabel() 只认 verified/draft/needs_revision/superseded
```

⇒ 三件事同时成立：① `done` 是"能存但显示不出来"的值（default 分支原样显示英文）；
   ② 没有任何东西拦得住任意字符串落库；③ 该 ingest 路径**生产从未走过**（0 条 `done`）。

## 处置（授权范围内）

· `constants.SPEC_STATUSES` = `[draft, needs_revision, verified, superseded]`（**单一来源**）；
· `SPEC_STATUS_DEFAULT = "verified"`（取代 ingest 的硬编码 `"done"`）；
· `spec_generation.py` 的 `status` 参数**过白名单**（fail-loud `ValueError`）；
· policy 顶层新增 `spec_statuses`（机读）；
· 前端给 `done` 留一个中文映射（**防御存量**，不是给新写入用）。

**为什么不把 `done` 加进白名单**：它不在任何展示词表里 ⇒ 加进去等于**保留一个能存但显示不出来的状态**。
**为什么不回填存量 `superseded` 5 条**：那是历史事实（时间都在 07-03～08-01），
回填＝倒填今天时间去描述过去，与 E48 的同一条纪律（编造审计）。

## 判据

① `SPEC_STATUSES` 是**所有写入点取值集合的超集**（防止将来又长出一套词表）；
② `_validate_spec_status` 对非法值**抛错**（不静默回落 —— 静默回落会让"我设了 X 存成 Y"不可见）；
③ `_status_for_score` 的三个返回值**都在白名单里**（防止它自己产出非法值）；
④ `spec_ingest.py` **不再有 `status="done"`** 字面量（AST/文本双查）；
⑤ 前端 `statusLabel` 对 `done` 有中文映射（防御存量）；
⑥ policy 暴露的词表 == 常量（parity）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.constants import SPEC_STATUS_DEFAULT, SPEC_STATUSES  # noqa: E402
from app.services.spec_generation import _status_for_score, _validate_spec_status  # noqa: E402

REPO_ROOT = BACKEND_ROOT.parent


def test_whitelist_is_the_single_source():
    """① 白名单内容与顺序稳定（改它必须是有意识的动作）。"""
    assert SPEC_STATUSES == ["draft", "needs_revision", "verified", "superseded"]
    assert SPEC_STATUS_DEFAULT in SPEC_STATUSES


def test_score_mapping_never_produces_an_illegal_value():
    """③ `_status_for_score` 的三个档位**必须都在白名单里**。

    这条防的是"白名单加了但生成侧漏了某个档"—— 那种情况下生成路径会在运行时炸。
    """
    for score in (0.0, 0.29, 0.3, 0.79, 0.8, 1.0):
        got = _status_for_score(score)
        assert got in SPEC_STATUSES, (score, got, SPEC_STATUSES)


def test_invalid_status_raises_loudly():
    """② 非法值**抛错**，不静默回落。"""
    import pytest

    with pytest.raises(ValueError) as ei:
        _validate_spec_status("done")
    assert "SPEC_STATUSES" in str(ei.value), str(ei.value)
    # 合法值原样返回
    for ok in SPEC_STATUSES:
        assert _validate_spec_status(ok) == ok


def test_ingest_no_longer_writes_literal_done():
    """④ `api/spec_ingest.py` 里**不该再有** `status="done"` 字面量。

    这是本次的**现场**：修前它逐字写着 `status="done"`，而 `done` 不在任何词表里。
    """
    src = (BACKEND_ROOT / "app" / "api" / "spec_ingest.py").read_text(encoding="utf-8")
    # 去掉注释行再查（注释里可能引用历史值）
    code_lines = [ln for ln in src.splitlines() if not ln.lstrip().startswith("#")]
    code = "\n".join(code_lines)
    assert not re.search(r"status\s*=\s*[\"\']done[\"\']", code), \
        "spec_ingest 仍在硬编码 status=\"done\""
    assert "SPEC_STATUS_DEFAULT" in code, "应该走常量而不是字面量"


def test_frontend_has_a_label_for_legacy_done():
    """⑤ 前端对 `done` 有中文映射（**防御存量**，不是给新写入用）。"""
    src = (REPO_ROOT / "frontend" / "src" / "pages" / "SpecPage.tsx").read_text(encoding="utf-8")
    assert re.search(r"case\s+'done'\s*:\s*return\s+'", src), \
        "SpecPage.statusLabel 缺 done 映射 ⇒ 存量 done 会原样显示英文"


def test_policy_exposes_the_same_whitelist():
    """⑥ policy 的词表 == 常量（parity，防两处漂移）。"""
    from app.policy import build_policy

    p = build_policy()["spec_statuses"]
    assert p["allowed"] == list(SPEC_STATUSES), p
    assert p["default_for_ingest"] == SPEC_STATUS_DEFAULT, p


def test_build_spec_rejects_illegal_status_end_to_end():
    """★ **独立复核 2026-10-05 抓到漏网的那条**：既有 6 条判据**没有一条端到端覆盖** _build_spec。

    复核者的变异实验：把 _build_spec 里的 `_validate_spec_status(...)` 调用**删掉** ⇒
    **6 条全绿**（漏网）。端到端补证：变异后 `status="done"` **真的落库**。

    本用例就是那条端到端腿：直接调 `_build_spec` 传非法 status ⇒ 必须抛错。
    （今天两个调用点都不传 status ⇒ 该路径"不可达"；但**不可达不等于不用守** ——
     它正是本批要守的"唯一外部入口"，将来谁传了 status 就靠这条拦。）
    """
    import pytest

    from app.services.spec_generation import _build_spec

    class _Combo:
        id = "c1"

    generated = {"feasibility_score": 0.9, "name": "n", "spec_markdown": "m"}
    # 必填的 keyword-only 参数（实测签名：user_prompt/thread_id/parent_spec_id/role）
    base = dict(user_prompt="p", thread_id="t", parent_spec_id=None, role="architect")
    # 合法：走白名单 → 不抛
    _build_spec(generated, [_Combo()], status="draft", **base)
    # 非法：**必须抛**（变异掉 _validate_spec_status 调用后，这条会红 ⇒ 判据非空转）
    with pytest.raises(ValueError):
        _build_spec(generated, [_Combo()], status="done", **base)


def test_policy_spec_statuses_is_top_level_and_shaped():
    """**独立复核 2026-10-05 抓到错插层级**：这两个键一度落进 `chair.lease_anomaly_paths`
    （该段语义是"会长租约异常路径"）⇒ 键集 9→13，而**没有任何测试守护**那个键集。

    本用例守两件事：① 它在**顶层**（不在 lease 段里）；② 形状正确。
    """
    from app.policy import build_policy

    p = build_policy()
    assert "spec_statuses" in p, "必须在顶层"
    lease = p["chair"]["lease_anomaly_paths"]
    assert "spec_statuses" not in lease, "不许落进 lease 段（语义不符）"
    assert "spec_status_default" not in lease, "同上"
    assert p["spec_statuses"]["allowed"] == list(SPEC_STATUSES)


def test_lease_anomaly_paths_key_set_is_pinned():
    """**独立复核 2026-10-05**：`chair.lease_anomaly_paths` 的键集**此前零测试守护**
    ⇒ 批1的错插才能全绿通过。

    这条把键集**钉死**：将来谁往里塞东西（或误插）都会红，必须显式改这里 ——
    那就逼他想清楚"这个键属于这一段吗"。
    """
    from app.policy import build_policy

    lease = build_policy()["chair"]["lease_anomaly_paths"]
    expected = {
        "ttl_bounds", "renew", "takeover", "takeover_audit", "expired_is_free",
        "status_semantics", "release_failure", "epoch_fencing", "no_db_edit",
        "high_risk_write_gate", "high_risk_actions",
    }
    assert set(lease) == expected, sorted(lease)
