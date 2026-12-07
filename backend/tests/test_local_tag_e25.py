"""Synthetic tag/describe fixtures cover tag suffixes, bare SHAs, missing paths, host mapping, evidence generation and idempotent backfill. Version strings are never substituted for an unavailable git tag."""

import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.services import upstream_jobs as U  # noqa: E402


# ---------------------------------------------------------------------------
# ① describe 原串 → 最近 tag（纯函数）
# ---------------------------------------------------------------------------

def test_nearest_tag_of_three_describe_forms():
    """带尾巴 ⇒ 尾前是 tag；无尾巴 ⇒ 整串是 tag；裸 sha ⇒ None（**不猜**）。"""
    # Synthetic describe forms retain prerelease, namespace, commit-count and SHA syntax.
    assert U._nearest_tag_of("demo-v4.2.8-alpha.3-7-gabcdef5") == "demo-v4.2.8-alpha.3"
    assert U._nearest_tag_of("demo-v4.2.6-rc.2-4-gabcdef2") == "demo-v4.2.6-rc.2"
    assert U._nearest_tag_of("v1.0.0-6-gabcdef4") == "v1.0.0"
    assert U._nearest_tag_of("demo-tools/v0.1.1-5-gabcdef3") == "demo-tools/v0.1.1"
    assert U._nearest_tag_of("v1.0.0-7-gabcdef5-dirty") == "v1.0.0"      # -dirty 也算尾巴
    # 无尾巴：`git describe` 只有在**能描述到 tag** 时才这么输出 ⇒ 整串即 tag 名
    assert U._nearest_tag_of("v2.5") == "v2.5"
    assert U._nearest_tag_of("demo-v4.2.6-rc.2") == "demo-v4.2.6-rc.2"
    # 裸 sha（`--always` 兜底：一个可达 tag 都没有）⇒ **无 tag**，绝不当成 tag 名
    for sha in ("334ccc0", "ebc5043", "7b81480", "e5866a2355d6d4264eb468921d12c71bdcee3f4d"):
        assert U._nearest_tag_of(sha) is None, sha
    # 空/None
    for empty in ("", "   ", None):
        assert U._nearest_tag_of(empty) is None, empty


def test_nearest_tag_of_never_invents_from_version_string():
    """描述串与**版本串**不是一回事：版本串里的内容不会被"提取"成 tag（负向）。"""
    # `package.json` 的版本串照原样喂进去 ⇒ 只会**原样**返回（它不是 describe 输出）；
    # 生产上这个函数只吃 describe 原串，所以这里的关键断言是：它**不做**任何"猜前缀/补前缀"。
    assert U._nearest_tag_of("4.2.6-rc.2") == "4.2.6-rc.2"
    assert U._nearest_tag_of("4.2.6-rc.2") != "demo-v4.2.6-rc.2"   # 不许给它补 `demo-v`
    assert U._nearest_tag_of("v1.0.0-6-gabcdef4") != "v1.0.0-6-gabcdef4"  # 尾巴必须被去掉


# ---------------------------------------------------------------------------
# ② `_local_tag()`：fail-soft 且**不伪造**
# ---------------------------------------------------------------------------

def test_local_tag_is_none_for_missing_path_and_never_falls_back_to_version(monkeypatch):
    """路径缺失/非 git/describe 失败 ⇒ `None`；**绝不回落到 `local_version`**。"""
    assert U._local_tag(None) is None
    assert U._local_tag("") is None
    assert U._local_tag("   ") is None
    # 不存在的路径：describe 失败 ⇒ None（即使同一路径下 _read_local_version 能给出**版本串**，
    # 也**不许**把它当 tag —— 这正是线上假告警的成因）
    missing = "/host-ai/__e25_no_such_repo__"
    version, src = U._read_local_version(missing)
    assert version is None or isinstance(version, str)   # 只为说明"两条路径互相独立"
    assert U._local_tag(missing) is None


def test_local_tag_maps_host_path_and_strips_describe_tail(monkeypatch):
    """映射口径与 `_read_local_version()` 一致；describe 带尾巴 ⇒ 只取最近 tag。"""
    seen: list[str] = []

    def fake_describe(root: Path) -> str | None:
        seen.append(str(root))
        return "demo-v4.2.6-rc.2-4-gabcdef2"

    monkeypatch.setattr(U, "_git_describe", fake_describe)
    monkeypatch.setattr(U, "map_host_path", lambda p: (p.replace("X:\\Workspace", "/host-ai"), "经挂载映射"))
    assert U._local_tag("X:\\Workspace\\demo-beta") == "demo-v4.2.6-rc.2"
    assert seen and seen[0].replace("\\", "/") == "/host-ai/demo-beta", seen

    # 未配置挂载时**一字不改**路径（宿主机行为零变化）
    monkeypatch.setattr(U, "map_host_path", lambda p: (p, "未命中"))
    monkeypatch.setattr(U, "_git_describe", lambda root: "v9.9.9")
    assert U._local_tag("X:\\Workspace\\x") == "v9.9.9"


def test_local_tag_is_fail_soft_when_git_raises(monkeypatch):
    """git 抛错/超时 ⇒ `None`，**不抛给调用方**（落卡主流程不许被打断）。"""
    def boom(root):
        raise RuntimeError("git 爆炸")
    monkeypatch.setattr(U, "_git_describe", boom)
    assert U._local_tag("/host-ai/x") is None

    monkeypatch.setattr(U, "_git_describe", lambda root: None)
    assert U._local_tag("/host-ai/x") is None


def test_falsifiability_version_string_as_tag_would_fake_a_match():
    """With no tag evidence, the UI must report that comparison is unavailable instead of inventing a tag from the package version."""
    real_tag = U._nearest_tag_of("ebc5043")                    # 好实现：裸 sha ⇒ 无 tag
    assert real_tag is None

    def faked(_described):                                      # 坏实现：拿版本串当 tag
        return "4.2.6-rc.2"

    faked_tag = faked("ebc5043")
    assert faked_tag is not None and faked_tag != "ebc5043"      # 造出了一个"tag"
    # 好实现下前端判 `no-local-tag`（中性）；坏实现会拿它去和基线比 ⇒ 出现"不一致"假告警
    known = "demo-v4.2.6-rc.2"
    assert (faked_tag == known) is False
    with pytest.raises(AssertionError):
        assert real_tag is not None, "好实现没有 tag —— 冒充式实现会在这里造出一个假 tag"


# ---------------------------------------------------------------------------
# ③ 落卡路径：证据里带 `local_tag`
# ---------------------------------------------------------------------------

def test_build_evidence_includes_local_tag(monkeypatch):
    """`_build_upstream_insight` 产出的 upstream 元素带结构化 `local_tag`（本地采集、不联网）。"""
    import inspect
    src = inspect.getsource(U)
    assert '"local_tag": local_tag' in src, "落卡路径必须写入 local_tag（键名/变量名冻结）"
    assert "local_tag = _local_tag(project.repo_path)" in src, "必须与 _read_local_version 并列采集"
    # 与 compare 基线同源的那条注释也在（防止后人把它删了又回到"位置漂移"）
    assert "_local_tag(project.repo_path)" in src


# ---------------------------------------------------------------------------
# ④ 回填脚本契约（`local_tag` 是本地键，顺序冻结）
# ---------------------------------------------------------------------------

def test_backfill_new_keys_include_local_tag_in_frozen_order():
    """回填契约：`local_tag` 是本机键（**不是远端键**），位置紧跟在来源键之后。"""
    import scripts.backfill_upstream_evidence as B

    assert B.NEW_KEYS == (
        "local_version", "local_version_source", "local_tag",
        "latest_published_at", "latest_body", "latest_body_truncated",
        "latest_html_url", "latest_compare_url",
    ), B.NEW_KEYS
    # 本地键不许混进"远端 5 键"（否则限流时会被判成"取不到"而写不出）—— 它根本不需要网络
    assert "local_tag" not in B.REMOTE_KEYS, B.REMOTE_KEYS
    # 也不许进"详情缺失"判据（那是远端 4 键的事）
    assert "local_tag" not in B.DETAIL_CONTENT_KEYS, B.DETAIL_CONTENT_KEYS
    # 它不是"既有键白名单"（那是 known_version 的专属例外）；老卡缺键要照常**补齐**
    assert "local_tag" not in B.REFRESHABLE_KEYS, B.REFRESHABLE_KEYS


def test_backfill_merge_fills_local_tag_and_is_idempotent():
    """老卡缺 `local_tag` ⇒ 补齐；值相同 ⇒ 不写（幂等）；空值不覆盖既有值。"""
    import scripts.backfill_upstream_evidence as B

    old = {"type": "upstream", "url": "https://github.com/o/r", "latest_version": "v2",
           "known_version": "demo-v4.2.6-rc.2",
           "local_version": "4.2.6-rc.2", "local_version_source": "package.json:version"}
    merged, changed = B.merge_upstream_element(old, {"local_tag": "demo-v4.2.6-rc.2"})
    assert merged["local_tag"] == "demo-v4.2.6-rc.2" and changed == ["local_tag"], (merged, changed)
    # 幂等
    merged2, changed2 = B.merge_upstream_element(merged, {"local_tag": "demo-v4.2.6-rc.2"})
    assert changed2 == [] and merged2 == merged, (changed2, merged2)
    # 取不到 tag（None）⇒ 按**既有契约**补 `local_tag: None`（键齐备 UI 才渲染得出原因），
    # 但**绝不**用 `local_version` 顶上 —— 这条正是本卡要修的假信号
    merged3, changed3 = B.merge_upstream_element(old, {"local_tag": None})
    assert merged3["local_tag"] is None and changed3 == ["local_tag"], (merged3, changed3)
    assert merged3["local_version"] == "4.2.6-rc.2", merged3      # 版本串仍在，但它不是 tag
    assert merged3["local_tag"] != merged3["local_version"], "不许拿版本串冒充 tag"
