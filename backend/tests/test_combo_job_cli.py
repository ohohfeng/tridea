"""卡 ee2f0427（入口面 D4）：`combo` / `job` 补 CLI 命令组（此前**没有命令组**）。

## 缺口（卡面原文）
> `combo` / `job` **无命令组**；`spec 删除`缺失。

与 D1（note add）/ D2（lineage 写端点）**同型**：端点一直在（`GET /api/combos` / `GET /api/jobs`），
缺的是 CLI 入口 ⇒ 纯入口缺口。本批只补**只读**面（`ls` / `show`）。

## 为什么 `job` 值得补
它是**异步任务的可观测面**（embedding / upstream_check / auto_combo / spec 生成…）。
没有它，agent 只能靠猜"那个后台任务到底成没成" —— 这与「功能随容器启停」的设计原则
（AGENTS.md 的 principles 段）配套的**可观测性缺口**。实测生产 871 个 job。

## 判据
① 两个命令组存在且打到**正确的路径**（`/api/combos` / `/api/jobs`）；
② 筛选项真的透传（`--status` / `--type` / `--min-score` …）—— 用**记录到的 query** 断言，
   不看输出文字（"回显用户输入当判据"是本仓踩过的假阳性来源）；
③ `show` 打到 `/{id}` 子路径；
④ 不在已知 group 列表里的组仍然报错（回归腿）。
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path

import httpx

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_module  # noqa: E402

CID = "11111111-2222-3333-4444-555555555555"


def _recording(seen, payload):
    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["query"] = dict(request.url.params)
        return httpx.Response(200, json=payload)
    return httpx.MockTransport(handler)


def _run(argv, transport):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli_module.main(argv, transport=transport)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def test_combo_ls_hits_the_right_path_and_passes_filters():
    """①+② `combo ls` ⇒ `GET /api/combos`，筛选项逐项透传。"""
    seen = {}
    payload = {"items": [{"id": CID, "title": "t", "content": "c", "score": 0.9,
                          "combo_type": "auto"}], "total": 1}
    code, out, err = _run(
        ["combo", "ls", "--size", "7", "--min-score", "0.5", "--type", "synergy",
         "--category", "tool"],
        _recording(seen, payload))
    assert code == 0, (code, err)
    assert seen["method"] == "GET" and seen["path"] == "/api/combos", seen
    assert seen["query"]["size"] == "7", seen["query"]
    assert seen["query"]["min_score"] == "0.5", seen["query"]
    assert seen["query"]["combo_type"] == "synergy", seen["query"]
    assert seen["query"]["category"] == "tool", seen["query"]


def test_combo_show_hits_the_id_subpath():
    """③ `combo show <id>` ⇒ `GET /api/combos/{id}`。"""
    seen = {}
    payload = {"id": CID, "title": "t", "content": "c", "score": 0.5, "combo_type": "auto"}
    code, _, err = _run(["combo", "show", CID], _recording(seen, payload))
    assert code == 0, (code, err)
    assert seen["path"] == f"/api/combos/{CID}", seen


def test_job_ls_hits_the_right_path_and_passes_filters():
    """①+② `job ls` ⇒ `GET /api/jobs`，`--status` / `--type` 透传。"""
    seen = {}
    payload = {"items": [{"id": CID, "status": "succeeded", "job_type": "auto_combo",
                          "attempts": 1, "error": None, "created_at": "2026-10-04T00:00:00"}],
               "total": 1}
    code, _, err = _run(["job", "ls", "--status", "succeeded", "--type", "upstream_check"],
                        _recording(seen, payload))
    assert code == 0, (code, err)
    assert seen["path"] == "/api/jobs", seen
    assert seen["query"]["status"] == "succeeded", seen["query"]
    assert seen["query"]["job_type"] == "upstream_check", seen["query"]


def test_job_show_hits_the_id_subpath():
    """③ `job show <id>` ⇒ `GET /api/jobs/{id}`。"""
    seen = {}
    payload = {"id": CID, "status": "failed", "job_type": "note_embedding",
               "attempts": 2, "error": "boom", "created_at": "2026-10-04T00:00:00"}
    code, _, err = _run(["job", "show", CID], _recording(seen, payload))
    assert code == 0, (code, err)
    assert seen["path"] == f"/api/jobs/{CID}", seen


def test_groups_are_registered_and_unknown_still_fails():
    """④ 回归腿：两个组已注册；不存在的组仍然非零退出。"""
    code, out, err = _run(["--help"], _recording({}, {}))
    text = out + err
    for g in ("combo", "job"):
        assert g in text, (g, text[:600])
    code2, _, _ = _run(["nosuchgroup", "ls"], _recording({}, {}))
    assert code2 != 0, "不存在的组必须非零退出"
