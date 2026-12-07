"""卡 00993176（P0 插队）：**「开工即挂进行中」从纪律变成可执行 + 违规当下可见 + 长期可见**。

老板 2026-10-01 当场指出「怎么都没有挂进行中」；Lead 实测 **164/189（86%）** 的完成卡从未经过 `doing`。
根因不是"忘了"，是**机制缺位**（三条都要修）：
  1. `task add` 只能建在 inbox（没有任何状态开关）⇒「开工即挂」在创建那一刻**无法一次完成**；
  2. 派活的单位是**消息**不是**卡** ⇒ 队友在干活、板面 doing 列空着；
  3. `task done` 对"从未 doing 的卡"**一句话都不说** ⇒ 违规在当下不可见（本仓最忌的静默退化）。

本文件钉三件事：
  · **M1** `add --start` ⇒ 建卡即 doing + owner_hint（一次请求写完）；不带 ⇒ 仍 inbox（不回归）；
  · **M2** 从未 doing 就结算 ⇒ **响应体 + CLI 输出 + activity.detail** 三处可见（**软限制**：不阻断）；
        **负向对照**：经过 doing 的卡**不许**出现该警告（防"永远都警告"）；
  · **M3** `task stats` 出 `never_doing_done` 计数 ⇒ 这个比例长期可见（基线见报告）。

历史**不回填**（倒填 doing 行 = 编造审计，明令禁止）——本文件只做"从今天起可见 + 可执行"。
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(TESTS_DIR))

from app import cli as cli_module  # noqa: E402
from test_cli_project_onboard import _cli, _isolated_server  # noqa: E402

UA = {"User-Agent": "python-httpx/0.28.1"}


def _api(base, method, path, **kw):
    return httpx.request(method, base + path, timeout=15, **kw)


def _cli_body(argv):
    """跑一次 CLI（MockTransport）：返回**实际发出的请求体**（判据是请求行，不是输出文案）。"""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content) if request.content else None
        return httpx.Response(201, json={"id": "11111111-1111-1111-1111-111111111111",
                                         "status": (seen["body"] or {}).get("status") or "inbox",
                                         "title": "t", "priority": 3, "owner_hint": None})

    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        code = cli_module.main(argv, transport=httpx.MockTransport(handler))
    assert code == 0, code
    return seen


# ───────────────── M1：建卡即挂「进行中」─────────────────

def test_m1_add_start_sends_status_and_owner_in_one_request():
    seen = _cli_body(["task", "add", "X", "--start", "--by", "agent:dsh-a"])
    assert seen["method"] == "POST" and seen["path"] == "/api/tasks"
    assert seen["body"]["status"] == "doing", seen["body"]          # ← 一次请求写完
    assert seen["body"]["owner_hint"] == "agent:dsh-a", seen["body"]


def test_m1_add_without_start_is_still_inbox():
    """不回归：不带 `--start` 时请求体里**没有** status（交给服务端默认 inbox）。"""
    seen = _cli_body(["task", "add", "X", "--by", "agent:dsh-a"])
    assert "status" not in seen["body"], seen["body"]


def test_m1_add_start_reads_back_doing_and_owner(tmp_path):
    """**回读库里的值**（不是看 CLI 输出）。"""
    with _isolated_server(str(tmp_path)) as base:
        r = _cli(base, "task", "add", "开工卡", "--start", "--by", "agent:e2e")
        assert r.returncode == 0, (r.stdout, r.stderr)
        assert "已挂进行中" in r.stdout, r.stdout
        cards = _api(base, "GET", "/api/tasks", params={"size": 200}).json()["items"]
        card = [c for c in cards if c["title"] == "开工卡"]
        assert card and card[0]["status"] == "doing", card
        assert card[0]["owner_hint"] == "agent:e2e", card[0]

        r2 = _cli(base, "task", "add", "普通卡", "--by", "agent:e2e")
        assert r2.returncode == 0, r2.stderr
        cards2 = _api(base, "GET", "/api/tasks", params={"size": 200}).json()["items"]
        plain = [c for c in cards2 if c["title"] == "普通卡"]
        assert plain and plain[0]["status"] == "inbox", plain


# ───────────────── M2：从未 doing 就结算 ⇒ 三处可见（软限制 + 负向对照）─────────────────

def test_m2_never_doing_is_visible_in_response_and_activity(tmp_path):
    with _isolated_server(str(tmp_path)) as base:
        t = _api(base, "POST", "/api/tasks", json={"title": "从未 doing"}, headers=UA).json()
        r = _api(base, "POST", f"/api/tasks/{t['id']}/done", json={"note": "结算证据", "by": "agent:e2e"})
        assert r.status_code == 200, r.text
        assert r.json()["never_doing"] is True, r.json()            # ① 响应体
        acts = _api(base, "GET", "/api/activity", params={"task_id": t["id"], "size": 5}).json()["items"]
        done_row = [a for a in acts if a["action"] == "done"][0]
        assert done_row["detail"]["never_doing"] is True            # ② **库里的值**（机读字段）
        warn = done_row["detail"]["warnings"]
        assert any("never_doing" in w for w in warn), warn          # ③ warning 文案


def test_m2_done_after_doing_has_no_warning_negative_control(tmp_path):
    """**负向对照**：经过 doing 的卡不许出现该警告（防"永远都警告"的假防线）。"""
    with _isolated_server(str(tmp_path)) as base:
        t = _api(base, "POST", "/api/tasks", json={"title": "先进 doing"},
                 headers=UA).json()
        # 领牌（→doing）再结算 ⇒ 账本里就该有 to_status='doing' 的行
        claim = _api(base, "PATCH", f"/api/tasks/{t['id']}", json={"status": "doing", "by": "agent:e2e"})
        assert claim.status_code == 200, claim.text
        r = _api(base, "POST", f"/api/tasks/{t['id']}/done", json={"note": "结算证据", "by": "agent:e2e"})
        assert r.status_code == 200, r.text
        assert r.json()["never_doing"] is False, r.json()
        acts = _api(base, "GET", "/api/activity", params={"task_id": t["id"], "size": 10}).json()["items"]
        done_row = [a for a in acts if a["action"] == "done"][0]
        assert "never_doing" not in (done_row["detail"] or {}), done_row["detail"]
        assert not any("never_doing" in w for w in (done_row["detail"].get("warnings") or [])), done_row["detail"]

        # 另一条正例：**建卡即 doing**（M1）也算"经过"（create 那行的 to_status 就是 doing）
        t2 = _api(base, "POST", "/api/tasks", json={"title": "开工即 doing", "status": "doing",
                                                   "source": "agent:e2e", "owner_hint": "agent:e2e"},
                  headers=UA).json()
        r2 = _api(base, "POST", f"/api/tasks/{t2['id']}/done", json={"note": "n", "by": "agent:e2e"})
        assert r2.json()["never_doing"] is False, r2.json()


def test_m2_cli_prints_the_warning_but_still_succeeds(tmp_path):
    """CLI 输出也要看得见（且**不阻断**：exit 0 + 卡真的 done 了）。"""
    with _isolated_server(str(tmp_path)) as base:
        t = _api(base, "POST", "/api/tasks", json={"title": "CLI 从未 doing"}, headers=UA).json()
        r = _cli(base, "task", "done", t["id"], "--note", "结算证据", "--by", "agent:e2e")
        assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
        assert "从未经过 doing" in r.stdout, r.stdout
        assert "不回填" in r.stdout, r.stdout
        card = _api(base, "GET", f"/api/tasks/{t['id']}").json()
        assert card["status"] == "done", card                         # 软限制：照样结算成功


# ───────────────── M3：比例长期可见 ─────────────────

def test_m3_stats_exposes_never_doing_count(tmp_path):
    with _isolated_server(str(tmp_path)) as base:
        a = _api(base, "POST", "/api/tasks", json={"title": "A"}, headers=UA).json()
        _api(base, "POST", f"/api/tasks/{a['id']}/done", json={"note": "n", "by": "agent:e2e"})
        b = _api(base, "POST", "/api/tasks", json={"title": "B"}, headers=UA).json()
        _api(base, "POST", f"/api/tasks/{b['id']}/done", json={"note": "n", "by": "agent:e2e"})
        c = _api(base, "POST", "/api/tasks", json={"title": "C", "status": "doing", "source": "agent:e2e"},
                 headers=UA).json()
        _api(base, "POST", f"/api/tasks/{c['id']}/done", json={"note": "n", "by": "agent:e2e"})

        st = _api(base, "GET", "/api/tasks/stats").json()["never_doing_done"]
        assert st["done_total"] == 3, st
        assert st["never_doing"] == 2, st           # A / B 从未 doing；C 建卡即 doing
        assert st["pct"] == 67, st
        assert "doing" in st["criterion"], st

        human = _cli(base, "task", "stats")
        assert human.returncode == 0, human.stderr
        assert "never_doing_done: 2/3（67%）" in human.stdout, human.stdout
