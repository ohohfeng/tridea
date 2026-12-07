"""批次 3：LLM job 契约守卫（req 574）——纪律的机械载体。

三向对照（判据必须能失败）：
- 原样绿：注册表 ⊆ 契约表 ⊆ 注册表（双向对账，走 job_contracts.check_registry_contracts）；
- 负向红：monkeypatch 未登记 job_type / 无界形态 → **同一个守卫函数**返回非空问题清单
  （负向对照必须穿过真实守卫代码，不允许测试里重算一份——复核 2026-11-14 抓到的洞）；
- 形状红：非法词表 / batch 非正整数 / batch_max < batch / daily-cap 缺 env → 校验红。

⚠️ 本文件只做**声明契约**的机械校验；各形态的行为上限（每日闸数量、单批 20 等）
由各自的既有测试钉死（derived-data-lifecycle 的每日闸、r16/r20/r25 的 caption 批）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.services import jobs as jobs_mod  # noqa: E402
from app.services.derived_jobs import register_derived_job_handlers  # noqa: E402
from app.services.file_scan_jobs import register_file_scan_job_handlers  # noqa: E402
from app.services.job_contracts import (  # noqa: E402
    JOB_CONTRACTS,
    check_all_contracts_bounded,
    check_contract_shape,
    check_registry_contracts,
)
from app.services.req_derivation import register_req_derivation_job_handlers  # noqa: E402
from app.services.spec_jobs import register_spec_job_handlers  # noqa: E402
from app.services.upstream_jobs import register_upstream_job_handlers  # noqa: E402


@pytest.fixture()
def registry():
    """真实注册表：把全部 register_* 跑一遍（与 main.py lifespan 同清单）。"""
    jobs_mod._handlers.clear()
    register_spec_job_handlers()
    register_derived_job_handlers()
    register_upstream_job_handlers()
    register_req_derivation_job_handlers()
    register_file_scan_job_handlers()
    yield jobs_mod._handlers
    jobs_mod._handlers.clear()


def test_every_registered_job_has_contract(registry):
    """新增 job 忘登记契约 → 红（req 574 的主闸）。走守卫函数本体。"""
    assert check_registry_contracts(registry) == []


def test_no_phantom_contracts(registry):
    """删了 job 忘清契约表 → 红（防契约腐化成摆设）。走守卫函数本体。"""
    problems = [p for p in check_registry_contracts(registry) if "已不存在" in p]
    assert problems == []


def test_all_contract_shapes_are_valid():
    """词表 / batch 正整数 / batch_max ≥ batch / daily-cap 必须声明 env。走守卫函数本体。"""
    problems: list[str] = []
    for job_type, c in JOB_CONTRACTS.items():
        problems.extend(check_contract_shape(job_type, c))
    assert problems == []


def test_llm_bearing_jobs_are_never_unbounded():
    """纪律核心：碰 LLM 的 job 形态必须 ∈ {single, single+daily-cap, batch, manual-only}。
    走守卫函数本体。"""
    assert check_all_contracts_bounded() == []


# ---------------------------------------------------------------------------
# 负向对照：必须穿过与正向测试**同一个**守卫函数（复核 2026-11-14：测试里重算一份 =
# 守卫可被绕过，是假绿）
# ---------------------------------------------------------------------------


def test_guard_catches_unregistered_job(registry, monkeypatch):
    """变异：注册一个契约表里没有的 job_type ⇒ check_registry_contracts 报问题。"""

    async def rogue_handler(ctx, payload):  # pragma: no cover
        return {}

    monkeypatch.setitem(registry, "rogue_llm_job", rogue_handler)
    problems = check_registry_contracts(registry)
    assert problems, "守卫必须抓到未登记 job（负向对照）"
    assert any("rogue_llm_job" in p for p in problems), problems


def test_guard_catches_unbounded_form(monkeypatch):
    """变异：auto_combo 形态改成 "all-at-once" ⇒ 形状校验 + 无界禁令双双报问题。"""
    monkeypatch.setitem(JOB_CONTRACTS, "auto_combo",
                        {"llm": "chat", "form": "all-at-once"})
    shape_problems = check_contract_shape("auto_combo", JOB_CONTRACTS["auto_combo"])
    assert shape_problems, "形状校验必须红（form 不在词表）"
    bounded_problems = check_all_contracts_bounded()
    assert bounded_problems, "无界禁令必须红（LLM 型 + all-at-once）"


def test_guard_catches_bad_batch(registry, monkeypatch):
    """变异：batch 形态带非正整数 / batch_max < batch ⇒ 形状校验红。"""
    monkeypatch.setitem(JOB_CONTRACTS, "embedding_backfill",
                        {"llm": "embed", "form": "batch", "batch": 0, "batch_max": 5})
    problems = check_contract_shape("embedding_backfill", JOB_CONTRACTS["embedding_backfill"])
    assert problems, "batch=0 必须红"