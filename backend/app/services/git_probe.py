"""git 仓库探测（只读）：给「来源记录」提供事实，不给删除授权。

## 铁律：不联网

## 为什么

2026-11-05 实测：`github.com/foo/bar` 返回 **404**，而
`github.com/alchaincyf/huashu-skills` 返回 **200**。temp 下 7 个 git 仓库里
**4 个是测试脚手架**（remote 指向本地临时路径，或 github.com/foo/bar 这种假 remote）。

如果有人按「有 remote 且工作区干净 ⇒ 可以从远端重建」来判定，
`hook-test/r` 会被判成「可从 github.com/foo/bar.git 重建」—— **这是假的**。

所以本模块只回答**可离线证明的事**：

    remote 是什么形态（https_public / local_path / none）
    有没有同步痕迹（refs/remotes/* 或 FETCH_HEAD）
    最后提交是什么
    工作区脏不脏

**不回答**「远端还在不在」「能不能重建」。那是证据，不是授权。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime

logger = logging.getLogger("tridea.git_probe")

#: 探测超时（秒）。本机磁盘，5s 足够；超时一律判「不知道」，不判「干净」。
PROBE_TIMEOUT = 5

#: .git 遍历深度上限（防止极端目录结构把扫描拖死）
MAX_SCAN_DEPTH = 6


@dataclass
class RepoInfo:
    repo_root: str
    remote_url: str | None
    remote_kind: str          # https_public | local_path | none
    last_commit_at: datetime | None
    last_commit_sha: str | None
    worktree_clean: bool | None
    has_sync_trace: bool      # 有 refs/remotes/* 或 FETCH_HEAD
    size_bytes: int
    pack_bytes: int
    file_count: int


def _run_git(repo: str, *args: str) -> str | None:
    """跑一条 git 命令，失败一律返回 None（不抛）。"""
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("git probe failed %s %s: %s", repo, args, exc)
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def classify_remote(url: str | None) -> str:
    """判断 remote 的**形态**（不是可达性）。

    判据（纯字符串，不联网）：
      · 空                                                -> none
      · 盘符 / UNC / file:// / 相对路径 / 含反斜杠         -> local_path
      · 其余（http(s)://、git@host:path）                  -> https_public

    ⚠️ https_public **不代表远端存在**。`github.com/foo/bar` 也是 https_public。
    """
    raw = (url or "").strip()
    if not raw:
        return "none"
    low = raw.lower()
    if low.startswith("file://"):
        return "local_path"
    # Windows 盘符：E:\ / E:/
    if re.match(r"^[a-z]:[\\/]", low):
        return "local_path"
    # UNC：\\\\host\\share
    if raw.startswith("\\\\"):
        return "local_path"
    # 反斜杠出现即视为本地形态（git URL 不用反斜杠）
    if "\\" in raw:
        return "local_path"
    # 相对路径（./  ../  或裸目录名，无 scheme 也无 scp 形式）
    if raw.startswith("./") or raw.startswith("../"):
        return "local_path"
    if "://" not in raw and not re.match(r"^[\w.+-]+@[\w.-]+:", raw):
        return "local_path"
    return "https_public"


def _dir_stats(path: str) -> tuple[int, int, int]:
    """返回 (size_bytes, pack_bytes, file_count)。**不跟随链接**。"""
    total = pack = count = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            if os.path.islink(full):
                continue
            try:
                st = os.lstat(full)
            except OSError:
                continue
            total += st.st_size
            count += 1
            if os.sep + "objects" + os.sep + "pack" + os.sep in full:
                pack += st.st_size
    return total, pack, count


def probe_repo(repo_root: str) -> RepoInfo:
    """探测单个仓库。所有失败都降级为 None，绝不抛。"""
    # ⚠️ remote 名不一定是 origin（实测 bare-test/r 的 remote 叫 `backup`）。
    #    写死 origin 会让「有 remote 的仓库」被误判成 none。
    remote_url = None
    names = _run_git(repo_root, "remote")
    if names:
        first = names.strip().splitlines()[0].strip() if names.strip() else ""
        if first:
            url = _run_git(repo_root, "remote", "get-url", first)
            remote_url = url.strip() if url else None

    sha = _run_git(repo_root, "-c", "safe.directory=*", "rev-parse", "HEAD")
    last_sha = sha.strip() if sha else None

    last_at = None
    ts = _run_git(repo_root, "-c", "safe.directory=*", "log", "-1", "--format=%cI")
    if ts and ts.strip():
        try:
            last_at = datetime.fromisoformat(ts.strip().replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            last_at = None

    # ⚠️ 加 -c safe.directory：容器内跑宿主仓库会撞 "dubious ownership"，
    #    命令直接失败 -> None -> 界面显示「未知」。实测就是这个原因。
    status = _run_git(repo_root, "-c", "safe.directory=*", "status", "--porcelain")
    worktree_clean = (len(status.strip()) == 0) if status is not None else None

    # 同步痕迹：refs/remotes/* 或 FETCH_HEAD 存在
    gitdir = os.path.join(repo_root, ".git")
    has_trace = False
    try:
        has_trace = os.path.isfile(os.path.join(gitdir, "FETCH_HEAD")) or bool(
            os.listdir(os.path.join(gitdir, "refs", "remotes"))
        )
    except OSError:
        has_trace = False

    size, pack, count = _dir_stats(gitdir if os.path.isdir(gitdir) else repo_root)

    return RepoInfo(
        repo_root=repo_root,
        remote_url=remote_url,
        remote_kind=classify_remote(remote_url),
        last_commit_at=last_at,
        last_commit_sha=last_sha,
        worktree_clean=worktree_clean,
        has_sync_trace=has_trace,
        size_bytes=size,
        pack_bytes=pack,
        file_count=count,
    )


def find_repos(scan_base: str, max_depth: int = MAX_SCAN_DEPTH) -> list[str]:
    """在扫描根下找所有 `.git` 目录，返回其父目录（= 仓库根）。

    不跟随链接（与扫描器同一条铁律）。
    """
    base_depth = scan_base.rstrip(os.sep).count(os.sep)
    found: list[str] = []
    for dirpath, dirnames, _filenames in os.walk(scan_base, followlinks=False):
        depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
            continue
        dirnames[:] = [
            d for d in dirnames
            if not os.path.islink(os.path.join(dirpath, d))
        ]
        if ".git" in dirnames:
            if os.path.isdir(os.path.join(dirpath, ".git")):
                found.append(dirpath)
            dirnames[:] = [d for d in dirnames if d != ".git"]
        # 裸仓库：当前目录本身有 objects/refs/HEAD —— 它是仓库根，不是某个子目录
        if (
            os.path.isdir(os.path.join(dirpath, "objects"))
            and os.path.isdir(os.path.join(dirpath, "refs"))
            and os.path.isfile(os.path.join(dirpath, "HEAD"))
        ):
            found.append(dirpath)
            dirnames[:] = [d for d in dirnames if d != "objects"]
    return found
