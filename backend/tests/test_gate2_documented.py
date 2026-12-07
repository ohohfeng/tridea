"""卡 9aeaffbf：闸② 的**定性**必须写在代码里（否则读者会误判）。

## 为什么需要这条守卫

闸②（diversity）在 live 数据上**拦截力恒为 0**（实测上界 0.9015 < 阈值 0.97）。
若代码里**不写明**这件事，会出两种误判：
· 读者以为「重复没被拦住 = 闸② 失灵」⇒ 去调它（**实测纯亏**：+7 拦截 / 7 误伤）；
· 或者以为「闸② 在正常工作」⇒ 不知道真正在拦的是 `same_note_set`。

## 判据（成对）

· **G1** 模块 docstring 必须写明「闸② 在 live 数据上拦下 0 / 是防御性闸」；
· **G2 ★ 成对** 必须**同时**写明「不改它」的理由（防止有人只看到"它是死闸"就去删）。

★ **G2 的必要性**：只断言 G1 的话，docstring 光写"闸② 是死闸"就绿 ——
而读者读到"死闸"的自然反应是**删掉它**。G2 钉住"保留 + 为什么"。
"""
from __future__ import annotations

from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "app" / "engine" / "semantic_dedup.py"


def _doc() -> str:
    src = MODULE.read_text(encoding="utf-8")
    start = src.index(chr(34) * 3)
    end = src.index(chr(34) * 3, start + 3)
    return src[start:end]


def test_gate2_is_documented_as_defensive():
    """G1：必须写明闸② 在 live 数据上拦下 0。"""
    d = _doc()
    assert "闸②" in d, "模块 docstring 必须提到闸②"
    assert "0.9015" in d, ("★ 必须写明实测上界 0.9015（可核对的数字，不是形容词）", d[:400])
    assert "拦截力恰为 0" in d or "拦下 = 0" in d or "不期待它触发" in d, (
        "★ 必须写明它实际拦下 0", d[:400])


def test_gate2_is_kept_with_reason():
    """G2 ★ 成对：必须写明「不改它」的理由（否则读者会去删）。"""
    d = _doc()
    assert "不改" in d, ("★ 必须写明「为什么保留」—— 只写「它是死闸」会诱导删除", d[:400])
    assert "纯亏" in d or "误伤" in d, ("★ 保留理由必须提到实测代价", d[:600])
    assert "别删它" in d or "保留" in d, ("★ 必须明确说「保留」", d[:600])
