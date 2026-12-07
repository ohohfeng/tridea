"""仓库路径的**归一化与匹配** —— 单一来源（卡 p1-onboard / P2-F3）。

为什么单独一个叶子模块（与 `evidence_prefixes.py` 同款理由）：
CLI（`project which` / `create` / `-p` 解析）与服务端（`POST /api/projects` 查重）
**必须用同一套归一化**，否则就会出现"CLI 说重复、API 说没事"这种**两边口径不一致**的经典形态
（P2-F1/F3 的实测现场：CLI 拒、裸 POST 201）。所以判据只有这一份，两边都 import 它。

归一化口径（匹配用；**不落库**）：
  · 去首尾空白；反斜杠 → 正斜杠（库里两种写法都有：`X:/Workspace/tridea` 与反斜杠形态）；
  · 折叠重复斜杠、去尾斜杠；
  · **小写**（Windows 路径本就不区分大小写）；
  · **MSYS 盘符形态** `/x/Workspace/x` → `X:/Workspace/x`（Git Bash 里 `$PWD` 就是这种形态；
    只认"单字母 + 紧跟斜杠"，`/home/x` 不受影响）。
"""

from __future__ import annotations

import re

__all__ = ["normalize_repo_path", "repo_path_for_storage", "same_repo_path", "MSYS_GIT_PREFIXES",
           "looks_like_msys_rewrite"]

#: Git Bash（MSYS2）会把 `/host-ai/x` 拼成 `C:/Program Files/Git/host-ai/x`。
#: 只用于**识别并给出提示**（不要静默当成正常路径 —— Lead 就是这么误建出一个垃圾项目的）。
MSYS_GIT_PREFIXES = (
    "c:/program files/git/",
    "c:/program files (x86)/git/",
)


def normalize_repo_path(raw: str | None) -> str:
    """归一成**可比较**形态（见模块 docstring）。空输入 ⇒ `''`。"""
    p = (raw or "").strip().replace("\\", "/")
    p = re.sub(r"/{2,}", "/", p)
    p = re.sub(r"^/([a-zA-Z])/", lambda m: m.group(1).upper() + ":/", p)
    return p.rstrip("/").lower()


def repo_path_for_storage(raw: str | None) -> str:
    """落库形态：折反斜杠 + 折叠重复斜杠 + 去尾斜杠 + 去空白 + **MSYS 盘符还原**，但**不改大小写**。

    为什么还原盘符：`create --path /x/Workspace/x`（gitbash 里 `$PWD` 的形态）落库成 `/x/Workspace/x` 的话，
    库里就会出现一个"其它地方都不认识"的路径；`/e/` 在 MSYS 里就是盘符 E:，**不是猜**。
    """
    p = (raw or "").strip().replace("\\", "/")
    p = re.sub(r"/{2,}", "/", p)
    p = re.sub(r"^/([a-zA-Z])/", lambda m: m.group(1).upper() + ":/", p)
    return p.rstrip("/")


def same_repo_path(a: str | None, b: str | None) -> bool:
    """两个路径**归一化后是否相等**（查重判据 —— 注意：子目录 **不算** 相等，嵌套是合法的）。"""
    na, nb = normalize_repo_path(a), normalize_repo_path(b)
    return bool(na) and na == nb


def looks_like_msys_rewrite(normalized_path: str) -> str | None:
    """像是被 MSYS 改写过的路径 ⇒ 返回被吃掉的尾部（`/host-ai/…`），否则 None。"""
    for prefix in MSYS_GIT_PREFIXES:
        if normalized_path.startswith(prefix):
            return "/" + normalized_path[len(prefix):]
    return None
