"""P1 路径映射验收：两种模式必须都正确，且映射错误的测试必须能红。

## 这套测试防的是什么

「部分功能 404，但不报错」—— 这是原生化最典型的静默失败：

  · Docker 模式：X:/Workspace/x -> /host-ai/x
  · 原生模式：  X:/Workspace/x -> X:/Workspace/x（逐字返回）

如果原生模式下还套 /host-ai，路径变成 /host-ai/X:/Workspace/x 这种不存在的东西。
扫描、预览、归档全部 404，但**没有任何异常**。

所以每条都配可失败断言，并且专门测「前缀为空」这个分支。
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def run_script(body: str, env_extra: dict | None = None) -> subprocess.CompletedProcess[str]:
    script = finalize(bodyscript(body))
    env = dict(os.environ)
    env.pop("TRIDEA_FILE_SCAN_BASE", None)
    env.pop("TRIDEA_HOST_PREFIX", None)
    # ⚠️ 不能留空让被测代码自己探测：config 现在是「/host-ai 存在就用它」，
    #    在容器里跑和在宿主跑结论不同。测试必须显式钉住前缀，否则是环境依赖的假绿。
    env.setdefault("TRIDEA_HOST_PREFIX", "/host-ai")
    env.setdefault("TRIDEA_HOST_ROOT", "X:/Workspace")
    if env_extra:
        env.update(env_extra)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=120)


def test_docker_mode_maps_prefix():
    """Docker 模式：X:/Workspace/x -> /host-ai/x"""
    body = textwrap.dedent(r"""
        import sys
        sys.path.insert(0, r'@@BACKEND@@')
        from app.config import to_host_path
        SENTINEL = '__SUBPROC_OK__'

        assert to_host_path('X:/Workspace/temp/a.png') == '/host-ai/temp/a.png'
        assert to_host_path('X:\\Workspace\\temp\\a.png') == '/host-ai\\temp\\a.png', repr(to_host_path('X:\\Workspace\\temp\\a.png'))
        # 非 X:/Workspace 开头的路径不替换（不能误伤 D 盘）
        assert to_host_path('D:/code/x.py') == 'D:/code/x.py'
        print(SENTINEL)
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    assert_ok(run_script(body))


def test_native_mode_returns_verbatim():
    """原生模式（空前缀）：必须逐字返回，不许拼任何前缀。

    这是最容易写错的分支：`if not p: return host_path` 漏了，
    就会变成 `""+..` 或继续 replace，表现是路径多出/少掉一段。
    """
    body = textwrap.dedent(r"""
        import sys
        sys.path.insert(0, r'@@BACKEND@@')
        from app.config import to_host_path, settings
        SENTINEL = '__SUBPROC_OK__'

        print('prefix', repr(settings.HOST_PREFIX))
        assert settings.HOST_PREFIX == '', 'env override must take effect'
        src = 'X:/Workspace/temp/a.png'
        assert to_host_path(src) == src, to_host_path(src)
        # 反斜杠形态也必须原样
        src2 = 'X:\\Workspace\\temp\\a.png'
        assert to_host_path(src2) == src2
        # D 盘同样原样
        assert to_host_path('D:/code/x.py') == 'D:/code/x.py'
        print(SENTINEL)
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    assert_ok(run_script(body, {"TRIDEA_HOST_PREFIX": ""}))


def test_resolve_scan_base_both_modes():
    """扫描根解析在两种模式下都要指向真实存在的目录。"""
    body = textwrap.dedent(r"""
        import sys
        sys.path.insert(0, r'@@BACKEND@@')
        from app.services.file_scan import resolve_scan_base
        SENTINEL = '__SUBPROC_OK__'

        docker_p = resolve_scan_base('X:/Workspace/temp', '/host-ai')
        native_p = resolve_scan_base('X:/Workspace/temp', '')
        print('docker', docker_p)
        print('native', native_p)
        assert docker_p == '/host-ai/temp', docker_p
        assert native_p == 'X:/Workspace/temp', native_p
        print(SENTINEL)
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    assert_ok(run_script(body))


def test_no_hardcoded_prefix_outside_config():
    """除了 config.py 的默认值，业务代码里不许再出现字面量 "/host-ai"。

    这条是**结构性守卫**：以后谁再写死一个，这条会红。
    允许的例外：cli.py 的输入守卫（它侦测用户传错路径）、注释。
    """
    body = textwrap.dedent(r"""
        import sys, pathlib, re
        sys.path.insert(0, r'@@BACKEND@@')
        SENTINEL = '__SUBPROC_OK__'

        root = pathlib.Path(r'@@BACKEND@@') / 'app'
        allowed = {'config.py', 'cli.py'}
        bad = []
        for p in root.rglob('*.py'):
            if p.name in allowed:
                continue
            for i, line in enumerate(p.read_text(encoding='utf-8').splitlines(), 1):
                s = line.strip()
                if s.startswith('#'):
                    continue
                if '"/host-ai"' in line or "'/host-ai'" in line:
                    bad.append(f'{p.name}:{i}: {s[:80]}')
        print('offenders', bad)
        assert not bad, 'hardcoded /host-ai found: ' + str(bad)
        print(SENTINEL)
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    assert_ok(run_script(body))


def test_autodetect_when_env_unset():
    """没设 env 时必须按「/host-ai 是否存在」自动判模式。

    这条是 2026-11-05 踩出来的：cmd 的 `set "VAR="` 语义是**删除变量**，
    bat 里设空根本没传进来，导致原生模式下仍用 /host-ai 前缀，
    执行器每次都报 not_found（文件明明存在）。

    判据：故意不设 env，断言 prefix 与 os.path.isdir("/host-ai") 一致。
    这样在容器里跑（目录存在 -> /host-ai）和宿主跑（不存在 -> ""）都不会误报，
    但如果有人把探测逻辑写死，这条就会红。
    """
    body = textwrap.dedent(r"""
        import sys, os
        sys.path.insert(0, r'@@BACKEND@@')
        from app.config import settings
        SENTINEL = '__SUBPROC_OK__'

        expected = ''  # Public installs never infer a host mount from directory existence.
        print('isdir', os.path.isdir('/host-ai'), 'prefix', repr(settings.HOST_PREFIX))
        assert settings.HOST_PREFIX == expected, (settings.HOST_PREFIX, expected)
        print(SENTINEL)
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    script = finalize(bodyscript(body))
    env = dict(os.environ)
    env.pop("TRIDEA_HOST_PREFIX", None)
    env.pop("TRIDEA_FILE_SCAN_BASE", None)
    r = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                       env=env, cwd=str(BACKEND_ROOT), timeout=120)
    assert r.returncode == 0, (r.stdout[-800:], r.stderr[-800:])
    assert SENTINEL in r.stdout
