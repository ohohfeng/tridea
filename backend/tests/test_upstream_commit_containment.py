"""卡 39f37825：commit 型上游"永久误报有更新"的回归守卫。

根因：上游没有 release 也没有 tag 时，`_pick_version` 回落到默认分支 HEAD 的短 sha
并写成 `commit:<sha>`；而判"有没有更新"用的是简单字符串比较
`latest_version != known_version` —— 这个串与 `known_version`（恒空或人工基线）**永不相等**
⇒ **每一轮巡检都落一张"有新版本"卡，永远消不掉**。

实测（生产）：lobsterai2api 卡面写 `commit:fe299f124c62`，而
`git rev-list --left-right --count HEAD...origin/HEAD` = `25  0`
—— 那个 commit **早就在我们历史里**，上游自 2026-08-14 起冻结。零有效更新、常驻噪声。

本文件钉住两条腿（**卡面明确要求的反向路径必须一起验**）：
  ① 那个 commit 已是本地祖先 ⇒ **不再**落卡；
  ② 那个 commit **真的不在**本地 ⇒ **仍必须**落卡（不能把修复做成"一律不报"）；
  ③ 判不了（非 commit 型 / 无 repo_path / 非 git 目录）⇒ 三态 `None`，**保持既有行为**。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.services.upstream_jobs import _commit_already_in_local  # noqa: E402

ZERO_SHA = "0" * 12


def _git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


@pytest.fixture()
def repo(tmp_path):
    """造一个真临时 git 仓库（只读探测的判据要真 git 才测得准）。"""
    r = tmp_path / "repo"
    r.mkdir()
    _git(["init", "-q"], r)
    _git(["config", "user.email", "t@t"], r)
    _git(["config", "user.name", "t"], r)
    (r / "a.txt").write_text("1", encoding="utf-8")
    _git(["add", "."], r)
    _git(["commit", "-qm", "first"], r)
    first = _git(["rev-parse", "HEAD"], r).stdout.strip()
    (r / "a.txt").write_text("2", encoding="utf-8")
    _git(["commit", "-qam", "second"], r)
    head = _git(["rev-parse", "HEAD"], r).stdout.strip()
    return r, first, head


def test_ancestor_commit_is_contained(repo):
    """① 已在本地历史里的 commit ⇒ True（本卡要治的那种）。"""
    r, first, head = repo
    assert _commit_already_in_local("commit:" + first[:12], str(r)) is True
    assert _commit_already_in_local("commit:" + head[:12], str(r)) is True


def test_commit_on_side_branch_is_not_contained(repo):
    """② **反向路径**：对象在本地但**不是** HEAD 的祖先 ⇒ False（必须仍然算"有更新"）。

    ⚠️ 这条的构造很关键，我第一次写错了，记下来：
      · 「**对象根本不在本仓库**」⇒ `git merge-base` 退 **128（Not a valid object name）**
        ⇒ 我们的实现返回 **None（判不了）**，**不是 False**。
      · 真正能拿到 **False** 的，是「**对象在本地、但不是 HEAD 的祖先**」——
        比如上游推进到了某个分支，而那个 commit 已经 fetch 进本地对象库却没并进 HEAD。
    两种都**不等于 True** ⇒ 结论一致（仍算有更新），但**语义不同**，别混。
    """
    r, _first, head = repo
    # 造一个 side 分支上的 commit：它在本地对象库里，但不是 master/HEAD 的祖先
    _git(["checkout", "-q", "-b", "side"], r)
    (r / "c.txt").write_text("side", encoding="utf-8")
    _git(["add", "."], r)
    _git(["commit", "-qm", "side commit"], r)
    side_sha = _git(["rev-parse", "HEAD"], r).stdout.strip()
    _git(["checkout", "-q", "-"], r)  # 回到 master，HEAD 不再是 side_sha
    assert _git(["rev-parse", "HEAD"], r).stdout.strip() == head, "应回到原来的 HEAD"
    got = _commit_already_in_local("commit:" + side_sha[:12], str(r))
    assert got is False, "本地有该对象但不是 HEAD 祖先 ⇒ False"


def test_undecidable_returns_none(repo):
    """③ 判不了 ⇒ None（**不是** False！把"判不了"当"没包含"会退回误报）。"""
    r, _first, _head = repo
    assert _commit_already_in_local("v1.0.0", str(r)) is None, "非 commit 型不该表态"
    assert _commit_already_in_local("commit:", str(r)) is None, "空 sha 不该表态"
    assert _commit_already_in_local("commit:abc123", None) is None, "无 repo_path 判不了"
    assert _commit_already_in_local("commit:abc123", "") is None
    assert _commit_already_in_local("commit:abc123", "Z:/definitely/not/here") is None
    assert _commit_already_in_local(None, str(r)) is None
    # ⚠️ 本仓库里**根本不存在**的对象也走这条（`git merge-base` 退 128 = Not a valid object name）
    # ⇒ None。语义是"我判不了"，**不是**"它没包含"。判不了时**保持既有行为**（照旧报更新）。
    assert _commit_already_in_local("commit:" + ZERO_SHA, str(r)) is None


def test_non_git_directory_returns_none(tmp_path):
    """③b 目录存在但不是 git 仓库 ⇒ None（fail-soft，不抛）。"""
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _commit_already_in_local("commit:abc123456789", str(plain)) is None


def test_probe_is_read_only(repo):
    """**只读纪律**：探测不得改变仓库状态（与 _git_describe 同款要求）。"""
    r, first, head = repo
    before_head = _git(["rev-parse", "HEAD"], r).stdout.strip()
    before_status = _git(["status", "--porcelain"], r).stdout
    _commit_already_in_local("commit:" + first[:12], str(r))
    _commit_already_in_local("commit:" + ZERO_SHA, str(r))
    assert _git(["rev-parse", "HEAD"], r).stdout.strip() == before_head
    assert _git(["status", "--porcelain"], r).stdout == before_status


def test_long_sha_also_works(repo):
    """完整 40 位 sha 也要能判（上游 API 给的是长 sha，我们只是截断显示）。"""
    r, first, _head = repo
    assert _commit_already_in_local("commit:" + first, str(r)) is True
