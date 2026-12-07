"""卡 a00df542 / 9e50670d：两个**直连库写脚本**的收口契约（机械可判）。

## 为什么要有这个文件

`reclassify_combos.py` / `rescore_combos.py` **绕过 API 直连 SQLite 写** ——
CLI 与端点那一整套「身份 + 留痕 + 闸门」对它们**完全无效**。
本仓的纪律是"每条判据都要能被一条命令证伪"，而这两个脚本此前**没有任何判据**：
它们写库、没人知道是谁写的、`--restore` 一条命令覆盖整库。

## 覆盖五件（全部是**源码级/行为级**判据，不靠人眼读代码）

  ① 两个脚本都**不再**自己拼库路径（`app.database` 是唯一解析处）；
  ② 两个脚本都**不再**存在"无身份也能写"的路径（`--by` 在非 dry-run 时必填）；
  ③ 留痕调用点存在，且**与业务写入同事务**（`record_activity` 之后才 `commit`）；
  ④ `--restore` 必须 `--yes`，且**覆盖前先自动备份**；
  ⑤ **负向对照**：把 `--by` 校验摘掉 ⇒ ①–④ 里对应的断言必须红（内存变异，不写回源文件）。

不碰生产库、不起服务：全部是 AST/源码 + 子进程 `--help`/`--by` 缺失路径。
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

SCRIPTS = {
    "reclassify": BACKEND_ROOT / "scripts" / "reclassify_combos.py",
    "rescore": BACKEND_ROOT / "scripts" / "rescore_combos.py",
}


def _src(name: str) -> str:
    return SCRIPTS[name].read_text(encoding="utf-8")


def _tree(name: str) -> ast.Module:
    return ast.parse(_src(name))


# ─────────────────────── ① 库路径与 app 同源 ───────────────────────

def _string_constants(name: str) -> set[str]:
    """脚本里所有**字符串字面量**（注释与 docstring 之外的、真正会被执行的值）。

    ⚠️ 为什么必须走 AST 而不是 `"xxx" not in src`：本文件的注释里**逐字引用了**
    修前那行坏代码（那是有价值的现场记录）。用子串判据会把"注释里提到它"误判成
    "它还在"——**判据必须落在代码上，不是文本上**（同 §五.6：别拿文本当判据）。
    """
    out: set[str] = set()
    for node in ast.walk(_tree(name)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.add(node.value)
    return out


def test_no_script_builds_its_own_db_path():
    """两个脚本都必须 import `app.database` 的解析结果，不许自己拼。

    修前 `reclassify_combos.py` 写死 `sqlite+aiosqlite:///tridea.db`（**相对路径**）——
    容器 cwd 是 /app/backend ⇒ 它去开一个不存在的文件、SQLite 新建空库、
    脚本静默写进**没人看的空库**还打印"完成"。
    """
    for name in SCRIPTS:
        src = _src(name)
        consts = _string_constants(name)
        assert "sqlite+aiosqlite:///tridea.db" not in consts, (name, "相对路径字面量复活")
        assert "tridea.db" not in consts, (name, "又出现裸文件名")
        assert "app.database" in src, (name, "没有从 app.database 取解析结果")


def test_reclassify_uses_app_db_url():
    """正面判据（不只看"没有坏东西"）：`DATABASE_URL = DB_URL` 真的接上了。"""
    src = _src("reclassify")
    assert "from app.database import DB_PATH, DB_URL" in src, src[:400]
    assert "DATABASE_URL = DB_URL" in src, src[:400]


# ─────────────────── ② 无身份不许写（--by 必填） ───────────────────

def test_both_scripts_require_by_for_writes():
    """源码级：两个脚本都有 `--by` 参数，且都有"非 dry-run 且缺 by ⇒ 退出"的分支。"""
    for name in SCRIPTS:
        src = _src(name)
        assert '"--by"' in src, (name, "没有 --by 参数")
        assert "is_valid_actor" in src, (name, "没有过与 CLI/端点同一套判据")
        assert "SystemExit(2)" in src, (name, "缺身份时没有 fail-loud 退出")


def test_reclassify_refuses_write_without_by():
    """行为级：真跑一次（**不带 --by**）⇒ exit 2 且 stderr 说清原因，且**不写库**。"""
    proc = subprocess.run(
        [PYTHON, "-m", "scripts.reclassify_combos", "--batch-size", "1"],
        cwd=str(BACKEND_ROOT), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 2, (proc.returncode, proc.stdout[-400:], proc.stderr[-400:])
    assert "--by" in proc.stderr, proc.stderr[-400:]


def test_rescore_refuses_write_without_by():
    proc = subprocess.run(
        [PYTHON, "-m", "scripts.rescore_combos", "--batch-size", "1"],
        cwd=str(BACKEND_ROOT), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 2, (proc.returncode, proc.stdout[-400:], proc.stderr[-400:])
    assert "--by" in proc.stderr, proc.stderr[-400:]


# ─────────────────────── ③ 留痕与业务同事务 ───────────────────────

def test_activity_recorded_before_commit():
    """留痕调用点存在，且在源码里**出现在 commit 之前**。

    `record_activity` 自己不 commit（见 services/activity.py 的契约）—— 所以顺序必须是
    "先 record_activity、后 session.commit()"。顺序反了就等于"combo 改了、账没记上"（静默丢）。
    """
    for name in SCRIPTS:
        src = _src(name)
        assert "record_activity(" in src, (name, "没有留痕调用")
        i_rec = src.index("record_activity(")
        i_commit = src.index("await session.commit()", i_rec)
        assert i_rec < i_commit, (name, "留痕在 commit 之后 ⇒ 会静默丢")


# ─────────────────── ④ --restore 的破坏性保护 ───────────────────

def test_restore_requires_yes_and_backs_up_first():
    """`--restore` 是整库覆盖 ⇒ 必须 `--yes`，且覆盖前先备份当前库。"""
    src = _src("rescore")
    assert '"--yes"' in src, "没有 --yes 确认开关"
    i = src.index("if args.restore:")
    block = src[i:i + 900]
    assert "args.yes" in block, "没有检查 --yes"
    assert "create_sqlite_backup(DB_PATH)" in block, "覆盖前没有自动备份"
    assert block.index("create_sqlite_backup(DB_PATH)") < block.index("restore_sqlite_backup("), \
        "备份发生在覆盖之后 ⇒ 等于没备份"


def test_restore_without_yes_is_refused():
    proc = subprocess.run(
        [PYTHON, "-m", "scripts.rescore_combos", "--restore", "no-such-backup.db"],
        cwd=str(BACKEND_ROOT), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 2, (proc.returncode, proc.stdout[-300:], proc.stderr[-300:])
    assert "--yes" in proc.stderr, proc.stderr[-300:]


# ─────────────────────── ⑤ 负向对照（防恒真） ───────────────────────

def test_mutation_without_by_check_makes_assertion_red(monkeypatch):
    """把 `--by` 校验摘掉 ⇒ `test_both_scripts_require_by_for_writes` 必须红。

    这条防的是"永不失败的自检"：若哪天有人把 --by 整段删掉而测试恰好也松了，
    这条对照会先红。变异**只改本模块读到的文本**（内存），不写回源文件。
    """
    real = _src
    monkeypatch.setattr(sys.modules[__name__], "_src",
                        lambda name: real(name).replace("is_valid_actor", "bool"))
    try:
        test_both_scripts_require_by_for_writes()
    except AssertionError:
        pass
    else:
        raise AssertionError("摘掉 --by 判据后断言竟然还绿 ⇒ 本组判据是空转")
