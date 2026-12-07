"""T-54 CLI：`tridea policy`（机读操作契约）+ `task done` 的结算复核三旗标。

背景：结算复核（谁复核、用什么方法、证据是什么）此前只有一句自由文本 ——
「是否已经完成 / 谁复核过 / 用什么方法」无法一眼回答。本卡给 CLI 接上两件事：
1. `tridea policy [--json]`：把后端 `GET /api/agent/policy` 的七段打印成人读段落
   （合法 actor / 状态与合法转移 / 需授权动作 / 结算纪律 / 计数口径 / 错误码与处置 / 入口指针）；
2. `task done --checked-by/--check-method/--check-evidence`：结算时带复核信息。

测试策略（与 test_t52_cli_note.py / test_p2_activity_cli.py 同源）：
- httpx.MockTransport 假服务端，主进程直测 CLI（无状态薄客户端，不碰 engine、不碰真库）；
- 断言「发出去的请求」而非「函数被调用」：URL、请求体、退出码、stdout 形态 ——
  agent 契约就是这些字节；
- 「本地预检失败必须零请求」用记录+抛错的 handler 双重验证（既证明没发，也证明
  即便服务端配合也走不到那里）；
- 退出码语义沿用既有 _raise_for_status：2=用法错/422，3=401，4=409，1=其他。

**本文件不能证明的**：endpoint 真实形状（后端 policy 段由另一条 lane 同时实现，
契约冻结但尚未落地）—— 这里用的是**按契约手写的**假响应。故 human 打印器对
actors/states 的形状按语义宽容渲染，并用 `test_policy_human_tolerates_other_shapes`
覆盖另一种可能形状；真正的形状一致性只能等后端就绪后跑一次真机 `tridea policy`。
"""

import contextlib
import io
import json
import sys
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(BACKEND_ROOT))

from app import cli as cli_module  # noqa: E402

TASK_ID = "11111111-2222-3333-4444-555555555555"

# GET /api/agent/policy 的契约形态（§2 冻结）：七段键名 + 条目形状
# 契约形状的唯一真相 = 后端 build_policy()（此前手写的假形状 actors 是 list、与真实端点不一致，
# 会让渲染器测试在「不存在的输入」上变绿；合成形状的宽容性由下面的 tolerates_other_shapes 用例覆盖）
from app.policy import build_policy  # noqa: E402

POLICY = build_policy()

POLICY_KEYS = {
    "version", "actors", "states", "authorized_actions",
    "settlement", "counters", "error_codes", "entrypoints",
}

#: v7 新增：会长制 / 设计原则的机读化。
#: 「人人可当会长」这类规则此前只写在人读文档里 ⇒ 刚接入的 agent 读 policy 看不到。
POLICY_KEYS_V7 = {"chair", "principles"}


def _mock_backend(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _run_cli(argv, transport):
    """与 test_t52_cli_note 同款：CliError 继承 SystemExit，捕获后取其 code。"""
    buf_out, buf_err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        try:
            cli_module.main(argv, transport=transport)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, buf_out.getvalue(), buf_err.getvalue()


def _recording(seen: dict, *, policy: dict | None = None, done: dict | None = None):
    """记录请求序列/请求体，按路径返回假响应。"""
    def handler(request: httpx.Request) -> httpx.Response:
        seen.setdefault("requests", []).append(f"{request.method} {request.url.path}")
        if request.content:
            seen["body"] = json.loads(request.content)
        if request.url.path == "/api/agent/policy" and request.method == "GET":
            return httpx.Response(200, json=policy if policy is not None else POLICY)
        if request.method == "POST" and request.url.path.endswith("/done"):
            return httpx.Response(200, json=done if done is not None else {
                "id": TASK_ID, "status": "done", "title": "x", "priority": 2,
            })
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    return httpx.MockTransport(handler)


def _no_request_handler_factory(seen: dict):
    """本地预检失败的用例：任何请求都算 bug（记录 + 抛错，双重断言）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        seen.setdefault("requests", []).append(f"{request.method} {request.url.path}")
        raise AssertionError(f"no request should be sent, got {request.method} {request.url}")
    return httpx.MockTransport(handler)


def _status_transport(status: int, detail: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"detail": detail})
    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# policy：人读分段输出（规格 §4①②）
# ---------------------------------------------------------------------------

def test_policy_human_sections(monkeypatch):
    """默认模式 = 人性化分段；「需授权」「结算」字样必须在（规格 §4①）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, out, err = _run_cli(["policy"], _recording(seen))
    assert code == 0, err
    assert seen["requests"] == ["GET /api/agent/policy"]      # 只读一次，无额外往返
    for title in ("合法 actor", "状态与合法转移", "需授权动作", "结算纪律",
                  "计数口径", "错误码与处置", "入口指针"):
        assert f"【{title}】" in out, f"缺段落：{title}\n{out}"
    assert "需授权" in out and "结算" in out
    # 段落内容确实被渲染（不是只有标题的空壳）—— 样本**从真实契约里取**，
    # 不写死字符串：此前对着手写假 payload 断言 "task.done.force"/"强制完成"，
    # 而真实契约里根本没有 force 概念（done 只有 note/by/expect_status + 复核三字段）⇒ 对着空气变绿。
    assert POLICY["authorized_actions"][0]["label"] in out, out[:400]
    assert str(POLICY["settlement"]["who"])[:10] in out
    assert any(k in out for k in POLICY["counters"]), sorted(POLICY["counters"])
    assert "409" in out and "422" in out
    assert "GET /api/agent/policy" in out
    assert out.startswith("tridea 操作契约 v")


def test_policy_json_seven_keys(monkeypatch):
    """`--json` 原样透传，可 json.loads 且含七段键（规格 §4②）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, out, err = _run_cli(["policy", "--json"], _recording(seen))
    assert code == 0, err
    data = json.loads(out)
    assert POLICY_KEYS <= set(data)
    assert data == POLICY                        # 原样，不增不减不改写
    # 不是人读模式：不应出现分段标题
    assert "【" not in out


def test_policy_human_tolerates_other_shapes(monkeypatch):
    """actors / states 的形状契约未冻结 → 人读打印器对 dict 形态也不崩、不丢内容。

    （契约只约束「合法 actor」「状态与合法转移」的语义：后端若用
    `{state: [允许转移]}` 表达 states，这里必须照样打得出来，而不是渲染成空白。）
    """
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    alt = dict(POLICY)
    alt["actors"] = {"allowed": ["human", "agent:<name>"], "denied": ["robot"]}
    alt["states"] = {"inbox": ["planned", "dropped"], "doing": ["done"]}
    code, out, err = _run_cli(["policy"], _recording(seen, policy=alt))
    assert code == 0, err
    assert "agent:<name>" in out
    assert "inbox: planned、dropped" in out
    assert "doing: done" in out


def test_policy_missing_section_is_loud(monkeypatch):
    """端点少给一段 → 明说「未提供」，不假装「没这条规矩」。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    partial = {k: v for k, v in POLICY.items() if k != "settlement"}
    code, out, err = _run_cli(["policy"], _recording(seen, policy=partial))
    assert code == 0, err
    assert "【结算纪律】\n  （端点未提供该段）" in out


def test_policy_server_error_exit_codes(monkeypatch):
    """只读入口同样 fail-loud：不拿一份本地常量糊弄 agent。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, out, err = _run_cli(["policy"], _status_transport(404, "no such route"))
    assert code == 1
    assert "HTTP 404" in err and "no such route" in err

    code, _, err = _run_cli(["policy", "--json"], _status_transport(401, "Missing or invalid X-Tridea-Token"))
    assert code == 3
    assert "unauthorized" in err


# ---------------------------------------------------------------------------
# task done：三个新旗标（规格 §3.2 / §4③④⑤）
# ---------------------------------------------------------------------------

def test_task_done_full_check_body(monkeypatch):
    """三个旗标齐 → 请求体含三个键，值原样透传（规格 §4③）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, out, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "已完成并自测", "--by", "agent:builder",
         "--check-method", "test",
         "--check-evidence", "note:11111111-0000-0000-0000-000000000001",
         "--check-evidence", "commit:abc1234"],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["requests"] == [f"POST /api/tasks/{TASK_ID}/done"]
    assert seen["body"] == {
        "note": "已完成并自测",
        "by": "agent:builder",
        "check_method": "test",
        "check_evidence": ["note:11111111-0000-0000-0000-000000000001", "commit:abc1234"],
    }
    assert out.strip() == "done [11111111] done x"


def test_task_done_checked_by_only_sent_as_given(monkeypatch):
    """复核信息不全（只给 checked_by）在 **CLI 侧不拦** —— 缺字段是软默认（服务端裁决）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "n", "--by", "human", "--checked-by", "human"],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["body"] == {"note": "n", "by": "human", "checked_by": "human"}
    assert "check_method" not in seen["body"]


def test_task_done_without_flags_body_has_no_extra_flags(monkeypatch):
    """回归：不带旗标时请求体不凭空塞 null / 不塞多余键。

    ⚠️ F8 后的**契约变更（有意为之）**：不带 --by 时请求体里**没有** by 键 ——
    旧行为是 CLI 把缺省值 "human" 塞进 body，于是服务端那条「写操作未携带操作者身份」
    的信号（每进程一次 warning）永远看不到 done 这条路径。actor 落库仍是 human
    （服务端既有回落），行为差别只在**信号可见性**。见 tests/test_cli_by_default_omitted.py。
    """
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "n"],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["body"] == {"note": "n"}, seen["body"]


def test_task_done_expect_status_still_works(monkeypatch):
    """回归：CAS 旗标与三新旗标共存。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "n", "--expect-status", "doing", "--check-method", "probe"],
        _recording(seen),
    )
    assert code == 0, err
    # F8：不带 --by ⇒ 不发 by 键（见上一条用例的说明）
    assert seen["body"] == {"note": "n", "expect_status": "doing", "check_method": "probe"}


@pytest.mark.parametrize("method", ["unit", "TEST", "", "e2e", "Test", "probe,pixel"])
def test_task_done_invalid_check_method_no_request(method, monkeypatch):
    """非法 --check-method → code=2 且**零请求**（规格 §4④）。

    `"  probe  "` 这类带空白的值不进这个列表：CLI 先 strip，strip 后合法即放行
    （真实终端里粘贴/引号引入的空白不该算用法错），见下一条用例。
    """
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "n", "--check-method", method],
        _no_request_handler_factory(seen),
    )
    assert code == 2
    assert seen.get("requests", []) == []
    assert "--check-method" in err


def test_task_done_check_method_whitespace_is_stripped(monkeypatch):
    """尾随空格不算用法错：strip 后合法即放行，落库值不带空格。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "n", "--check-method", "  probe  "],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["body"]["check_method"] == "probe"


@pytest.mark.parametrize("actor", ["robot", "agent:", "agent", "", "Human", "env:vm2"])
def test_task_done_invalid_checked_by_no_request(actor, monkeypatch):
    """非法 --checked-by → code=2 且零请求（与 actor 白名单同一判据）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "n", "--checked-by", actor],
        _no_request_handler_factory(seen),
    )
    assert code == 2
    assert seen.get("requests", []) == []
    assert "--checked-by" in err


@pytest.mark.parametrize("ref", ["commit", "badprefix:x", "", "doc", "note", "Commit:abc", " evidence:x"])
def test_task_done_invalid_evidence_prefix_no_request(ref, monkeypatch):
    """非法 --check-evidence 前缀 → code=2 且零请求（规格 §4⑤）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "n", "--check-evidence", ref],
        _no_request_handler_factory(seen),
    )
    assert code == 2
    assert seen.get("requests", []) == []
    assert "--check-evidence" in err


@pytest.mark.parametrize("ref", ["note:n1", "doc:docs/agent/SKILL.md", "commit:abc1234", "file:backend/app/cli.py"])
def test_task_done_valid_evidence_prefixes(ref, monkeypatch):
    """四个合法前缀逐个放行（别的形状不动引用原文）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "n", "--check-evidence", ref],
        _recording(seen),
    )
    assert code == 0, err
    assert seen["body"]["check_evidence"] == [ref]


def test_task_done_note_still_required_first(monkeypatch):
    """回归：账本纪律在前 —— --note 缺失先报（code=2，零请求）。"""
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    seen: dict = {}
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--check-method", "test"],
        _no_request_handler_factory(seen),
    )
    assert code == 2
    assert seen.get("requests", []) == []
    assert "--note" in err


# ---------------------------------------------------------------------------
# task done：服务端错误 → 退出码沿用 _raise_for_status（规格 §4⑥）
# ---------------------------------------------------------------------------

def test_task_done_422_exit2(monkeypatch):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "n", "--check-method", "test"],
        _status_transport(422, "checked_by is required when settlement gate is on"),
    )
    assert code == 2
    assert "invalid arguments (422)" in err
    assert "settlement gate" in err


def test_task_done_409_exit4(monkeypatch):
    monkeypatch.delenv("TRIDEA_TOKEN", raising=False)
    code, _, err = _run_cli(
        ["task", "done", TASK_ID, "--note", "n", "--expect-status", "doing"],
        _status_transport(409, "status conflict: card is done"),
    )
    assert code == 4
    assert "conflict (409)" in err
    assert "status conflict" in err


# ---------------------------------------------------------------------------
# 帮助与目录登记（规格 §3.3）
# ---------------------------------------------------------------------------

def test_policy_registered_in_help():
    """新顶层命令必须在 --help 里出现（否则 agent 找不到入口）。"""
    parser = cli_module.build_parser()
    actions = [a for a in parser._actions if getattr(a, "choices", None)]
    groups = set()
    for a in actions:
        groups.update(a.choices.keys())
    assert "policy" in groups
    code, out, err = _run_cli(["policy", "--help"], _no_request_handler_factory({}))
    assert code == 0, err
    assert "--json" in out


def test_policy_has_chair_and_principles_machine_readable(monkeypatch):
    """v7：会长制与设计原则必须出现在 **机读面**，且关键口径可断言。

    为什么单独钉住：这两条是「**谁都能当会长**」和「软件优先」——
    它们此前**只在人读的 MANAGEMENT.md 里**，一个新接进来的 agent 读 `policy`
    时完全不知道自己是会长候选。规则只让人读得到 = 一半的 agent 读不到。
    """
    monkeypatch.delenv('TRIDEA_TOKEN', raising=False)
    seen: dict = {}
    code, out, err = _run_cli(['policy', '--json'], _recording(seen))
    assert code == 0, err
    data = json.loads(out)
    assert POLICY_KEYS_V7 <= set(data), sorted(data)

    chair = data['chair']
    assert chair['anyone_eligible'] is True, chair
    assert chair['concurrent_limit'] == 1, chair
    assert [d['id'] for d in chair['duties']] == ['audit', 'decide', 'schedule', 'close'], chair['duties']
    assert len(chair['red_lines']) == 2, chair['red_lines']
    # 红线必须点明「授权动作」「独立复核不得自证」两件事，不能只写句空话
    joined = ' '.join(chair['red_lines'])
    assert '授权动作' in joined and '独立复核' in joined, joined

    pr = data['principles']
    assert set(pr) == {'software_first', 'container_lifecycle'}, sorted(pr)
    assert pr['container_lifecycle']['periodic_jobs_in'], pr['container_lifecycle']
    assert 'cron' in ' '.join(pr['container_lifecycle']['forbidden']), pr['container_lifecycle']


def test_policy_version_bumped_to_current(monkeypatch):
    """版本号必须跟上（唯一真源 = constants.POLICY_VERSION）—— 否则接入方按旧版号读、
    拿不到新段还以为契约没变。

    v8（2026-10-01，P0 卡 4eed2265 / F-02）：tasks 的**合法迁移表**升为常量单一来源
    + 新增「离开终态必须带理由并留痕」⇒ 版本必须升，否则接入方不会重读。
    ⚠️ 断言写**字面量**（不引常量）：引常量就退化成"自己等于自己"，版本忘了升也照样绿。
    """
    monkeypatch.delenv('TRIDEA_TOKEN', raising=False)
    seen: dict = {}
    code, out, err = _run_cli(['policy', '--json'], _recording(seen))
    assert code == 0, err
    # v9（2026-10-01，卡 bed2eb02 / D）：actor 语义变更（缺身份记 unattributed，不再冒充 human）
    # —— 属「上面动了」，接入方必须重读 actors 段。
    # v10（2026-10-01，卡 f7fd8008 复核）：归档项目不接受新卡（409）—— 属"上面动了"。
    assert json.loads(out)['version'] == '23', out[:200]   # v22 = 卡 71559806（done 完工待复核与带凭据结算分流）
