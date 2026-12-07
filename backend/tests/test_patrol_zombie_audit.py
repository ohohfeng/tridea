"""僵尸卡只读巡检（scripts/patrol_zombie_audit.py）的守卫。

判据必须能失败：
  · 干净夹具（doing 5h / inbox 无证据）⇒ 三类计数为 0；
  · 6h 前 activity 的 doing ⇒ A 命中；inbox latest note 写「实现完成」⇒ B 命中；
    done_unchecked 统计取全库 stats（不是只有列表样例）；
  · 阈值可配（8h ⇒ 7h 的那张不命中）；
  · 输出硬上限 2048 字节（人类与 --json 都测；计数不截、样例截）；
  · 读取只发 GET（monkeypatch urlopen 抓 method）。
"""

import copy
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from scripts import patrol_zombie_audit as audit  # noqa: E402

NOW = datetime(2026, 10, 28, 4, 0, 0, tzinfo=timezone.utc)


def ts(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def task(tid: str, title: str, status: str, *, created: str | None = None, completed: str | None = None):
    return {"id": tid, "title": title, "status": status, "created_at": created or ts(100), "completed_at": completed}


def build_snapshot(**over):
    snap = {
        "generated_at": "2026-10-28T04:00:00Z",
        "stats": {"unchecked_done": {"total": 2}},
        "doing": [
            task("d1-full", "doing 7h 无动态", "doing"),
            task("d2-full", "doing 5h 有动态", "doing"),
        ],
        "inbox": [
            task("i1-full", "inbox 有完成证据", "inbox"),
            task("i2-full", "inbox 纯新建", "inbox"),
        ],
        "done_unchecked": [
            task("x1-full", "done 未复核样例", "done", completed=ts(10)),
        ],
        "latest": {
            "d1-full": {"id": "a1", "action": "note", "created_at": ts(7), "note": "进度"},
            "d2-full": {"id": "a2", "action": "note", "created_at": ts(5), "note": "进度"},
            "i1-full": {"id": "a3", "action": "note", "created_at": ts(2), "note": "实现完成，待验收"},
            "i2-full": {"id": "a4", "action": "create", "created_at": ts(2), "note": "标题"},
        },
    }
    snap.update(over)
    return snap


def test_classify_hits_four_buckets():
    r = audit.classify(build_snapshot(), now=NOW, threshold_hours=6)
    assert r["read_only"] is True
    assert r["counts"] == {"doing_stale": 1, "inbox_completion_evidence": 1, "done_unchecked": 2, "awaiting_acceptance": 0}
    assert [x["id"] for x in r["items"]["doing_stale"]] == ["d1-full"]
    assert r["items"]["doing_stale"][0]["hours"] == 7.0
    b = r["items"]["inbox_completion_evidence"][0]
    assert b["id"] == "i1-full" and "实现完成" in b["matched"]
    # C 类的 total 取全库 stats（2），items 只有 1 条样例 —— 两个口径不混
    assert r["counts"]["done_unchecked"] == 2
    assert len(r["items"]["done_unchecked"]) == 1


def test_threshold_is_configurable():
    r6 = audit.classify(build_snapshot(), now=NOW, threshold_hours=6)
    r8 = audit.classify(build_snapshot(), now=NOW, threshold_hours=8)
    assert r6["counts"]["doing_stale"] == 1
    assert r8["counts"]["doing_stale"] == 0
    # B/C 不受阈值影响
    assert r8["counts"]["inbox_completion_evidence"] == 1
    assert r8["counts"]["done_unchecked"] == 2


def test_classify_does_not_mutate_snapshot():
    snap = build_snapshot()
    before = copy.deepcopy(snap)
    audit.classify(snap, now=NOW, threshold_hours=6)
    assert snap == before


def _with_batch(steps_done=7, steps_total=7, hours_ago=200):
    """批次卡：created/最后 activity 都很久以前，但 steps 全 done ⇒ 应进 D 类、不进 A 类。"""
    snap = build_snapshot()
    batch = task("batch-full", "批次卡（steps 全 done）", "doing", created=ts(hours_ago))
    batch["step_summary"] = {"done": steps_done, "total": steps_total, "in_progress": 0, "pending": 0, "failed": 0}
    snap["doing"] = snap["doing"] + [batch]
    snap["latest"]["batch-full"] = {"id": "ab", "action": "note", "created_at": ts(hours_ago), "note": "批次建立"}
    return snap


def test_batch_all_steps_done_is_awaiting_acceptance_not_stale():
    r = audit.classify(_with_batch(), now=NOW, threshold_hours=6)
    assert r["counts"]["doing_stale"] == 1  # 只有 d1；批次不算僵尸
    assert r["counts"]["awaiting_acceptance"] == 1
    assert [x["id"] for x in r["items"]["awaiting_acceptance"]] == ["batch-full"]
    assert r["items"]["awaiting_acceptance"][0]["steps"] == "7/7"
    assert [x["id"] for x in r["items"]["doing_stale"]] == ["d1-full"]


def test_batch_partial_steps_is_still_stale_and_not_awaiting():
    r = audit.classify(_with_batch(steps_done=3, steps_total=7), now=NOW, threshold_hours=6)
    assert r["counts"]["awaiting_acceptance"] == 0
    assert [x["id"] for x in r["items"]["doing_stale"]] == ["batch-full", "d1-full"]  # 按龄降序


def test_ui_evidence_words_match_script():
    """UI chip 与审计脚本必须用同一份强短语（改一边不改另一边 ⇒ 红）。

    这是「前端不可单测」的替代：直接解析 TasksPage.tsx 的常量并逐字比较。
    """
    ui = BACKEND_ROOT.parent / "frontend" / "src" / "pages" / "TasksPage.tsx"
    text = ui.read_text(encoding="utf-8")
    m = re.search(r"const ACCEPTANCE_EVIDENCE_WORDS = \[(.*?)\]", text, re.S)
    assert m, "TasksPage.tsx 里找不到 ACCEPTANCE_EVIDENCE_WORDS"
    ui_words = re.findall(r"'([^']+)'", m.group(1))
    assert tuple(ui_words) == audit.EVIDENCE_WORDS, (ui_words, audit.EVIDENCE_WORDS)


def _big_snapshot(n=300):
    doing = [task("d%04d-full" % i, "很长的标题" * 8, "doing") for i in range(n)]
    inbox = [task("i%04d-full" % i, "很长的标题" * 8, "inbox") for i in range(n)]
    done = [task("x%04d-full" % i, "很长的标题" * 8, "done", completed=ts(10)) for i in range(n)]
    latest = {t["id"]: {"id": t["id"], "action": "note", "created_at": ts(7), "note": "实现完成，待验收"}
              for t in doing + inbox}
    return {
        "generated_at": "2026-10-28T04:00:00Z",
        "stats": {"unchecked_done": {"total": n}},
        "doing": doing, "inbox": inbox, "done_unchecked": done, "latest": latest,
    }


@pytest.mark.parametrize("as_json", [False, True], ids=["human", "json"])
def test_output_is_capped_at_2kb_and_counts_not_truncated(as_json):
    r = audit.classify(_big_snapshot(), now=NOW, threshold_hours=6)
    text, result = audit._shrink_to_limit(r, audit.render_json if as_json else audit.render_human)
    assert len(text.encode("utf-8")) <= audit.OUTPUT_LIMIT_BYTES, len(text.encode("utf-8"))
    assert result["counts"] == {"doing_stale": 300, "inbox_completion_evidence": 300, "done_unchecked": 300, "awaiting_acceptance": 0}
    assert sum(result["truncated"].values()) > 0
    if as_json:
        payload = json.loads(text)
        assert payload["counts"]["doing_stale"] == 300
        assert payload["read_only"] is True


def test_main_with_fixture_json_human_and_json(tmp_path, capsys):
    p = tmp_path / "board.json"
    p.write_text(json.dumps(build_snapshot(), ensure_ascii=False), encoding="utf-8")

    code = audit.main(["--fixture", str(p), "--now", "2026-10-28T04:00:00Z"])
    out = capsys.readouterr().out
    assert code == 0
    assert "A doing>阈值 无 activity：1" in out
    assert "B inbox 有完成证据：1" in out
    assert "C done 未复核（全库）：2" in out
    assert "D doing 但 steps 全 done（批次待验收）：0" in out
    assert len(out.encode("utf-8")) <= audit.OUTPUT_LIMIT_BYTES

    code = audit.main(["--fixture", str(p), "--json", "--now", "2026-10-28T04:00:00Z"])
    out = capsys.readouterr().out
    assert code == 0
    payload = json.loads(out)
    assert payload["counts"]["doing_stale"] == 1 and payload["read_only"] is True
    assert len(out.encode("utf-8")) <= audit.OUTPUT_LIMIT_BYTES


def test_main_missing_fixture_is_usage_error_not_silent_pass(tmp_path, capsys):
    code = audit.main(["--fixture", str(tmp_path / "nope.json")])
    err = capsys.readouterr().err
    assert code == audit.EXIT_USAGE
    assert "不能把「跑不起来」当成「没有僵尸卡」" in err


def test_main_bad_fixture_key_is_usage_error(tmp_path, capsys):
    p = tmp_path / "bad.json"
    p.write_text(json.dumps({"doing": []}, ensure_ascii=False), encoding="utf-8")
    code = audit.main(["--fixture", str(p)])
    assert code == audit.EXIT_USAGE
    assert "fixture 缺键" in capsys.readouterr().err


def test_live_loader_only_sends_get(monkeypatch):
    calls = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = json.dumps(payload).encode("utf-8")

        def read(self):
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=30):
        calls.append((req.get_method(), req.full_url))
        url = req.full_url
        if "/api/tasks/stats" in url:
            return FakeResp({"unchecked_done": {"total": 4}})
        if "status=doing" in url:
            return FakeResp({"items": [task("d1", "t", "doing")]})
        if "status=inbox" in url:
            return FakeResp({"items": [task("i1", "t", "inbox")]})
        if "status=done" in url:
            return FakeResp({"items": []})
        if "/api/activity/latest" in url:
            return FakeResp({"items": {}})
        raise AssertionError("unexpected URL " + url)

    monkeypatch.setattr(audit.urllib.request, "urlopen", fake_urlopen)
    snap = audit.load_live("http://127.0.0.1:8010")
    assert snap["stats"]["unchecked_done"]["total"] == 4
    assert calls and all(method == "GET" for method, _ in calls), calls
    assert all("/api/" in url for _, url in calls), calls
