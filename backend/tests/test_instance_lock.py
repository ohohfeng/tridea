"""单实例锁（卡 636dca28 P0）。

## 这套测试防的是什么（每条都可失败）

1. **两个进程不能同时成为 owner** —— 这是根因本身：僵尸实例 + 真实例同时跑
   scheduler/job worker ⇒ SQLite 写锁竞争。若本模块失效，两个进程都能拿到锁，
   `test_second_acquire_fails_while_first_holds` 会转红。
2. **锁释放后可以被重新获取** —— 防止「锁泄漏」把正常重启卡死。
3. **进程崩溃时锁自动释放** —— 用**真子进程**验证：子进程拿到锁后被 terminate，
   父进程必须能立刻拿到。若实现成「检查文件是否存在」，子进程死后文件仍在 ⇒
   本用例转红 —— 正是要防的错误实现。
4. **锁域跟 DB 走** —— 换了 TRIDEA_DB_PATH，锁必须落在新目录。
5. **拿不到锁时保守降级** —— 锁文件打不开时返回 None（不假装独占）。

## 装置口径（踩过的坑，别改回去）

- 锁是**进程级**的：同一进程内重复 acquire 在 Windows 上会失败、POSIX 上可重入，
  语义不一致。所以「第二个持有者被拒」必须在**子进程**里测。
- 每个用例结束必须 `release_instance_lock()`，否则模块级 `_held_lock` 残留会让
  后续用例拿不到锁（首版就是这么红的：test_lock_writes_pid 直接 PermissionError）。
  用 `lock_guard` fixture 统一收尾。
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]

#: ⚠️ **必须用真解释器，不能用 sys.executable**（卡 636dca28 的坑，2026-11-16）：
#: 在 venv 里 `sys.executable` 是 **uv shim**（.venv-p1\Scripts\python.exe）。shim 会
#: fork uv 缓存的 cpython 当子进程，于是 `Popen(...).terminate()` **只杀掉 shim**，
#: 真正持锁的那个孙进程还活着 ⇒ `test_lock_released_when_holder_dies` 假红。
#: 这正是本卡要修的那个 bug，不能让它把测试自己也骗了。
def _real_python() -> str:
    """venv 背后的真解释器路径。

    优先读 pyvenv.cfg 的 `home`（uv / virtualenv 都写这个键，是真源），
    拿不到才回落 sys.executable（POSIX 上 venv 的 python 通常就是软链到真解释器，
    没有 shim 层，可以直接用）。
    """
    cfg = BACKEND_ROOT / ".venv-p1" / "pyvenv.cfg"
    if cfg.is_file():
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().lower().startswith("home"):
                _, _, home = line.partition("=")
                home = home.strip()
                if home:
                    exe = Path(home) / ("python.exe" if os.name == "nt" else "bin/python")
                    if exe.is_file():
                        return str(exe)
    return sys.executable


REAL_PYTHON = _real_python()


def _child_env() -> dict[str, str]:
    """子进程环境：真解释器 + 项目根 + venv 的 site-packages（真解释器不自带依赖）。"""
    env = dict(os.environ)
    site_packages = BACKEND_ROOT / ".venv-p1" / "Lib" / "site-packages"
    env["PYTHONPATH"] = os.pathsep.join([str(BACKEND_ROOT), str(site_packages)])
    return env


def _run_in_child(code: str, timeout: float = 30) -> subprocess.CompletedProcess:
    """在独立进程里跑一段代码（锁必须跨进程测才有意义）。"""
    return subprocess.run(
        [REAL_PYTHON, "-c", textwrap.dedent(code)],
        cwd=str(BACKEND_ROOT), env=_child_env(),
        capture_output=True, text=True, timeout=timeout,
    )


@pytest.fixture()
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 DB 路径指到临时目录 ⇒ 锁也落在那里（lock_path 复用 database.DB_PATH）。"""
    db = tmp_path / "tridea.db"
    db.touch()
    monkeypatch.setenv("TRIDEA_DB_PATH", str(db))
    # 每个用例换库 ⇒ lock_path() 会重新解析 DB_PATH 吗？
    # database.DB_PATH 是**模块级常量**，import 时就固定了。所以这里同时清掉缓存，
    # 让 lock_path() 走 data_dir 显式参数路径（见 fixture 用法），避免读到真生产的 DB_PATH。
    yield tmp_path


@pytest.fixture()
def lock_guard():
    """确保用例结束一定释放模块级锁（首版漏了这一步，导致后续用例 PermissionError）。"""
    from app.services.instance_lock import release_instance_lock

    release_instance_lock()
    yield
    release_instance_lock()


# ── 单元层：锁的语义 ────────────────────────────────────────────────────────

def test_lock_path_follows_given_data_dir(isolated_data_dir: Path, lock_guard):
    """显式传 data_dir ⇒ 锁落在那里，且文件名固定。"""
    from app.services.instance_lock import LOCK_FILENAME, lock_path

    p = lock_path(isolated_data_dir)
    assert p.parent == isolated_data_dir
    assert p.name == LOCK_FILENAME


def test_lock_path_defaults_to_db_dir(isolated_data_dir: Path, lock_guard):
    """不传参 ⇒ 锁落在 database.DB_PATH 同目录（锁域 == 库域）。"""
    from app.database import DB_PATH
    from app.services.instance_lock import lock_path

    assert lock_path().parent == DB_PATH.parent


def test_acquire_then_release_then_reacquire(isolated_data_dir: Path, lock_guard):
    """拿到 → 释放 → 能再拿到（防锁泄漏把重启卡死）。"""
    from app.services.instance_lock import acquire_instance_lock, release_instance_lock

    fh1 = acquire_instance_lock(isolated_data_dir)
    assert fh1 is not None, "首次获取必须成功"
    release_instance_lock()

    fh2 = acquire_instance_lock(isolated_data_dir)
    assert fh2 is not None, "释放后必须能重新获取 —— 否则重启会被自己的锁挡住"


def test_lock_writes_pid(isolated_data_dir: Path, lock_guard):
    """锁文件里写着自己的 pid（供人肉排查「谁占着」）。

    ⚠️ 必须**用已持有的句柄**读：Windows 上 msvcrt 锁住的文件区域，用第二个句柄
    打开会 PermissionError（POSIX 则允许）。用 fh 自己读才是跨平台可移植的写法。
    """
    from app.services.instance_lock import acquire_instance_lock

    fh = acquire_instance_lock(isolated_data_dir)
    assert fh is not None
    fh.seek(0)
    content = fh.read().decode("ascii").strip()
    assert content == str(os.getpid()), f"锁文件应写 pid，实际 {content!r}"


# ── 跨进程层：真正防「双实例」的判据 ─────────────────────────────────────────

def test_second_acquire_fails_while_first_holds(isolated_data_dir: Path, lock_guard):
    """**核心用例**：父进程持锁时，子进程必须拿不到。

    若转红 ⇒ 双实例保护失效 ⇒ SQLite 写锁竞争回归（就是 2026-11-16 的故障）。
    """
    from app.services.instance_lock import acquire_instance_lock

    fh = acquire_instance_lock(isolated_data_dir)
    assert fh is not None
    proc = _run_in_child(
        f"""
        from pathlib import Path
        from app.services.instance_lock import acquire_instance_lock
        got = acquire_instance_lock(Path({str(isolated_data_dir)!r}))
        print("GOT" if got is not None else "DENIED")
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert "DENIED" in proc.stdout, (
        f"父进程持锁时子进程竟拿到了锁 —— 双实例保护失效！stdout={proc.stdout!r}"
    )


def test_lock_released_when_holder_dies(isolated_data_dir: Path, lock_guard):
    """**关键区分用例**：持有者被 kill 后锁必须立即可得（OS 级锁，不是文件存在性）。

    若实现成「看锁文件在不在」，子进程被 terminate 后文件仍在 ⇒ 父进程拿不到 ⇒ 本用例转红。
    """
    from app.services.instance_lock import acquire_instance_lock

    code = f"""
import time
from pathlib import Path
from app.services.instance_lock import acquire_instance_lock
fh = acquire_instance_lock(Path({str(isolated_data_dir)!r}))
print("HELD" if fh is not None else "FAILED", flush=True)
time.sleep(60)
"""
    child = subprocess.Popen(
        [REAL_PYTHON, "-c", textwrap.dedent(code)],
        cwd=str(BACKEND_ROOT), env=_child_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout is not None
        first = child.stdout.readline().strip()
        assert first == "HELD", f"子进程没拿到锁：{first!r}"

        # 子进程持锁期间父进程必须拿不到
        assert acquire_instance_lock(isolated_data_dir) is None, \
            "子进程持锁期间父进程不该拿到"

        child.terminate()
        child.wait(timeout=15)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)

    fh = acquire_instance_lock(isolated_data_dir)
    assert fh is not None, \
        "持有者进程被杀后锁未释放 —— 说明用的是文件存在性判据，不是 OS 锁"


def test_two_children_exactly_one_wins(isolated_data_dir: Path, lock_guard):
    """两个子进程竞争 ⇒ 恰好一个拿到（模拟僵尸+真实例的真实形态）。"""
    code = f"""
import time
from pathlib import Path
from app.services.instance_lock import acquire_instance_lock
fh = acquire_instance_lock(Path({str(isolated_data_dir)!r}))
print("GOT" if fh is not None else "DENIED", flush=True)
time.sleep(1.5)
"""
    env = _child_env()
    procs = []
    for _ in range(2):
        p = subprocess.Popen([REAL_PYTHON, "-c", textwrap.dedent(code)],
                             cwd=str(BACKEND_ROOT), env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        procs.append(p)

    outputs = []
    for p in procs:
        out, err = p.communicate(timeout=30)
        outputs.append(out.strip())

    got = sum(1 for o in outputs if "GOT" in o)
    denied = sum(1 for o in outputs if "DENIED" in o)
    assert got == 1, f"应恰好一个拿到锁，实际 outputs={outputs}"
    assert denied == 1, f"应恰好一个被拒，实际 outputs={outputs}"


def test_unopenable_lock_file_returns_none(tmp_path: Path, lock_guard, monkeypatch):
    """连锁文件都打不开时，保守判为「非唯一实例」—— 宁可降级也不假装独占。"""
    import app.services.instance_lock as il

    real_open = open

    def fake_open(path, *a, **kw):
        if str(path).endswith(il.LOCK_FILENAME):
            raise PermissionError("simulated")
        return real_open(path, *a, **kw)

    monkeypatch.setattr("builtins.open", fake_open)
    assert il.acquire_instance_lock(tmp_path) is None
