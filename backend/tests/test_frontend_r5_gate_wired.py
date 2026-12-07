"""卡 f73dc8ad 的接线（自审角度 B 的 CR，2026-10-08）：让前端 R5 判据真的会被执行。

## 为什么要这个文件

`frontend/src/pages/lineageR5Gate.test.ts` 断言了那份从未被断言的真实快照夹具。
但复核者实测：它可能从未被执行过 ——
```
frontend/package.json  scripts = {dev, build, typecheck, preview}   <- 没有 test
frontend/package.json  devDependencies 里没有 vitest
frontend/tsconfig.json  exclude: ["src/**/*.test.ts"]              <- 显式排除
grep -rn lineageR5Gate --include=*.json --include=*.yml --include=*.sh  -> 零命中
```
=> 只能靠恰好全局装了 vitest 的人手动 `npx vitest run` 才跑得起来。
   换台机器 / 清掉全局包 => 静默消失，且没有任何东西会红。

⚠️ 同一个病换了一层：卡面卖点是「补上从未被断言的夹具」，
   而断言本身没被执行 —— 与本仓 test_t81 的教训同族。

## 判据

· W1 `npx vitest run` 该文件 => exit 0（真跑，不是"文件存在"）；
· W2 成对 把夹具里的一个期望值改坏 => 必须 exit != 0
  （证明这条接线真的在跑它，而不是 pytest 里写了个恒真的 assert True）。

⚠️ 前提：本机 vitest 靠全局解析（npx --no-install vitest 命中 5.0.3）。
   若某天全局没有 vitest，本用例会 skip（不假绿）—— 那时应改用本仓已有的
   frontend/guard/*.guard.cjs 那套零依赖 node 直跑的路子。
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND = REPO_ROOT / "frontend"
TEST_FILE = "src/pages/lineageR5Gate.test.ts"
FIXTURE = FRONTEND / "src" / "pages" / "__fixtures__" / "lineageRealSnapshot.ts"


# ⚠️ `shutil.which("npx")` 在 pytest 的子进程环境里**可能找不到**（实测 FileNotFoundError）——
#    npx 装在 `C:/Program Files/nodejs/`，不一定在 PATH 上。⇒ 显式给候选路径。
_NPX_CANDIDATES = [
    shutil.which("npx"),
    r"C:\Program Files\nodejs\npx.cmd",
    r"C:\Program Files\nodejs\npx",
]


def _npx() -> str | None:
    for c in _NPX_CANDIDATES:
        if c and Path(c).exists():
            return c
    return None


def _vitest_available() -> bool:
    # R23: only claim available when the local vitest binary truly resolves.
    # Global npx --no-install used to hit vitest 5.0.3; on this host it is absent
    # and non-interactive npx cancels with "missing packages and no YES option".
    # Treat that as an environment SKIP, not a product failure.
    if not (_npx() is not None and (FRONTEND / "node_modules").is_dir()):
        return False
    for rel in ("node_modules/vitest/vitest.mjs", "node_modules/.bin/vitest.CMD", "node_modules/.bin/vitest.cmd"):
        if (FRONTEND / rel).exists():
            return True
    return False
def _run_vitest() -> subprocess.CompletedProcess:
    return subprocess.run(
        [_npx(), "--no-install", "vitest", "run", TEST_FILE],
        cwd=str(FRONTEND), capture_output=True, text=True, timeout=300,
    )


@pytest.mark.skipif(not _vitest_available(), reason="需要 npx + frontend/node_modules")
def test_w1_r5_gate_actually_runs():
    """W1：R5 判据必须真能跑过（exit 0）。"""
    p = _run_vitest()
    assert p.returncode == 0, (
        "★ lineageR5Gate.test.ts 跑不过 —— 它是「从未被断言夹具」的守卫，必须绿",
        (p.stdout + p.stderr)[-1200:],
    )
    assert "lineageR5Gate" in (p.stdout + p.stderr), "没找到该文件的运行输出（接线可能失效）"


@pytest.mark.skipif(not _vitest_available(), reason="需要 npx + frontend/node_modules")
def test_w2_r5_gate_is_actually_executed_not_just_present():
    """W2 成对：把夹具期望值改坏 => 必须红（证明 pytest 真的在跑它）。

    ⚠️ 这是文件级变异：改的是 __fixtures__/lineageRealSnapshot.ts 的一个数字，
       跑完立即还原（finally），并回读确认字节未变。
    """
    orig = FIXTURE.read_text(encoding="utf-8")
    mutated = orig.replace("  r5ExplainedByR3: 2,", "  r5ExplainedByR3: 99,")
    assert mutated != orig, "变异锚点失效（夹具里找不到 r5ExplainedByR3: 2）—— 需更新本用例"
    try:
        FIXTURE.write_text(mutated, encoding="utf-8")
        p = _run_vitest()
    finally:
        FIXTURE.write_text(orig, encoding="utf-8")
    assert FIXTURE.read_text(encoding="utf-8") == orig, "★ 还原失败（夹具被改坏了）"
    assert p.returncode != 0, (
        "★ 改坏夹具期望值后仍绿 => pytest 根本没在跑那个前端判据（接线是假的）",
        (p.stdout + p.stderr)[-1200:],
    )
