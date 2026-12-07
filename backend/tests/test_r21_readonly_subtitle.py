"""R21 · 文件巡检副标题和只读说明的单一真源。

检查旧产品文案、共享常量及 pagemeta.ts 和 FilesPage.tsx 的接线。
旧的全站副标题字面量比对漏判了 /orch 的近义描述和第二个标题，页面结构改由
test_v4_page_headings.py 检查。

产品文案扫描限于 frontend/src 和 backend/app。R2 测试保留旧文案作为反例。
"""

from __future__ import annotations

import os
import re
import textwrap
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ROOT = Path(os.environ.get("R21_SOURCE_ROOT", str(REPO_ROOT)))

FRONTEND_SRC = Path("frontend/src")
SHARED_REL = FRONTEND_SRC / "constants" / "readOnly.ts"
PAGEMETA_REL = FRONTEND_SRC / "pagemeta.ts"
FILESPAGE_REL = FRONTEND_SRC / "pages" / "FilesPage.tsx"
R2_TEST_REL = Path("backend/tests/test_file_queue_r2.py")

OLD_TEXT = "P1 只读，不动磁盘"
BOUNDARY = "索引只读；已批准动作由本进程执行器按六闸执行"
SUBTITLE = "临时文件索引与内容检索 · 索引只读；已批准动作由本进程执行器按六闸执行"
R2_OLD_TEXTS_LINE = 'OLD_TEXTS = ("宿主侧", "容器对 X:/Workspace", "P1 只读，不动磁盘", "P2 只写决策", "不动磁盘")'

PAGEMETA_IMPORT_RE = re.compile(r"import\s*\{[^}]*\}\s*from\s*['\"]\./constants/readOnly['\"]")
FILESPAGE_IMPORT_RE = re.compile(r"import\s*\{[^}]*\}\s*from\s*['\"]\.\./constants/readOnly['\"]")
EXPORT_BOUNDARY_RE = re.compile(r"^\s*export const READ_ONLY_BOUNDARY\s*=", re.M)
ANY_DEFINITION_RE = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+READ_ONLY_BOUNDARY\s*=", re.M)
LOCAL_DEFINITION_RE = re.compile(r"^\s*(?:const|let|var)\s+READ_ONLY_BOUNDARY\s*=", re.M)
PAGEMETA_FILES_RE = re.compile(r"path:\s*'/files'[^\n]*subtitle:\s*FILES_SUBTITLE")


def _strip_comments(text: str) -> str:
    """去掉 // 行注释与 /* */ 块注释，只留**真实代码**。

    为什么需要：判据是「页面内不得再引用 FILES_SUBTITLE」，而本次改动**刻意在注释里
    写明了原因**（"文案真源仍在 readOnly.ts / pagemeta.ts"）。若不剥注释，说明性注释
    会被当成代码引用 ⇒ 判据变成"连解释都不许写"，是过严导致的假红（已实测踩过）。
    只做粗粒度剥离：字符串里恰好含 // 或 /* 的极少数情形会误伤，本文件无此写法。
    """
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"(?m)^\s*//.*$", "", text)
    text = re.sub(r"(?m)//[^\n'\"`]*$", "", text)
    return text

PRODUCT_SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".py", ".html"}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _product_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for rel in (FRONTEND_SRC, Path("backend/app")):
        base = root / rel
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file() and p.suffix in PRODUCT_SUFFIXES:
                files.append(p)
    return files


def check_sources(root: Path | str = DEFAULT_ROOT) -> list[str]:
    """返回全部违规；空列表 = 绿。root 可由 R21_SOURCE_ROOT 指向变异夹具。"""
    root = Path(root)
    issues: list[str] = []
    shared = root / SHARED_REL
    pagemeta = root / PAGEMETA_REL
    filespage = root / FILESPAGE_REL

    if not shared.is_file():
        issues.append("shared module missing: frontend/src/constants/readOnly.ts")
        shared_text = ""
    else:
        shared_text = _read(shared)
        if f"export const READ_ONLY_BOUNDARY = '{BOUNDARY}'" not in shared_text:
            issues.append("READ_ONLY_BOUNDARY export is missing or not verbatim")
        if f"export const FILES_SUBTITLE = '{SUBTITLE}'" not in shared_text:
            issues.append("FILES_SUBTITLE export is missing or not verbatim")

    if not pagemeta.is_file():
        issues.append("pagemeta.ts missing")
        pagemeta_text = ""
    else:
        pagemeta_text = _read(pagemeta)
        pm_import = PAGEMETA_IMPORT_RE.search(pagemeta_text)
        if not pm_import or "FILES_SUBTITLE" not in pm_import.group(0):
            issues.append("pagemeta.ts does not import shared constants")
        if not PAGEMETA_FILES_RE.search(pagemeta_text):
            issues.append("/files subtitle is not FILES_SUBTITLE")

    if not filespage.is_file():
        issues.append("FilesPage.tsx missing")
        filespage_text = ""
    else:
        filespage_text = _read(filespage)
        # 判据只看**真实代码**：注释里写明"为什么删"是允许的（见 _strip_comments 注释）。
        filespage_code = _strip_comments(filespage_text)
        fp_import = FILESPAGE_IMPORT_RE.search(filespage_code)
        if not fp_import or "READ_ONLY_BOUNDARY" not in fp_import.group(0):
            issues.append("FilesPage.tsx does not import shared constants")
        # 副标题只由 pagemeta 接入，文件页也不保留孤儿 import。
        if "FILES_SUBTITLE" in filespage_code:
            issues.append(
                "FilesPage.tsx still references FILES_SUBTITLE (孤儿 import / 重复渲染)"
            )
        if LOCAL_DEFINITION_RE.search(filespage_code):
            issues.append("FilesPage.tsx still defines READ_ONLY_BOUNDARY locally")
        for fragment in (
            "'当前没有待处置文件 · ' + READ_ONLY_BOUNDARY",
            "title={READ_ONLY_BOUNDARY}",
            "'还没有索引 —— 点上方「扫描」建立索引 · ' + READ_ONLY_BOUNDARY",
            "data-readonly-boundary={READ_ONLY_BOUNDARY}",
            "{READ_ONLY_BOUNDARY}",
        ):
            if fragment not in filespage_code:
                issues.append("FilesPage lost an existing READ_ONLY_BOUNDARY reference: " + fragment)
        if filespage_code.count("READ_ONLY_BOUNDARY") < 5:
            issues.append("FilesPage READ_ONLY_BOUNDARY reference count dropped below 5")

    product_files = _product_files(root)
    for p in product_files:
        if OLD_TEXT in _read(p):
            issues.append(f"obsolete P1 product copy survived in {p.relative_to(root)}")

    subtitle_hits = sum(_read(p).count(SUBTITLE) for p in product_files if p.suffix in {".ts", ".tsx"})
    if subtitle_hits != 1:
        issues.append(f"FILES_SUBTITLE verbatim literal must appear exactly once, got {subtitle_hits}")

    ts_files = [p for p in product_files if p.suffix in {".ts", ".tsx"}]
    boundary_defs = [(p, len(ANY_DEFINITION_RE.findall(_read(p)))) for p in ts_files]
    total_defs = sum(count for _, count in boundary_defs)
    shared_defs = dict(boundary_defs).get(shared, 0)
    if total_defs != 1 or shared_defs != 1:
        issues.append("READ_ONLY_BOUNDARY must have exactly one definition, in shared module")
    if shared_text and not EXPORT_BOUNDARY_RE.search(shared_text):
        issues.append("shared module must export READ_ONLY_BOUNDARY")

    return issues


def write_green_tree(root: Path) -> None:
    """合成一套最小绿态源码树，供变异测试做否决对照。"""
    (root / "frontend/src/constants").mkdir(parents=True, exist_ok=True)
    (root / "frontend/src/pages").mkdir(parents=True, exist_ok=True)
    (root / "backend/app").mkdir(parents=True, exist_ok=True)
    (root / SHARED_REL).write_text(
        "export const READ_ONLY_BOUNDARY = '" + BOUNDARY + "'\n"
        + "export const FILES_SUBTITLE = '" + SUBTITLE + "'\n",
        encoding="utf-8",
    )
    (root / PAGEMETA_REL).write_text(textwrap.dedent("""\
        import { FILES_SUBTITLE } from './constants/readOnly'
        export const PAGES = [
          { path: '/files', title: 'Files', subtitle: FILES_SUBTITLE },
        ]
        """), encoding="utf-8")
    (root / FILESPAGE_REL).write_text(textwrap.dedent("""\
        import { READ_ONLY_BOUNDARY } from '../constants/readOnly'
        // FILES_SUBTITLE 由顶栏读取元数据后显示。
        export function FilesPage() {
          return (
            <div data-readonly-boundary={READ_ONLY_BOUNDARY}>
              <p>{READ_ONLY_BOUNDARY}</p>
              <p>{'当前没有待处置文件 · ' + READ_ONLY_BOUNDARY}</p>
              <button title={READ_ONLY_BOUNDARY}>归档</button>
              <p>{'还没有索引 —— 点上方「扫描」建立索引 · ' + READ_ONLY_BOUNDARY}</p>
            </div>
          )
        }
        """), encoding="utf-8")
    (root / "backend/app/__init__.py").write_text("", encoding="utf-8")


def test_r21_source_contract_is_green():
    """现态红、改后绿；R21_SOURCE_ROOT 可指向变异夹具。"""
    issues = check_sources()
    assert issues == [], "R21 source contract violations: " + " | ".join(issues)


def test_r2_historical_old_texts_line_is_unchanged():
    """R2 的 OLD_TEXTS 是历史旧文案列表，本批明确不改。"""
    r2 = REPO_ROOT / R2_TEST_REL
    assert R2_OLD_TEXTS_LINE in _read(r2), "test_file_queue_r2.py OLD_TEXTS was modified"


def test_mutation_green_fixture_is_not_tautological(tmp_path):
    """否决对照：合成绿树必须先真的绿，否则变异用例会假绿。"""
    write_green_tree(tmp_path)
    assert check_sources(tmp_path) == []


def test_mutation_old_p1_subtitle_is_red(tmp_path):
    write_green_tree(tmp_path)
    pm = tmp_path / PAGEMETA_REL
    pm.write_text(_read(pm).replace(
        "subtitle: FILES_SUBTITLE",
        "subtitle: '临时文件索引与内容检索 · P1 只读，不动磁盘'",
    ), encoding="utf-8")
    issues = check_sources(tmp_path)
    assert any("obsolete P1" in i for i in issues), issues
    assert any("/files subtitle" in i for i in issues), issues


def test_mutation_remove_shared_import_is_red(tmp_path):
    write_green_tree(tmp_path)
    pm = tmp_path / PAGEMETA_REL
    pm.write_text(_read(pm).replace(
        "import { FILES_SUBTITLE } from './constants/readOnly'\n", ""
    ), encoding="utf-8")
    issues = check_sources(tmp_path)
    assert any("pagemeta.ts does not import" in i for i in issues), issues


def test_mutation_duplicate_local_definition_is_red(tmp_path):
    write_green_tree(tmp_path)
    fp = tmp_path / FILESPAGE_REL
    fp.write_text(_read(fp) + "\nconst READ_ONLY_BOUNDARY = '" + BOUNDARY + "'\n", encoding="utf-8")
    issues = check_sources(tmp_path)
    assert any("defines READ_ONLY_BOUNDARY locally" in i for i in issues), issues
    assert any("exactly one definition" in i for i in issues), issues


def test_mutation_duplicate_shared_export_is_red(tmp_path):
    write_green_tree(tmp_path)
    shared = tmp_path / SHARED_REL
    shared.write_text(_read(shared) + "export const READ_ONLY_BOUNDARY = '" + BOUNDARY + "'\n", encoding="utf-8")
    issues = check_sources(tmp_path)
    assert any("exactly one definition" in i for i in issues), issues


def test_mutation_orphan_files_subtitle_import_is_red(tmp_path):
    """只留 import 不渲染也算红：孤儿 import 是删改不干净的同族问题。"""
    write_green_tree(tmp_path)
    fp = tmp_path / FILESPAGE_REL
    fp.write_text(
        _read(fp).replace(
            "import { READ_ONLY_BOUNDARY }",
            "import { FILES_SUBTITLE, READ_ONLY_BOUNDARY }",
        ),
        encoding="utf-8",
    )
    issues = check_sources(tmp_path)
    assert any("still references FILES_SUBTITLE" in i for i in issues), issues
