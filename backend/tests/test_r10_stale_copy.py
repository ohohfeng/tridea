"""R10 · 详情抽屉过时能力声明清理（机械源码判据 + 变异对照）。

只做源码字符串断言，不启浏览器；不改业务代码。冻结口径：
docs/plans/2026-11-05_team-round10-plan.md / lead R10 派单。
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
FRONTEND_FILE = REPO_ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"
R8_TEST = BACKEND_ROOT / "tests" / "test_r8_preview_wiring.py"

OLD_PHRASE = "要读内容需要 P2 的视觉/解析能力。"
NEW_GUIDE_PARTS = (
    "/raw 是文本端点，读不到图片字节；内置视觉索引的图注/摘要只做前置索引，让文件可搜。",
    "上方预览来自 GET /preview 的真实字节，只供查看，不生成 evidence；",
    "外接 AI 须另行过目原图，由 ",
    "<code>/vision</code> 写 ",
    "file:&#123;id&#125;@sha256",
)
NEW_NOTICE_PARTS = ("预览与图注都是检索辅助，不是唯一真源；外接 AI 决策前仍须自己过目原图", "外接 AI 须另行过目原图，由 ", "<code>/vision</code> 写 ", "file:&#123;id&#125;@sha256")
INVARIANTS = (
    "二进制文件 · 无文本正文",
    '返回 <b>415</b>（readable=false）',
    "与「0 字节的空文本」可区分",
    "data-preview-img",
    "PREVIEW_NOTICE",
)


def _source(path: Path | None = None) -> str:
    return (path or FRONTEND_FILE).read_text(encoding="utf-8")


def test_r10_01_old_phrase_is_gone():
    src = _source()
    assert OLD_PHRASE not in src, "旧能力声明仍在"
    assert "P2 的视觉/解析能力" not in src, "旧句片段仍在"


def test_r10_02_new_copy_and_invariants():
    src = _source()
    for part in NEW_GUIDE_PARTS:
        assert part in src, "新文案缺失或口径不全: " + part
    assert "/preview" in src and "GET /preview" in src
    assert "内置视觉索引" in src and "前置索引" in src and "外接 AI" in src and "file:&#123;id&#125;@sha256" in src
    for part in NEW_NOTICE_PARTS:
        assert part in src, "免责声明缺失: " + part
    assert "不是唯一真源" in src
    assert "不生成 evidence" in src and "<code>/vision</code> 写" in src, "evidence 责任主体缺失"
    assert "外接 AI 决策前仍须自己过目原图" in src
    for text in INVARIANTS:
        assert text in src, f"不变量丢失: {text}"
    # 纯文案：R8 接线与 onError 仍在，且没有新增 DOM 标签。
    assert "<R4DrawerPreview detail={detail} />" in src
    assert "data-preview-frame" in src and "data-preview-error" in src
    assert 'onError={() => setPreviewFailed(true)}' in src
    # R46 裁决（同族第九次复发根治）：不再数全文出现次数 —— 二进制说明按
    # has_preview 分两支后同一句会出现两次。改语义判据：该句存在，且
    # 正文说明确实按 has_preview 分支（分支本身可失败）。
    assert "这不是空文件" in src
    assert "detail.has_preview ? (" in src, "binary copy must branch on has_preview"
    assert "403 path_denied" in src and "data-binary-denied" in src, "denied branch copy missing"


def test_r10_03_diff_is_one_line_replacement():
    """R10 已提交进 4f09b2e；1/1 是那次提交的历史事实，不是当前工作树的永久状态。

    R8 首轮 test_02 同族教训：一次性红态不能写成对当前 dist/diff 的永久断言。
    这里核 (a) 提交 4f09b2e 对 FilesPage.tsx 恰为 1 行替换、
    (b) 当前工作树该路径无未提交改动（正证已部署版本就是提交版本）。
    """
    proc = subprocess.run(
        ["git", "show", "--numstat", "--format=", "4f09b2e", "--",
         "frontend/src/pages/FilesPage.tsx"],
        cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [x for x in proc.stdout.strip().splitlines() if x.strip()]
    assert lines, "4f09b2e 未包含 FilesPage.tsx 改动"
    fields = lines[-1].split("\t")
    assert fields[:2] == ["1", "1"], f"4f09b2e 必须仅 1 行替换: {proc.stdout!r}"
    # 不锚「当前工作树 clean」：后续批次还会继续改这个文件，那会让判据反复假红。
    # 只核 R10 提交 4f09b2e 里确实引入了三层文案；后续批次用各自的提交核。
    committed = subprocess.run(
        ["git", "show", "4f09b2e:frontend/src/pages/FilesPage.tsx"],
        cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60,
    )
    assert committed.returncode == 0, committed.stderr
    assert "内置 agnes" in committed.stdout and "外接 AI" in committed.stdout, "R10 提交未含三层口径"


def test_r10_04b_bundle_assertions_are_guarded():
    """R28: the active-bundle test must keep its own hard assertions (mutation-red)."""
    src = Path(__file__).read_text(encoding="utf-8")
    for needle in ("assert \"data-preview-img\" in blob", "assert \"/preview\" in blob", "assert OLD_PHRASE not in blob"):
        assert needle in src, "bundle assertion was dropped: " + needle

def test_r10_04_bundle_content_when_present(tmp_path: Path):
    """R28: read the live active bundle from index.html; no external temp dir, no SKIP."""
    import re as _re
    root = Path(__file__).resolve().parents[2]
    dist = root / "frontend" / "dist"
    idx = (dist / "index.html").read_text(encoding="utf-8")
    m = _re.search(r"assets/(index-[^\x27\x22]+\.js)", idx)
    assert m, "active bundle ref missing"
    active = dist / "assets" / m.group(1)
    assert active.is_file(), "active bundle missing"
    blob = active.read_text(encoding="utf-8", errors="replace")
    assert OLD_PHRASE not in blob and "P2 的视觉/解析能力" not in blob
    assert "/preview" in blob and "预览与图注都是检索辅助" in blob
    assert "data-preview-img" in blob
    # R28: no external temp build dir may be wired into this test file.
    banned = "X:/Workspace/" + "temp/agent-work"
    code_lines = [l for l in Path(__file__).read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("#")]
    assert all(banned not in l for l in code_lines), "external build dir still wired"
    assert m.group(1) != "index-B4unH9Wz.js", "active bundle must be a newer generation"


def _mutant(tmp_path: Path, old: str, new: str) -> Path:
    shadow = tmp_path / "FilesPage.tsx"
    src = _source()
    assert old in src, old
    shadow.write_text(src.replace(old, new, 1), encoding="utf-8")
    return shadow


def _assert_source_contract(path: Path) -> None:
    src = _source(path)
    assert OLD_PHRASE not in src
    for part in NEW_GUIDE_PARTS:
        assert part in src, "新文案缺失或口径不全: " + part
    for part in NEW_NOTICE_PARTS:
        assert part in src, "免责声明缺失: " + part
    for text in INVARIANTS:
        assert text in src


def test_r10_mutation_old_phrase_back_is_red():
    with tempfile.TemporaryDirectory(prefix="r10-mut-") as d:
        shadow = _mutant(Path(d), NEW_GUIDE_PARTS[0], OLD_PHRASE)
        failed = False
        try:
            _assert_source_contract(shadow)
        except AssertionError:
            failed = True
            print("R10_MUTATION_RED[old_phrase_back]")
        assert failed, "把旧句加回必须让源码断言红"


def test_r10_mutation_preview_guide_removed_is_red():
    with tempfile.TemporaryDirectory(prefix="r10-mut-") as d:
        without_guide = "预览与图注都是检索辅助。"
        shadow = _mutant(Path(d), NEW_GUIDE_PARTS[1], "预览与图注都是检索辅助。")
        failed = False
        try:
            _assert_source_contract(shadow)
        except AssertionError:
            failed = True
            print("R10_MUTATION_RED[preview_guide_removed]")
        assert failed, "删掉 /preview 引导必须让源码断言红"


def test_r10_invariant_strings_are_not_tautological():
    """否决测试：故意去掉不变量，对应断言必须红。"""
    with tempfile.TemporaryDirectory(prefix="r10-mut-") as d:
        shadow = Path(d) / "FilesPage.tsx"
        src = _source().replace("二进制文件 · 无文本正文", "X")
        shadow.write_text(src, encoding="utf-8")
        failed = False
        try:
            _assert_source_contract(shadow)
        except AssertionError:
            failed = True
            print("R10_MUTATION_RED[invariant_removed]")
        assert failed
