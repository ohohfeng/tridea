"""tridea CLI 的真实入口（可在**任意 cwd** 下运行）。

由 `tridea.cmd`（Windows）或 `tridea`（POSIX shell / gitbash）调用，也可以直接
`python X:/Workspace/tridea/backend/tridea.py <args>`。

## 为什么需要它（P0-B）

修前实测（2026-09-28）：CLI 只能**在 backend/ 目录下**跑 ——

    $ cd /x/Workspace && python -m app.cli --help
    ModuleNotFoundError: No module named 'app'

因为 `python -m app.cli` 把**当前工作目录**放进 sys.path，而 CLI 的代码在 backend/app/ 下
⇒ 站在别处 cwd 就 import 不到自己。而 docs/agent/SKILL.md 的**全部示例**（含 §5 的典型
agent 循环）都写成裸的 `tridea task handoff ...` —— **文档承诺了一个不存在的入口**。

## 它怎么解决

不看 cwd、也不依赖外部 PYTHONPATH：**从本文件自己的位置反推 backend 目录**，插到
sys.path[0]，再用 runpy.run_module("app.cli", run_name="__main__") 把 CLI 当主模块跑 ——
于是 sys.argv[0] 是本脚本的路径、`if __name__ == "__main__"` 分支正常触发、
sys.exit(main()) 的退出码**原样透出**（退出码语义是 SKILL.md §2 的契约，不能被吞）。

⚠️ **不改任何全局状态**：不动机器 PATH、不装 console_scripts、不写注册表、不产生 .pth /
site-packages 落物。它就是一个仓内文件，放到哪都在。
（老板 2026-09-22 拍板 A 方案：不改 DSH、不改机器环境变量这条同理 —— 要「能顺手用」，
但代价不许摊到机器配置上。）
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

#: backend 根 —— 本文件位于 <backend>/tridea.py，故父目录就是它。
BACKEND_ROOT = Path(__file__).resolve().parent


def main() -> int:
    # ① 把 backend 插到 sys.path 最前 —— 这一步就是「修 No module named app」的全部内容。
    #    插最前（不是 append）：本仓没有别的 app 包，插最前才能压过 cwd 里的同名目录。
    root = str(BACKEND_ROOT)
    if root in sys.path:
        sys.path.remove(root)
    sys.path.insert(0, root)

    # ② 把 CLI 当**主模块**跑（run_name="__main__"）。
    #    ⚠️ 别改成 `from app.cli import main as _m; _m()`：看起来一样，但那样就没走
    #    `python -m app.cli` 的那条路径（少掉 __main__ 分支语义），将来一动就错。
    #    runpy 让它与 `python -m app.cli` **逐字同路径**。
    runpy.run_module("app.cli", run_name="__main__")
    return 0  # pragma: no cover —— app.cli 的 __main__ 分支自己 sys.exit，走不到这里


if __name__ == "__main__":
    sys.exit(main())
