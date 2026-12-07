"""卡 63d02bb6 验收②：`known_version` 为空时，标题必须是**中性文案**（不是"有新版本"）。

## 为什么

修前标题恒为「「X」上游有新版本 <ver>」—— **即便 `known_version` 为空**。
而基线为空时，"有新版本"**没有可操作信息**：读者不知道"新"是相对**什么**而言的。

⇒ 与既有四态精神一致（`baselineVerdict()` 的 `no-local-tag` 用**中性文案**而非告警）：
  · 有基线 ⇒ 「上游有新版本 X」；
  · **无基线 ⇒ 「上游有版本 X（基线未知，需人工确认）」** —— 把「判不了」与「有新版本」分开。

## 判据（成对）

· **N1** 有基线 ⇒ 说「**有新版本**」；
· **N2 ★ 成对** 无基线 ⇒ **不得**说「有新版本」，且必须写明「基线未知，需人工确认」。

★ **N2 的必要性**：只断言 N1 的话，"恒用中性文案"也能让它绿 ——
而那会让**所有**卡都退化成"判不了"，等于把可操作信号也抹掉。
两条一起才钉住"**分档**"这件事。
"""
from __future__ import annotations

from types import SimpleNamespace

from app.services.upstream_jobs import _upstream_card_title


def _proj(name: str, known: str | None):
    return SimpleNamespace(name=name, upstream_known_version=known)


def test_title_says_new_version_when_baseline_exists():
    """N1：有基线 ⇒ 说「有新版本」。"""
    t = _upstream_card_title(_proj("proj-x", "v1.0.0"), "v2.0.0")
    assert "有新版本" in t, t
    assert "v2.0.0" in t, t
    assert "基线未知" not in t, t


def test_title_is_neutral_when_baseline_is_unknown():
    """N2 ★ 成对：无基线 ⇒ **不得**说「有新版本」，必须写明「基线未知」。"""
    t = _upstream_card_title(_proj("proj-x", None), "v2.0.0")
    assert "有新版本" not in t, (
        "★ 基线未知时说「有新版本」没有可操作信息 —— 读者不知道「新」是相对什么而言", t)
    assert "基线未知" in t and "需人工确认" in t, t
    assert "v2.0.0" in t, t


def test_title_treats_blank_baseline_as_unknown():
    """空白串与 None 同档（`""` 是"没填"，不是"填了空"）。"""
    for blank in (None, "", "   "):
        t = _upstream_card_title(_proj("proj-x", blank), "v2.0.0")
        assert "有新版本" not in t, (blank, t)
        assert "基线未知" in t, (blank, t)
