"""R8 · A 方案「详情抽屉内嵌预览」前端接线机械测试（红→绿 + 变异）。

只做源码字符串判据 + 临时影子树变异，不启动浏览器、不发 HTTP、不碰 dist/后端源码。
红态基线：backend/tests/fixtures/2026-11-05_r8-red-probe.json（仓内夹具）
（distImgTag=0 / distDataPreviewImg=0 / sourceHasR4Preview=false）。

正式实物：backend/tests/fixtures/2026-11-05_r4-preview-A.tsx（仓内夹具）
计划/冻结：docs/plans/2026-11-05_team-round8-plan.md、2026-11-05_r4-ui-design.md
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
A_TSX = FIXTURES / "2026-11-05_r4-preview-A.tsx"
RED_PROBE = FIXTURES / "2026-11-05_r8-red-probe.json"
DIST_DIR = ROOT / "frontend" / "dist"

HEADING = "图片预览 · 原图字节"

#: 完整接线断言：每项都是「能失败」的字符串判据，改坏实现必须红。
CHECKS: tuple[tuple[str, str], ...] = (
    ("type_has_preview", "has_preview?: boolean"),
    ("type_preview_url", "preview_url?: string | null"),
    ("notice_const", "export const PREVIEW_NOTICE"),
    ("component", "function R4DrawerPreview"),
    ("heading", HEADING),
    ("frame_attr", "data-preview-frame"),
    ("file_id_attr", "data-file-id={detail.id}"),
    ("img_attr", "data-preview-img"),
    ("notice_attr", "data-preview-notice"),
    ("img_class", 'className="r4-img"'),
    ("img_src", "src={preview_url}"),
    ("guard_has_preview", "if (!detail.has_preview || !detail.preview_url) return null"),
    ("mount_condition", "detail.has_preview && detail.preview_url"),
    ("css_frame", ".v4shell .r4a-preview{"),
    ("css_img", ".v4shell .r4-img{"),
    ("css_notice", ".v4shell .r4-notice{"),
    ("error_state", "setPreviewFailed(true)"),
    ("error_attr", "data-preview-error"),
)

#: 不变量：R8 明确要求「既有两列年龄、元数据、只读边界、页脚归一化一字不动」。
INVARIANTS: tuple[tuple[str, str], ...] = (
    ("age_content", "data-file-age-content"),
    ("age_path", "data-file-age-path"),
    ("age_header_content", "内容年龄"),
    ("age_header_path", "路径年龄"),
    ("metadata", "首次发现"),
    ("readonly", "只读边界"),
    ("footer", "data-readonly-boundary="),
    ("normalized", "normalized"),
    ("queue", "决策队列"),
    ("non_text_semantics", "二进制文件 · 无文本正文"),
)


def _drawer_body(src: str) -> str:
    """机械切出 .drw-body 区块：预览必须在它顶部，非图片分支不得渲染 img。"""
    start = src.find('<div className="drw-body">')
    assert start > 0, "drw-body not found"
    end = src.find('<div className="drw-foot">', start)
    assert end > start, "drw-foot not found"
    return src[start:end]



def _read_notice(src: str) -> str:
    m = re.search(r"export const PREVIEW_NOTICE = '([^']+)'", src)
    assert m, "PREVIEW_NOTICE 导出常量缺失"
    return m.group(1)


def _assert_all(src: str) -> None:
    for label, needle in CHECKS:
        assert needle in src, f"missing {label}: {needle!r}"
    # 免责声明单一真源：由源码导出的 PREVIEW_NOTICE 常量断言，不重复抄文案。
    notice = _read_notice(src)
    assert "不是唯一真源" in notice and "检索辅助" in notice, f"notice drifted: {notice!r}"
    # 前端不自行调 /vision、不重算 sha、不改图注语义（冻结口径⑤）。
    # 注意：注释里可以写「不调 /vision」；判据只禁止真实的字符串调用形态。
    assert "'/vision'" not in src and '"/vision"' not in src, "frontend must not call /vision"
    assert "crypto.subtle" not in src and "createHash" not in src, "no sha recompute"
    body = _drawer_body(src)
    # 预览区块在 .drw-body 顶部：排在摘要 / 正文预览 / 元数据之前。
    p = body.find("R4DrawerPreview")
    assert p > 0, "R4DrawerPreview not mounted in drw-body"
    assert p < body.find("摘要 · 确定性抽取"), "preview must be at top of drw-body"
    assert p < body.find("正文预览 · 前 2000 字"), "preview must be above text preview"
    assert p < body.find("元数据"), "preview must be above metadata"
    # 非图片 / has_preview=false / preview_url=null：组件早返回 null；
    # 全源码只有这一处 data-preview-img（无破图占位、非图片分支不渲染）。
    # 组件定义在模块级（不在 JSX body 内），故按全源码计数，而不是 body 内计数。
    assert src.count("data-preview-img") == 1, src.count("data-preview-img")
    assert body.count("R4DrawerPreview") == 1, body.count("R4DrawerPreview")
    assert "detail.has_preview && detail.preview_url" in body, "mount guard missing"
    assert "二进制文件 · 无文本正文" in body, "non-text branch semantics changed"
    assert body.find("二进制文件 · 无文本正文") > body.find("R4DrawerPreview")
    # CSS 只用既有变量与 .v4shell 前缀，不引入新配色/新依赖。
    for css in (".v4shell .r4a-preview{", ".v4shell .r4-img{", ".v4shell .r4-notice{"):
        i = src.find(css)
        assert i > 0, css
        rule = src[i : src.find("}", i) + 1]
        assert "var(--" in rule, (css, rule)
        assert "#" not in rule and "rgb(" not in rule, (css, rule)
    for label, needle in INVARIANTS:
        assert needle in src, f"invariant {label} lost: {needle!r}"


def test_00_no_external_absolute_paths():
    """R27：红态/实物夹具必须仓内可达，测试不得写死仓外临时目录。"""
    banned = "X:/Workspace/" + "temp/agent-work"  # 拼接构造，避免断言读到自身字面量恒红
    code_lines = [l for l in Path(__file__).read_text(encoding="utf-8").splitlines()
                 if not l.lstrip().startswith("#") and "\"\"\"" not in l]
    assert all(banned not in l for l in code_lines), "external fixture path still wired"
    assert A_TSX.is_relative_to(ROOT) and RED_PROBE.is_relative_to(ROOT)
    assert A_TSX.exists() and RED_PROBE.exists()

def test_01_wiring_is_complete_after_r8():
    """绿态：A 实物等价接线 + 既有语义不变量全部成立。"""
    src = SOURCE.read_text(encoding="utf-8")
    assert A_TSX.exists(), "R4 A 实物缺失，无法核对等价实现来源"
    a = A_TSX.read_text(encoding="utf-8")
    assert 'className="r4-img"' in a and "data-preview-img" in a
    assert "if (!detail.has_preview || !detail.preview_url) return null" in a
    _assert_all(src)
    print("R8_WIRING_OK", SOURCE.name, len(src), "checks", len(CHECKS))


def test_02_red_probe_records_current_dist_has_no_preview():
    """R8-1 红态证据文件 + 现役 dist 字符串判据（内容判据，不靠 mtime）。"""
    probe = json.loads(RED_PROBE.read_text(encoding="utf-8"))
    assert probe["checks"]["distImgTag"] == 0
    assert probe["checks"]["distDataPreviewImg"] == 0
    assert probe["checks"]["sourceHasR4Preview"] is False
    assert probe["checks"]["detailApiHasPreview"] is True  # 后端 R7 已上线
    assert probe["checks"]["livePreviewStatus"] == 200
    # R31 / 同族第八次复发根治：dist 清理后历史 bundle 文件必然消失，
    # 「探针历史 bundle 物理存在」不是世代无关事实。红态探针 JSON 本身
    # 就是「部署前无预览」的不可变证据（上面 5 条已断言），不再依赖旧文件。
    # 只核两条现役事实：active bundle 含预览、active 名 != 探针历史名（能失败）。
    active_html = (DIST_DIR / "index.html").read_text(encoding="utf-8")
    m = re.search(r"assets/(index-[^\x27\x22]+\.js)", active_html)
    assert m, "active bundle ref missing"
    active = DIST_DIR / "assets" / m.group(1)
    assert active.is_file(), f"active bundle missing: {active.name}"
    assert "data-preview-img" in active.read_text(encoding="utf-8", errors="ignore"), (
        f"active bundle still lacks preview: {active.name}"
    )
    assert active.name != probe["distBundle"], (
        f"active bundle 仍是探针记录的部署前世代，部署未换代: {active.name}"
    )
    print("RED_PROBE_OK", probe["distBundle"], "active", active.name, "generation-independent")


def _mutate(old: str, new: str, label: str) -> str:
    src = SOURCE.read_text(encoding="utf-8")
    count = src.count(old)
    assert count == 1, f"{label}: expected exactly 1 occurrence, got {count}"
    return src.replace(old, new)


@pytest.mark.parametrize("label,old,new,failed", [
    (
        "delete_img_render",
        '        <img className="r4-img" src={preview_url} alt={detail.rel_path + \' 的图片预览\'} data-preview-img onError={() => setPreviewFailed(true)} />',
        '        {/* mutation: img deliberately removed */}',
        "data-preview-img",
    ),
    (
        "delete_notice",
        '      <div className="r4-notice" data-preview-notice>{PREVIEW_NOTICE}</div>',
        '      {/* mutation: notice deliberately removed */}',
        "data-preview-notice",
    ),
    (
        "has_preview_always_true",
        "if (!detail.has_preview || !detail.preview_url) return null",
        "if (!detail.preview_url) return null",
        "if (!detail.has_preview || !detail.preview_url) return null",
    ),
])
def test_03_mutations_must_turn_assertions_red(label, old, new, failed):
    """≥3 变异对照：删 img / 删免责声明 / has_preview 判断恒 true，各自断言必须红。"""
    mutated = _mutate(old, new, label)
    assert failed not in mutated, (label, "mutation anchor survived")
    # 用同一套完整断言跑变异源码：必须抛 AssertionError（判据能失败，不是恒绿）。
    with pytest.raises(AssertionError) as exc:
        _assert_all(mutated)
    print(f"MUTATION_RED[{label}] {str(exc.value)[:120]}")
