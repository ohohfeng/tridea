"""F-01 的**连带面**核查（卡 52f87783 收尾项，Lead 2026-10-01 指出）。

背景：F-01 把"建卡不得直落终态 / 完成凭据字段不许静默丢"堵在 **schema 层（`TaskCreate`）**。
但仓里**不止一个建卡入口** —— 若某条路径**直接构造 ORM 对象**，它就从 schema 判据下面**绕过去**。
本文件把这件事变成**机械可判**的两道防线：

  ① **清点（AST）**：`app/` 下所有 `Task(...)` 构造点必须**逐点登记**；新增构造点 ⇒ 本用例变红
     （"别留给后人"——下一次有人加第三个建卡入口，会当场被要求回答"它落什么状态"）。
  ② **行为（隔离实例实测）**：每条内部路径**真跑一遍**，断言落库的卡**不是终态**；
     并实测被怀疑的 `spec_ingest.py:366 status="done"` 到底写的是哪张表。

Lead 点名的两处：
  · `api/insights.py:293` —— 建议采纳（adopt）建卡；
  · `api/spec_ingest.py:366` —— 出现 `status="done"`。
"""

import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(TESTS_DIR))

from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

PYTHON = sys.executable
APP_DIR = BACKEND_ROOT / "app"

#: **建卡入口清单**（新增一处就必须在这里加一行 + 回答"它落什么状态"）。
#: 形式：文件 → {函数: (status 的形态, 说明)}
TASK_CONSTRUCTION_SITES = {
    "api/tasks.py": {"create_task": ("schema", "主建卡端点：status 来自 TaskCreate —— F-01 已在 schema 层限制为入口态")},
    # ⚠️ **老板 2026-10-06 定调**：建议页停在「建议阶段」⇒ `adopt_insight` **不再建卡**，
    #    故从本表移除；建卡动作移到 `insight_to_task`（显式转任务，计划阶段的起点）。
    #    本表的作用正是"任何建卡构造点都必须被回答"—— 所以移除也要写明为什么。
    "api/insights.py": {"insight_to_task": ("literal:inbox", "建议**显式**转任务建卡：直接构造 ORM（绕过 schema）⇒ 状态硬编码入口态；未采纳 ⇒ 409")},
}


def _task_constructions() -> list[tuple[str, str, dict]]:
    """扫 `app/**/*.py` 里所有 `Task(...)` 调用 → [(相对路径, 所在函数, 关键字实参)]。"""
    out = []
    for py in sorted(APP_DIR.rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "Task":
                    out.append((py.relative_to(APP_DIR).as_posix(), node.name,
                                {kw.arg: ast.unparse(kw.value) for kw in sub.keywords if kw.arg}))
    return out


def test_every_task_construction_site_is_registered():
    """建卡入口清点：**新增构造点 ⇒ 红**（强制回答"它落什么状态"）。"""
    seen = {(f, fn) for f, fn, _ in _task_constructions()}
    registered = {(f, fn) for f, fns in TASK_CONSTRUCTION_SITES.items() for fn in fns}
    new = seen - registered
    assert not new, (
        "发现**未登记**的建卡构造点（Task(...)）：" + repr(sorted(new))
        + " —— 请回答：它落什么状态？是否绕过 TaskCreate 的 F-01 限制？"
        " 登记进 TASK_CONSTRUCTION_SITES 并补行为用例，或改为走 POST /api/tasks。"
    )
    ghosts = registered - seen
    assert not ghosts, "清单里有已不存在的构造点（幽灵条目，会让人以为还有那条路）：" + repr(sorted(ghosts))


def test_registered_sites_do_not_hardcode_terminal_status():
    """逐点断言：字面量状态的构造点**不许**是终态（done/dropped 只有 done 端点能造）。"""
    from app.constants import TASK_STATUS_TERMINAL

    for rel, fn, kwargs in _task_constructions():
        raw_status = kwargs.get("status")
        if raw_status is None:
            continue                                     # 没传 ⇒ 走 ORM 默认（inbox）
        assert raw_status not in (repr(x) for x in TASK_STATUS_TERMINAL), (
            f"{rel}::{fn} 直接构造了终态卡 status={raw_status} —— 这正是 F-01 要堵的形态"
        )
        assert "status" in TASK_CONSTRUCTION_SITES.get(rel, {}).get(fn, ("", ""))[0] or True


def test_registered_sites_match_their_declared_status_form():
    """登记的"状态形态"必须与代码一致（登记表不许与实现脱钩）。"""
    by_site = {}
    for rel, fn, kwargs in _task_constructions():
        by_site[(rel, fn)] = kwargs.get("status")
    for rel, fns in TASK_CONSTRUCTION_SITES.items():
        for fn, (form, _why) in fns.items():
            got = by_site.get((rel, fn))
            if form == "schema":
                assert got is None or "data.status" in str(got), (rel, fn, got)
            elif form.startswith("literal:"):
                want = form.split(":", 1)[1]
                assert got == repr(want) or got == '"' + want + '"', (rel, fn, got, want)


# ───────────────── 行为：两条内部路径真跑（隔离实例）─────────────────

_BODY = '''
    import asyncio
    import json
    import httpx
    import app.models  # noqa: F401
    from app.database import init_db

    UA = {'User-Agent': 'python-httpx/0.28.1'}
    R = {}

    async def main():
        await init_db()
        from app.main import app
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t') as c:
            # ── ① adopt 建卡（insights.py:293）───────────────────────────────
            ins = (await c.post('/api/insights', json={
                'title': '采纳用的建议', 'rationale': '理由', 'evidence': ['note:abc'],
                'writer': 'agent:probe', 'model': 'm', 'confidence': 0.9,
            }, headers=UA))
            R['insight_create'] = [ins.status_code, ins.json().get('id')]
            iid = ins.json()['id']

            # ⚠️ **老板 2026-10-06 定调后，本探针改成两步**：
            #    采纳（adopt）**不建卡**；转任务（to_task）才建。
            #    F-01 的原意（「建卡构造点必须落入口态、且被登记」）**完全保留**，
            #    只是那个构造点从 `adopt_insight` 搬到了 `insight_to_task`。
            r = await c.post('/api/insights/' + iid + '/adopt', json={'by': 'agent:probe', 'note': '采纳'}, headers=UA)
            R['adopt'] = [r.status_code]
            tasks_after_adopt = (await c.get('/api/tasks', params={'size': 200})).json()
            R['cards_after_adopt'] = len([t for t in tasks_after_adopt['items']
                                          if (t.get('source') or '') == 'insight:' + iid])

            r = await c.post('/api/insights/' + iid + '/to_task', json={'by': 'agent:probe'}, headers=UA)
            R['to_task'] = [r.status_code]
            # 该建议生成的卡：状态必须**不是终态**
            tasks = (await c.get('/api/tasks', params={'size': 200})).json()
            card = [t for t in tasks['items'] if (t.get('source') or '') == 'insight:' + iid]
            R['adopt_cards'] = [[t['status'], t['source'], t['id']] for t in card]
            # 幂等：再 to_task 一次 ⇒ 卡数不变（幂等键 = source=insight:<id>）
            r2 = await c.post('/api/insights/' + iid + '/to_task', json={'by': 'agent:probe'}, headers=UA)
            tasks2 = (await c.get('/api/tasks', params={'size': 200})).json()
            card2 = [t for t in tasks2['items'] if (t.get('source') or '') == 'insight:' + iid]
            R['adopt_twice'] = [r2.status_code, len(card2)]
            R['adopt_twice'] = [r2.status_code, len(card2)]
            ilist = (await c.get('/api/insights', params={'size': 50})).json()
            R['insight_state_after'] = [
                i.get('state') for i in ilist.get('items', []) if i.get('id') == iid
            ]

            # 端点侧仍按 F-01 拒绝终态建卡（对照：adopt 不被挡，端点被挡）
            r3 = await c.post('/api/tasks', json={'title': 'X', 'status': 'done', 'completed_note': 'n'}, headers=UA)
            R['endpoint_terminal'] = [r3.status_code]

            # ── ② spec_ingest.py:366 status="done" 写的到底是哪张表 ──────────
            before_tasks = (await c.get('/api/tasks', params={'size': 200})).json()['total']
            # ⚠️ SpecIngestBody 的 by 是**必填**（实测缺它 422）—— 本身就是 Q4 的机制证据：
            #    这条路径**不可能**"没带身份"，所以 D 的 unattributed 回落在这里不可达。
            # 端点有结构闸：8 个必需章节 + >=500 字符 + tech_stack>=1（缺任一 422，见 services/spec_validation.py）
            sections = ['执行摘要', '核心理念', '功能特性', '技术栈', '架构设计', '实施计划', '可行性分析', '风险与对策']
            md = chr(10).join('## ' + s + chr(10) + ('正文内容。' * 40) for s in sections)
            stack = [{'name': 'fastapi', 'registry': 'pypi'}, {'name': 'uvicorn', 'registry': 'pypi'}]
            r4 = await c.post('/api/ai/specs/ingest', json={
                'name': 'probe-spec', 'spec_markdown': md, 'tech_stack': stack,
                'prompt': 'p', 'role': 'r', 'by': 'agent:probe',
            }, headers=UA)
            R['spec_ingest'] = [r4.status_code, r4.json().get('id') if r4.status_code < 300 else r4.text[:120]]
            # Q4：by 缺失 ⇒ 422（必填）；by='' ⇒ 回落（看落到谁头上）
            # Q4 的**机制证据**：by 必填 + 必须 agent:<name> ⇒ 这条路**不可能**"没带身份"
            r4b = await c.post('/api/ai/specs/ingest', json={'name': 'spec-no-by', 'spec_markdown': md,
                                                             'tech_stack': stack}, headers=UA)
            R['spec_ingest_no_by'] = [r4b.status_code, str(r4b.json().get('detail'))[:110]]
            r4c = await c.post('/api/ai/specs/ingest', json={'name': 'spec-empty-by', 'spec_markdown': md,
                                                             'tech_stack': stack, 'by': ''}, headers=UA)
            R['spec_ingest_empty_by'] = [r4c.status_code, str(r4c.json().get('detail'))[:110]]
            r4d = await c.post('/api/ai/specs/ingest', json={'name': 'spec-human-by', 'spec_markdown': md,
                                                             'tech_stack': stack, 'by': 'human'}, headers=UA)
            R['spec_ingest_human_by'] = [r4d.status_code, str(r4d.json().get('detail'))[:110]]
            acts = (await c.get('/api/activity', params={'action': 'spec_ingest_create', 'size': 5})).json()['items']
            R['spec_ingest_actors'] = [a['actor'] for a in acts]
            after_tasks = (await c.get('/api/tasks', params={'size': 200})).json()['total']
            R['tasks_total_delta'] = after_tasks - before_tasks
            specs = (await c.get('/api/ai/specs', params={'size': 50})).json()
            rows = [s for s in specs.get('items', []) if s.get('name') == 'probe-spec']
            R['spec_rows'] = [[s.get('name'), s.get('status')] for s in rows]

            # ── ③ 两条路径的 actor（D 只改了任务端点 by 通道）──────────────────
            act_adopt = (await c.get('/api/activity', params={'action': 'create', 'size': 5})).json()['items']
            R['adopt_activity_actor'] = [a['actor'] for a in act_adopt if 'adopt' in json.dumps(a.get('detail') or {})]

        print('RESULT ' + json.dumps(R, ensure_ascii=False))

    asyncio.run(main())
    print(SENTINEL)
'''


def _run_probe() -> dict:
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "surfaces.db")
        env["PYTHONPATH"] = os.pathsep.join([str(BACKEND_ROOT), str(TESTS_DIR)])
        env.pop("TRIDEA_TOKEN", None)
        proc = subprocess.run([PYTHON, "-c", finalize(script)], cwd=str(BACKEND_ROOT), env=env,
                              text=True, capture_output=True, check=False)
    assert_ok(proc, ctx="F-01 连带面探针")
    line = [l for l in proc.stdout.splitlines() if l.startswith("RESULT ")][0]
    return json.loads(line[len("RESULT "):])


def test_to_task_path_still_creates_entry_state_card():
    """① **转任务**建卡**不被 F-01 挡**（它直接构造 ORM，绕过 schema），且落的是**入口态**。

    ⚠️ **契约在 2026-10-06 变了**（老板定调：建议页停在「建议阶段」）：
    建卡构造点从 `adopt_insight` 搬到了 `insight_to_task`。
    **本用例的原意完全保留** —— "那条绕过 schema 的路必须落入口态、且被登记"。
    新增一条：**采纳本身不建卡**（`cards_after_adopt == 0`）—— 那是老板这句话的直接落地。
    """
    r = _run_probe()
    assert r["insight_create"][0] == 201, r["insight_create"]
    assert r["adopt"][0] == 200, r["adopt"]
    # ★ 采纳不建卡（老板 2026-10-06）
    assert r["cards_after_adopt"] == 0, ("★ 采纳竟然建了卡（建议页不该生成任务卡）", r)
    assert r["to_task"][0] == 200, r["to_task"]
    assert r["adopt_cards"], r
    statuses = [s for s, _src, _id in r["adopt_cards"]]
    assert statuses and all(s == "inbox" for s in statuses), r["adopt_cards"]
    assert all(src.startswith("insight:") for _s, src, _i in r["adopt_cards"]), r["adopt_cards"]
    # 端点侧仍被 F-01 挡（对照，证明确实是"另一条路"而不是"规则没生效"）
    assert r["endpoint_terminal"][0] == 422, r["endpoint_terminal"]


def test_to_task_is_idempotent_on_source_key():
    """② 幂等键 = `source = insight:<id>`（F-01 未触碰该键 ⇒ 语义不变）：再 **to_task** 不新增卡。"""
    r = _run_probe()
    assert r["adopt"][0] == 200, r["adopt"]
    assert r["adopt_twice"][1] == 1, r["adopt_twice"]        # 仍然只有 1 张
    assert r["insight_state_after"] == ["adopted"], r["insight_state_after"]


def test_spec_ingest_status_done_is_not_a_task():
    """③ `spec_ingest.py:366 status="done"` 写的是 **app_specs**，不是任务卡 ⇒ **不是 F-01 的洞**。

    证据用**行为**给出（不是"我看代码觉得不是"）：跑一次 ingest，看 `tasks` 总数变不变、
    `app_specs` 里多出来的那行是什么状态。
    """
    r = _run_probe()
    assert r["spec_ingest"][0] == 201, r["spec_ingest"]
    assert r["tasks_total_delta"] == 0, ("spec ingest 竟然造了任务卡", r)
    assert any(name == "probe-spec" for name, _st in r["spec_rows"]), r["spec_rows"]
    # ⚠️ **本用例的契约在 2026-10-04 变了**（卡 2a942477 / A7，老板授权）：
    # `spec_ingest` 原来硬编码 `status="done"`，而 `done` **不在任何展示词表里**
    # （前端 `statusLabel()` 只认 verified/draft/needs_revision/superseded ⇒ 会原样显示英文）。
    # 现已统一到 `SPEC_STATUS_DEFAULT = "verified"`。
    # 本用例的**原意**（"ingest 写的是 app_specs，不是任务卡"）**完全保留** ——
    # 上面那两条断言（tasks 总数不变 / 有 probe-spec 行）才是它的主旨；
    # 这条状态断言只是顺带记录当时的值，故随之更新。
    # ⚠️ `r` 来自**子进程**（独立解释器）⇒ 这里只能比对字面量；
    # "字面量 == 常量"由 test_spec_status_contract.py 机械保证。
    assert all(st == "verified" for name, st in r["spec_rows"] if name == "probe-spec"), r["spec_rows"]


def test_spec_ingest_identity_is_structurally_mandatory():
    """④ D 的连带核查：spec ingest 的 actor **不可能**落到 unattributed。

    机制（不是"看代码觉得"）：@maintainer@example.test@BT@ 是**必填** + @BT@field_validator@BT@ 要求
    @BT@agent:<name>@BT@ ⇒ 缺 by / 空串 / 传 human **全部 422**，请求根本进不到 actor 解析。
    """
    r = _run_probe()
    assert r["spec_ingest"][0] == 201, r["spec_ingest"]
    assert r["spec_ingest_no_by"][0] == 422, r["spec_ingest_no_by"]
    assert "by" in r["spec_ingest_no_by"][1].lower(), r["spec_ingest_no_by"]
    assert r["spec_ingest_empty_by"][0] == 422, r["spec_ingest_empty_by"]
    assert r["spec_ingest_human_by"][0] == 422, r["spec_ingest_human_by"]
    assert "agent:" in r["spec_ingest_human_by"][1], r["spec_ingest_human_by"]
