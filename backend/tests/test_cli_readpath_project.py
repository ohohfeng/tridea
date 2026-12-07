"""卡 7dd1ccb3 / 批A（0d198130）：CLI **读路径**的 `-p` 必须解析项目引用，解析不到必须非 0 退出。

## 修前实测（生产，2026-10-01）

    tridea lineage rejected -p tridea     → rejected=0  扫描 0/0   **exit 0**
    tridea lineage rejected -p d6e990ec   → rejected=0  扫描 0/0   **exit 0**
    而该项目（tridea）真值是 3 个否决（同一数据用完整 uuid 才拿得到）

    ⚠️ **事实更正**（批A 复核 2026-10-01）：`d6e990ec` **就是 `tridea` 的项目 id 前缀**，
    两者是同一条记录 —— 原文写"这两个项目、真值 3 / 8"**不成立**（那个 8 属于 `dc93dc06`
    = 另一个项目，与 tridea 无关）。

这是最坏的一类缺陷：命令不报错、退出码 0、输出"0 个" —— 执行者会**确信**
「该项目没有历史否决」，于是跳过「为什么这次不一样」的说明直接提方案。
而 `docs/plans/v4.0:890` 的纪律原文写的就是 `-p <项目>`，从没说过必须是完整 UUID。

## 本文件四条腿

  ① slug / name / id 前缀 / 完整 uuid 四种写法 ⇒ 都解析成同一个 uuid；
  ② 不存在的项目 ⇒ **CliError(exit 2)**，且报错文本里说清"接受哪些写法"；
  ③ **零请求泄漏**：解析失败时**不发** `/api/lineage` 请求（断言假 client 的调用记录）；
  ④ 负向对照：把 `_resolve_project_ref` 换成恒等函数 ⇒ 断言必须失败（证明这条腿有判别力）。

假 client 注入，不碰网络、不碰库。
"""
from __future__ import annotations

import argparse
import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_mod  # noqa: E402

ALPHA = "d6e990ec-0e31-4bb8-ac82-8720e2c1edec"
BETA = "11112222-3333-4444-5555-666677778888"
PROJECTS = [
    {"id": ALPHA, "name": "tridea", "slug": "tridea"},
    {"id": BETA, "name": "Other", "slug": "other-project"},
]


class _FakeClient:
    """按路径分派的假 client：`/api/projects` 回项目清单，`/api/lineage` 回节点。"""

    def __init__(self, nodes=None, total=None):
        self.nodes = nodes or []
        self.total = len(self.nodes) if total is None else total
        self.calls = []

    def request(self, method, path, params=None, **kwargs):
        params = dict(params or {})
        self.calls.append((method, path, params))
        if path == "/api/projects":
            q = params.get("q")
            items = [x for x in PROJECTS if q in (None, "", x["name"], x["slug"])] if q else PROJECTS
            payload = {"items": items, "total": len(items)}
        elif path == "/api/lineage":
            payload = {"items": self.nodes, "total": self.total}
        else:
            payload = {"items": [], "total": 0}
        return httpx.Response(200, json=payload, request=httpx.Request(method, "http://test" + path))

    def lineage_calls(self):
        return [c for c in self.calls if c[1] == "/api/lineage"]


def _node(nid, note, status="rejected"):
    return {
        "id": nid, "node_type": "reject", "source_ref": None, "note": note,
        "actor": "agent:test", "status": status, "created_at": "2026-09-29T00:00:00",
    }


def _run_rejected(ref, nodes=None, total=None):
    fake = _FakeClient(nodes or [_node("n1", "R1")], total)
    args = argparse.Namespace(sub="rejected", project=ref, ref=None, limit=200, json=True)
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli_mod.cmd_lineage(args, fake)
    return json.loads(buf.getvalue()), fake


@pytest.mark.parametrize("ref", ["tridea", ALPHA, ALPHA[:8]])
def test_rejected_resolves_every_reference_form(ref):
    """★ 主判据：slug / 完整 uuid / id 前缀三种写法都解析成同一 uuid 并真的带进请求。

    ⚠️ 大写 uuid **不在**此列：`_resolve_project_ref` 对完整 uuid 形态是**原样返回**
    （不打额外查询，注释里写明是刻意优化），所以 `ALPHA.upper()` 会原样透传。
    服务端 uuid 比较是否大小写不敏感**不由本文件断言**（那是另一个事实），
    这里只钉住 CLI 侧的契约：**slug 与 id 前缀必须被解析**（修前它们静默归零）。
    """
    payload, fake = _run_rejected(ref)
    assert payload["project_id"] == ALPHA, payload
    assert payload["rejected_count"] == 1, payload
    assert fake.lineage_calls(), "根本没发 lineage 请求"
    assert fake.lineage_calls()[0][2]["project_id"] == ALPHA, fake.lineage_calls()


def test_rejected_unknown_project_fails_loud_and_sends_no_lineage_request():
    """★ 解析不到 ⇒ exit 2；且**一个 lineage 请求都没发**（"不发请求"类结论要给请求行差）。"""
    fake = _FakeClient()
    args = argparse.Namespace(sub="rejected", project="no-such-xyz", ref=None, limit=200, json=True)
    with pytest.raises(cli_mod.CliError) as ei:
        with redirect_stdout(io.StringIO()):
            cli_mod.cmd_lineage(args, fake)
    # CliError 是 SystemExit 的子类：code 是退出码，人读消息走 stderr（captured）。
    assert ei.value.code == 2, ei.value
    assert fake.lineage_calls() == [], fake.calls


def test_rejected_human_output_shows_scan_scope():
    """人读输出必须写明"扫的是哪个项目"——「0 个否决」与「扫了 0 个节点」必须可分。"""
    fake = _FakeClient([_node("n1", "R1")])
    args = argparse.Namespace(sub="rejected", project="tridea", ref=None, limit=200, json=False)
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli_mod.cmd_lineage(args, fake)
    head = buf.getvalue().splitlines()[0]
    assert head.startswith("rejected=1"), head
    assert "项目 d6e990ec" in head, head


def test_show_also_resolves_project_reference():
    """`lineage show -p` 是同族读路径（同一缺陷类同一药方）。"""
    fake = _FakeClient([_node("n1", "R1")])
    args = argparse.Namespace(sub="show", project="tridea", ref=None, limit=100, json=True)
    buf = io.StringIO()
    with redirect_stdout(buf):
        cli_mod.cmd_lineage(args, fake)
    assert fake.lineage_calls()[0][2]["project_id"] == ALPHA, fake.lineage_calls()


def test_mutation_identity_resolver_breaks_the_assertion(monkeypatch):
    """★ 负向对照：把解析器换成恒等函数 ⇒ 上面的核心断言必须失败。

    这条防的是"永不失败的自检"：若 `_resolve_project_ref` 被短路成透传，
    slug 会原样进请求 ⇒ 服务端按 uuid 精确匹配 ⇒ 又是静默归零。
    变异只改**内存里的模块属性**，不写回源文件。
    """
    monkeypatch.setattr(cli_mod, "_resolve_project_ref", lambda client, ref: ref)
    payload, fake = _run_rejected("tridea")
    assert payload["project_id"] == "tridea", payload
    assert fake.lineage_calls()[0][2]["project_id"] == "tridea"
    assert payload["project_id"] != ALPHA, "变异未生效 ⇒ 本对照失去判别力"
