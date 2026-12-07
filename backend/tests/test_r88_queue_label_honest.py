"""R88 · 用户裁决 req 452 第①切片：决策队列文案如实化（源码机械判据）。

真相（政策 A 演进，卡 08bf3206 · 2026-11-14）：agent_actionable 桶仍是
content_text 非空 + mtime 早于 7 天的机械分桶、不含孤儿判定；但 LLM
caption/summary 已在勾选行展示（仅供参考、不能全信），且人工预批准批次成为
AI delete 的唯一授权面 —— 旧 tooltip 的「未经 LLM 分析」已不再成立，
被新口径取代。本测试钉住：旧误导标签/tooltip 消失、新标签/tooltip/说明行如实。
"""
from __future__ import annotations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRONT = ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"
OLD_LABEL = "可交 AI 处置"
OLD_TIP = "AI 可以建议 keep / archive"
NEW_LABEL = "有正文且超 7 天 · 待核对"

def _src():
    return FRONT.read_text(encoding="utf-8")

def test_01_misleading_label_and_tooltip_gone():
    s = _src()
    assert OLD_LABEL not in s, "旧误导标签仍在"
    assert OLD_TIP not in s, "旧 tooltip 仍声称 AI 可处置"
    assert NEW_LABEL in s, "新如实标签缺失"

def test_02_new_tooltip_states_the_gate():
    """tooltip 新口径（政策 A）：机械分桶 + caption/summary 已展示仅供参考 + 人工预批准唯一授权面。"""
    s = _src()
    assert "机械分桶" in s
    assert "人工预批准是唯一授权面" in s, "tooltip 必须点明政策 A 的授权面"
    assert "未经 LLM 分析" not in s, "旧口径已失效（caption/summary 现已展示）——不得回流"
    assert "422" in s, "tooltip 必须点明批外处置会被拒"

def test_03_caption_explains_limits_without_new_disclaimer():
    s = _src()
    assert "机械分桶" in s and "不含孤儿判定" in s
    assert "仅供参考" in s, "说明行必须写明 LLM 粗筛的参考属性（老板口径：只能粗略不能全信）"
    assert "data-queue-honest" in s, "说明行需可数/可定位"
    # R70 用户选 A：单句免责声明不得被这次改动复活
    assert "图注只帮检索" not in s


def test_04_honest_hint_precedes_rows():
    s = _src()
    assert s.index("data-queue-honest") < s.index("activeRows.map"), "说明行必须在列表之前（否则 210px 滚动区里看不到）"
