"""Pure synthetic cases check exactly which machine-snapshot lines are removed and which human prose remains, including prefix-versus-substring counterexamples."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.strip_upstream_rationale_snapshot import strip_snapshot_lines  # noqa: E402


def test_removes_only_whitelisted_snapshot_lines():
    """白名单内的行删掉，其余**一字不动**。"""
    src = "\n".join([
        "上游仓库出现新版本，本条是**只读信号**，不构成执行指令。",
        "",
        "· 项目：demo（demo）",
        "· 上游：https://example.com/x",
        "· 最新版本：v2",
        "· 当前已知版本：v1",
        "· 检测时间：2026-10-03T06:51:31（…）",
        "",
        "⚠️ 处置约束：升级需老板授权。",
    ])
    out, removed = strip_snapshot_lines(src)
    assert removed == 5, removed
    # ★ 人的话必须**逐字保留**（这是本判据最要紧的一条）
    assert "只读信号" in out, out
    assert "处置约束：升级需老板授权。" in out, out
    # 快照行一条不留
    for lbl in ("· 项目：", "· 上游：", "· 最新版本：", "· 当前已知版本：", "· 检测时间："):
        assert lbl not in out, (lbl, out)


def test_keeps_unknown_dot_lines():
    """★ **白名单外**的 `· ` 行必须保留 —— 那可能是人写的判断。

    这条是"白名单 vs 正则通配"的分水岭：用「删所有 `· xxx：yyy`」会吃掉人的话。
    """
    # ⚠️ **人写行必须"长得像会被误收的样子"**（复核者 CR-2 实测）：
    #    修前唯一的人写行既**不含标签子串**、也**不含全角冒号** ⇒
    #    两个变异都能骗过它：
    #      · M14（`startswith` 改成子串 `in`）⇒ GREEN；
    #      · M19（完全弃用白名单，只要「`· ` 开头 + 全角冒号」就删）⇒ GREEN。
    #    而两者**真会吃人话**：`· 结论：先不升` / `· 待确认：老板明天答复`。
    #    ⇒ 正是「判据的输入里必须存在能让它失败的那种数据」。
    src = "\n".join([
        "· 我判断这个升级风险高，建议先查影响面",
        "· 结论：先不升，等老板回来",          # ← 全角冒号 + 人写（M19 会吃）
        # ★ M14（`startswith` → 子串 `in`）要吃掉的行，必须**含完整标签串** ——
        #   我第一版写的「· 待确认：项目名是否要同步改」**骗过了 M14**：它只含「项目」二字，
        #   不含完整标签「· 项目：」。实测 M14 对它是 removed=0（不红）。
        #   ⇒ 真正的判别数据是**引用了标签的人写行**（M14 实测 removed=1）：
        "· 我判断：见 · 项目：那一行的说明",   # ← 含完整标签串「· 项目：」（M14 会吃）
        "· 检测时间：2026-10-03T06:51:31",     # ← 真快照，该删
        "· 项目：demo",                        # ← 真快照，该删
    ])
    out, removed = strip_snapshot_lines(src)
    assert removed == 2, removed
    assert "我判断这个升级风险高" in out, ("★ 人的话被吃掉了", out)
    assert "· 结论：先不升，等老板回来" in out, ("★ 人写的全角冒号行被吃了（M19 变异）", out)
    assert "· 我判断：见 · 项目：那一行的说明" in out, ("★ 引用了标签的人写行被吃了（M14 变异）", out)


def test_idempotent():
    """已剥过的再跑 ⇒ `removed=0` 且文本不变（幂等）。"""
    src = "只读信号\n\n处置约束：升级需老板授权。"
    out1, n1 = strip_snapshot_lines(src)
    assert n1 == 0, n1
    assert out1 == src, (out1, src)


def test_empty_and_none_safe():
    assert strip_snapshot_lines("") == ("", 0)
    assert strip_snapshot_lines(None) == (None, 0)  # type: ignore[arg-type]