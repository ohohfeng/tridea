"""卡 2808f276（老板 2026-10-07 裁决）：**「AI 是怎么被叫醒的」必须写进契约**。

## 缺陷（实测）

唯一把板面变化**主动**送给 AI 的机制 —— Hermes cron `tridea-patrol` ——
**自 2026-09-29T23:56:47 起 paused，已停 7 天**，且 `paused_reason=None`（**静默停**）。
而 `policy.entrypoints` 只列三个**被动**入口，**一个字都没提它**
⇒ 接入方读契约会以为「板面变化会自动到达」。

## 老板裁决（逐字）

> 「**不重启 cron，因为我现在已经在「人工催进度」了，没必要让 cron 来接手。**」

⇒ 现状 = **人工驱动**，这是**有意的设计选择，不是故障** —— 但必须写进契约。

## 判据（每条都能失败）

· **W1**：`entrypoints.wake_up` 必须存在（★ 修前没有 ⇒ 这条会红）；
· **W2**：`mode` 必须是 `manual` —— 且**老板裁决改变它时必须同步改这里**；
· **W3**：必须写明「**不是故障**」并**引用老板原话**（否则接入方会去"修"它）；
· **W4**：必须写明「若要恢复自动触达 ⇒ **需老板授权**」（不能悄悄恢复）。

## 为什么不探测探针状态

探针跑在 Hermes 侧（`%LOCALAPPDATA%/hermes/cron/jobs.json`），tridea 容器**读不到**
（容器只挂了 `X:/Workspace` 只读）。跨进程读别人的状态文件 = 造一个**会静默失效**的耦合。
⇒ 契约里**声明**现状即可：稳定、可读、且**不假装能探测**。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.policy import build_policy  # noqa: E402


def test_wake_up_channel_is_declared_in_contract():
    """W1–W4：主动触达通道的状态必须在契约里可读。"""
    ep = build_policy()["entrypoints"]
    # W1：修前没有这一段
    assert "wake_up" in ep, ("★ 契约没写「AI 是怎么被叫醒的」", list(ep.keys()))
    wu = ep["wake_up"]
    # W2：现状是人工驱动（老板 2026-10-07 裁决）
    assert wu.get("mode") == "manual", ("★ 触达模式变了却没同步契约", wu.get("mode"))
    # W3：必须说清「不是故障」并引原话 —— 否则接入方会去"修"它
    naf = wu.get("not_a_fault") or ""
    assert "不是故障" in naf or "不是" in naf, ("没说清这不是故障", naf)
    assert "人工催进度" in naf, ("没引用老板原话（接入方会以为是 bug）", naf)
    # W4：恢复自动触达 = 授权动作，不能悄悄做
    need = wu.get("if_you_need_auto") or ""
    assert "授权" in need, ("没写明「恢复自动触达需授权」", need)


def test_wake_up_mode_is_not_silently_changed_to_auto():
    """★ 反向闸：**若将来有人悄悄把 cron 重启并改 mode，这里必须红**。

    老板 2026-10-07 明确「不重启 cron」—— 那是一个**有意的决定**。
    若某天要改，必须**同时**改契约（这条会提醒），而不是只动 Hermes 侧。
    """
    wu = build_policy()["entrypoints"]["wake_up"]
    assert wu["mode"] == "manual", (
        "触达模式不是 manual —— 若老板已授权恢复自动触达，请同步更新本条与契约文案",
        wu,
    )
    # 且必须仍保留「不重启」的历史背景（改 mode 时不能把这段静默删掉）
    bg = wu.get("background") or ""
    assert "tridea-patrol" in bg, ("丢了 patrol 的背景说明", bg)
    assert "2026-09-29" in bg, ("丢了停摆日期（那是事实，不是叙述）", bg)

def test_ui_gaps_are_declared_not_silent():
    """卡 ee2f0427 验收标准第 2 条：**不补的必须显式写进契约，不许沉默**。

    实测：4 个能力**有端点、有 CLI，但前端 `*.tsx` 零调用**
    （`judgeNotes` / `reviseInsight` / `createTaskSteps` / `updateNoteAttribution`）。
    它们**不是闭环断点**（AI 侧路径通），但人用 UI 时做不到 —— 所以必须**声明**。

    ★ 本判据**能失败**：删掉 `ui_gaps` 或把它清空 ⇒ 红。
    """
    ep = build_policy()["entrypoints"]
    assert "ui_gaps" in ep, ("★ 契约没登记「哪一端缺」—— 验收标准第 2 条要求不许沉默", list(ep.keys()))
    gaps = ep["ui_gaps"]
    items = gaps.get("items") or []
    assert len(items) >= 4, ("★ ui_gaps 项数变少了（有 UI 接上了吗？若是，请同步契约）", items)
    blob = " ".join(items)
    for fn in ("judgeNotes", "reviseInsight", "createTaskSteps", "updateNoteAttribution"):
        assert fn in blob, (f"★ {fn} 未登记（它在前端零调用）", items)
    assert gaps.get("why_not_deleted"), ("必须说明「为什么不删」", gaps)
