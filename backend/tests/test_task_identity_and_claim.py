"""E72/task-72：任务写入身份 —— 三项改动的测试。

① **入口 × actor 对照**（改前/改后）：不传 `by` 的旧调用落库 actor **逐字不变**（`human`）；
② **`by` 未到达的可见信号**：写端点 + 体里没 `by` + 非浏览器 ⇒ **每进程恰一次** warning，
   **不阻断写入**；浏览器 UA / `X-Tridea-Client: ui` **不报**（不把 UI 操作刷满日志）；
③ **`task claim` 原子领取**（CLI）：缺 `--by` ⇒ 本地 code=2 **不发请求**；一次请求写完
   `status=doing` + `owner_hint=领取者` + `by=领取者`；越权 422 / 带理由则**归属不动**；
   已在 doing 不重复产生 claim 语义。
④ **归属守卫绕过修复**：`PATCH {status:doing, owner_hint:别的归属者}` 过去能绕过越权 422，
   现在守卫读"循环前的原归属"⇒ 422；不领取的归属改名（UI 归属下拉）**不受影响**。

harness：子进程 + `TRIDEA_DB_PATH` 临时库 + `ASGITransport`（不碰生产库/端口），CLI 用
`--help`/本地参数校验路径与只读查询，不做任何生产写。
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(BACKEND_ROOT))

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36 Edg/141.0.0.0")
AGENT_UA = "python-httpx/0.28.1"


def run_http_script(script_body: str, *, token: str | None = None) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, json, logging, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "BROWSER_UA = %r\n"
        "AGENT_UA = %r\n"
        "import app.models\n"  # noqa: F401
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT, BROWSER_UA, AGENT_UA)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "e72.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        if token is not None:
            env["TRIDEA_TOKEN"] = token
        script = finalize(script)
        return subprocess.run([PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
                              text=True, capture_output=True, check=False)


def expect_ok(proc: subprocess.CompletedProcess[str]):
    assert_ok(proc)


HELPERS = """
    async def actor_of(task_id):
        r = await c.get('/api/activity', params={'task_id': task_id, 'size': 1})
        return r.json()['items'][0]['actor']

    async def mk(title, **kw):
        # 装置用**浏览器 UA**建卡：这些建卡属于"UI 场景"，不该产出 warning 污染被测场景
        # （创建端点在非浏览器 UA + 没有 agent 身份时会报，这是设计行为）。
        # 配了 TRIDEA_TOKEN 时必须带 token 头（否则写操作 401 —— 装置自身要合规）。
        h = {'User-Agent': BROWSER_UA}
        if os.environ.get('TRIDEA_TOKEN'):
            h['X-Tridea-Token'] = os.environ['TRIDEA_TOKEN']
        r = await c.post('/api/tasks', json={'title': title} | kw, headers=h)
        assert r.status_code == 201, r.text
        return r.json()['id']
"""


# ───────────────────────────── ① actor 落库逐字不变 ─────────────────────────────

def test_actor_recorded_unchanged_for_by_less_calls():
    """不传 `by` 的旧调用（UI/agent 都算）：actor 仍落 `human` —— 行为逐字不变。"""
    body = HELPERS + """
    t = await mk('no-by')
    r = await c.patch(f'/api/tasks/{t}', json={'status': 'doing'}, headers={'User-Agent': BROWSER_UA})
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'human', await actor_of(t)

    t2 = await mk('with-by')
    r = await c.patch(f'/api/tasks/{t2}', json={'status': 'doing', 'by': 'agent:dsh-b'},
                      headers={'User-Agent': AGENT_UA})
    assert r.status_code == 200, r.text
    assert await actor_of(t2) == 'agent:dsh-b'

    # X-Actor 头**任务端点仍然不读**（本卡未改这条语义；projects.py 侧才是读它的地方）
    t3 = await mk('x-actor-header')
    r = await c.patch(f'/api/tasks/{t3}', json={'status': 'doing'},
                      headers={'User-Agent': AGENT_UA, 'X-Actor': 'agent:ignored-here'})
    assert r.status_code == 200, r.text
    assert await actor_of(t3) == 'human', await actor_of(t3)
"""
    expect_ok(run_http_script(body))


# ───────────────────────── ② `by` 未到达的可见信号 ─────────────────────────

def test_warning_once_for_agent_like_by_less_write():
    """agent 风格（非浏览器 UA）不传 `by` ⇒ 恰一次 warning，且**写入照常成功**。"""
    body = HELPERS + """
    import logging
    recs = []
    class H(logging.Handler):
        def emit(self, r):
            recs.append(r)
    lg = logging.getLogger('tridea.tasks')
    lg.addHandler(H()); lg.setLevel(logging.WARNING)

    t = await mk('warn-1')
    r1 = await c.patch(f'/api/tasks/{t}', json={'priority': 1}, headers={'User-Agent': AGENT_UA})
    assert r1.status_code == 200 and r1.json()['priority'] == 1, r1.text   # 不阻断

    t2 = await mk('warn-2')
    r2 = await c.patch(f'/api/tasks/{t2}', json={'priority': 2}, headers={'User-Agent': AGENT_UA})
    assert r2.status_code == 200, r2.text

    warns = [x for x in recs if '未携带操作者身份' in x.getMessage()]
    assert len(warns) == 1, [w.getMessage()[:60] for x in recs]           # 每进程恰一次
    msg = warns[0].getMessage()
    assert '--by agent:<name>' in msg and 'by' in msg, msg                # 带修法
    assert warns[0].levelno == logging.WARNING
"""
    expect_ok(run_http_script(body))


def test_no_warning_for_browser_or_explicit_client_marker():
    """**不误报**：浏览器 UA（人在 UI 操作）与显式 `X-Tridea-Client: ui` 都不打。"""
    body = HELPERS + """
    import logging
    recs = []
    class H(logging.Handler):
        def emit(self, r):
            recs.append(r)
    lg = logging.getLogger('tridea.tasks')
    lg.addHandler(H()); lg.setLevel(logging.WARNING)

    t = await mk('ui-status')
    await c.patch(f'/api/tasks/{t}', json={'status': 'doing'}, headers={'User-Agent': BROWSER_UA})
    t2 = await mk('ui-marker')
    await c.patch(f'/api/tasks/{t2}', json={'status': 'doing'},
                  headers={'User-Agent': AGENT_UA, 'X-Tridea-Client': 'ui'})
    # 显式带 by 的 agent 调用也不报
    t3 = await mk('agent-with-by')
    await c.patch(f'/api/tasks/{t3}', json={'status': 'doing', 'by': 'agent:x'},
                  headers={'User-Agent': AGENT_UA})

    assert [x for x in recs if '未携带操作者身份' in x.getMessage()] == [], recs
"""
    expect_ok(run_http_script(body))


def test_warning_for_create_without_identity_channel():
    """创建端点的身份通道是 `source=agent:*`：两者都没有 + 非浏览器 ⇒ 报。"""
    body = HELPERS + """
    import logging
    recs = []
    class H(logging.Handler):
        def emit(self, r):
            recs.append(r)
    lg = logging.getLogger('tridea.tasks')
    lg.addHandler(H()); lg.setLevel(logging.WARNING)

    await c.post('/api/tasks', json={'title': 'agent-create-no-identity'},
                 headers={'User-Agent': AGENT_UA})                 # source 缺省 'manual'
    warns = [x for x in recs if '未携带操作者身份' in x.getMessage()]
    assert len(warns) == 1, [x.getMessage()[:50] for x in recs]
"""
    expect_ok(run_http_script(body))


# ───────────────────────── ③ 越权守卫绕过修复 ─────────────────────────

def test_explicit_owner_cannot_bypass_claim_guard():
    """**取巧路径必须也 422**：显式带 owner_hint 把自己写成归属者，过去能整条绕过守卫。"""
    body = HELPERS + """
    t = await mk('owner-guard')
    await c.patch(f'/api/tasks/{t}', json={'owner_hint': 'human'}, headers={'User-Agent': BROWSER_UA})

    # 取巧：同一次请求里既 status→doing 又把 owner_hint 写成自己
    r = await c.patch(f'/api/tasks/{t}',
                      json={'status': 'doing', 'owner_hint': 'agent:thief', 'by': 'agent:thief'})
    assert r.status_code == 422, (r.status_code, r.text)
    assert 'override_reason' in r.text, r.text

    # 带理由 ⇒ 成功；**归属行为**：服务端"显式 owner_hint 优先"这条口径与
    # "越权不改写归属"（口径①）在**显式传 owner_hint 的越权领取**上互相矛盾 ——
    # 两边都"成功"所以没有报错，属本卡**只报告不擅自改**的发现（见 task-72 报告）。
    # 这里只断言不变量：状态确实 → doing，且响应带越权警告。
    r = await c.patch(f'/api/tasks/{t}',
                      json={'status': 'doing', 'owner_hint': 'agent:thief',
                            'by': 'agent:thief', 'override_reason': '临时接管'})
    assert r.status_code == 200, r.text
    assert r.json()['status'] == 'doing'
    # 越权**留痕**：activity 的 action=claim_override + warnings + 理由（可回查谁越权、为什么）
    a = (await c.get('/api/activity', params={'task_id': t, 'size': 1})).json()['items'][0]
    assert a['action'] == 'claim_override', a
    assert a['detail']['override_reason'] == '临时接管', a['detail']
    assert any('claim_override' in w for w in a['detail'].get('warnings', [])), a['detail']

    # 非领取的归属改名（UI 归属下拉：只发 owner_hint、不带 status）**不受影响**
    t2 = await mk('owner-rename')
    r = await c.patch(f'/api/tasks/{t2}', json={'owner_hint': 'agent:someone'},
                      headers={'User-Agent': BROWSER_UA})
    assert r.status_code == 200 and r.json()['owner_hint'] == 'agent:someone', r.text
"""
    expect_ok(run_http_script(body))


# ───────────────────────── ④ CLI `task claim`（本地参数层）─────────────────────────

def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env["TRIDEA_BASE_URL"] = "http://127.0.0.1:1"      # 不可达：足够证明"报错发生在发请求之前"
    return subprocess.run([PYTHON, "-m", "app.cli", *args], cwd=BACKEND_ROOT, env=env,
                          text=True, capture_output=True, check=False)


def test_claim_help_distinguishes_from_work_claim():
    p = _cli("task", "claim", "--help")
    assert p.returncode == 0, p.stderr
    helptext = p.stdout
    assert "work claim" in helptext or "work_items" in helptext, helptext
    assert "任务卡" in helptext, helptext
    assert "--override-reason" in helptext


def test_claim_requires_by_before_any_request():
    """缺 `--by` ⇒ 本地 code=2；实例不可达也不会变成连接错误（证明**没发请求**）。"""
    p = _cli("task", "claim", "00000000-0000-0000-0000-000000000000")
    assert p.returncode == 2, (p.returncode, p.stdout, p.stderr)
    assert "requires --by" in (p.stderr + p.stdout), (p.stdout, p.stderr)


def test_claim_body_is_atomic_single_request():
    """`task claim` 的请求体：**一次 PATCH 写三件事**（status/owner 语义 + by），不含多余字段。"""
    import app.cli as cli_mod

    captured = {}

    class FakeResp:
        status_code = 200
        text = "{}"
        content = b"{}"

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def request(self, method, path, json_body=None, params=None):
            captured.update(method=method, path=path, body=json_body)
            return FakeResp({"id": "t", "title": "t", "status": "doing",
                             "owner_hint": "agent:c", "source": "human", "priority": 2,
                             "project_id": None})

    args = cli_mod.build_parser().parse_args(
        ["task", "claim", "abc", "--by", "agent:c", "--json"]
    )
    cli_mod.cmd_task(args, FakeClient())
    assert captured["method"] == "PATCH" and captured["path"] == "/api/tasks/abc"
    body = captured["body"]
    assert body == {"status": "doing", "by": "agent:c"}, body      # 归属交给服务端"谁领谁的"
    args2 = cli_mod.build_parser().parse_args(
        ["task", "claim", "abc", "--by", "agent:c", "--override-reason", "理由"]
    )
    cli_mod.cmd_task(args2, FakeClient())
    assert captured["body"] == {"status": "doing", "by": "agent:c", "override_reason": "理由"}


# ═══════════════════════════════════════════════════════════════════════════
# E76/task-76：`tasks_ext.py` 的 done / note / steps 三端点补齐同一信号
#   + `actor_from_token` 真消费（显式 by > 兜底 actor；今天两者同值）
#   + 三个 step body 加 `extra="forbid"`（未知字段/逐条 by 不再静默丢弃）
# ═══════════════════════════════════════════════════════════════════════════

# 改前实测基线（`X:/Workspace/_audit/scratch/e76_token_impact.py`，改动**之前**跑的）——下列断言就是
# 逐格复现这张表，**改动后必须逐格相同**：
#   未配 token：done/note/steps 不带 by ⇒ human；带 by=agent:explicit ⇒ agent:explicit
#   配 token  ：同上（**完全一样**）—— 因为 `require_write_token` 两个分支都返回 human
_PRE_CHANGE_TABLE = """
| 场景 | 不带 by | 带 by=agent:explicit |
|---|---|---|
| 未配 token | human | agent:explicit |
| 配 token   | human | agent:explicit |
"""


def test_signal_covers_each_extended_endpoint():
    """done / note / steps-add / steps-set 四个写路径**各自**都会发信号（重置每进程标志逐条验）。"""
    body = HELPERS + """
    import logging
    import app.api.tasks_ext as te
    recs = []
    class H(logging.Handler):
        def emit(self, r):
            recs.append(r)
    lg = logging.getLogger('tridea.tasks_ext')
    lg.addHandler(H()); lg.setLevel(logging.WARNING)

    def reset():
        te._identity_missing_warned = False
        recs.clear()

    def warns():
        return [x for x in recs if '未携带操作者身份' in x.getMessage()]

    t = await mk('ext-signal')
    # done
    reset()
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n'}, headers={'User-Agent': AGENT_UA})
    assert r.status_code == 200, r.text                       # 不阻断
    assert len(warns()) == 1 and '/done' in warns()[0].getMessage(), warns()
    # note
    reset()
    r = await c.post(f'/api/tasks/{t}/note', json={'note': 'n'}, headers={'User-Agent': AGENT_UA})
    assert r.status_code == 200, r.text
    assert len(warns()) == 1 and '/note' in warns()[0].getMessage(), warns()
    # steps add
    reset()
    r = await c.post(f'/api/tasks/{t}/steps', json={'title': 's1'}, headers={'User-Agent': AGENT_UA})
    assert r.status_code in (200, 201), r.text
    assert len(warns()) == 1 and '/steps' in warns()[0].getMessage(), warns()
    sid = (await c.get(f'/api/tasks/{t}/steps')).json()['items'][0]['id']
    # step status
    reset()
    r = await c.patch(f'/api/tasks/steps/{sid}', json={'status': 'in_progress'},
                      headers={'User-Agent': AGENT_UA})
    assert r.status_code == 200, r.text
    assert len(warns()) == 1 and 'steps/{step_id}' in warns()[0].getMessage(), warns()
    # 每进程恰一次：同一端点连打两次只出一条
    reset()
    await c.patch(f'/api/tasks/steps/{sid}', json={'status': 'done'}, headers={'User-Agent': AGENT_UA})
    await c.post(f'/api/tasks/{t}/note', json={'note': 'n2'}, headers={'User-Agent': AGENT_UA})
    assert len(warns()) == 1, [x.getMessage()[:40] for x in warns()]
"""
    expect_ok(run_http_script(body))


def test_extended_endpoints_exempt_ui():
    """UI 场景豁免：浏览器 UA 与 `X-Tridea-Client: ui` 在 done/note/steps 上都不报。"""
    body = HELPERS + """
    import logging
    import app.api.tasks_ext as te
    recs = []
    class H(logging.Handler):
        def emit(self, r):
            recs.append(r)
    lg = logging.getLogger('tridea.tasks_ext')
    lg.addHandler(H()); lg.setLevel(logging.WARNING)

    t = await mk('ext-ui')
    await c.post(f'/api/tasks/{t}/done', json={'note': 'n'}, headers={'User-Agent': BROWSER_UA})
    t2 = await mk('ext-ui2')
    await c.post(f'/api/tasks/{t2}/done', json={'note': 'n'},
                 headers={'User-Agent': AGENT_UA, 'X-Tridea-Client': 'ui'})
    t3 = await mk('ext-ui3')
    await c.post(f'/api/tasks/{t3}/note', json={'note': 'n'},
                 headers={'User-Agent': AGENT_UA, 'X-Tridea-Client': 'ui'})
    assert [x for x in recs if '未携带操作者身份' in x.getMessage()] == [], recs
    assert te._identity_missing_warned is False
"""
    expect_ok(run_http_script(body))


def test_actor_from_token_consumed_but_zero_behavior_change():
    """`actor_from_token` 真消费了，但**逐格等于改前基线**（±token × ±by 四组合）。"""
    body = HELPERS + """
    import app.api.tasks_ext as te
    H = {'X-Tridea-Token': 'e76-secret'}
    dep = await te.require_write_token(x_tridea_token='e76-secret')
    assert dep == 'human', dep            # 配了 token 也只返回 human（docstring 已如实改）

    async def mk2(title):
        return await mk(title)

    async def actor_after(fn):
        ts = await mk2('token-' + str(len([])) + str(id(fn)))
        await fn(ts)
        return await actor_of(ts)

    # 不带 by ⇒ **unattributed**（卡 bed2eb02 / D **取代**了 E76 这里的 'human' 期望：
    #   D 的判据是"缺身份不许冒充 human" ⇒ 期望值随契约变更，不是把用例改松）
    t = await mk2('tok-done-noby')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n'}, headers=H)
    assert r.status_code == 200 and await actor_of(t) == 'unattributed', (r.status_code, await actor_of(t))
    t = await mk2('tok-note-noby')
    await c.post(f'/api/tasks/{t}/note', json={'note': 'n'}, headers=H)
    assert await actor_of(t) == 'unattributed'
    t = await mk2('tok-steps-noby')
    await c.post(f'/api/tasks/{t}/steps', json={'title': 's'}, headers=H)
    assert await actor_of(t) == 'unattributed'
    steps = (await c.get(f'/api/tasks/{t}/steps')).json()['items']
    assert steps[0]['assignee'] == 'unattributed', steps[0]

    # 带 by ⇒ 显式优先（与改前一致）
    t = await mk2('tok-done-by')
    await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'agent:explicit'}, headers=H)
    assert await actor_of(t) == 'agent:explicit'
    t = await mk2('tok-steps-by')
    await c.post(f'/api/tasks/{t}/steps', json={'title': 's', 'by': 'agent:explicit'}, headers=H)
    steps = (await c.get(f'/api/tasks/{t}/steps')).json()['items']
    assert steps[0]['assignee'] == 'agent:explicit', steps[0]
"""
    expect_ok(run_http_script(body, token="e76-secret"))


def test_step_bodies_reject_unknown_fields():
    """三个 step body 加 `extra="forbid"`：逐条 `by` / 拼错键 / 顶层未知键 ⇒ 422，不静默丢弃。"""
    body = HELPERS + """
    t = await mk('step-forbid')

    # ① 逐条 by（以前 200 且 assignee 落 human —— 静默丢弃）
    r = await c.post(f'/api/tasks/{t}/steps',
                     json={'steps': [{'title': 's1', 'by': 'agent:x'}]},
                     headers={'User-Agent': BROWSER_UA})
    assert r.status_code == 422, (r.status_code, r.text)
    # fastapi 报的是**路径列表**形式（loc=["body","steps",0,"by"]）—— 断言结构化 loc，别只搜字符串
    loc = r.json()['detail'][0]['loc']
    assert loc == ['body', 'steps', 0, 'by'], loc

    # ② 拼错键（以前静默忽略）
    r = await c.post(f'/api/tasks/{t}/steps',
                     json={'steps': [{'ttile': 's1'}]}, headers={'User-Agent': BROWSER_UA})
    assert r.status_code == 422, (r.status_code, r.text)

    # ③ 顶层未知键
    r = await c.post(f'/api/tasks/{t}/steps',
                     json={'steps': [{'title': 's1'}], 'bby': 'agent:x'},
                     headers={'User-Agent': BROWSER_UA})
    assert r.status_code == 422, (r.status_code, r.text)

    # ④ 拒绝时不产生步骤（原子），也不产生活动
    assert (await c.get(f'/api/tasks/{t}/steps')).json()['items'] == []
    assert (await c.get('/api/activity', params={'task_id': t})).json()['total'] == 1  # 只有建卡那条

    # ⑤ 合法形态（顶层 by）照旧
    r = await c.post(f'/api/tasks/{t}/steps', json={'steps': [{'title': 'ok'}], 'by': 'agent:x'},
                     headers={'User-Agent': BROWSER_UA})
    assert r.status_code in (200, 201), r.text
    steps = (await c.get(f'/api/tasks/{t}/steps')).json()['items']
    assert steps[0]['assignee'] == 'agent:x', steps[0]

    # ⑥ step 状态 body 的未知键同样 422
    r = await c.patch(f"/api/tasks/steps/{steps[0]['id']}",
                      json={'status': 'in_progress', 'bby': 'x'},
                      headers={'User-Agent': BROWSER_UA})
    assert r.status_code == 422, (r.status_code, r.text)
"""
    expect_ok(run_http_script(body))
