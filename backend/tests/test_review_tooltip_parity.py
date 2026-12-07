"""E85 独立复核发现②的机械守卫：复核 tooltip 文案必须逐字保持（前端唯一副本）。

## 这条守卫是为什么立的

E85 把任务板内联的复核徽标口径抽成 review.ts 时，
reviewLabel / reviewChipCls / reviewState / isUncheckedDone 四条腿是移植（零漂移），
但 reviewTitle 被重写了 —— 独立复核者用 576 组真值表 A/B 测得 144/576 分歧
（整个 none 态），把“会被计入任务页顶部计数”这句解释也弄丢了。

抽取公共模块的验收标准是「两边同源、行为不变」。文案属于行为的一部分（它是用户看得见的
解释），“反正没人会逐字比对”不是理由 —— 本仓对这类漂移的一贯处置是加机械断言。

## 判据（**扫目录**，不是硬编码路径清单）

⚠️ 第一版把范围写成硬编码的 3 个路径，被复核者实测出盲区：往 `widget/src/api.ts` 注入一份
复核 tooltip 副本，守卫 rc=0 **不红**。而在同一份报告里我刚刚才因为「守卫只守 1/4 处副本」
补过 CHECK_METHODS 的盲区 —— **同一个形态不该在同一批里犯两次**。
⇒ 现在改为**遍历 frontend/src 与 widget/src 下所有 .ts/.tsx**，断言复核 tooltip 的字面量
**只出现在 review.ts 一处**。新增页面/新端引入副本会自动被抓住，不需要有人记得回来改清单。
"""
from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
REVIEW_TS = REPO_ROOT / "frontend" / "src" / "services" / "review.ts"
SCAN_ROOTS = (REPO_ROOT / "frontend" / "src", REPO_ROOT / "widget" / "src")
SCAN_SUFFIXES = (".ts", ".tsx")

# 逐字冻结（= E85 之前任务板内联实现的原文，一字未改）
CHECKED_PREFIX = "复核："
CHECKED_METHOD_WORD = "方法"
PARTIAL_HEAD = "复核信息不全（checked_by="
PARTIAL_TAIL = "）—— 谁用什么方法验过还答不上来"
NONE_TEXT = "未复核：完成时未提交复核人与复核方法（未复核的完成卡会被计入任务页顶部计数）"

# 判「这是不是复核 tooltip 副本」用的特征串（全部来自 review.ts 的独有文案）
TOOLTIP_FINGERPRINTS = (PARTIAL_HEAD, PARTIAL_TAIL, NONE_TEXT)


def _read(p: Path) -> str:
    assert p.exists(), f"找不到前端文件：{p}"
    return p.read_text(encoding="utf-8")


def _scan_files() -> list[Path]:
    """frontend/src 与 widget/src 下所有 .ts/.tsx（跳过 review.ts 自己）。"""
    out: list[Path] = []
    for root in SCAN_ROOTS:
        assert root.is_dir(), f"扫描根不存在：{root}"
        for p in sorted(root.rglob("*")):
            if p.suffix in SCAN_SUFFIXES and p.name != REVIEW_TS.name:
                out.append(p)
    assert len(out) >= 20, f"扫描面太小（{len(out)} 个文件）—— 路径可能写错了"
    return out


def test_review_tooltip_literals_are_verbatim():
    src = _read(REVIEW_TS)

    # checked 态：前缀 + 方法说明 + 两个插值名（结构一致即可）
    assert CHECKED_PREFIX in src, "checked 态 tooltip 前缀被改：" + CHECKED_PREFIX
    assert CHECKED_METHOD_WORD in src, "checked 态 tooltip 少了“方法”字样"
    assert "t.checked_by" in src and "t.check_method" in src, "checked 态 tooltip 的插值被改名"

    # partial 态：头尾逐字
    assert PARTIAL_HEAD in src, "partial 态 tooltip 头被改写：" + PARTIAL_HEAD
    assert PARTIAL_TAIL in src, "partial 态 tooltip 尾被改写：" + PARTIAL_TAIL

    # none 态：整条逐字（这一条正是复核者抓到被改写的）
    assert NONE_TEXT in src, (
        "none 态复核 tooltip 被改写 —— 旧文案里那句「会被计入任务页顶部计数」是给用户的解释，"
        "不是冗余。期望原文：\n  " + NONE_TEXT
    )


def test_review_tooltip_exists_in_exactly_one_file():
    """**扫目录**版：复核 tooltip 的字面量只允许出现在 review.ts。

    这是 N1（复核者实测出的盲区）的修法：原来硬编码 3 个路径，往别的文件注入副本不会被发现。
    """
    offenders: list[str] = []
    for p in _scan_files():
        text = p.read_text(encoding="utf-8")
        hit = [f for f in TOOLTIP_FINGERPRINTS if f in text]
        if hit:
            offenders.append(f"{p.relative_to(REPO_ROOT)}（命中 {len(hit)} 个特征串）")
    assert not offenders, (
        "复核 tooltip 出现了第二份副本 —— 口径必须只留在 frontend/src/services/review.ts：\n  "
        + "\n  ".join(offenders)
    )


def test_review_module_is_wired_into_both_pages():
    """两页都必须真的渲染这枚徽标（卡 8b2a262f 的验收面）。"""
    for name in ("pages/TasksPage.tsx", "pages/TodayPage.tsx"):
        p = REPO_ROOT / "frontend" / "src" / name
        src = _read(p)
        assert "reviewLabel" in src, f"{name} 没有渲染复核徽标文案"
        assert "data-review=" in src, f"{name} 缺 data-review 三态钩子（机械断言要靠它）"
        assert "reviewTitle" in src, f"{name} 应当 import 并调用共用的 reviewTitle（tooltip 不许内联）"
