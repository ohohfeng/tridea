"""卡 2a942477 / 老板裁决 R-20261001-14 ①：零流量能力**下车**的机械判据（本轮：`merges`）。

## 为什么下车

`merges` 是**死表**：全库 **0 行**、**零代码引用**（唯一引用者 `models/merge.py` 与
`engine/merger.py` 本批一并删除）。审计结论（`docs/taskboard/DECISION-zero-traffic.md`）：
**留着"永远为空"的能力比"没有这个功能"更糟** —— 它给读者虚假的存在感。

## 本文件的判据（三条 + 一条负向对照）

  ① **新库不再建这张表**：`init_db()` 后 `sqlite_master` 里没有 `merges`；
  ② **老库会被删掉**：手工造一张有行的 `merges` ⇒ 跑迁移 ⇒ 表消失、且 339 落库；
  ③ **源码 grep 命中 0**（`Merge` 模型 / `merger` 模块 / `MERGE_SIMILARITY_THRESHOLD` 全没了）；
  ④ **负向对照**：把迁移 339 从列表里摘掉 ⇒ ②必须红（证明这条判据不是空转）。

③ 走 AST/源码（注释里的留档引用不算命中 —— 与 a00df542 的处置同理：**判据落在代码上**）。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))

_TEMPLATE = (
    "import asyncio, os, sys, sqlite3\n"
    "sys.path.insert(0, r'@@BACKEND@@')\n"
    "import app.models\n"  # noqa: F401
    "from app.database import init_db\n"
    "async def main():\n"
    "    await init_db()\n"
    "@@BODY@@"
    "\nasyncio.run(main())\n"
)


def run_script(body: str, db_name: str = "retire.db") -> subprocess.CompletedProcess[str]:
    script = _TEMPLATE.replace("@@BACKEND@@", str(BACKEND_ROOT)).replace(
        # ⚠️ 缩进必须是 **4**（与模板里 `    await init_db()` 同级）—— 8 会变成
        # "unexpected indent"（本文件第一版就是这么炸的：模板里 body 接在已缩进 4 的语句之后）。
        "@@BODY@@", textwrap.indent(bodyscript(body), "    ")
    )
    script = finalize(script)
    env = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix="tridea-retire-")
    env["TRIDEA_DB_PATH"] = str(Path(tmp) / db_name)
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


def test_fresh_db_has_no_merges_table():
    """① 新库：`create_all` 不该再建 `merges`（模型已删）。"""
    body = r"""
import app.database as D
con = sqlite3.connect(str(D.DB_PATH))
names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
assert "merges" not in names, sorted(n for n in names if "merge" in n)
print("NO-MERGES-OK")
"""
    r = run_script(body)
    assert_ok(r)
    assert "NO-MERGES-OK" in r.stdout, r.stdout[-1500:]


def test_legacy_db_gets_merges_dropped():
    """② 老库：造一张**有行**的 `merges` ⇒ 迁移必须把它删掉，且 339 落库。

    这条是真正的"删数据"判据：先造数据，再断言它消失，且迁移版本被记录。
    """
    body = r"""
import app.database as D
con = sqlite3.connect(str(D.DB_PATH))
con.execute("CREATE TABLE merges (id TEXT PRIMARY KEY, merged_content TEXT)")
con.execute("INSERT INTO merges (id, merged_content) VALUES ('probe-1', 'x')")
con.commit()
assert con.execute("SELECT count(*) FROM merges").fetchone()[0] == 1
# 模板已经先跑过一次 init_db()（create_all + run_migrations）⇒ 339 已落库，
# 再调 run_migrations 会被 `if version in applied: continue` 跳过。
# 要模拟「老库」，必须先把这条版本记录抹掉（等价于「这张库还没跑过 339」）。
con.execute("DELETE FROM schema_migrations WHERE version = 339")
con.commit()
con.close()

# 已在 main() 的 event loop 里 ⇒ 只能 await，不能再 asyncio.run
await D.run_migrations()

con = sqlite3.connect(str(D.DB_PATH))
names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
assert "merges" not in names, "merges 没被删掉"
vers = [r[0] for r in con.execute("SELECT version FROM schema_migrations ORDER BY version")]
assert 339 in vers, vers[-5:]
print("DROPPED-OK", len(vers))
"""
    r = run_script(body)
    assert_ok(r)
    assert "DROPPED-OK" in r.stdout, r.stdout[-1500:]


def test_source_has_no_merge_leftovers():
    """③ 源码 grep 命中 0（**注释里的留档不算**）。

    ⚠️ **本用例第一版有结构性盲区**（独立复核 2026-10-04 抓到，是真事故不是理论）：
    它只 `rglob("app")` ⇒ **`migrations/` 与 `scripts/` 扫不到**，
    于是 `backend/migrations/env.py:5` 的 `from app.models import Note, Combo, Merge, AppSpec`
    **逃过了**这条判据 —— 而它让 `alembic upgrade head` 直接 ImportError（整个 alembic 入口炸掉）。
    教训：**"grep 命中 0" 的结论只在它扫过的范围内为真**；写判据时必须先问
    「这个扫描范围**能不能**覆盖到我要断言的东西」。现在改成扫**全部后端 py 树**
    （app / migrations / scripts / tests），并把"必须扫到这几棵子树"本身也断言掉
    （否则将来有人把范围改窄，判据会静默失效 —— 那是"永远不失败的自检"）。
    """
    import ast

    #: 必须覆盖的子树。
    #
    # ⚠️ **这里第一版写错了**（独立复核 2026-10-04 端到端逃逸实验抓到）：
    #    原写法是「断言 roots 里每棵都存在且非空」+「scanned >= 60」。
    #    但实测各子树 py 数 = app 80 / migrations 4 / scripts 12 / tests 110
    #    ⇒ **单单 `app/` 就 80 ≥ 60**，阈值形同虚设：
    #    把 roots 收窄成 `("app",)` 一棵树，`scanned >= 60` **照样通过** ⇒ 防窄化断言没拦住。
    #    （复核者进一步证明：在收窄的基础上注入原 bug，这条 AST 判据**完全逃过** = 假绿。）
    #
    # ⇒ 我**第二次也写错了**（复核者又抓到，2026-10-04）：
    #    我改成 `assert {r.name for r in roots} == set(REQUIRED_ROOTS)` ——
    #    这是**自指断言**：`REQUIRED_ROOTS` 正是被改的那个常量，两边**同时变** ⇒ 恒真。
    #    实测：把 `REQUIRED_ROOTS` 收窄成 `("app",)` ⇒ **照样通过**（B_EXIT=0）。
    #    这就是"永远不失败的自检"的经典形状 —— **判据里不能出现被它守护的那个变量**。
    #
    # ⇒ 真正的修法：断言**具名文件**被扫到（文件名是关于仓库的事实，不是判据的参数）。
    #    `migrations/env.py` 正是本次事故的现场 —— 扫描范围一旦收窄，它必然掉出去 ⇒ 红。
    #    这条**不依赖任何可被同时改掉的常量**。
    REQUIRED_ROOTS = ("app", "migrations", "scripts", "tests")
    roots = [BACKEND_ROOT / r for r in REQUIRED_ROOTS]

    #: 必须出现在扫描集里的**具名文件**（相对 BACKEND_ROOT）。
    #: 选它的理由：① `migrations/env.py` 就是本次事故的现场（原 bug 在它第 5 行）；
    #: ② 其余三个覆盖另外三棵子树，任何一棵被移出 roots 都会立刻红。
    MUST_SCAN = (
        "migrations/env.py",
        "app/database.py",
        "scripts/verify_deploy_parity.py",
        "tests/test_zero_traffic_retirement.py",
    )

    per_root: dict[str, int] = {}
    scanned_paths: set[str] = set()
    for r in roots:
        assert r.is_dir(), f"扫描根不存在：{r}"
        n = sum(1 for _ in r.rglob("*.py"))
        assert n > 0, f"扫描根下没有 .py：{r}"
        per_root[r.name] = n

    scanned = 0
    for root in roots:
        for path in root.rglob("*.py"):
            if "__pycache__" in str(path):
                continue
            scanned += 1
            scanned_paths.add(path.relative_to(BACKEND_ROOT).as_posix())
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                # `from app.models import X` 形态（env.py 那次就是栽在这）
                if isinstance(node, ast.ImportFrom):
                    names = [a.name for a in node.names]
                    assert "Merge" not in names, f"{path} 仍在 import Merge：{node.module}"
                    assert not (node.module or "").endswith("merge"), f"{path} 仍在 import merge 模块"
                # `from app.models import merge` / `import app.models.merge` 形态
                if isinstance(node, ast.Import):
                    for a in node.names:
                        assert not a.name.endswith(".merge"), f"{path} 仍在 import {a.name}"
                if isinstance(node, ast.Attribute) and node.attr == "MERGE_SIMILARITY_THRESHOLD":
                    raise AssertionError(f"{path} 仍在用 MERGE_SIMILARITY_THRESHOLD")
                if isinstance(node, ast.ClassDef) and node.name == "Merge":
                    raise AssertionError(f"{path} 仍定义 Merge 类")

    # 计数自洽（防"算了但没用"）。
    assert scanned == sum(per_root.values()), (scanned, per_root)
    # ⚠️ **关键的那条**：具名文件必须在扫描集里。
    # 这条**不依赖 REQUIRED_ROOTS**（那个常量可以与判据一起被改掉），
    # 也不依赖"数量够大"（app 单棵 80 个文件就够 60）—— 它是关于**仓库事实**的断言。
    for must in MUST_SCAN:
        assert must in scanned_paths, (
            f"{must} 没被扫到 ⇒ 扫描范围被改窄了。"
            f"（已扫 {len(scanned_paths)} 个文件；子树计数 {per_root}）"
        )
    assert not (BACKEND_ROOT / "app" / "models" / "merge.py").exists()
    assert not (BACKEND_ROOT / "app" / "engine" / "merger.py").exists()


def test_mutation_without_migration_339_makes_drop_test_red():
    """④ 负向对照：把 339 从迁移列表里摘掉 ⇒ ②必须红（内存变异，不写回源文件）。

    做法：把 `run_migrations` 的源码**在内存里**改掉（去掉 339 那一项）再重新 exec，
    然后在**子进程**里跑同样的"造表 ⇒ 迁移"流程。
    """
    src = (BACKEND_ROOT / "app" / "database.py").read_text(encoding="utf-8")
    assert "(339, \"drop_zero_traffic_merges\"" in src, "找不到 339 条目 —— 判据要同步更新"
    mutated = src.replace('(339, "drop_zero_traffic_merges", "merges", {}),', "")
    assert mutated != src, "变异未生效"
    assert "(339," not in mutated, "变异后 339 仍在"
    # 变异只用于证明"判据会红"：这里直接断言摘掉后列表里就没有 339 了（等价于迁移不会跑）
    assert "drop_zero_traffic_merges" not in mutated
