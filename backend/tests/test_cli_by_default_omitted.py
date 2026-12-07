"""卡 0ad57557 · F8：写路径的 --by 缺省不再写死 "human"（身份静默退化的堵口）。

缺陷（审计员 B 实测，Reviewer 复核）：服务端的判据是 **请求体里有没有 by 这个键**
（Pydantic model_fields_set），**不看值**。CLI 原先把 --by 缺省成 "human" 并无条件塞进
body ⇒ key 永远在 ⇒ 那条「写操作未携带操作者身份」的每进程一次 warning 在 done / note /
update / drop / steps 这些路径上**永远不触发**，身份静默=human、没人说话。
（task add 是特例：建卡的身份通道是 source，只有 source=agent:* 才算「身份到达」。）

修法（统一一条路径，不逐个手拼）：
  · 所有 --by 站点 default=None（claim 除外 —— 它是硬要求：本地 exit 2，不走软信号）；
  · body 一律经 app.cli._put_identity()（None ⇒ 不发该键）；
  · task add 走 key="source"；project archive 走 X-Actor 头（不给就不发那个头）。

判据：
  ① CLI 侧：不给 --by ⇒ 请求体里**没有**身份键；显式 --by agent:x / --by human 原样透传；
  ② 端到端（真 CLI → 真 app；**每个场景一个全新子进程**，因为 warning 是 once-per-process）：
     逐命令统计服务端 warning 条数并回读 actor —— 不给 --by ⇒ 恰好 1 条且 actor=**unattributed**
（卡 bed2eb02 / D 之前是 human；D 的判据是"缺身份不许冒充 human"，故期望值随契约变更）；
     给 --by agent:<X> ⇒ 0 条且 actor=agent:<X>。
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(TESTS_DIR))

from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

from app import cli as cli_module  # noqa: E402

TASK_ID = "11111111-2222-3333-4444-555555555555"
AGENT_UA = "python-httpx/0.28.1"
PROBE_ACTOR = "agent:f8probe"


# ---------------------------------------------------------------------------
# ① CLI 侧：发出去的请求体（httpx.MockTransport 假服务端，主进程直测）
# ---------------------------------------------------------------------------

def _recording(seen, status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.setdefault("requests", []).append(request.method + " " + request.url.path)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content) if request.content else None
        return httpx.Response(status, json={"id": TASK_ID, "status": "done", "title": "x",
                                            "priority": 2, "name": "p", "seq": 1})
    return httpx.MockTransport(handler)


def _run_cli(argv, transport):
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            cli_module.main(argv, transport=transport)
        except SystemExit as e:                      # CliError 继承 SystemExit
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


#: (argv 模板, 身份键)：**除建卡外**，不给 --by 时该键必须缺席。
#: 建卡是特例（F8 · F-1）：它的身份键 source **恒发**且缺省 "human" —— 见 test_task_add_*。
_WRITE_COMMANDS = [
    (["task", "done", TASK_ID, "--note", "n"], "by"),
    (["task", "note", TASK_ID, "--note", "n"], "by"),
    (["task", "update", TASK_ID, "--priority", "P1"], "by"),
    (["task", "drop", TASK_ID], "by"),
    (["task", "steps", "add", TASK_ID, "s1"], "by"),
    (["task", "steps", "set", TASK_ID, "done"], "by"),
]


@pytest.mark.parametrize("argv,key", _WRITE_COMMANDS,
                         ids=[" ".join(a[:3]) for a, _ in _WRITE_COMMANDS])
def test_write_command_without_by_omits_identity_key(argv, key):
    seen = {}
    code, _, err = _run_cli(argv, _recording(seen))
    assert code == 0, (err, seen)
    assert key not in seen["body"], f"不给 --by 却仍发了 {key!r}：{seen['body']}"


@pytest.mark.parametrize("argv,key", _WRITE_COMMANDS,
                         ids=[" ".join(a[:3]) for a, _ in _WRITE_COMMANDS])
def test_write_command_explicit_by_is_passthrough(argv, key):
    """显式 --by 原样透传；--by human 与「压根没给」必须可区分（服务端判据靠这个差别）。"""
    for who in (PROBE_ACTOR, "human"):
        seen = {}
        code, _, err = _run_cli(argv + ["--by", who], _recording(seen))
        assert code == 0, (err, seen)
        assert seen["body"][key] == who, seen["body"]


def test_task_add_without_by_omits_source_key():
    """建卡（卡 8fe3b83b / 批B）：不给 --by ⇒ **不发 source 键**（修前恒发 "human"）。

    ⚠️ 本条与下一条**一起**构成契约：
      · 不给 --by ⇒ 请求体里没有 source ⇒ 服务端按"没自报身份"处理
        （记 `unattributed`，或按 `MISSING_ACTOR_POLICY=reject` 直接 422）；
      · 给 --by ⇒ 原样作为 source 发出（`agent:<name>` 是身份；`human` 是明确声称的人）。
    修前那条"恒发 human"的写法等于**替调用方声称了一个身份**，正是 D 要消灭的冒充。
    """
    seen = {}
    code, _, err = _run_cli(["task", "add", "T1"], _recording(seen))
    assert code == 0, err
    assert seen["body"] == {"title": "T1"}, seen["body"]


def test_task_add_with_by_sends_source_verbatim():
    """给 --by ⇒ 原样作为 source 发出（两条都验，因为服务端判据看的是**值**）。"""
    for who in (PROBE_ACTOR, "human"):
        seen = {}
        code, _, err = _run_cli(["task", "add", "T1", "--by", who], _recording(seen))
        assert code == 0, err
        assert seen["body"] == {"title": "T1", "source": who}, seen["body"]


PROJECT_ID = "22222222-3333-4444-5555-666666666666"


def test_project_archive_omits_x_actor_header_when_not_given():
    """项目端点身份走 X-Actor 头：不给 ⇒ 头不该出现（也不能是字符串 'None'）。

    传 uuid 形态的 --project，绕开别名解析（那条路另有用例，见 test_cli_project_alias.py）。
    """
    seen = {}
    code, _, err = _run_cli(["project", "archive", PROJECT_ID, "--by", "agent:p"],
                            _recording(seen))
    assert code == 0, err
    assert seen["headers"].get("x-actor") == "agent:p", seen["headers"]

    seen2 = {}
    code, _, err = _run_cli(["project", "archive", PROJECT_ID], _recording(seen2))
    assert code == 0, err
    assert "x-actor" not in seen2["headers"], seen2["headers"]


def test_update_without_fields_still_fails_locally_with_zero_requests():
    """nothing-to-update 检查没被这次的 by 改动影响：本地 code=2 且不发请求。"""
    def handler(request: httpx.Request) -> httpx.Response:      # pragma: no cover
        raise AssertionError("不该发请求：" + request.method + " " + str(request.url))

    code, _, err = _run_cli(["task", "update", TASK_ID], httpx.MockTransport(handler))
    assert code == 2, err
    assert "nothing to update" in err, err


# ---------------------------------------------------------------------------
# ② 端到端：真 CLI（子进程）→ 真 app（同进程 ASGITransport），每场景一个全新进程
# ---------------------------------------------------------------------------

E2E_BODY = '''
    import app.cli as cli_mod
    import app.api.tasks_ext as te

    NAME = "@@NAME@@"
    WITH_BY = @@WITH_BY@@
    BY = "@@ACTOR@@"

    recs = []
    class H(logging.Handler):
        def emit(self, r):
            recs.append(r)
    for _name in ('tridea.tasks_ext', 'tridea.tasks'):
        _lg = logging.getLogger(_name)
        _lg.addHandler(H())
        _lg.setLevel(logging.WARNING)

    def warns():
        return [x for x in recs if '未携带操作者身份' in x.getMessage()]

    def cli_request(argv, card_id):
        '真 CLI 打到假服务端 —— 抓它**实际发出**的请求（不猜 CLI 内部）。'
        seen = {}
        def handler(request):
            seen['method'] = request.method
            seen['path'] = request.url.path
            seen['body'] = json.loads(request.content) if request.content else None
            return httpx.Response(200, json={'id': card_id, 'status': 'done', 'title': 'x',
                                             'priority': 2, 'name': 'p', 'seq': 1,
                                             'items': [], 'created': 0, 'reused': 0})
        code = cli_mod.main(argv, transport=httpx.MockTransport(handler))
        assert code == 0, code
        return seen

    async def mk(title):
        r = await c.post('/api/tasks', json={'title': title}, headers={'User-Agent': AGENT_UA})
        assert r.status_code == 201, r.text
        return r.json()['id']

    async def actor_of(tid):
        r = await c.get('/api/activity', params={'task_id': tid, 'size': 1})
        return r.json()['items'][0]['actor']

    card = await mk('f8-' + NAME) if NAME != 'add' else '00000000-0000-0000-0000-000000000000'
    argv = {
        'add': ['task', 'add', 'f8-add-' + str(WITH_BY)],
        'done': ['task', 'done', card, '--note', 'n'],
        'note': ['task', 'note', card, '--note', 'n'],
        'update': ['task', 'update', card, '--priority', 'P1'],
        'drop': ['task', 'drop', card],
    }[NAME]
    if WITH_BY:
        argv = argv + ['--by', BY]

    sent = cli_request(argv, card)
    te._identity_missing_warned = False
    recs.clear()
    r = await c.request(sent['method'], sent['path'], json=sent['body'],
                        headers={'User-Agent': AGENT_UA})
    assert r.status_code in (200, 201), r.text
    n_warns = len(warns())
    actor = await actor_of(r.json()['id'] if NAME == 'add' else card)
    if NAME == 'add':
        # 建卡（卡 8fe3b83b / 批B）：缺省 source 不再由 CLI 恒发 "human"。
        #   给 --by ⇒ source=<by>；不给 ⇒ source=unattributed（**不冒充 human**）。
        # 这里**回读**（GET 单卡）而不是信建卡响应本身，证明库里落的就是它。
        expect_source = BY if WITH_BY else 'unattributed'
        assert r.json()['source'] == expect_source, r.json()
        readback = (await c.get('/api/tasks/' + r.json()['id'])).json()
        assert readback['source'] == expect_source, readback
    print('PROBE name=%-6s with_by=%-5s body_keys=%-28s warnings=%d actor=%s'
          % (NAME, WITH_BY, sorted(sent['body']), n_warns, actor))
    assert n_warns == (0 if WITH_BY else 1), [x.getMessage()[:70] for x in warns()]
    # D（卡 bed2eb02）+ 批B（卡 8fe3b83b）：**身份没到达 ⇒ unattributed**，建卡也不例外。
    # ⚠️ 修前建卡是**刻意例外**（source 缺省恒发 "human"）—— 批B 把它收掉了：
    #    非 UI（CLI 就是非 UI）+ 不给身份 ⇒ 记 unattributed（或按策略 422），与 PATCH/done/note 同口径。
    #    UI 建卡不受影响（浏览器 UA / X-Tridea-Client: ui ⇒ "manual"，actor 仍是 human）。
    expected = BY if WITH_BY else 'unattributed'
    assert actor == expected, (actor, expected)
    print(SENTINEL)
'''


def _run_e2e_scenario(name: str, with_by: bool) -> subprocess.CompletedProcess:
    body = (E2E_BODY.replace("@@NAME@@", name)
            .replace("@@WITH_BY@@", "True" if with_by else "False")
            .replace("@@ACTOR@@", PROBE_ACTOR))
    # 用字符串拼接（不用 % 格式化）：body 里有 %-6s 之类的字面量，会被 % 格式化吃掉。
    script = (
        "import asyncio, json, logging, os, sys\n"
        "sys.path.insert(0, " + repr(str(BACKEND_ROOT)) + ")\n"
        "sys.path.insert(0, " + repr(str(TESTS_DIR)) + ")\n"
        "from _subproc_harness import SENTINEL\n"
        "AGENT_UA = " + repr(AGENT_UA) + "\n"
        "import app.models\n"
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(body, strict=True), "        ")
        + "\nasyncio.run(main())\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / ("f8-" + name + ".db"))
        env["PYTHONPATH"] = os.pathsep.join([str(BACKEND_ROOT), str(TESTS_DIR)])
        env.pop("TRIDEA_TOKEN", None)
        return subprocess.run([sys.executable, "-c", finalize(script)], cwd=BACKEND_ROOT,
                              env=env, text=True, capture_output=True, check=False)


def _probe_line(proc, ctx: str) -> str:
    """取出并**打印**子进程的实测结论行（-s 下成为可粘贴进报告的证据）。"""
    assert_ok(proc, ctx=ctx)
    lines = [l for l in (proc.stdout or "").splitlines() if l.startswith("PROBE ")]
    assert len(lines) == 1, (ctx, proc.stdout)
    print("[f8]" + lines[0])
    return lines[0]


@pytest.mark.parametrize("name", ["add", "done", "note", "update", "drop"])
def test_f8_probe_without_by_yields_exactly_one_warning(name):
    """不给 --by ⇒ 服务端恰好 1 条 warning，且 actor 落 **unattributed**（D 取代 'human' 回落）。"""
    line = _probe_line(_run_e2e_scenario(name, with_by=False), "f8 probe " + name + " no-by")
    assert "warnings=1" in line, line
    # D（卡 bed2eb02）：by 通道缺身份 ⇒ actor=unattributed；建卡（add）例外——它的身份通道是
    # source（缺省 "human" 保 provenance），本卡只收紧 by 通道（范围边界，见 constants 的 scope）。
    # D（卡 bed2eb02）+ 批B（卡 8fe3b83b）：**身份没到达 ⇒ actor=unattributed**，建卡也不例外
    #（修前 add 是刻意例外：source 缺省恒发 "human"；批B 收掉了它）。
    assert "actor=unattributed" in line, line


@pytest.mark.parametrize("name", ["add", "done", "note", "update", "drop"])
def test_f8_probe_with_by_yields_no_warning_and_right_actor(name):
    """给 --by agent:x ⇒ 0 条 warning 且 actor 正确（显式身份照旧生效）。"""
    line = _probe_line(_run_e2e_scenario(name, with_by=True), "f8 probe " + name + " with-by")
    assert "warnings=0" in line, line
    assert "actor=" + PROBE_ACTOR in line, line
