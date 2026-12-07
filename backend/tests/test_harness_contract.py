"""E83/task-83：子进程 harness 契约本身的测试（**两条变异必须真红**）。

本文件的被测对象是 `_subproc_harness`（测试基建），不是业务代码。
每条加固都写清"**它能抓住什么**"；两个变异体就是 `task-78` 那次假绿的两种形态：

① **body 被清空/替换成 `pass`** ⇒ `bodyscript()` 直接抛（缺哨兵）—— 复核者指出
   "`ok()` 只查 rc ⇒ 发现不了"的那条缺口，现在**在装置层就挡住**。
② **脚本被注入 `IndentationError`**（`task-78` 的真实形态：dedent 静默失效）⇒
   `finalize()` 的 `compile()` 当场抛 —— 子进程根本没机会空跑。
③ 顺带补一条**父进程侧**的形态：伪造一个 `rc=0` 但 stdout 空的进程对象 ⇒
   `assert_ok()` 必须抛（证明"只查 rc"的那种实现会被这套断言抓住）。
"""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

PYTHON = str(Path(__file__).resolve().parents[1] / ".venv-p1" / "Scripts" / "python.exe")
if not Path(PYTHON).exists():
    PYTHON = sys.executable


def _run(body: str) -> subprocess.CompletedProcess[str]:
    """用**契约**跑一个最简脚本：体（顶层）+ 哨兵，编译防线全在。

    注意 body 必须落在**顶层**（不再额外 indent）—— 本文件自己就踩过一次
    "把 body 塞进没有头的块里 ⇒ `unexpected indent`" 的坑。
    """
    script = finalize("import sys\n" + bodyscript(body) + "\n")
    return subprocess.run([PYTHON, "-c", script], text=True, capture_output=True, check=False)


# ---------------------------------------------------------------------------
# 正常路径：不误报（哨兵在 → 通过）
# ---------------------------------------------------------------------------

def test_normal_body_passes_with_sentinel():
    """**能抓住什么**：无（这是"不误报"基线）—— 正常 body 带哨兵 ⇒ 断言通过。"""
    body = f"""
    assert 1 + 1 == 2
    print({SENTINEL!r})
    """
    assert_ok(_run(body))


def test_sentinel_must_be_last_statement():
    """哨兵必须在**所有断言之后**：哨兵提前打印 + 后续断言失败 ⇒ 仍被抓住（靠 rc）。

    **能抓住什么**：把哨兵提前打印（或在 `finally` 里打印）会掩盖"断言没跑完" ⇒
    这条用例证明**两个信号都要**：哨兵在（stdout 有）**且** rc==0，缺一即红。
    """
    script = finalize(
        "import sys\n"
        f"print({SENTINEL!r})\n"          # 哨兵提前打印（违规写法）
        "assert False, '哨兵之后才失败的断言'\n"
    )
    proc = subprocess.run([PYTHON, "-c", script], text=True, capture_output=True, check=False)
    assert proc.returncode != 0, proc.stdout          # 子进程失败了
    assert SENTINEL in proc.stdout                    # 但哨兵**确实**在
    with pytest.raises(AssertionError, match="非零退出"):
        assert_ok(proc)                               # ⇒ 靠 rc 抓住（不是靠哨兵）


# ---------------------------------------------------------------------------
# 变异 ①：body 被换成"什么都不做" ⇒ 必须红
# ---------------------------------------------------------------------------

def test_mutation_empty_body_is_rejected():
    """**变异 ①**：body 清空/`pass` ⇒ `bodyscript()` 抛错（不是"跑了但没断言"）。

    **能抓住什么**：复核者那条缺口 —— 旧 `ok()` 只看 rc，body 被换成 `pass` 时
    序列照跑、rc=0、断言一条没执行 ⇒ 假绿。现在体在**拼装阶段**就被拒。
    """
    for bad in ("", "   \n  ", "pass", "# 只有注释\n"):
        with pytest.raises(AssertionError, match="哨兵|空的|假绿"):
            bodyscript(bad)                       # 两种模式都拒（默认 lenient 也拒）
        with pytest.raises(AssertionError, match="哨兵|空的|假绿"):
            bodyscript(bad, strict=True)


def test_mutation_body_without_sentinel_is_rejected():
    """**变异 ①的等价形态**：body 有断言但没写哨兵 ⇒ 同样被拒（不许悄悄放行）。"""
    # lenient（存量文件口径）：不要求 body 自带哨兵 —— 由装置追加，故**不抛**
    bodyscript("assert 1 == 1")
    # strict（新文件/强形态）：body 必须自己把哨兵写在所有断言之后 ⇒ 抛
    with pytest.raises(AssertionError, match="哨兵"):
        bodyscript("assert 1 == 1", strict=True)


def test_mutation_fake_zero_exit_process_is_caught():
    """**父进程侧变异**：`rc=0` 但 stdout 空（子进程空跑的等价物）⇒ `assert_ok` 必须抛。

    **能抓住什么**：只会 `assert proc.returncode == 0` 的实现（42 个 harness 里的现状）。
    """
    fake = subprocess.CompletedProcess(args=["py", "-c", ""], returncode=0, stdout="", stderr="")
    with pytest.raises(AssertionError, match="没有哨兵"):
        assert_ok(fake)
    # 对照：真有哨兵时同一函数不抛（证明它不是因为别的理由才抛）
    okp = subprocess.CompletedProcess(args=[], returncode=0, stdout=f"{SENTINEL}\n", stderr="")
    assert_ok(okp)


# ---------------------------------------------------------------------------
# 变异 ②：注入 IndentationError ⇒ compile() 防线必须红
# ---------------------------------------------------------------------------

def test_mutation_indentation_error_is_caught_by_compile():
    """**变异 ②**：`IndentationError`（`task-78` 的真实形态）⇒ `finalize()` 抛 SyntaxError。

    **能抓住什么**：dedent 静默失效导致的 8/12 混合缩进 —— 子进程会"空跑并退 0"，
    父进程只看 rc 时就是假绿。`compile()` 让它**在父进程里当场炸**。
    """
    broken = "def f():\n    x = 1\n  return x\n"          # 缩进错，编译期就会炸
    with pytest.raises(SyntaxError):
        finalize(broken)


def test_mutation_empty_script_is_unrunnable_syntax():
    """**变异 ②的等价形态**：空脚本/只剩注释 ⇒ `compile()` 能过，但**没有哨兵** ⇒ 父进程红。"""
    empty = finalize("# 什么都没干\n")                     # 语法合法
    proc = subprocess.run([PYTHON, "-c", empty], text=True, capture_output=True, check=False)
    assert proc.returncode == 0                            # 正是"退 0 的空跑"
    with pytest.raises(AssertionError, match="没有哨兵"):
        assert_ok(proc)


# ═══════════════════════════════════════════════════════════════════════════
# E45/ae34c088：**CLI 族**成功标记断言（`assert_cli_ok`）自身的可证伪用例
#
# 哨兵机制不适用于"跑命令行"的调用 ⇒ 这里用 rc + 子串/键集；下面把**它能抓住什么**逐条钉死，
# 尤其是本卡要求的两条：① 去掉 rc 判据 ⇒ 必红 ② 子串判据改空串 ⇒ 必红（空串恒真 = 新假绿源）。
# ═══════════════════════════════════════════════════════════════════════════

from _subproc_harness import MARKER_CLI, assert_cli_ok  # noqa: E402


def _proc(rc=0, out="", err=""):
    return subprocess.CompletedProcess(args=["cli"], returncode=rc, stdout=out, stderr=err)


def test_cli_ok_normal_paths():
    """**不误报**：rc + 子串 / rc + 键集 / 探针标记 三种正常形态都通过。"""
    assert_cli_ok(_proc(0, "done [abc12345] T-1\n"), contains=("done [abc12345]",))
    assert_cli_ok(_proc(0, '{"id": "x", "status": "done"}'), keys_exact=("id", "status"),
                  json_stdout=True)
    assert_cli_ok(_proc(0, '{"id": "x", "extra": 1}'), keys_subset=("id",))
    assert_cli_ok(_proc(0, f"探针跑完\n{MARKER_CLI}\n"), contains=(MARKER_CLI,))
    assert_cli_ok(_proc(1, "boom", "err"), expect_rc=1)          # 失败路径也要能断言


def test_cli_ok_mutation_rc_criterion_removed_is_caught():
    """**变异 ①**：`rc` 判据若被去掉（或期望值写错），真实失败会被放过 ⇒ 这里必须红。

    **能抓住什么**：把 `assert proc.returncode == expect_rc` 删掉/写宽松的实现，
    会让"命令其实失败了"变成绿 —— 本用例用 rc=1 验证它确实会抛。
    """
    with pytest.raises(AssertionError, match="rc=1 != 期望 0"):
        assert_cli_ok(_proc(1, "done [abc12345]\n"), contains=("done [",))


def test_cli_ok_mutation_empty_substring_is_caught():
    """**变异 ②**：子串判据改成空串（`"" in stdout` 恒真）⇒ 必须红。

    **能抓住什么**：有人为了"少写点断言"把 contains 写成 `("",)` 或 `(" ")`，
    这条判据就永远成立 ⇒ 新的假绿源。这里让装置**主动拒绝**空判据。
    """
    for empty in ("", "   ", "\n"):
        with pytest.raises(AssertionError, match="子串判据是空的|恒为真"):
            assert_cli_ok(_proc(0, "whatever\n"), contains=(empty,))


def test_cli_ok_mutation_json_and_forbid():
    """**补充**：JSON 不可解析 / 键集不符 / 出现禁止字样 ⇒ 都红。"""
    with pytest.raises(AssertionError, match="不是可解析的 JSON"):
        assert_cli_ok(_proc(0, "not json at all"), json_stdout=True)
    with pytest.raises(AssertionError, match="键集不符"):
        assert_cli_ok(_proc(0, '{"a": 1}'), keys_exact=("a", "b"), json_stdout=True)
    with pytest.raises(AssertionError, match="缺少键"):
        assert_cli_ok(_proc(0, '{"a": 1}'), keys_subset=("a", "b"))
    with pytest.raises(AssertionError, match="禁止字样"):
        assert_cli_ok(_proc(0, "OK but LEAK"), forbid=("LEAK",))
    with pytest.raises(AssertionError, match="缺少成功标记"):
        assert_cli_ok(_proc(0, "nothing here"), contains=("done [",))
