"""issue 索引生成器（app/services/issue_index.py）的机械判据。

2026-10-26（卡 8896068f）从 B 槽脚本迁入 tridea 后补的测试。要守住：
1. status 只认 metadata.status，正文里的状态词只进 hint（不裁决）；
2. 同 ISS 多条不同 status ⇒ 冲突；
3. 同一输入除 generated_at 外逐字节相同（幂等）；
4. 摘要列不得出现 ISS-（否则下游解析出幽灵编号）；
5. needs_refresh：缺失/坏 JSON/过期 ⇒ True；新鲜 ⇒ False；
6. refresh_index 只在过期时抓取，原子写 JSON（可选 md）。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.services import issue_index as svc  # noqa: E402


MEMS = [
    {
        "id": "m1",
        "text": "ISS-20261021-aaa-open 记录：open 状态，tridea 项目。",
        "metadata": {"issue_id": "ISS-20261021-aaa-open", "status": "open"},
        "tags": ["issue", "project:tridea"],
        "date": "2026-10-21",
    },
    {
        "id": "m2",
        "text": "ISS-20261021-aaa-open 复核：正文提到 fixed，但 metadata 没有 status。",
        "metadata": {},
        "tags": ["issue", "project:tridea"],
        "mentioned_at": "2026-10-22T08:00:00Z",
    },
    {
        "id": "m3",
        "text": "ISS-20261020-bbb-undecided 一条未判定问题。",
        "metadata": {"issue_id": "ISS-20261020-bbb-undecided"},
        "tags": ["issue", "project:hindsight"],
        "date": "2026-10-20",
    },
]


def test_aggregate_status_only_from_metadata_hint_is_not_verdict():
    agg = svc.aggregate(MEMS)
    a = agg["ISS-20261021-aaa-open"]
    assert a["status"] == "open", "正文里的 fixed 不能覆盖 metadata.status=open"
    assert a["count"] == 2
    assert a["projects"] == ["tridea"]
    assert a["first"] == "2026-10-21" and a["last"] == "2026-10-22"
    assert "fixed×1" in a["hint"], a["hint"]
    assert "ISS-" not in a["summary"], "摘要必须把 ISS 编号抹干净"
    assert agg["ISS-20261020-bbb-undecided"]["status"] == "待判定"


def test_conflicting_metadata_status_is_reported_truthfully():
    mems = [
        {"id": "a", "text": "ISS-20261021-ccc-conflict", "metadata": {
            "issue_id": "ISS-20261021-ccc-conflict", "status": "open"}, "tags": ["issue"], "date": "2026-10-21"},
        {"id": "b", "text": "ISS-20261021-ccc-conflict", "metadata": {
            "issue_id": "ISS-20261021-ccc-conflict", "status": "fixed"}, "tags": ["issue"], "date": "2026-10-22"},
    ]
    agg = svc.aggregate(mems)
    assert agg["ISS-20261021-ccc-conflict"]["status"] == "冲突"


def test_build_json_is_deterministic_except_generated_at():
    agg = svc.aggregate(MEMS)
    a = svc.build_json(agg, len(MEMS), "2026-10-26T00:00:00Z")
    b = svc.build_json(agg, len(MEMS), "2026-10-26T00:00:00Z")
    assert a == b
    c = svc.build_json(agg, len(MEMS), "2026-10-26T01:00:00Z")
    a2, c2 = dict(a), dict(c)
    assert a2.pop("generated_at") == "2026-10-26T00:00:00Z"
    assert c2.pop("generated_at") == "2026-10-26T01:00:00Z"
    assert a2 == c2, "除 generated_at 外必须逐字节相同"


def test_build_json_rows_status_order_and_by_project():
    payload = svc.build_json(svc.aggregate(MEMS), len(MEMS), "2026-10-26T00:00:00Z")
    assert [r["id"] for r in payload["rows"]][0] == "ISS-20261021-aaa-open"
    assert payload["iss_total"] == 2
    assert payload["by_project"] == [
        {"project": "hindsight", "total": 1, "open": 0},
        {"project": "tridea", "total": 1, "open": 1},
    ]
    assert payload["refs"]["ISS-20261021-aaa-open"] == ["m1", "m2"]
    assert all("ISS-" not in r["summary"] for r in payload["rows"])


def _write(p: Path, data) -> None:
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_needs_refresh_missing_bad_stale_and_fresh(tmp_path: Path):
    p = tmp_path / "issue-index.json"
    assert svc.needs_refresh(str(p)) is True, "缺失 ⇒ 需要刷新"
    _write(p, {"generated_at": "not-a-date"})
    assert svc.needs_refresh(str(p)) is True, "坏时间戳 ⇒ 需要刷新"
    fresh = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write(p, {"generated_at": fresh})
    assert svc.needs_refresh(str(p)) is False, "刚生成过 ⇒ 不刷新"
    old = (datetime.now(timezone.utc) - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write(p, {"generated_at": old})
    assert svc.needs_refresh(str(p)) is True, "超过 6h ⇒ 刷新"


def test_needs_refresh_future_timestamp_is_treated_as_stale(tmp_path: Path):
    p = tmp_path / "issue-index.json"
    future = (datetime.now(timezone.utc) + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write(p, {"generated_at": future})
    assert svc.needs_refresh(str(p)) is True, "未来 10 天（坏值）必须视为 stale，不能冻结刷新"
    near = (datetime.now(timezone.utc) + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write(p, {"generated_at": near})
    assert svc.needs_refresh(str(p)) is False, "1h 容差内的时钟漂移不触发刷新"


def test_default_index_path_is_host_aware(monkeypatch):
    monkeypatch.delenv("TRIDEA_ISSUE_INDEX", raising=False)
    monkeypatch.delenv("TRIDEA_ISSUE_INDEX_MD", raising=False)
    p = svc.index_json_path().replace("\\", "/")
    m = svc.index_md_path().replace("\\", "/")
    if os.path.exists("/.dockerenv"):
        assert p == "/data/issue-index.json", p
        assert m == "/data/issue-index.md", m
    else:
        assert p.endswith("/backend/data/issue-index.json"), p
        assert m.endswith("/backend/data/issue-index.md"), m


def test_replace_with_retry_retries_permission_errors(tmp_path: Path, monkeypatch):
    """Windows 上读者持有句柄时的 PermissionError 必须重试，而不是第一次就放弃。

    用 monkeypatch 模拟：前两次 os.replace 抛 PermissionError，第三次成功。
    这条用例在 Linux 上也必须绿（retry 分支靠 os.name 判定，这里显式置 nt）。
    """
    calls = {"n": 0}
    real_replace = os.replace

    def fake_replace(src, dst):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError("file busy (simulated)")
        real_replace(src, dst)

    sleeps = []
    monkeypatch.setattr(svc.os, "name", "nt")
    monkeypatch.setattr(svc.os, "replace", fake_replace)
    monkeypatch.setattr(svc.time, "sleep", lambda s: sleeps.append(s))
    src = tmp_path / "src.json"
    dst = tmp_path / "dst.json"
    src.write_text("{}", encoding="utf-8")
    svc._replace_with_retry(str(src), str(dst))
    assert calls["n"] == 3, calls
    assert dst.exists()
    assert sleeps == [0.05, 0.1], sleeps


def test_refresh_index_writes_json_and_md(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(svc, "fetch_all_issue_memories", lambda **kw: MEMS)
    jp = tmp_path / "index.json"
    mp = tmp_path / "index.md"
    lp = tmp_path / "refresh.log"
    payload = svc.refresh_index(json_path=str(jp), md_path=str(mp), log_path=str(lp),
                                write_md=True, generated_at="2026-10-26T00:00:00Z")
    assert payload["iss_total"] == 2
    disk = json.loads(jp.read_text(encoding="utf-8"))
    assert disk == payload, "写盘内容必须与返回 payload 一致"
    body = mp.read_text(encoding="utf-8")
    assert "# Issue 索引（机械生成 · 全量）" in body
    assert svc._assert_no_iss_in_summary(body) == []
    log = lp.read_text(encoding="utf-8")
    assert "generated_at=2026-10-26T00:00:00Z" in log, log
    assert "source=service" in log, log
    assert "iss_total=2" in log and "memories=3" in log, log


def test_maybe_refresh_skips_when_fresh(tmp_path: Path, monkeypatch):
    p = tmp_path / "index.json"
    _write(p, {"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})

    def _boom(**kw):
        raise AssertionError("新鲜索引不应再抓 Hindsight")

    monkeypatch.setattr(svc, "refresh_index", _boom)
    assert svc.maybe_refresh_index(json_path=str(p)) is None


def test_cli_defaults_follow_service_paths(monkeypatch):
    """B3（2026-10-26）：CLI --write-json 的默认落点必须与端点/调度同源。

    修前脚本自带 DEFAULT_JSON_OUT=/app/backend/data/issue-index.json，而 API 读
    /data/issue-index.json —— 照前端提示跑 --write-json（不给路径）会写错地方。
    """
    for k in ("TRIDEA_ISSUE_INDEX", "TRIDEA_ISSUE_INDEX_MD",
              "ISSUE_INDEX_OUT", "ISSUE_INDEX_JSON_OUT"):
        monkeypatch.delenv(k, raising=False)
    import importlib

    from scripts import issue_index as cli
    cli = importlib.reload(cli)
    assert cli.DEFAULT_JSON_OUT == svc.index_json_path()
    assert cli.DEFAULT_OUT == svc.index_md_path()


def test_hint_keeps_unknown():
    """B4（2026-10-26）：hint 词序必须含 unknown，不能只按 STATUS_ORDER 拼。

    unknown 是 issue 台账的合法历史状态（metadata.status 可为 unknown；HINT 正则也匹配）；
    修前 hint 只在 STATUS_ORDER 里取词 ⇒ 正文里的 unknown 计数永远消失。
    """
    mems = [{
        "id": "u1",
        # ISS id 本身不能再含 unknown 字样，否则 HINT 会从 id 里多算一次（这是数据事实，
        # 不是 bug）—— 本用例只想证明"正文里的 unknown 不再被 hint 丢掉"。
        "text": "ISS-20261021-hint-demo unknown open",
        "metadata": {"issue_id": "ISS-20261021-hint-demo"},
        "tags": ["issue"],
        "date": "2026-10-21",
    }]
    hint = svc.aggregate(mems)["ISS-20261021-hint-demo"]["hint"]
    assert "unknown×1" in hint, hint
    assert "open×1" in hint, hint
