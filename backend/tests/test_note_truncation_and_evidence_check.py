#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""#10 + #9 的**永久机械守卫**（挂账卡 892e2361 → 实施卡 6cc9adb1）。

## 为什么要有它
这两条改的都是**记录面语义**（写进去的东西长什么样）：
  · #10 超长 note 静默截断 ⇒ 现在带标记，但**标记可能被后来者"优化"掉**
  · #9 evidence 零校验 ⇒ 现在只警告，但**警告可能被改成硬拒**（会破坏存量数据）
两者都属于「改错了不会有人立刻发现」的类型 ⇒ 必须机械守住。

## 判据
#10：超长带标记且 ≤ 上限 / 标记不改变原意 / 短文本零改动
#9：合规无警告 / 可疑有警告 / **不得抛异常**（"只警告"的语义保证）
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

# 直跑（python tests/xxx.py）时也能 import app（pytest 下由 rootdir/conftest 处理）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api.tasks_ext import EVIDENCE_PREFIXES, inspect_evidence_refs
from app.services.activity import ACTIVITY_NOTE_MAX_CHARS, _truncate_with_mark, clip_note, sanitize_note

REPO_ROOT = Path(__file__).resolve().parents[2]
ACT = REPO_ROOT / "backend/app/services/activity.py"
EXT = REPO_ROOT / "backend/app/api/tasks_ext.py"


# ══════════════════════ #10 note 截断 ══════════════════════
def test_overlong_note_is_marked_and_capped():
    """超长 note ⇒ 带**可见标记**且总长 ≤ 上限（标记计入上限，不撑破防膨胀线）。"""
    limit = ACTIVITY_NOTE_MAX_CHARS
    txt = "甲" * (limit + 500)
    out = _truncate_with_mark(txt)
    assert "已截断" in out, f"超长 note 没有可见标记 ⇒ 又回到「静默截断」：{out[-40:]!r}"
    assert len(out) <= limit, f"标记计入上限后仍超线：{len(out)} > {limit}"
    # 标记里要能看出原长（审计者一眼知道少了多少）
    assert str(len(txt)) in out, f"标记未写明原长：{out[-40:]!r}"


def test_marking_preserves_original_prefix():
    """标记只加在尾部，**不改变原意**（前缀逐字保留）。"""
    limit = ACTIVITY_NOTE_MAX_CHARS
    txt = "".join(chr(0x4E00 + (i % 100)) for i in range(limit + 200))
    out = _truncate_with_mark(txt)
    assert out.startswith(txt[:100]), "截断把开头改了 ⇒ 原意被破坏"


def test_short_note_untouched():
    """未超长 ⇒ **零改动**（不许给正常文本加噪声）。"""
    for s in ("", "短备注", "x" * ACTIVITY_NOTE_MAX_CHARS):
        assert _truncate_with_mark(s) == s, f"短/边界文本被改动：{s[:30]!r}..."


def test_clip_and_sanitize_both_marked():
    """两个入口（clip_note / sanitize_note）都必须带标记 —— 只改一个会留后门。"""
    limit = ACTIVITY_NOTE_MAX_CHARS
    long_txt = "x" * (limit + 100)
    assert "已截断" in clip_note(long_txt), "clip_note 没带标记"
    assert "已截断" in sanitize_note(long_txt), "sanitize_note 没带标记"


def test_truncation_marker_is_single_source():
    """标记文案只有**一处**定义（口径写两处必然漂移 —— 本仓铁律）。"""
    src = ACT.read_text(encoding="utf-8")
    assert src.count("已截断") <= 2, (
        f"'已截断' 在 activity.py 里出现 {src.count('已截断')} 次 ⇒ 可能有多份标记文案，"
        "应只有 _TRUNC_SUFFIX 一处定义 + 注释里的说明"
    )


# ══════════════════════ #9 evidence 检查 ══════════════════════
def test_clean_refs_produce_no_warning():
    """仓内真实文件（doc:/file:）⇒ **无警告**。

    R54 口径拆分：note:/commit: 属「本机判不了」的独立类别，会产生
    unverifiable_* 软警告（不算误报），由 test_r54 单独验；本用例只守
    「形态合规且仓内文件真实存在 ⇒ 零警告」这一原意。
    """
    ok = [
        "file:AGENTS.md",           # 仓内真实文件
        "file:backend/tridea.py",   # 仓内真实文件
        "doc:AGENTS.md",            # 仓内真实文件
    ]
    w = inspect_evidence_refs(ok)
    assert not w, f"合规引用被误报：{w}"


def test_note_commit_refs_are_unverifiable_not_missing():
    """R54：note:/commit: 只产生各自 unverifiable 警告，不冒充不存在。"""
    w = inspect_evidence_refs(["note:abc123", "commit:abc1234", "commit:HEAD~1"])
    assert w and all("evidence_ref_unverifiable_" in x for x in w), w
    assert not any("missing" in x or "suspicious" in x for x in w), w

def test_valid_shape_missing_path_only_warns_existence():
    """R47：形态合法但仓内不存在 ⇒ 只有 missing_path 警告，不报形态可疑。"""
    w = inspect_evidence_refs(["file:src/a.ts", "doc:readme"])
    assert w and all("evidence_ref_missing_path" in x for x in w), w
    assert not any("evidence_ref_suspicious" in x for x in w), w


def test_suspicious_refs_warn_but_do_not_raise():
    """可疑引用 ⇒ **逐个产生警告**，且**绝不抛异常**（"只警告不拒绝"的语义保证）。

    为什么这条最重要：口径是「存量裸 UUID 不能被拒」⇒ 一旦有人把它改成 raise，
    done 会 500（实测变异验证过），而存量数据里裸 UUID 是真实存在的。
    """
    bad = [
        "abc12345-1234-1234-1234-123456789abc",   # 裸 UUID（存量里真有）
        "randomstring",                            # 无前缀
        "doc:",                                    # 前缀后无值
        "commit:zzz!",                             # 值形态可疑
        "file:notapath",                           # 值形态可疑
        "",                                        # 空
    ]
    try:
        w = inspect_evidence_refs(bad)
    except Exception as e:  # noqa: BLE001
        raise AssertionError(f"inspect_evidence_refs 抛异常了（应为只警告）：{type(e).__name__}: {e}")
    assert len(w) == len(bad), f"可疑项未逐个警告：{len(w)}/{len(bad)}｜{w}"


def test_inspect_is_pure_and_never_raises_on_weird_input():
    """任意输入都不抛（含 None / 非字符串元素）—— 它是**只读检查器**。"""
    for weird in (None, [], [None], [123], [{}], ["", "  "]):
        try:
            inspect_evidence_refs(weird)  # type: ignore[arg-type]
        except Exception as e:  # noqa: BLE001
            raise AssertionError(f"输入 {weird!r} 时抛了异常：{type(e).__name__}: {e}")


def test_done_path_merges_evidence_warnings():
    """done 路径必须**调用**检查器并把结果并入 warnings（复用既有通道，不改响应契约）。"""
    src = EXT.read_text(encoding="utf-8")
    assert "inspect_evidence_refs(body.check_evidence)" in src, (
        "done 路径没接入 evidence 检查 ⇒ #9 等于没做"
    )
    # 必须是**并入**（warnings = warnings + ...），不是覆盖（否则会丢掉未完成步骤警告）
    assert re.search(r"warnings\s*=\s*warnings\s*\+", src), (
        "evidence 警告不是并入而是覆盖 ⇒ 会丢掉 T-51 的未完成步骤警告"
    )


def test_evidence_prefixes_still_single_source():
    """检查器必须用**既有**的 EVIDENCE_PREFIXES（不许新造第二套前缀表）。"""
    src = EXT.read_text(encoding="utf-8")
    i = src.find("def inspect_evidence_refs")
    assert i > 0
    seg = src[i:i + 1200]
    assert "EVIDENCE_PREFIXES" in seg, "检查器没用既有的 EVIDENCE_PREFIXES ⇒ 前缀表分叉了"


if __name__ == "__main__":
    import sys
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    fails = []
    for fn in fns:
        try:
            fn()
            print(f"  ✓ {fn.__name__}")
        except AssertionError as e:
            print(f"  ✗ {fn.__name__}:\n     {e}")
            fails.append(fn.__name__)
        except Exception as e:
            print(f"  ✗ {fn.__name__}（异常）: {type(e).__name__}: {e}")
            fails.append(fn.__name__)
    print(f"\n{len(fns) - len(fails)}/{len(fns)} 通过" + ("" if not fails else f"｜失败: {fails}"))
    sys.exit(1 if fails else 0)
