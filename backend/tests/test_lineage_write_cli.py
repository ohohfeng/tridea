"""卡 ee2f0427（入口面 D2）：谱系**四个写端点**补 CLI —— 此前只有 UI 与裸 HTTP 够得着。

## 缺口（卡面原文）

> **谱系四个写端点 CLI 纯只读**（`lineage = {show, rejected}`；`lineage fork` exit 2）
> ⇒ revive/fork/merge 只有 UI 与裸 HTTP。

与 `note add`（D1）**同型**：端点早就存在，缺的是 CLI 入口 ⇒ 纯入口缺口。

## 本文件的判据

① 四条命令都存在且**打到正确的方法+路径**（PATCH /api/lineage/{id}；POST .../{id}/{revive,merge,fork}）；
② 必填项在**客户端**就拦（缺 --note / 缺 --by ⇒ exit 2，不发请求）；
③ 走 **body** 而不是 query（端点 E1 起 body 优先；query 未知字段也 422）；
④ `patch` 空 body 在客户端就拒（服务端会接受一个"什么都没改"的 PATCH）。

## 端到端实测（隔离实例，回读库里的值 —— 不看提示文字）

```
  ('complete', 'rejected', 1, '改过的标题', '', 'agent:e2e')      ← patch: status+title 都落库
  ('fork',     'merged',   0, '候选A', 'e2eA', 'agent:e2e')      ← fork 建节点 + merge 置 merged
  ('promote',  'active',   0, '复活自 改过的标题', 'R', 'agent:e2e')  ← revive
  ('adopt',    'adopted',  1, '合并自分支 e2eA', '', 'agent:e2e')   ← merge 的主线锚点
```

负向实测：非法 status ⇒ 422 并列出白名单；不存在的节点 ⇒ 404。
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

NODE = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _recording(seen, status=200, payload=None):
    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["query"] = dict(request.url.params)
        seen["body"] = json.loads(request.content) if request.content else None
        body = payload or {"id": NODE, "node_type": "fork", "status": "suggested",
                           "parent_id": NODE, "note": "n", "actor": "agent:x",
                           "branch_label": "", "title": "t"}
        return httpx.Response(status, json=body)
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


def test_fork_posts_to_the_right_path_with_body():
    """fork ⇒ `POST /api/lineage/{id}/fork`，note/actor 走 **body**。"""
    seen = {}
    code, out, err = _run(["lineage", "fork", NODE, "--note", "为什么", "--by", "agent:x"],
                          _recording(seen))
    assert code == 0, (code, err)
    assert seen["method"] == "POST", seen
    assert seen["path"] == f"/api/lineage/{NODE}/fork", seen
    assert seen["body"]["note"] == "为什么" and seen["body"]["actor"] == "agent:x", seen["body"]


def test_revive_and_merge_hit_their_own_paths():
    """revive / merge 各自打到 `/revive` 与 `/merge`（不是共用一个）。"""
    for sub in ("revive", "merge"):
        seen = {}
        code, _, err = _run(["lineage", sub, NODE, "--note", "n", "--by", "agent:x"],
                            _recording(seen))
        assert code == 0, (sub, code, err)
        assert seen["path"] == f"/api/lineage/{NODE}/{sub}", (sub, seen)
        assert seen["method"] == "POST", (sub, seen)


def test_patch_uses_patch_method_and_sends_only_given_fields():
    """patch ⇒ `PATCH`，且**只发给了的字段**（不发一堆 null 覆盖服务端）。"""
    seen = {}
    code, _, err = _run(["lineage", "patch", NODE, "--status", "rejected"], _recording(seen))
    assert code == 0, (code, err)
    assert seen["method"] == "PATCH", seen
    assert seen["path"] == f"/api/lineage/{NODE}", seen
    assert seen["body"] == {"status": "rejected"}, seen["body"]


def test_patch_without_any_field_is_rejected_locally():
    """空 patch ⇒ **客户端 exit 2 且不发请求**（服务端会接受一个什么都没改的 PATCH）。"""
    seen = {}
    code, _, err = _run(["lineage", "patch", NODE], _recording(seen))
    assert code == 2, (code, err)
    assert "至少给一个字段" in err, err
    assert not seen, ("不该发请求", seen)


def test_missing_required_flags_are_rejected_locally():
    """缺 --note / --by ⇒ argparse 就拦（exit 2，不发请求）。"""
    for argv in (["lineage", "fork", NODE, "--by", "agent:x"],
                 ["lineage", "fork", NODE, "--note", "n"],
                 ["lineage", "merge", NODE, "--note", "n"]):
        seen = {}
        code, _, err = _run(argv, _recording(seen))
        assert code != 0, (argv, code)
        assert not seen, (argv, "不该发请求", seen)


def test_show_and_rejected_are_untouched():
    """回归腿：读路径两个子命令仍在（补写端点不该动它们）。"""
    code, out, err = _run(["lineage", "--help"], _recording({}))
    text = out + err
    for sub in ("show", "rejected", "patch", "revive", "merge", "fork"):
        assert sub in text, (sub, text[:400])
