"""`scripts/issue_status.py` 的写入闸契约（M3 §8.2「写前必做」）。

**它要守住的东西**：同 `issue_id` + 同 `status` 的记录**已经存在时不许再写**。
背景（实测 2026-10-21）：6 条逻辑记录写成 17 条物理记录（2.8×），根因是 retain 无 upsert
+ 超时重投；契约写了"写前先查"，但执行者自己就没查。

判据全部落在**实际发出的请求**上（`_req` 被替换），不看打印文案 —— 文案会改，请求是契约。
"""
from __future__ import annotations

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from scripts import issue_status as guard  # noqa: E402


class FakeHTTP:
    def __init__(self, existing: list[dict] | None = None, list_status: int = 200,
                 post_status: int = 202):
        self.calls: list[tuple] = []
        self.existing = existing or []
        self.list_status = list_status
        self.post_status = post_status

    def __call__(self, method: str, path: str, params=None, body=None):
        self.calls.append((method, path, params, body))
        if method == "GET" and path.endswith("/memories/list"):
            if self.list_status != 200:
                return self.list_status, {"detail": "boom"}
            return 200, {"items": [{"id": f"mem-{i}", "date": "2026-10-21", "metadata": md}
                                   for i, md in enumerate(self.existing)]}
        if method == "POST" and path.endswith("/memories"):
            return self.post_status, {"operation_id": "op-1"}
        if method == "GET" and "/operations/" in path:
            return 200, {"status": "completed"}
        return 404, {}

    @property
    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]


def _run(monkeypatch, fake, argv):
    monkeypatch.setattr(guard, "_req", fake)
    return guard.main(argv)


BASE_ARGV = [
    "--issue-id", "ISS-20261020-demo-x",
    "--status", "fixed",
    "--evidence", "commit:abc123",
    "--criterion", "上游改为 X",
]


def test_same_status_already_exists_skips_write(monkeypatch, capsys):
    """核心判据：同 status 已存在 ⇒ **零 POST**。"""
    fake = FakeHTTP(existing=[{"issue_id": "ISS-20261020-demo-x", "status": "fixed"}])
    code = _run(monkeypatch, fake, BASE_ARGV + ["--json"])
    assert code == 0
    assert fake.posts == [], f"重复时不应写，实际：{fake.posts}"
    out = capsys.readouterr().out
    assert '"action": "skipped"' in out, out


def test_different_status_is_a_legitimate_change_and_writes(monkeypatch, capsys):
    """状态**变化**（fixed → …）不是重复，必须写。"""
    fake = FakeHTTP(existing=[{"issue_id": "ISS-20261020-demo-x", "status": "open"}])
    code = _run(monkeypatch, fake, BASE_ARGV + ["--json"])
    assert code == 0
    assert len(fake.posts) == 1, fake.calls
    body = fake.posts[0][3]
    item = body["items"][0]
    assert item["metadata"]["issue_id"] == "ISS-20261020-demo-x"
    assert item["metadata"]["status"] == "fixed"
    assert item["metadata"]["kind"] == "issue"
    assert item["context"] == "problem-ledger"
    assert "issue" in item["tags"]
    assert body["async"] is True, "写入必须异步（同步会撞超时）"


def test_other_issue_ids_do_not_count_as_duplicate(monkeypatch):
    """精确匹配：别的 ISS 的 fixed 记录不能当成"已存在"。"""
    fake = FakeHTTP(existing=[{"issue_id": "ISS-20261020-other", "status": "fixed"}])
    code = _run(monkeypatch, fake, BASE_ARGV)
    assert code == 0
    assert len(fake.posts) == 1, "按 issue_id 精确匹配失败 → 误判重复"


def test_records_without_status_do_not_count(monkeypatch):
    """只有 metadata.status 的记录参与判重；无 status 的老记忆不算。"""
    fake = FakeHTTP(existing=[{"issue_id": "ISS-20261020-demo-x"}])
    code = _run(monkeypatch, fake, BASE_ARGV)
    assert code == 0
    assert len(fake.posts) == 1


def test_dry_run_never_posts(monkeypatch, capsys):
    fake = FakeHTTP(existing=[])
    code = _run(monkeypatch, fake, BASE_ARGV + ["--dry-run", "--json"])
    assert code == 0
    assert fake.posts == []
    assert '"action": "would-write"' in capsys.readouterr().out


def test_invalid_issue_id_exits_2_without_any_request(monkeypatch):
    fake = FakeHTTP()
    code = _run(monkeypatch, fake, ["--issue-id", "ISS-bad", "--status", "fixed",
                                    "--evidence", "x", "--criterion", "y"])
    assert code == 2
    assert fake.calls == [], "参数非法时不应发任何请求"


def test_query_failure_exits_3_and_never_blind_writes(monkeypatch):
    """查询失败 ⇒ exit 3 且**绝不盲写**（盲写正是重复副本的来源）。"""
    fake = FakeHTTP(list_status=500)
    code = _run(monkeypatch, fake, BASE_ARGV)
    assert code == 3
    assert fake.posts == []


def test_write_failure_exits_4(monkeypatch):
    fake = FakeHTTP(existing=[], post_status=500)
    code = _run(monkeypatch, fake, BASE_ARGV)
    assert code == 4


def test_find_existing_paginates_past_first_page(monkeypatch):
    """B8（2026-10-26）：同 ISS 记忆 > 一页时，重复状态不能在第二页漏掉。

    修前只查 limit=50 且不翻页；本用例第一页 200 条全是别的 ISS，第二页才有同 status
    记录 ⇒ 必须翻到 offset=200 并命中，否则会重复写入。
    """
    calls: list[dict] = []

    def fake(method, path, params=None, body=None):
        calls.append(dict(params or {}))
        off = int((params or {}).get("offset", 0))
        if off == 0:
            return 200, {"items": [
                {"id": f"m{i}", "metadata": {"issue_id": "ISS-other", "status": "open"}}
                for i in range(200)
            ]}
        return 200, {"items": [
            {"id": "hit", "date": "2026-10-21",
             "metadata": {"issue_id": "ISS-20261020-demo-x", "status": "fixed"}},
        ]}

    monkeypatch.setattr(guard, "_req", fake)
    out = guard.find_existing("ISS-20261020-demo-x")
    assert [x["id"] for x in out] == ["hit"], out
    assert calls[0].get("limit") == 200 and calls[0].get("offset") == 0, calls[0]
    assert calls[1].get("offset") == 200, calls[1]


def test_find_existing_has_page_cap(monkeypatch):
    """防御 P2：服务端若忽略 offset（恒定满页），翻页必须有硬上限，不能无限循环。"""
    calls: list[dict] = []

    def fake(method, path, params=None, body=None):
        calls.append(dict(params or {}))
        return 200, {"items": [
            {"id": f"m{len(calls)}-{i}",
             "metadata": {"issue_id": "ISS-other", "status": "open"}}
            for i in range(200)
        ]}

    monkeypatch.setattr(guard, "_req", fake)
    out = guard.find_existing("ISS-20261010-demo-x")
    assert out == [], out
    assert len(calls) == 20, ("翻页必须有 20 页硬上限", len(calls))
