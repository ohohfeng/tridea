"""P0「板面可信度」两条的守卫（卡 52f87783 / F-01 与 4eed2265 / F-02）。

## F-01：建卡即直落终态 + **校验过的字段被静默丢弃**
旧行为（isolated 实测）：`POST /api/tasks {"status":"done","completed_note":"x"}` ⇒ **201**，
而库里 completed_note=空串、done_by=null、checked_by=null、**谱系节点 0** ⇒ done 的三件套全被绕过；
且 `Task(...)` 构造**不传** completed_note/done_by ⇒ schema 校验过的值被**静默丢掉**。

本文件两道防线：
  ① **行为**：建卡只允许入口态；完成凭据字段一律 422（要么落库、要么显式 422，不许静默丢）；
  ② **机械 parity**（防"下次又静默丢一个"）：`TaskCreate` 的字段集 − 建卡端点**实际写入**的字段集
     − **显式拒绝**的字段集 == **空**。这条用 AST 读端点源码里的 `Task(...)` 实参，不靠人肉核对。

## F-02：终态可被无理由重开（done 计数不可信）
旧行为：PATCH 是裸 setattr 循环、**零迁移校验** ⇒ done→inbox = 200（生产实测 done→inbox ×4 / done→doing ×2）。
现在：迁移按 `constants.TASK_TRANSITIONS` **强校验**；离开终态必须带理由（reopen_reason 或 override_reason）并留痕。

harness：子进程 + `TRIDEA_DB_PATH` 临时库 + ASGITransport（**绝不碰 8010 生产库**）。
"""

import ast
import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(TESTS_DIR))

from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

PYTHON = sys.executable
APP_TASKS = BACKEND_ROOT / "app" / "api" / "tasks.py"

_BODY = '''
    import asyncio
    import json
    import httpx
    import app.models  # noqa: F401
    from app.database import init_db

    UA = {'User-Agent': 'python-httpx/0.28.1'}
    CLI_UA = {'User-Agent': 'python-httpx/0.28.1', 'X-Tridea-Client': 'cli'}
    R = {}

    async def main():
        await init_db()
        from app.main import app
        tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=tr, base_url='http://t') as c:
            # ── F-01 ──────────────────────────────────────────────────────────
            r = await c.post('/api/tasks', json={'title': 'A', 'status': 'done', 'completed_note': 'x'}, headers=UA)
            R['create_status_done'] = [r.status_code, str(r.json().get('detail'))]
            r = await c.post('/api/tasks', json={'title': 'B', 'completed_note': 'x'}, headers=UA)
            R['create_completed_note'] = [r.status_code, str(r.json().get('detail'))]
            r = await c.post('/api/tasks', json={'title': 'C', 'done_by': 'agent:x'}, headers=UA)
            R['create_done_by'] = [r.status_code, str(r.json().get('detail'))]
            r = await c.post('/api/tasks', json={'title': 'D', 'completed_at': '2026-01-01T00:00:00'}, headers=UA)
            R['create_completed_at'] = [r.status_code, str(r.json().get('detail'))]
            r = await c.post('/api/tasks', json={'title': 'E', 'status': 'dropped'}, headers=UA)
            R['create_status_dropped'] = [r.status_code, str(r.json().get('detail'))]
            r = await c.post('/api/tasks', json={'title': 'F'}, headers=UA)
            R['create_plain'] = [r.status_code, r.json().get('status'), r.json().get('completed_note'), r.json().get('done_by')]
            tid = r.json()['id']

            # ── F-02 ──────────────────────────────────────────────────────────
            d = await c.post('/api/tasks/' + tid + '/done', json={'note': '完成证据', 'by': 'agent:probe'}, headers=UA)
            R['setup_done'] = [d.status_code, d.json().get('status')]

            r = await c.patch('/api/tasks/' + tid, json={'status': 'inbox', 'by': 'agent:probe'}, headers=CLI_UA)
            R['reopen_no_reason'] = [r.status_code, str(r.json().get('detail'))]

            r = await c.patch('/api/tasks/' + tid, json={'status': 'inbox', 'by': 'agent:probe',
                                                        'reopen_reason': '误结算纠正'}, headers=CLI_UA)
            R['reopen_with_reason'] = [r.status_code, r.json().get('status')]
            act = (await c.get('/api/activity', params={'task_id': tid, 'size': 1})).json()['items'][0]
            R['reopen_trace'] = [act['action'], act['from_status'], act['to_status'], act['actor'],
                                 act['detail'].get('reopen')]

            # 重开后再完成一次，走 **override_reason**（CLI 既有通道，不改 CLI 就能重开）
            await c.post('/api/tasks/' + tid + '/done', json={'note': '第二次完成', 'by': 'agent:probe'}, headers=UA)
            r = await c.patch('/api/tasks/' + tid, json={'status': 'planned', 'by': 'agent:probe',
                                                         'override_reason': 'CLI 既有通道'}, headers=CLI_UA)
            R['reopen_via_override'] = [r.status_code, r.json().get('status')]
            act = (await c.get('/api/activity', params={'task_id': tid, 'size': 1})).json()['items'][0]
            R['reopen_trace_override'] = act['detail'].get('reopen')

            # 非法迁移：→ done（schema 层，既有一字未改）+ 表外组合
            r = await c.patch('/api/tasks/' + tid, json={'status': 'done', 'by': 'agent:probe'}, headers=CLI_UA)
            R['patch_to_done'] = [r.status_code, str(r.json().get('detail'))]

            t2 = (await c.post('/api/tasks', json={'title': 'G'}, headers=UA)).json()['id']
            r = await c.patch('/api/tasks/' + t2, json={'status': 'dropped', 'by': 'agent:probe'}, headers=CLI_UA)
            R['setup_dropped'] = [r.status_code]
            r = await c.patch('/api/tasks/' + t2, json={'status': 'done', 'by': 'agent:probe'}, headers=CLI_UA)
            R['dropped_to_done'] = [r.status_code, str(r.json().get('detail'))]
            r = await c.patch('/api/tasks/' + t2, json={'status': 'doing', 'by': 'agent:probe'}, headers=CLI_UA)
            R['dropped_to_doing_no_reason'] = [r.status_code, str(r.json().get('detail'))]
            r = await c.patch('/api/tasks/' + t2, json={'status': 'doing', 'by': 'agent:probe',
                                                        'reopen_reason': '要接着做'}, headers=CLI_UA)
            R['dropped_to_doing_with_reason'] = [r.status_code, r.json().get('status')]
            r = await c.patch('/api/tasks/' + t2, json={'status': 'inbox', 'by': 'agent:probe'}, headers=CLI_UA)
            R['doing_to_inbox_no_reason'] = [r.status_code, r.json().get('status')]
            r = await c.patch('/api/tasks/' + t2, json={'status': 'inbox', 'by': 'agent:probe'}, headers=CLI_UA)
            R['self_transition'] = [r.status_code]
            r = await c.patch('/api/tasks/' + t2, json={'status': 'planned', 'by': 'agent:probe'}, headers=CLI_UA)
            R['inbox_to_planned'] = [r.status_code, r.json().get('status')]

            # ── D（卡 bed2eb02）：缺身份不许冒充 human ──────────────────────
            t3 = (await c.post('/api/tasks', json={'title': 'D'}, headers=UA)).json()['id']
            r = await c.post('/api/tasks/' + t3 + '/done', json={'note': '无身份完成'}, headers=UA)
            R['d_done_no_by'] = [r.status_code, r.json().get('done_by')]
            act = (await c.get('/api/activity', params={'task_id': t3, 'size': 1})).json()['items'][0]
            R['d_activity_actor'] = act['actor']
            # ⚠️ 用**新卡**：对已 done 的卡再 done 只是 duplicate_complete 留痕，响应回显的是
            #    库里既有的 done_by（第一次落的值），断言它会变成"在测旧值"，不是测本次请求。
            t4 = (await c.post('/api/tasks', json={'title': 'D2'}, headers=UA)).json()['id']
            r = await c.post('/api/tasks/' + t4 + '/done', json={'note': '带身份', 'by': 'agent:probe'}, headers=UA)
            R['d_done_with_by'] = [r.status_code, r.json().get('done_by')]
            r = await c.patch('/api/tasks/' + t3, json={'priority': 2}, headers=UA)
            act = (await c.get('/api/activity', params={'task_id': t3, 'size': 1})).json()['items'][0]
            R['d_patch_no_by_actor'] = act['actor']
            r = await c.post('/api/tasks/' + t3 + '/note', json={'note': '留言'}, headers=UA)
            R['d_note_no_by_code'] = r.status_code

        print('RESULT ' + json.dumps(R, ensure_ascii=False))

    asyncio.run(main())
    print(SENTINEL)
'''


def _run_matrix() -> dict:
    script = (
        "import os, sys\n"
        "sys.path.insert(0, r'" + str(BACKEND_ROOT) + "')\n"
        "sys.path.insert(0, r'" + str(TESTS_DIR) + "')\n"
        "from _subproc_harness import SENTINEL\n"
        + bodyscript(_BODY, strict=True)
        + "\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ)
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "p0.db")
        env["PYTHONPATH"] = os.pathsep.join([str(BACKEND_ROOT), str(TESTS_DIR)])
        env.pop("TRIDEA_TOKEN", None)
        proc = subprocess.run([PYTHON, "-c", finalize(script)], cwd=str(BACKEND_ROOT), env=env,
                              text=True, capture_output=True, check=False)
    assert_ok(proc, ctx="P0 迁移矩阵")
    line = [l for l in proc.stdout.splitlines() if l.startswith("RESULT ")][0]
    return json.loads(line[len("RESULT "):])


# ───────────────── F-01：机械 parity（防"下次又静默丢一个"）─────────────────

def _task_call_kwargs() -> set:
    """AST 读 `create_task` 里 `Task(...)` 的实参名（不靠人肉核对、不靠正则）。"""
    tree = ast.parse(APP_TASKS.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "create_task":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "Task":
                    return {kw.arg for kw in sub.keywords if kw.arg}
    raise AssertionError("没在 create_task 里找到 Task(...) 构造")



def _rule_text(x) -> str:
    """规范化一条 `states.tasks.rules` 条目为文本。

    ⚠️ **v19 / CR-1（2026-10-08）起，条目可能是 dict** —— 带 `enforced` 标记的那种
    （本仓现成约定，见 `settlement.self_audit`）。早期条目都是纯字符串。
    ⇒ 断言必须先规范化，否则 `" ".join(...)` 会 TypeError（我第一版就撞了）。
    """
    if isinstance(x, dict):
        return str(x.get("rule") or "")
    return str(x)

def test_every_taskcreate_field_is_persisted_or_explicitly_rejected():
    """`TaskCreate` 字段集 − 实际写入 − 显式拒绝 == **空**（F-01 的机械防线）。"""
    from app.schemas.task import TASK_CREATE_REJECTED_FIELDS, TaskCreate

    schema_fields = set(TaskCreate.model_fields)
    persisted = _task_call_kwargs()
    rejected = set(TASK_CREATE_REJECTED_FIELDS)

    silently_dropped = schema_fields - persisted - rejected
    assert not silently_dropped, (
        "这些字段 schema 接受、但建卡端点既不落库也不显式 422 ⇒ **静默丢弃**："
        + repr(sorted(silently_dropped))
        + "（要么进 Task(...)，要么进 TASK_CREATE_REJECTED_FIELDS 并在 schema 里 422）"
    )
    ghost = persisted - schema_fields
    assert not ghost, "Task(...) 传了 schema 里不存在的字段：" + repr(sorted(ghost))


def test_rejected_fields_are_actually_enforced_in_schema():
    """显式拒绝清单必须**真的**在 schema 里被拒（不是写个常量装样子）。"""
    from app.schemas.task import TASK_CREATE_REJECTED_FIELDS, TaskCreate

    for field in TASK_CREATE_REJECTED_FIELDS:
        assert field in TaskCreate.model_fields, field
    src = (BACKEND_ROOT / "app" / "schemas" / "task.py").read_text(encoding="utf-8")
    assert "TASK_CREATE_REJECTED_FIELDS" in src.split("def _entry_state_only")[1], \
        "建卡校验器没有引用 TASK_CREATE_REJECTED_FIELDS（清单与实现脱钩）"


# ───────────────── F-01 / F-02：行为（隔离实例实测）─────────────────

def test_f01_creation_rejects_terminal_state_and_completion_credentials():
    r = _run_matrix()
    for key in ("create_status_done", "create_status_dropped"):
        code, detail = r[key]
        assert code == 422, (key, code, detail)
        assert "/done" in detail, (key, detail)          # 错误信息必须指路
    for key in ("create_completed_note", "create_done_by", "create_completed_at"):
        code, detail = r[key]
        assert code == 422, (key, code, detail)
        assert "完成凭据" in detail, (key, detail)
    code, status, note, done_by = r["create_plain"]
    assert [code, status, note, done_by] == [201, "inbox", "", None], r["create_plain"]


def test_f02_terminal_exit_requires_reason_and_leaves_a_trace():
    r = _run_matrix()
    assert r["setup_done"] == [200, "done"], r["setup_done"]

    code, detail = r["reopen_no_reason"]
    assert code == 422, r["reopen_no_reason"]
    assert "必须带理由" in detail and "reopen_reason" in detail, detail

    assert r["reopen_with_reason"] == [200, "inbox"], r["reopen_with_reason"]
    action, frm, to, actor, trace = r["reopen_trace"]
    assert action == "update" and frm == "done" and to == "inbox", r["reopen_trace"]
    assert actor == "agent:probe", r["reopen_trace"]
    assert trace == {"from": "done", "to": "inbox", "reason": "误结算纠正",
                     "reason_field": "reopen_reason"}, trace

    # 既有通用理由通道同样可用（CLI 今天就能重开，不必改 CLI）
    assert r["reopen_via_override"] == [200, "planned"], r["reopen_via_override"]
    assert r["reopen_trace_override"]["reason_field"] == "override_reason", r["reopen_trace_override"]


def test_f02_illegal_and_legal_transitions():
    r = _run_matrix()
    # → done 仍只走专用端点（schema 层，既有一字未改）
    code, detail = r["patch_to_done"]
    assert code == 422 and "/done" in detail, r["patch_to_done"]
    # 表外组合：dropped → done
    code, detail = r["dropped_to_done"]
    assert code == 422, r["dropped_to_done"]
    # 离开终态（dropped）无理由 ⇒ 422；带理由 ⇒ 200
    code, detail = r["dropped_to_doing_no_reason"]
    assert code == 422 and "必须带理由" in detail, r["dropped_to_doing_no_reason"]
    assert r["dropped_to_doing_with_reason"] == [200, "doing"], r["dropped_to_doing_with_reason"]
    # 非终态之间自由改（免理由）+ 同值自转放行（claim 已 doing 的卡走这条）
    assert r["doing_to_inbox_no_reason"] == [200, "inbox"], r["doing_to_inbox_no_reason"]
    assert r["self_transition"] == [200], r["self_transition"]
    assert r["inbox_to_planned"] == [200, "planned"], r["inbox_to_planned"]


# ───────────────── D（卡 bed2eb02）：actor 不许冒充 human ─────────────────

def test_d_missing_identity_records_unattributed_not_human():
    """不带 by 的写 ⇒ activity.actor = **unattributed**（绝不冒充 human）；带 by ⇒ 原样。

    为什么重要（跨模型对抗评审的定性）：它是"每次发生都在写错数据"的那一类 ——
    高频、静默、**全量污染 actor 维度**，直接架空结算纪律（checked_by）与会长制的追责链。
    """
    r = _run_matrix()
    assert r["d_done_no_by"] == [200, "unattributed"], r["d_done_no_by"]
    assert r["d_activity_actor"] == "unattributed", r["d_activity_actor"]
    assert r["d_done_with_by"][1] == "agent:probe", r["d_done_with_by"]
    assert r["d_patch_no_by_actor"] == "unattributed", r["d_patch_no_by_actor"]
    assert r["d_note_no_by_code"] == 200, r["d_note_no_by_code"]


def test_d_policy_exposes_missing_identity_contract():
    """策略进 policy（接入方可读）+ 版本已升（v8→v9）。"""
    from app.constants import MISSING_ACTOR_POLICY, POLICY_VERSION, UNATTRIBUTED_ACTOR
    from app.policy import build_policy

    p = build_policy()
    mi = p["actors"]["missing_identity"]
    assert mi["policy"] == MISSING_ACTOR_POLICY == "unattributed", mi
    assert mi["recorded_actor"] == UNATTRIBUTED_ACTOR == "unattributed", mi
    assert "不再冒充 human" in mi["rule"], mi
    # v9（D：缺身份记 unattributed）→ v10（P2 复核：归档项目不接受新卡 409）
    assert POLICY_VERSION == "23", POLICY_VERSION   # v22 = 卡 71559806（done 完工待复核与带凭据结算分流）


def test_d_reject_switch_is_one_word_away():
    """①（缺身份直接 422）已就位：策略切成 'reject' 即生效 —— 本用例证明开关**不是**装饰。

    做法：只在内存里改常量（不写回源文件），断言 _missing_actor_value 抛 422。
    """
    import app.api.tasks_ext as te

    original = te.MISSING_ACTOR_POLICY
    try:
        te.MISSING_ACTOR_POLICY = "reject"
        try:
            te._missing_actor_value("test")
        except Exception as e:  # HTTPException
            assert getattr(e, "status_code", None) == 422, e
            assert "必须带身份" in str(getattr(e, "detail", "")), e
        else:
            raise AssertionError("策略切成 reject 后仍没有 422 —— 开关是装饰")
    finally:
        te.MISSING_ACTOR_POLICY = original


# ── D · 四态存库断言（CLI / 裸 HTTP × 带/不带 by）—— 判据是**存进库的 actor 值** ──
# ⚠️ 刻意**不**拿"有没有那条 warning"当判据：warning 是**每进程一次**的节流信号，
#    第一枪之后一律无声 —— 用它做判据会造出"第二次以后的漏身份看起来是干净的"假绿。

_IDENTITY_BODY = '''
    import asyncio
    import json
    import httpx
    import app.cli as cli_mod
    import app.models  # noqa: F401
    from app.database import init_db

    UA = {'User-Agent': 'python-httpx/0.28.1'}
    R = {}

    async def main():
        await init_db()
        from app.main import app
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as c:
            async def mk(title):
                r = await c.post('/api/tasks', json={'title': title}, headers=UA)
                assert r.status_code == 201, r.text
                return r.json()['id']

            async def stored(tid):
                card = (await c.get('/api/tasks/' + tid)).json()
                act = (await c.get('/api/activity', params={'task_id': tid, 'size': 1})).json()['items'][0]
                return {'done_by': card['done_by'], 'activity_actor': act['actor'], 'action': act['action']}

            def cli_request(argv, card_id):
                '真 CLI 打到假服务端 —— 抓它**实际发出**的请求（不猜 CLI 内部）'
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

            # ① CLI × 不带 --by
            t = await mk('cli-noby')
            sent = cli_request(['task', 'done', t, '--note', 'n'], t)
            r = await c.request(sent['method'], sent['path'], json=sent['body'], headers=UA)
            R['cli_no_by'] = [r.status_code, 'by' in (sent['body'] or {}), await stored(t)]

            # ② CLI × 带 --by
            t2 = await mk('cli-by')
            sent = cli_request(['task', 'done', t2, '--note', 'n', '--by', 'agent:cli-probe'], t2)
            r = await c.request(sent['method'], sent['path'], json=sent['body'], headers=UA)
            R['cli_by'] = [r.status_code, (sent['body'] or {}).get('by'), await stored(t2)]

            # ③ 裸 HTTP × 不带 by
            t3 = await mk('http-noby')
            r = await c.post('/api/tasks/' + t3 + '/done', json={'note': 'n'}, headers=UA)
            R['http_no_by'] = [r.status_code, await stored(t3)]

            # ④ 裸 HTTP × 带 by
            t4 = await mk('http-by')
            r = await c.post('/api/tasks/' + t4 + '/done', json={'note': 'n', 'by': 'agent:http-probe'}, headers=UA)
            R['http_by'] = [r.status_code, await stored(t4)]

            # ⑤ 可捞性（您要求的"一条查询找出全部被降级的写"）
            r = await c.get('/api/activity', params={'actor': 'unattributed', 'size': 200})
            j = r.json()
            R['grep_api'] = [j['total'], sorted({i['task_id'] for i in j['items'] if i['task_id']})]
            R['grep_rows'] = [[i['task_id'], i['action']] for i in j['items']]
            R['grep_task_ids'] = [t, t2, t3, t4]

        print('RESULT ' + json.dumps(R, ensure_ascii=False))

    asyncio.run(main())
    print(SENTINEL)
'''


def _run_identity_matrix() -> dict:
    script = (
        "import os, sys\n"
        "sys.path.insert(0, r'" + str(BACKEND_ROOT) + "')\n"
        "sys.path.insert(0, r'" + str(TESTS_DIR) + "')\n"
        "from _subproc_harness import SENTINEL\n"
        + bodyscript(_IDENTITY_BODY, strict=True)
        + "\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ)
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "identity.db")
        env["PYTHONPATH"] = os.pathsep.join([str(BACKEND_ROOT), str(TESTS_DIR)])
        env.pop("TRIDEA_TOKEN", None)
        proc = subprocess.run([PYTHON, "-c", finalize(script)], cwd=str(BACKEND_ROOT), env=env,
                              text=True, capture_output=True, check=False)
    assert_ok(proc, ctx="D 四态存库矩阵")
    line = [l for l in proc.stdout.splitlines() if l.startswith("RESULT ")][0]
    return json.loads(line[len("RESULT "):])


def test_d_four_state_stored_actor_values():
    """CLI / 裸 HTTP × 带/不带 by：断言**存进库的 actor 值**（不是那条 warning）。"""
    r = _run_identity_matrix()

    code, has_key, stored = r["cli_no_by"]
    assert code == 200 and has_key is False, r["cli_no_by"]      # CLI 不给 --by ⇒ body 里没有 by 键
    assert stored["done_by"] == "unattributed", stored
    assert stored["activity_actor"] == "unattributed", stored

    code, sent_by, stored = r["cli_by"]
    assert code == 200 and sent_by == "agent:cli-probe", r["cli_by"]
    assert stored["done_by"] == "agent:cli-probe", stored
    assert stored["activity_actor"] == "agent:cli-probe", stored

    code, stored = r["http_no_by"]
    assert code == 200, r["http_no_by"]
    assert stored["done_by"] == "unattributed" and stored["activity_actor"] == "unattributed", stored

    code, stored = r["http_by"]
    assert code == 200, r["http_by"]
    assert stored["done_by"] == "agent:http-probe" and stored["activity_actor"] == "agent:http-probe", stored


def test_d_degraded_writes_are_discoverable_in_one_query():
    """可捞性：一条查询捞出全部被降级的写（不只是"本进程这一条"）。"""
    r = _run_identity_matrix()
    total, ids = r["grep_api"]
    t, t2, t3, t4 = r["grep_task_ids"]
    # async 池里可能混入别的降级行（如建步骤），但**本次四态里不带身份的两张卡必须都在**
    assert {t, t3} <= set(ids), (ids, r["grep_rows"])
    # 带 by 的两张卡**绝不**出现在降级集合里（否则说明显式身份被吞了）
    # ⚠️ 批B（卡 8fe3b83b）后必须按**动作**收窄：建卡（`mk()` 不带 source）本身就是一次
    #    "没自报身份"的写 ⇒ 它的 `create` 行**应当**是 unattributed。原先按 task_id 判
    #    会把这两张卡的 create 行也算进来，从而把**正确的行为**误判成"显式身份被吞"。
    degraded_done_ids = {tid for tid, action in r["grep_rows"] if action == "done"}
    assert t2 not in degraded_done_ids and t4 not in degraded_done_ids, (ids, r["grep_rows"])
    assert total >= 2, (total, r["grep_rows"])


# ───────────────── 契约：迁移表单一来源 + 版本 ─────────────────

def test_policy_transitions_single_source_and_version():
    from app.constants import POLICY_VERSION, TASK_REOPEN_REASON_FIELDS, TASK_TRANSITIONS
    from app.policy import build_policy

    p = build_policy()
    assert p["version"] == POLICY_VERSION, (p["version"], POLICY_VERSION)
    assert p["states"]["tasks"]["transitions"] == TASK_TRANSITIONS, p["states"]["tasks"]["transitions"]
    # ⚠️ `rules` 现在可能含 **dict 条目**（带 `enforced` 标记的，见 v19 / CR-1）⇒ 先规范化。
    rules = " ".join(_rule_text(x) for x in p["states"]["tasks"]["rules"])
    assert "强校验" in rules and "离开终态" in rules, rules
    for f in TASK_REOPEN_REASON_FIELDS:
        assert f in rules, (f, rules)
    # 端点必须**引用同一张表**（不是各写一份）
    src = APP_TASKS.read_text(encoding="utf-8")
    assert "TASK_TRANSITIONS[from_status]" in src, "端点没有按 TASK_TRANSITIONS 校验"


def test_policy_states_the_task_board_scope_rule():
    """v19（老板 2026-10-08 裁决 A）：**任务板只承载「我打算做」的事** 必须写在契约里。

    起因（老板原话）：「但是 我没有打算要做的任务，就不应该建卡。留着会 混淆吧。」
    实测板面混着三类非任务（技术债 / 上游留档 / 纯备忘），与真待办长得一样 ⇒ 分不清待办与备忘。

    ★ **成对**：
    · **R1** 契约必须有这条规则（否则下次又会混进来）；
    · **R2** 规则里必须**同时**写明「常驻载体不得 drop」——
    否则读者会拿这条规则去 drop 掉 L6 运行日志，**砸坏交接/收尾机制**。
    """
    from app.policy import build_policy

    raw = build_policy()["states"]["tasks"]["rules"]
    joined = "\n".join(_rule_text(x) for x in raw)

    # R1：范围规则在
    assert "只承载" in joined and "打算做" in joined, (
        "★ v19 的「任务板只承载「我打算做」的事」规则不在契约里",
        [x for x in raw if "承载" in _rule_text(x) or "打算" in _rule_text(x)],
    )
    # R2：例外也在（防有人拿它去 drop 常驻载体）
    assert "常驻载体" in joined and "不得 drop" in joined, (
        "★ 规则必须同时写明「常驻载体不得 drop」—— 否则会砸坏 L6 交接机制",
        [x for x in raw if "常驻" in _rule_text(x) or "drop" in _rule_text(x)],
    )

def test_v19_exception_rule_is_marked_not_enforced():
    """★ CR-1（自审角度 C，2026-10-08）：v19 的例外规则**必须标 `enforced: false`**。

    ## 为什么

    复核者实测：那条规则曾是**纯文案、零代码落点** ——
    `drop` 路径不检查卡面 ⇒ 建一张 detail 写「勿结算」的常驻卡，
    `PATCH status=dropped` 照样 **200**（卡真被删）。
    而本仓**有现成的「未生效」标记约定**（`settlement.self_audit` 的 `enforced: false`）。
    ⇒ 契约不能写一句"既不可执行、也不可核验"的话让接入方以为常驻卡受保护。

    ## 判据（成对）

    · **E1** 该条**必须是 dict** 且 `enforced is False`；
    · **E2 ★ 成对** 必须带 `status` 与 `status_note` ——
    `status_note` 要**写明它是靠纪律**（否则读者只知道"没强制"，不知道"为什么"）。
    """
    from app.policy import build_policy

    raw = build_policy()["states"]["tasks"]["rules"]
    hits = [x for x in raw if isinstance(x, dict) and "常驻载体" in str(x.get("rule") or "")]
    assert hits, ("★ v19 的常驻载体例外规则不见了（或被改回纯字符串）", raw[-3:])
    r = hits[0]
    assert r.get("enforced") is False, (
        "★ 该规则无代码守卫 ⇒ 必须显式标 enforced: false，否则接入方会以为常驻卡受保护", r)
    # E2 成对
    assert r.get("status"), ("★ 必须带 status（本仓约定：not_implemented / discipline_only）", r)
    note = str(r.get("status_note") or "")
    assert note, ("★ 必须带 status_note", r)
    assert "纪律" in note or "无代码守卫" in note, (
        "★ status_note 必须写明它是靠纪律（否则读者只知道没强制，不知道为何）", note)


def test_v19_exception_criterion_matches_the_real_cards():
    """★ CR-2（自审角度 C，2026-10-08）：例外判据**必须能命中契约自己点名的卡**。

    ## 复核者实测的不符

    契约原写「卡面明文**「不结算」**」，而**契约自己逐字点名的 L6 卡 `0ad57557`**
    用的是「**勿**结算」（实测 `"不结算" in detail == False`）。
    ⇒ 任何按字面写的筛选都会**漏掉最关键的那张**。

    ## 判据

    判据文本必须**不依赖单一句式**（同时认 不结算 / 勿结算 / 恒 planned）。
    """
    from app.policy import build_policy

    raw = build_policy()["states"]["tasks"]["rules"]
    r = [x for x in raw if isinstance(x, dict) and "常驻载体" in str(x.get("rule") or "")][0]
    text = str(r.get("rule") or "")
    for kw in ("不结算", "勿结算", "恒 planned"):
        assert kw in text, (
            f"★ 判据必须同时认「{kw}」—— 单一句式会漏掉契约自己点名的卡（L6 卡用的是「勿结算」）", text)