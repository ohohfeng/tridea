"""卡 2a942477 的**逃逸面**回归：`alembic` 入口必须能 import。

## 为什么单独一个文件（独立复核 2026-10-04 抓到的真事故）

我在 `c2f687e` 删了 `models/merge.py` 与 `Merge`，但 **`backend/migrations/env.py:5` 还 import 着它**：

```
from app.models import Note, Combo, Merge, AppSpec   # ← Merge 已不存在
```

⇒ `alembic upgrade head` 直接 **ImportError**（整个 alembic 入口炸掉）。
而当时那条"源码 grep 命中 0"的判据**结构性扫不到它** —— 它只 `rglob("app")`。

**这条事故的形状值得记住**：删除一个符号后，"还有谁 import 它"这个问题，
**不可能**靠"我 grep 了某几棵树"回答 —— 必须**遍历所有会 import 的入口**。
本文件就是对那个入口的**活体检查**：真跑一次 alembic，看它能不能起来。

（同源缺口已在 `test_zero_traffic_retirement.py` 里修：扫描范围扩到 app/migrations/scripts/tests，
  并断言"必须扫到这几棵子树"以防范围被改窄。本文件补的是**另一个独立路径**：
  不靠 AST 扫描，而是**真的把它跑起来** —— 两条独立路径互证。）
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def _run_alembic(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("TRIDEA_TOKEN", None)
    # 隔离库：`--sql` 是离线模式（只生成 SQL、不连库），但 env.py 的 import 仍会真跑。
    env["TRIDEA_DB_PATH"] = str(Path(os.environ.get("TEMP", ".")) / "alembic-entry-check.db")
    return subprocess.run(
        [PYTHON, "-m", "alembic", "-c", "alembic.ini", *args],
        capture_output=True, text=True, env=env, cwd=str(BACKEND_ROOT), timeout=180,
    )


def test_alembic_entry_imports():
    """`alembic upgrade head --sql` 必须 exit 0（离线模式 ⇒ 不碰任何真实库）。

    修前实测：`ImportError: cannot import name 'Merge' from 'app.models'` ⇒ exit 1。
    这条**不依赖 AST 扫描范围** —— 它直接跑入口，所以"还有谁 import 了已删符号"这类
    问题**无论藏在哪棵树里**都会在这里现形。
    """
    proc = _run_alembic("upgrade", "head", "--sql")
    assert proc.returncode == 0, (
        "alembic 入口起不来（很可能是删符号后还有 import 残留）：\n"
        + (proc.stderr or "")[-2000:]
    )
    # ⚠️ 防假绿：`exit 0` 还不够 —— 必须证明它**真的走到了 env.py 的离线迁移函数**。
    #
    # 本仓的迁移**不在 alembic versions/ 里**（迁移列表在 `app/database.py::run_migrations`，
    # 是自研的幂等 DDL），`alembic heads` 本来就返回空 ⇒ **不能**断言输出里有 CREATE TABLE
    # （第一版就是这么写的，跑出来是假红 —— 我又把"我以为"当成了"实际"）。
    #
    # 真正的证据是 alembic 自己打的这两行：它们只在 `run_migrations_offline()` **真的被调用**后出现。
    # 若 env.py 在 import 期就炸（本次事故的形状），这两行**根本不会出现**。
    assert "Generating static SQL" in proc.stderr, proc.stderr[-1500:]
    assert "Will assume non-transactional DDL" in proc.stderr, proc.stderr[-1500:]
    assert "ImportError" not in proc.stderr, proc.stderr[-1500:]


def test_migrations_env_does_not_import_removed_symbols():
    """AST 直查 `migrations/env.py`（**具体点名**那条出事的行，不靠扫描范围兜）。

    与上一条是两条独立路径：上一条"跑起来"，这条"看源码"。两条都红才算真修好。
    """
    import ast

    src = (BACKEND_ROOT / "migrations" / "env.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.extend(a.name for a in node.names)
    assert "Merge" not in imported, f"migrations/env.py 仍在 import Merge：{imported}"

    # 正向：它必须仍然 import 那些**还在**的模型（否则是"删过头"）
    for still_there in ("Note", "Combo", "AppSpec"):
        assert still_there in imported, (still_there, imported)
