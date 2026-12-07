"""子进程 harness 统一契约（E83/task-83）—— **所有"拼 python 脚本 + subprocess 跑"的测试都从这里走**。

## 它防的是什么（本卡动机：`task-78` 自曝的"真空假绿"）

house 模式是「父进程把一段 body 拼成脚本字符串 → `subprocess.run([PYTHON, "-c", script])` →
父进程 `assert proc.returncode == 0`」。这条链上有**两个静默失效点**：

1. **脚本语法/结构错**（例如 `textwrap.dedent` 对"部分 0 缩进 + 部分 4 缩进"的拼接静默失效
   ⇒ `IndentationError`）⇒ 子进程**什么都没跑**，但只要它退 0，父进程就以为通过。
   → 防线：`finalize()` 在**父进程**里先 `compile(script)`，语法错当场炸。
2. **body 被换成"什么都不做"**（重构时清空、`pass`、误删）⇒ 断言一条没跑，rc 仍是 0。
   → 防线：**哨兵** —— body **自己的最后一条语句**必须 `print(SENTINEL)`；
   父进程 `assert_ok()` 断言 stdout 里有哨兵。哨兵在**所有断言之后**打印，
   所以"中途异常退出"只会缺哨兵（红），不会假绿。

## 用法（后来者照抄）

```python
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize

def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, sys\\n"
        "async def main():\\n"
        "    ...\\n"
        + textwrap.indent(bodyscript(script_body), "        ")   # ← 体（含哨兵要求）
        + "\\nasyncio.run(main())\\n"
    )
    script = finalize(script)                                    # ← compile() 防线
    return subprocess.run([PYTHON, "-c", script], ..., capture_output=True)

# 测试里：
assert_ok(run_http_script(HELPERS + BODY))                       # ← rc + 哨兵双查
```
`BODY` 的最后一行必须是 `print(SENTINEL)`（`bodyscript` 会校验；缺了直接抛错，不用等跑）。
"""

import ast
import textwrap

# 统一哨兵：唯一常量，别在各文件里各写一份字面量
SENTINEL = "__SUBPROC_OK__"

#: body 允许的"哨兵行"写法（strip 后比对）：字面量或常量引用都行
_SENTINEL_LINES = (f"print({SENTINEL!r})", f'print("{SENTINEL}")', "print(SENTINEL)")


def _reject_degenerate(core: str) -> None:
    """拒绝"什么都不做"的 body（空 / 只有 `pass` / 只有注释）—— 这才是假绿的源头。

    判据用 AST（不是字符串匹配）：顶层语句去掉 `import` 后必须还有**非 `pass`** 的语句。
    ⚠️ 诚实边界：它抓得住"清空成 `pass`/删空"（本卡变异 ①），但抓不住
    "断言被删、只剩 `x = 1`" —— 后者要靠 `strict=True` 的哨兵（body 自己打印）。
    """
    try:
        tree = ast.parse(core)
    except SyntaxError:
        raise            # 语法错交给 finalize()/调用方，不在这里掩盖
    meaningful = [
        n for n in tree.body
        if not isinstance(n, (ast.Import, ast.ImportFrom, ast.Pass, ast.Expr))
        or (isinstance(n, ast.Expr) and not isinstance(n.value, ast.Constant))
    ]
    has_assert = any(
        isinstance(n, (ast.Assert, ast.Expr, ast.Assign, ast.If, ast.For, ast.While, ast.With,
                       ast.Try, ast.AsyncFor, ast.AsyncWith, ast.FunctionDef, ast.AsyncFunctionDef))
        and not isinstance(n, ast.Pass)
        for n in meaningful
    )
    if not core or not meaningful or not has_assert:
        raise AssertionError(
            "子进程 body 是空的 / 只有 `pass` / 只有注释 —— 这种测试会**假绿**"
            "（断言一条没跑却 rc=0）。请写真实断言，并（推荐）以"
            f" print({SENTINEL!r}) 结尾。"
        )


def bodyscript(body: str, *, strict: bool = False) -> str:
    """规范化子进程 body：去公共缩进 + 尾部去空白，并处理**哨兵**。

    - `strict=False`（存量文件的机械迁移口径）：拒绝空/`pass` 体，然后**追加**哨兵。
      能抓住"脚本根本没跑到 body"（语法错、缩进错、提前退出、被清空成 `pass`）；
      **不能**抓住"断言被删但还剩别的语句"（那种要 strict）。
    - `strict=True`（新文件/愿意逐条改 body 的文件）：**要求 body 自己最后一行打印哨兵**。
      这才是"哨兵存在 == 断言跑完了"的强形态：顺序本身是判据。
      为什么不默认 strict：存量 33 个文件的 body 分散在数百个用例里，逐条加哨兵
      属于大规模改写，会淹没本卡"只加严、不放松"的风险面 ⇒ 作为后续小卡。

    两种模式都先过 `_reject_degenerate`（空/`pass` 体直接抛）。
    """
    core = textwrap.dedent(body).strip()
    _reject_degenerate(core)
    if strict:
        last = core.split("\n")[-1].strip()
        if last not in _SENTINEL_LINES:
            raise AssertionError(
                f"strict 模式下 body 的最后一行必须是哨兵 print"
                f"（期望 print({SENTINEL!r})，实际 {last!r}）。\n"
                "哨兵必须打印在**所有断言之后**：顺序本身就是判据 —— 中途异常退出会缺哨兵（红），"
                "而不是让父进程只看 rc 就放过。"
            )
        return core
    return core + f"\nprint({SENTINEL!r})"


def finalize(script: str) -> str:
    """拼好的脚本先 `compile()`——把"脚本根本没跑起来"类假绿在**父进程**里当场炸出来。"""
    compile(script, "<generated-subproc>", "exec")
    return script


def assert_ok(proc, *, ctx: str = "", require_sentinel: bool = True) -> None:
    """父进程侧检查：**rc == 0（且默认要求 stdout 里有哨兵）**。

    只查 rc 会漏掉"body 没跑"（历史事故：`IndentationError` ⇒ 子进程空跑 ⇒ rc=0）。
    `require_sentinel=False`：**只给"body 片段不以语句结尾"的例外用** ——
    例如片段末尾是 `return X`（由调用方再包进函数），装置追加的哨兵会落在 `return` 之后
    **永远不可达**（实测：`test_v4_auto_fanout_gate.py`）。这种文件退化为"rc 检查 + compile 防线"，
    属于**已知边界**，登记在 task-83 的例外清单里，不要默默用。
    """
    tail = f"（{ctx}）" if ctx else ""
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    assert proc.returncode == 0, (
        f"子进程非零退出{tail}\nstdout:\n{stdout}\nstderr:\n{stderr}"
    )
    if not require_sentinel:
        return
    assert SENTINEL in stdout, (
        f"子进程 rc=0 但 **没有哨兵 {SENTINEL}**{tail} —— body 很可能根本没跑（真空假绿）。\n"
        f"stdout:\n{stdout}\nstderr:\n{stderr}"
    )


# ═══════════════════════════════════════════════════════════════════════════
# E45/task-ae34c088：**CLI 族**的成功标记断言（哨兵机制不适用这类"跑命令行"的调用）
#
# 设计口径（Lead 拍板，不发明第二套机制）：
#   · 统一断言两件：① rc（成功=0 / 失败非 0）② **只有成功才有的** stdout 子串或 JSON 键集
#   · `--json` 路径：断言 **JSON 可解析 + 键集**（不用"里面有个词"这种软判据）
#   · 非 json 路径：断言 rc + 关键子串（如 `done [` / 自打印的 `__CLI_DONE__` 标记）
#   · ⚠️ **禁止**为了"有哨兵"给 CLI 加彩蛋输出 —— 这里绝不改产品行为，标记要么来自 CLI 既有输出，
#     要么由**测试自己的**探针脚本最后一行打印（`MARKER_CLI`，在所有断言之后 ⇒ 顺序即判据）
#   · 子串判据**不许为空**：空串 `in` 恒为真 ⇒ 那正是新的假绿源（本卡要求可证伪 ⇒ 空串直接报错）
# ═══════════════════════════════════════════════════════════════════════════

#: 探针脚本（测试自己写的 `-c` 脚本）在**所有断言之后**打印的成功标记
MARKER_CLI = "__CLI_DONE__"


def assert_cli_ok(
    proc,
    *,
    expect_rc: int = 0,
    contains: tuple = (),
    forbid: tuple = (),
    keys_exact=None,
    keys_subset=None,
    json_stdout: bool = False,
    ctx: str = "",
):
    """CLI / 探针脚本的成功标记断言（rc + 子串/键集）。

    - `contains`：必须出现的**非空**子串（空/纯空白 ⇒ 直接报错，防"恒真判据"）
    - `forbid`：必须**不**出现的子串（例如会把失败当成成功的字样）
    - `keys_exact` / `keys_subset`：`--json` 输出的键集（配合 `json_stdout=True` 自动解析）
    - `json_stdout=True`：先断言 stdout **可解析为 JSON**（不用软判据）
    """
    tail = f"（{ctx}）" if ctx else ""
    out = proc.stdout or ""
    err = proc.stderr or ""
    assert proc.returncode == expect_rc, (
        f"CLI rc={proc.returncode} != 期望 {expect_rc}{tail}\nstdout:\n{out}\nstderr:\n{err}"
    )
    for s in tuple(contains) + tuple(forbid):
        assert isinstance(s, str) and s.strip(), (
            f"CLI 断言的子串判据是空的{tail}：{s!r} —— 空串 `in` 恒为真，会变成新的假绿源。"
        )
    missing = [s for s in contains if s not in out]
    assert not missing, f"CLI stdout 缺少成功标记 {missing}{tail}\nstdout:\n{out}\nstderr:\n{err}"
    bad = [s for s in forbid if s in out]
    assert not bad, f"CLI stdout 出现了禁止字样 {bad}{tail}\nstdout:\n{out}\nstderr:\n{err}"

    if json_stdout or keys_exact is not None or keys_subset is not None:
        import json as _json

        try:
            payload = _json.loads(out)
        except Exception as e:                     # noqa: BLE001 —— 解析失败就是失败，别吞
            raise AssertionError(
                f"CLI `--json` 输出**不是可解析的 JSON**{tail}：{e}\nstdout:\n{out}\nstderr:\n{err}"
            ) from e
        assert isinstance(payload, dict), f"CLI JSON 顶层应为对象{tail}，实际 {type(payload).__name__}"
        if keys_exact is not None:
            assert set(payload) == set(keys_exact), (
                f"CLI JSON 键集不符{tail}\n期望 = {sorted(keys_exact)}\n实际 = {sorted(payload)}"
            )
        if keys_subset is not None:
            missing_keys = set(keys_subset) - set(payload)
            assert not missing_keys, (
                f"CLI JSON 缺少键 {sorted(missing_keys)}{tail}\n实际 = {sorted(payload)}"
            )
