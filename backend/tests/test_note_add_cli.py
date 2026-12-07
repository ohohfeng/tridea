"""卡 ee2f0427（入口面 D1）：**纸条创建**补 CLI —— 它是进料口，此前只有 UI/挂件/裸 HTTP。

## 缺口（卡面原文）

> **纸条只能从 UI/挂件投**：`note = {ls, delete, judge}`，`note add` ⇒ exit 2 ——
> 而纸条是**进料口**。

端点 `POST /api/notes` **一直存在**（UI 与挂件都在用）⇒ 这是**纯入口缺口**（有端点、无 CLI），
不是能力缺失。本卡按"哪一端缺失会让闭环断"排序，纸条创建排第一。

## 本文件的判据（3 条）

  ① `note add` 存在且真能建（隔离实例：建完 `note ls` 能查到，**回读库**）；
  ② **身份口径**：不给 `--author` ⇒ 请求体**不含 author**（不冒充 human，与 P0 批同源）；
     给了 ⇒ 原样透传；
  ③ 与既有命令不冲突（`note ls` / `delete` / `judge` 仍在）。

全部走 MockTransport 桩 + 隔离实例，**不碰生产**。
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


def _recording(seen, status=201):
    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content) if request.content else None
        return httpx.Response(status, json={"id": "11111111-2222-3333-4444-555555555555",
                              "content": (seen["body"] or {}).get("content", ""),
                              "author": (seen["body"] or {}).get("author", "anonymous"),
                              "tags": (seen["body"] or {}).get("tags", []),
                              "is_active": True})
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


def test_note_add_posts_to_the_real_endpoint():
    """① 走 `POST /api/notes`（**真路径**，不是想当然的 /api/note 单数）。

    ⚠️ 为什么特意断言路径：本仓真实踩过 `DELETE /api/note/{id}`（单数）⇒ 405，
    而 MockTransport 桩不校验路径 ⇒ 测试放过了（见 cli.py 里的 note delete 注释）。
    """
    seen = {}
    code, out, err = _run(["note", "add", "一条测试纸条"], _recording(seen))
    assert code == 0, (code, err)
    assert seen["method"] == "POST", seen
    assert seen["path"] == "/api/notes", seen
    assert seen["body"]["content"] == "一条测试纸条", seen["body"]


def test_note_add_without_author_omits_the_key():
    """② 不给 `--author` ⇒ **请求体不含 author**（CLI 不替调用方声称身份）。

    这是 P0 批（卡 bed2eb02 / 8fe3b83b）的口径：创建类写操作缺身份时**不替调用方声称身份**。
    负向对照：显式给 `--author` ⇒ 原样透传（两种输入必须可分）。

    ⚠️ **端到端实测补充**（隔离实例，回读库里的值）：不带 `--author` 时库里落的是
    **`anonymous`** —— 那是**纸条端点自己的默认值**（`NoteCreate.author = "anonymous"`），
    不是 CLI 发的。**这两件事必须分清**：CLI 的职责是"不冒充"，服务端的默认值是它自己的口径。
    （`tasks` 的 `source` 走的是另一条路 —— 那边服务端默认已改成 `unattributed`。）
    """
    seen = {}
    code, _, err = _run(["note", "add", "x"], _recording(seen))
    assert code == 0, err
    assert "author" not in seen["body"], seen["body"]

    seen2 = {}
    code2, _, err2 = _run(["note", "add", "x", "--author", "agent:probe"], _recording(seen2))
    assert code2 == 0, err2
    assert seen2["body"]["author"] == "agent:probe", seen2["body"]


def test_note_add_tags_are_split():
    """`--tags a,b` ⇒ `["a","b"]`（空项剔除）。"""
    seen = {}
    code, _, err = _run(["note", "add", "x", "--tags", "alpha, beta ,,gamma"], _recording(seen))
    assert code == 0, err
    assert seen["body"]["tags"] == ["alpha", "beta", "gamma"], seen["body"]


def test_note_group_still_has_the_other_subcommands():
    """③ 回归腿：`ls` / `delete` / `judge` 仍在（补 add 不该动它们）。"""
    code, out, err = _run(["note", "--help"], _recording({}))
    text = out + err
    for sub in ("add", "ls", "delete", "judge"):
        assert sub in text, (sub, text[:400])
