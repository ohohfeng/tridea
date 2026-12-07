"""Synthetic actor names test backend/CLI/claim validator parity, allowed character classes, invalid punctuation/control characters, and 64/65-character boundaries."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.schemas.insight import actor_name_error, is_valid_actor

# Synthetic samples cover lowercase, uppercase, digits, dots, underscores, colons and hyphens.
GOOD = [
    "human",
    "agent:demo-owner",
    "agent:demo-peer",
    "agent:DEMO-Node7",
    "agent:demo.scheduler",
    "agent:demo:worker_2",
    "agent:demo-reviewer",
    "agent:demo-coder",
    "agent:" + "a" * 64,
]

# Bare names remain invalid; they do not acquire an agent prefix implicitly.
BAD = [
    "",
    "   ",
    "agent:",
    "agent:" + "a" * 65,
    "agent:x';DROP--",
    "agent:has space",
    "agent:has\ttab",
    "agent:has\nnewline",
    'agent:quote"in-name',
    "agent:非ASCII",
    "Agent:Upper",
    "bot:name",
    "demo-bare-0",          # 裸名：存量老数据形态，E86 前后都不合规（见上方注释）
    "demo-bare-1",           # 同上
]


@pytest.mark.parametrize("value", GOOD)
def test_known_good_actors_still_pass(value):
    assert actor_name_error(value) is None, f"合规 actor 被误伤：{value!r}"
    assert is_valid_actor(value) is True


@pytest.mark.parametrize("value", BAD)
def test_bad_actors_rejected(value):
    assert actor_name_error(value) is not None, f"不合规 actor 被放行：{value!r}"
    assert is_valid_actor(value) is False


def test_cli_fallback_regex_matches_backend_rule():
    """CLI 兜底正则（脱离后端包时用）必须与后端判据同判 —— 它是手抄的，最易漂移。"""
    cli_src = (Path(__file__).resolve().parents[1] / "app" / "cli.py").read_text(encoding="utf-8")
    m = re.search(r"_ACTOR_RE = _re\.compile\(r\"([^\"]+)\"\)", cli_src)
    assert m, "cli.py 里找不到兜底 _ACTOR_RE = _re.compile(r...)"
    fallback = re.compile(m.group(1))

    for value in GOOD + BAD:
        v = (value or "").strip()
        assert bool(fallback.match(v)) == is_valid_actor(v), (
            f"CLI 兜底正则与后端判据不同判：{value!r} —— 两端必须同改（本地更严会拦住服务端认的值）",
        )


def test_create_source_channel_uses_same_charset():
    """建卡的身份通道是 `source`（不是 `by`）—— 它必须过同一套 <name> 判据。

    E86 实测抓到：`POST /api/tasks {"source": "agent:x';DROP--"}` → **201**，
    且该值原样落进 `source` 与 `activity.actor`。卡 9663d508 收紧时漏了这个入口。
    """
    from app.schemas.task import TaskCreate

    # 合规的 source 形态全部放行（`manual` / `note:<id>` 是**来源类型**，不是 actor）
    for good in ("manual", "note:abc123", "agent:demo-owner", "agent:demo.scheduler", "ui", ""):
        TaskCreate(title="t", source=good)

    for bad in ("agent:x';DROP--", "agent:has space", "agent:" + "a" * 65, "agent:", "agent:quote\"x"):
        with pytest.raises(Exception) as ei:
            TaskCreate(title="t", source=bad)
        assert "source" in str(ei.value) or "agent" in str(ei.value), (bad, str(ei.value))


def test_claim_actor_charset_is_same_family():
    """tasks.py 的领取者判据（多放行 env:）与本体判据同族 —— 不许一边收紧一边放松。"""
    tasks_src = (Path(__file__).resolve().parents[1] / "app" / "api" / "tasks.py").read_text(encoding="utf-8")
    m = re.search(r"_NAME_CHARSET = r\"([^\"]+)\"", tasks_src)
    assert m, "tasks.py 里找不到 _NAME_CHARSET 常量（领取者判据应复用它）"
    name_charset = m.group(1)
    assert name_charset == "[A-Za-z0-9._:-]{1,64}", (
        f"领取者字符集与 schema 侧不一致：{name_charset!r} —— 两处必须同改"
    )
    claim_re = re.compile(rf"^(human|agent:{name_charset}|env:{name_charset})$")
    # 多放行 env:<machine>，但 agent: 那段与本体同判
    for value in GOOD + BAD:
        v = (value or "").strip()
        if v.startswith("env:") or v == "human":
            continue
        assert bool(claim_re.match(v)) == is_valid_actor(v), (
            f"领取者判据与 schema 判据在 {value!r} 上不同判"
        )
