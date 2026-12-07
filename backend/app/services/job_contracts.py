"""LLM job 契约声明表（批次 3，req 574 · 用户 2026-11-14 05:57 纪律）。

**纪律原文**：量大任务必须分批定时激活，不许一个 LLM 定时任务一次处理全量；
完整 B（裁决写回）同理——多批扫描若要调 LLM，必须分开。

本表是这条纪律的**机械载体**：每个 job_type 必须声明自己的 LLM 用量形态，
`tests/test_job_contracts.py` 双向对账：
- 新注册 job 忘了登记 ⇒ 红（逼作者先想清楚分批形态）；
- 删了 job 忘清表 ⇒ 红（防契约腐化成摆设）。

形态词表（`form`）：
- `single`           —— 单条/job（事件驱动或调度单选），天然限速；
- `single+daily-cap` —— 单条/job + 每日上限闸（AUTO_COMBO_MAX_PER_DAY）；
- `batch`            —— 每激活 ≤ batch 条 + 持久游标（状态字段/指针）推进，下次激活继续；
- `trigger-only`     —— job 只触发，LLM 在后续阶段自带分批（如 caption_pass 单批 20）；
- `manual-only`      —— 仅手动 API，无定时（用户按需 = 天然限速）。

`llm` 词表：`chat` / `embed` / `vision` / None（非 LLM）。
新增 LLM job 的正确姿势：先想好分批形态 → 在这里登记 → 再写 handler；
想要"一次处理全量"？词表里没有这个形态，这就是闸。
"""
from __future__ import annotations

from typing import Any

LLM_FORMS = ("single", "single+daily-cap", "batch", "trigger-only", "manual-only")
LLM_ENGINES = ("chat", "embed", "vision", None)

JOB_CONTRACTS: dict[str, dict[str, Any]] = {
    # ── chat ──────────────────────────────────────────────────────────────
    # derived_jobs：调度侧随机单选 1 张 ready note + 每日闸（AUTO_COMBO_MAX_PER_DAY）
    "auto_combo": {
        "llm": "chat", "form": "single+daily-cap",
        "cap_env": "AUTO_COMBO_MAX_PER_DAY",
    },
    # spec_jobs：仅手动 API 触发，用户按需 = 天然限速
    "spec_generate": {"llm": "chat", "form": "manual-only"},
    "spec_regenerate": {"llm": "chat", "form": "manual-only"},
    # ── embed ─────────────────────────────────────────────────────────────
    # derived_jobs：建卡/改卡时逐条入队（事件驱动）
    "note_embedding": {"llm": "embed", "form": "single"},
    # derived_jobs：默认每次 ≤20 条（BACKFILL_LIMIT），payload limit 可放大但硬顶 100；
    # 游标 = embedding_status 状态字段，没处理完的下次激活继续；follow-up 链禁用（防队风暴）
    "embedding_backfill": {"llm": "embed", "form": "batch", "batch": 20, "batch_max": 100},
    # ── trigger-only（LLM 在被触发阶段自带分批）──────────────────────────
    # file_caption 单批 ≤20 张 + 批间隔 30s；每 24h 一次扫描 ⇒ ≤20 vision 调用/天。
    # 批次 4（多扫描根）：run_scan_worker 顺序扫 N 个 enabled 根，但摘要/caption pass
    # 每 run 恰一次（全库）—— 跨根合计 ≤20，多根不放大 LLM 预算。
    "file_scan": {"llm": None, "form": "trigger-only",
                  "note": "每 run 顺序扫全部 enabled 根（基线逐根各记）；"
                          "caption_pass 每 run 恰一次、跨根合计 ≤20（TRIDEA_FILE_CAPTION_BATCH）"},
    # ── 非 LLM ────────────────────────────────────────────────────────────
    # upstream_jobs：GitHub REST（PAT 配额），无 LLM
    "upstream_check": {"llm": None, "form": "trigger-only",
                       "note": "GitHub API 配额闸在 upstream_jobs 内"},
    # req_derivation：纯 SQLite 行搬运（LLM 归并在 tridea 进程外，方案 A 分工）
    "req_derivation_sync": {"llm": None, "form": "trigger-only"},
}


# ---------------------------------------------------------------------------
# 守卫函数（tests/test_job_contracts.py 与负向对照共用同一实现——守卫必须可失败）
# ---------------------------------------------------------------------------

ALLOWED_LLM_FORMS = ("single", "single+daily-cap", "batch", "manual-only")


def check_registry_contracts(registry) -> list[str]:
    """双向对账：每个注册 job 必须有契约；每条契约必须指向真实 job。返回问题清单（空=过）。"""
    problems: list[str] = []
    for job_type in sorted(set(registry) - set(JOB_CONTRACTS)):
        problems.append(f"未登记 LLM 契约（先想清楚分批形态再写 handler）: {job_type}")
    for job_type in sorted(set(JOB_CONTRACTS) - set(registry)):
        problems.append(f"契约表里有已不存在的 job_type（删 job 要同步清表）: {job_type}")
    return problems


def check_contract_shape(job_type: str, c: dict) -> list[str]:
    """单条契约的形状校验：词表 / batch 正整数 / batch_max ≥ batch / daily-cap 必须声明上限。"""
    problems: list[str] = []
    if c.get("form") not in LLM_FORMS:
        problems.append(f"{job_type}: form {c.get('form')!r} 不在词表 {LLM_FORMS}")
    if c.get("llm") not in LLM_ENGINES:
        problems.append(f"{job_type}: llm {c.get('llm')!r} 不在词表 {LLM_ENGINES}")
    if c.get("form") == "batch":
        b = c.get("batch")
        if not isinstance(b, int) or isinstance(b, bool) or b < 1:
            problems.append(f"{job_type}: batch 形态必须带正整数 batch，got {b!r}")
        bm = c.get("batch_max")
        if bm is not None and (not isinstance(bm, int) or bm < (b or 0)):
            problems.append(f"{job_type}: batch_max {bm!r} 必须 ≥ batch")
    if c.get("form") == "single+daily-cap" and not c.get("cap_env"):
        problems.append(f"{job_type}: 每日闸必须声明上限的 env 名")
    return problems


def llm_form_bounded(c: dict) -> bool:
    """纪律核心判定：碰 LLM 的 job，形态必须是有界的（不存在"一次处理全量"这个词）。"""
    return c["form"] in ALLOWED_LLM_FORMS


def check_all_contracts_bounded() -> list[str]:
    """全部 llm 非空契约的无界禁令扫描。返回问题清单（空=过）。"""
    problems: list[str] = []
    for job_type, c in JOB_CONTRACTS.items():
        if c.get("llm") and not llm_form_bounded(c):
            problems.append(f"{job_type}: LLM 型 job 不允许无界形态 {c['form']!r}")
    return problems
