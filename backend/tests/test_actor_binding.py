"""方案 B 第一段 / task-11：**actor 白名单 + 三模式（off / warn / enforce）**。

## 这套测试防的是什么（每条都能失败）

方案 B 的动机（`docs/plans/2026-11-15_auth-trust-face-plan.md` §4）：方案 A 的单一写令牌只挡
**匿名者**，持令牌者仍可把 `by` 自报成任何人 —— 实测生产有 **16+ 个 actor** 在写盘。本段是
**分阶段过渡版**：单 token + actor 白名单 + 三模式，先观察（warn）再收紧（enforce）。

失败模式 ↔ 对应用例：
  · `off` 模式被改坏（默认形态，绝大多数部署）→ ①逐格对照改前基线（16 格）；
  · `warn` 变成拦写（观察期把生产写全废掉）  → ②仍 200 **且** caplog 里确有 warning；
  · `enforce` 不拦（本段存在的理由消失）      → ③④⑤ 未登记 by / by≠token actor / **冒名 human**；
  · 非法配置静默降级（"以为开了闸其实没开"）  → ⑥ 三种坏配置各自**启动**即 ValueError；
  · 白名单/生效值读不回来（接入方只能翻 env） → ⑦ policy `binding` 段 + `POLICY_VERSION == "23"`；
  · 挂载范围只覆盖 task 家族（files 侧裸奔）  → ⑧ 不碰 `files.py` 也能让它的写端点 422。

## 装置口径

**子进程 + `TRIDEA_DB_PATH` 临时库 + `ASGITransport`**（照 `test_task_identity_and_claim.py` /
`test_files_write_auth.py`）：env 必须在**子进程 import 之前**设好 —— 这正是产品行为
（令牌/绑定配置是**启动期**读的，改配置要重启），也让「启动即响亮失败」可被真实观察到。
不碰生产库、不碰 8010、不发任何写请求到生产。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36 Edg/141.0.0.0")
AGENT_UA = "python-httpx/0.28.1"

#: 三个 env 名（本文件里只出现这一处字面量，其余地方一律引用常量）
MODE_ENV = "TRIDEA_ACTOR_BINDING_MODE"
ALLOW_ENV = "TRIDEA_ACTOR_ALLOWLIST"
TOKEN_ACTOR_ENV = "TRIDEA_TOKEN_ACTOR"
_BINDING_ENVS = (MODE_ENV, ALLOW_ENV, TOKEN_ACTOR_ENV)


def run_http_script(script_body: str, *, token: str | None = None,
                    extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """跑一段 ASGI 内的 HTTP 脚本（临时库；binding 相关 env **默认全清**，由用例显式给）。"""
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
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "binding.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        for name in _BINDING_ENVS:
            env.pop(name, None)
        if token is not None:
            env["TRIDEA_TOKEN"] = token
        env.update(extra_env or {})
        script = finalize(script)
        return subprocess.run([PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
                              text=True, capture_output=True, check=False)


def run_import(extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """**只 import** `app.api.tasks_ext`（不建 app、不连库）—— 观察"启动即报错"。"""
    script = (
        "import sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"  # noqa: F401
        "import app.api.tasks_ext as te\n"
        "print('IMPORT_OK', te.current_actor_binding().mode)\n"
    ) % (BACKEND_ROOT,)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    for name in _BINDING_ENVS:
        env.pop(name, None)
    env.update(extra_env)
    return subprocess.run([PYTHON, "-c", finalize(script)], cwd=BACKEND_ROOT, env=env,
                          text=True, capture_output=True, check=False)


#: 用例内共用的辅助函数（建卡走浏览器 UA：装置自己的建卡不该产出被测场景的噪声）
HELPERS = """
    async def mk(title, **kw):
        h = {'User-Agent': BROWSER_UA}
        if os.environ.get('TRIDEA_TOKEN'):
            h['X-Tridea-Token'] = os.environ['TRIDEA_TOKEN']
        r = await c.post('/api/tasks', json={'title': title} | kw, headers=h)
        assert r.status_code == 201, r.text
        return r.json()['id']

    async def actor_of(task_id):
        r = await c.get('/api/activity', params={'task_id': task_id, 'size': 1})
        items = r.json()['items']
        return items[0]['actor'] if items else None

    def H(extra=None):
        h = {'User-Agent': AGENT_UA}
        if os.environ.get('TRIDEA_TOKEN'):
            h['X-Tridea-Token'] = os.environ['TRIDEA_TOKEN']
        h.update(extra or {})
        return h

    def rec_logs():
        import logging
        recs = []
        class _H(logging.Handler):
            def emit(self, r):
                recs.append(r)
        lg = logging.getLogger('tridea.tasks_ext')
        lg.addHandler(_H())
        lg.setLevel(logging.WARNING)
        return recs
"""


# ═══════════════════════════════════════════════════════════════════════════
# ① off 模式零变化：逐格对照**改前基线**
#
# 基线来源：`X:/Workspace/temp/2026-11-17-binding/baseline-before.json`
# （改动**之前**跑的同一张矩阵，`baseline_probe.py`；本用例把 16 格缩成下面这几条承重的，
#  其余格在同族既有用例里已被钉住：test_task_identity_and_claim / test_files_write_auth）。
# ═══════════════════════════════════════════════════════════════════════════

def test_off_mode_zero_change_matrix():
    """不设任何 binding env（= 默认 off）：写行为与改前**逐格相同**（含 token 配了但没绑身份）。"""
    body = HELPERS + """
    # ── 开放模式（无 TRIDEA_TOKEN）：显式 by 照旧生效、无 by 照旧 unattributed ──
    t = await mk('off-done-noby')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'unattributed', await actor_of(t)          # 基线格 1

    t = await mk('off-done-explicit')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'agent:explicit'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'agent:explicit', await actor_of(t)        # 基线格 2

    t = await mk('off-done-human')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'human'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'human', await actor_of(t)                 # 基线格 3

    t = await mk('off-note-explicit')
    r = await c.post(f'/api/tasks/{t}/note', json={'note': 'n', 'by': 'agent:nb'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'agent:nb', await actor_of(t)              # 基线格 4

    # **任意** by（含看起来像冒名的）在 off 下照旧 200 —— 这就是"本段之前的状态"
    t = await mk('off-patch-arbitrary')
    r = await c.patch(f'/api/tasks/{t}', json={'priority': 1, 'by': 'agent:anyone'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'agent:anyone', await actor_of(t)          # 基线格 5

    # 既有 422 判据不被本段改动（非法形态仍 422，文案仍是那句）
    t = await mk('off-patch-badby')
    r = await c.patch(f'/api/tasks/{t}', json={'priority': 1, 'by': 'hermes'}, headers=H())
    assert r.status_code == 422, r.text
    assert 'agent:<name>' in str(r.json().get('detail')), r.json()         # 基线格 6

    # ── files 侧：不改 files.py 也不该有任何行为变化（404 / 业务 422 原样）──
    r = await c.post('/api/files/no-such-loc/decide', json={'action': 'keep', 'by': 'human'}, headers=H())
    assert r.status_code == 404 and r.json()['detail']['error'] == 'not_found', r.text  # 基线格 7

    r = await c.post('/api/files/decide-batch', json={'ids': [], 'action': 'keep'}, headers=H())
    assert r.status_code == 422 and r.json()['detail']['error'] == 'ids_required', r.text  # 基线格 8
"""
    expect_ok(run_http_script(body), "off 零变化")

    # 同一次对照的"配了 token 但没配 token actor"半边：actor 仍回落 human / unattributed
    body = HELPERS + """
    t = await mk('tok-done-explicit')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'agent:explicit'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'agent:explicit', await actor_of(t)

    t = await mk('tok-done-noby')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'unattributed', await actor_of(t)   # 没绑 token actor ⇒ 仍是"缺身份"

    # 依赖返回值仍是 human（`require_write_token` 的方案 A 形态一字未变）
    import app.api.tasks_ext as te
    dep = await te.require_write_token(x_tridea_token='binding-secret')
    assert dep == 'human', dep
"""
    expect_ok(run_http_script(body, token="binding-secret"), "配 token 但未绑身份 ⇒ 仍 human")


# ═══════════════════════════════════════════════════════════════════════════
# ② warn 模式：**放行** + 有 warning（观察期）
# ═══════════════════════════════════════════════════════════════════════════

def test_warn_mode_allows_but_logs_warning():
    """warn：不符的 by **仍 200**（观察期绝不拦写），但日志里必须能数出"谁不符、为什么"。"""
    body = HELPERS + """
    recs = rec_logs()

    # ① by 未登记（allowlist = agent:lead,human；发 agent:stranger）
    t = await mk('warn-unlisted')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'agent:stranger'}, headers=H())
    assert r.status_code == 200, r.text                       # ★ 放行（与 enforce 的差别就在这）
    assert await actor_of(t) == 'agent:stranger', await actor_of(t)   # 账照记

    # ② by 与 token actor 不符（token actor = agent:lead，发 human）
    t = await mk('warn-mismatch')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'human'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'human', await actor_of(t)

    # ③ 符合的请求**不该**产生 warning（否则"警告"没有信息量）
    t = await mk('warn-ok')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'agent:lead'}, headers=H())
    assert r.status_code == 200, r.text

    msgs = [x.getMessage() for x in recs if 'actor' in x.getMessage() and '绑定' in x.getMessage()]
    assert len(msgs) == 2, msgs                    # 恰好两条不符、符合者零条
    blob = '\\n'.join(msgs)
    assert 'agent:stranger' in blob, blob          # 含 by
    assert 'agent:lead' in blob, blob              # 含 token_actor
    assert 'warn' in blob, blob                    # 含模式（观察期标识）
    assert all('未登记' in m or '不符' in m for m in msgs), msgs   # 含原因
"""
    expect_ok(run_http_script(
        body, token="binding-secret",
        extra_env={MODE_ENV: "warn", ALLOW_ENV: "agent:lead,human", TOKEN_ACTOR_ENV: "agent:lead"},
    ), "warn 放行 + 有 warning")


# ═══════════════════════════════════════════════════════════════════════════
# ③ enforce 模式：拦（两种"不符"）
# ═══════════════════════════════════════════════════════════════════════════

def test_enforce_mode_rejects_unlisted_and_mismatch():
    """enforce：未登记 by ⇒ 422；by ≠ token actor ⇒ 422；**且写不落库**（这才是"拦住了"）。"""
    body = HELPERS + """
    # ① 未登记身份
    t = await mk('enf-unlisted')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'agent:stranger'}, headers=H())
    assert r.status_code == 422, (r.status_code, r.text)
    det = r.json()['detail']
    assert det['error'] == 'actor_mismatch', det
    assert det['by'] == 'agent:stranger', det
    assert 'agent:stranger' in det['message'], det          # 文案点名"你声称的是谁"
    assert '未登记' in det['message'], det

    # ② 登记过但 ≠ token actor（allowlist 含 human，但本进程令牌是 agent:lead）
    t = await mk('enf-mismatch')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'human'}, headers=H())
    assert r.status_code == 422, (r.status_code, r.text)
    det = r.json()['detail']
    assert det['error'] == 'actor_mismatch', det
    assert det['token_actor'] == 'agent:lead', det
    assert 'agent:lead' in det['message'] and 'human' in det['message'], det   # 「你的令牌属于 X，但你声称 Y」

    # ★ 两条都必须**没写进账本**（422 不是"记完再报错"）
    for tid in (t,):
        acts = (await c.get('/api/activity', params={'task_id': tid})).json()['items']
        assert [a for a in acts if a['action'] == 'done'] == [], acts
"""
    expect_ok(run_http_script(
        body, token="binding-secret",
        extra_env={MODE_ENV: "enforce", ALLOW_ENV: "agent:lead,human", TOKEN_ACTOR_ENV: "agent:lead"},
    ), "enforce 拦两种不符")


# ═══════════════════════════════════════════════════════════════════════════
# ④ enforce 模式：放行合法请求（否则闸门就是"拒绝所有写"）
# ═══════════════════════════════════════════════════════════════════════════

def test_enforce_mode_allows_registered_matching_actor():
    """登记过 + 与 token actor 逐字一致 ⇒ 200，且账本 actor 就是那个身份。"""
    body_agent = HELPERS + """
    t = await mk('enf-ok')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'agent:lead'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'agent:lead', await actor_of(t)
    # 依赖返回值 = 真身份（不再是恒 human）—— 这正是方案 B 第一段第一次兑现的契约
    import app.api.tasks_ext as te
    dep = await te.require_write_token(x_tridea_token='binding-secret')
    assert dep == 'agent:lead', dep
"""
    expect_ok(run_http_script(
        body_agent, token="binding-secret",
        extra_env={MODE_ENV: "enforce", ALLOW_ENV: "agent:lead,human", TOKEN_ACTOR_ENV: "agent:lead"},
    ), "enforce 放行 agent 令牌")

    # human 令牌：白名单里两个都在，但**令牌身份是 human** ⇒ 只有 by=human 能过
    body_human = HELPERS + """
    t = await mk('enf-human')
    r = await c.post(f'/api/tasks/{t}/note', json={'note': 'n', 'by': 'human'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'human', await actor_of(t)

    t2 = await mk('enf-human-tries-agent')
    r = await c.post(f'/api/tasks/{t2}/note', json={'note': 'n', 'by': 'agent:lead'}, headers=H())
    assert r.status_code == 422, (r.status_code, r.text)      # 登记过但 ≠ 自己令牌的身份 ⇒ 仍拒
    assert r.json()['detail']['reasons'] == ['by_mismatch_token_actor'], r.json()
"""
    expect_ok(run_http_script(
        body_human, token="binding-secret",
        extra_env={MODE_ENV: "enforce", ALLOW_ENV: "agent:lead,human", TOKEN_ACTOR_ENV: "human"},
    ), "enforce 放行 human 令牌")


# ═══════════════════════════════════════════════════════════════════════════
# ⑤ 冒名必拒（**本段存在的理由**）：agent 令牌发 by:"human"
# ═══════════════════════════════════════════════════════════════════════════

def test_impersonating_human_rejected_under_enforce():
    """agent 令牌 + `by:"human"`：off 下 200（改前现状），enforce 下 **422** —— 这就是方案 B 的判据。"""
    body_off = HELPERS + """
    t = await mk('imp-off')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'human'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'human', await actor_of(t)     # 改前：冒名成功（本段要关掉的就是它）
"""
    expect_ok(run_http_script(body_off, token="agent-secret"), "冒名在 off 下仍成功（对照）")

    body_enf = HELPERS + """
    t = await mk('imp-enf')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n', 'by': 'human'}, headers=H())
    assert r.status_code == 422, (r.status_code, r.text)
    det = r.json()['detail']
    assert det['error'] == 'actor_mismatch', det
    assert det['token_actor'] == 'agent:foo', det
    assert 'agent:foo' in det['message'], det

    # 换成自己的真身份 ⇒ 同一个请求 200（证明不是"enforce 下谁都写不了"）
    t2 = await mk('imp-enf-ok')
    r = await c.post(f'/api/tasks/{t2}/done', json={'note': 'n', 'by': 'agent:foo'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t2) == 'agent:foo', await actor_of(t2)
"""
    expect_ok(run_http_script(
        body_enf, token="agent-secret",
        extra_env={MODE_ENV: "enforce", ALLOW_ENV: "agent:foo,human", TOKEN_ACTOR_ENV: "agent:foo"},
    ), "冒名在 enforce 下必拒")


# ═══════════════════════════════════════════════════════════════════════════
# ⑥ 非法配置**启动即响亮失败**（绝不静默降级）
# ═══════════════════════════════════════════════════════════════════════════

def test_valid_config_imports_fine_control():
    """正向对照：合规配置导入成功、mode 读回正确 —— 否则"导入失败"类断言可能只是别的原因在炸。"""
    for env, expect in (
        ({}, "off"),                                                   # 默认
        ({MODE_ENV: "off"}, "off"),
        ({MODE_ENV: "warn", ALLOW_ENV: "agent:lead,human"}, "warn"),
        ({MODE_ENV: "enforce", ALLOW_ENV: "agent:lead", TOKEN_ACTOR_ENV: "agent:lead"}, "enforce"),
    ):
        proc = run_import(env)
        assert proc.returncode == 0, (env, proc.stdout, proc.stderr)
        assert f"IMPORT_OK {expect}" in proc.stdout, (env, proc.stdout, proc.stderr)


def test_invalid_mode_fails_loud_at_import():
    """MODE 不在三值内 ⇒ **import 就 ValueError**（带允许值与实际值）。"""
    proc = run_import({MODE_ENV: "typo"})
    assert proc.returncode != 0, ("非法 mode 竟然导入成功", proc.stdout)
    err = proc.stderr + proc.stdout
    assert "ValueError" in err, err
    assert "typo" in err, err                                     # 实际值
    for allowed in ("off", "warn", "enforce"):
        assert allowed in err, (allowed, err)                     # 允许值全集（照着能改）
    assert "IMPORT_OK" not in proc.stdout, proc.stdout


def test_empty_or_missing_allowlist_fails_loud():
    """`MODE != off` 但白名单为空/缺失 ⇒ 启动 ValueError（"白名单为空等于拒绝所有写"）。"""
    for env in ({MODE_ENV: "warn"},                                     # 缺失
                {MODE_ENV: "warn", ALLOW_ENV: ""},                      # 显式空
                {MODE_ENV: "warn", ALLOW_ENV: "   "},                   # 纯空白
                {MODE_ENV: "enforce", ALLOW_ENV: ""}):
        proc = run_import(env)
        assert proc.returncode != 0, ("空白名单竟然导入成功", env, proc.stdout)
        err = proc.stderr + proc.stdout
        assert "ValueError" in err, (env, err)
        assert "白名单" in err and "拒绝所有写" in err, (env, err)


def test_malformed_allowlist_entries_fail_loud():
    """空条目 / 非法 actor 条目 ⇒ 启动 ValueError（用既有 `is_valid_actor` 判）。"""
    for allow in ("agent:lead,,human",          # 空条目
                  "agent:lead,",                # 尾随逗号 ⇒ 空条目
                  "hermes",                     # 裸名（is_valid_actor 拒）
                  "agent:o'brien",              # 字符集外
                  "agent:"):                    # 缺 name
        proc = run_import({MODE_ENV: "warn", ALLOW_ENV: allow})
        assert proc.returncode != 0, ("非法条目竟然导入成功", allow, proc.stdout)
        err = proc.stderr + proc.stdout
        assert "ValueError" in err, (allow, err)
        assert "allowlist" in err.lower() or "白名单" in err, (allow, err)


def test_actor_binding_config_unit():
    """解析函数本身（进程内）：off 时不要求白名单；token actor 也过 actor 判据。"""
    import importlib

    te = importlib.import_module("app.api.tasks_ext")

    cfg = te.parse_actor_binding({})
    assert cfg.mode == "off" and cfg.allowlist == () and cfg.token_actor is None, cfg

    # off 下白名单可为空（本段不碰开放模式，也不要求这一步配置齐）
    assert te.parse_actor_binding({MODE_ENV: "off", ALLOW_ENV: ""}).mode == "off"

    cfg = te.parse_actor_binding(
        {MODE_ENV: "enforce", ALLOW_ENV: " agent:lead , human ", TOKEN_ACTOR_ENV: " agent:lead "}
    )
    assert cfg.mode == "enforce", cfg
    assert cfg.allowlist == ("agent:lead", "human"), cfg      # 去空白、保序
    assert cfg.token_actor == "agent:lead", cfg

    # 非法 token actor ⇒ ValueError（"本进程令牌对应的 actor" 也是配置值，同样不许静默降级）
    try:
        te.parse_actor_binding({MODE_ENV: "warn", ALLOW_ENV: "human", TOKEN_ACTOR_ENV: "lead"})
    except ValueError as exc:
        assert "TRIDEA_TOKEN_ACTOR" in str(exc), exc
    else:
        raise AssertionError("非法 TRIDEA_TOKEN_ACTOR 竟然被接受")


# ═══════════════════════════════════════════════════════════════════════════
# ⑦ policy `binding` 段 + 版本号
# ═══════════════════════════════════════════════════════════════════════════

def test_policy_binding_segment():
    """`/api/agent/policy` 的 `binding` 段反映**当前生效配置**（不是默认值）。"""
    body = HELPERS + """
    r = await c.get('/api/agent/policy')
    assert r.status_code == 200, r.text
    b = r.json()['binding']
    assert set(b) == {'mode', 'allowlist_size', 'token_actor_configured', 'enforced',
                      'ineffective_reason', 'known_gap'}, b
    assert b['mode'] == 'enforce', b
    assert b['allowlist_size'] == 3, b
    assert b['token_actor_configured'] is True, b
    assert b['enforced'] is True, b
    assert b['ineffective_reason'] == '', b        # 有令牌 ⇒ 真的在拦
    # 白名单**内容**不外泄成"可枚举的名单"以外的东西：这里只报 size，值不落契约（防扩散）
    assert not isinstance(b['allowlist_size'], str), b
    gap = b['known_gap']
    assert '`by`' in gap and '`actor`、`writer`' in gap, gap
    assert '`X-Actor`' in gap and '`source`' in gap and '不受自动绑定检查' in gap, gap
    assert 'TRIDEA_TOKEN_ACTOR' in gap and 'approval-batches' in gap, gap
    assert '绑定关闭' in gap and '未绑定身份' in gap, gap
"""
    expect_ok(run_http_script(
        body, token="binding-secret",
        extra_env={MODE_ENV: "enforce", ALLOW_ENV: "agent:lead,human,agent:dsh-b",
                   TOKEN_ACTOR_ENV: "agent:lead"},
    ), "policy binding（enforce）")

    body_off = HELPERS + """
    b = (await c.get('/api/agent/policy')).json()['binding']
    assert b['mode'] == 'off', b
    assert b['allowlist_size'] == 0, b
    assert b['token_actor_configured'] is False, b
    assert b['enforced'] is False, b
    assert b['ineffective_reason'] == '', b        # off 不是"失效"，是"关着"
    assert 'known_gap' in b, b          # 默认 off 也要报边界（否则读者不知道闸门形状）
"""
    expect_ok(run_http_script(body_off), "policy binding（默认 off）")


def test_policy_version_is_23():
    """本段改了对外契约（`binding` 段）⇒ `POLICY_VERSION` 必须 22→23。"""
    from app.constants import POLICY_VERSION
    from app.policy import build_policy

    assert POLICY_VERSION == "23", POLICY_VERSION   # v23 ＝ task-11（actor 绑定三模式）
    assert build_policy()["version"] == POLICY_VERSION
    assert "binding" in build_policy(), sorted(build_policy())


# ═══════════════════════════════════════════════════════════════════════════
# ⑧ 挂载范围：**不改 files.py**，它的写端点也受同一层约束
# ═══════════════════════════════════════════════════════════════════════════

def test_files_write_endpoints_gated_by_shared_dependency():
    """enforce 下 files 写端点在**业务判据之前**就 422（证明闸在共享依赖里，而非只覆盖 task 家族）。

    若有人把一致性检查只挂在 tasks 家族（而不是 `require_write_token` 这个共同依赖），
    files 侧会先走到自己的业务分支（404 not_found / 422 ids_required）⇒ 本用例红。
    """
    body = HELPERS + """
    probes = [
        ('POST', '/api/files/no-such-loc/decide', {'action': 'keep', 'by': 'human'}),
        ('POST', '/api/files/decide-batch', {'ids': [], 'action': 'keep', 'by': 'human'}),
        ('POST', '/api/files/path-rules', {'name_pattern': 'x', 'verdict': 'ask', 'by': 'human'}),
        ('POST', '/api/files/approval-batches', {'location_ids': ['x'], 'by': 'human'}),
    ]
    for method, path, payload in probes:
        r = await getattr(c, method.lower())(path, json=payload, headers=H())
        assert r.status_code == 422, (path, r.status_code, r.text)
        assert r.json()['detail']['error'] == 'actor_mismatch', (path, r.json())
    # 读端点**永不**受这层影响（读免 token 是铁律）
    r = await c.get('/api/files/roots')
    assert r.status_code == 200, r.text
"""
    expect_ok(run_http_script(
        body, token="binding-secret",
        extra_env={MODE_ENV: "enforce", ALLOW_ENV: "agent:lead", TOKEN_ACTOR_ENV: "agent:lead"},
    ), "files 写端点同样受约束")


def expect_ok(proc: subprocess.CompletedProcess[str], ctx: str = "") -> None:
    assert_ok(proc, ctx=ctx)


# ═══════════════════════════════════════════════════════════════════════════
# 复核反例轮（2026-11-17 Lead 独立复现的 3 条真缺陷）—— 每条先红后修
# ═══════════════════════════════════════════════════════════════════════════

def test_off_mode_ignores_token_actor_ledger_unchanged():
    """**反例 1**：`mode=off` + 配了 `TRIDEA_TOKEN_ACTOR` ⇒ 账本必须仍是**改前的值**。

    缺陷：修前 `require_write_token` 无论 mode 是什么都返回 token actor ⇒ off 下账本从
    `unattributed` 变成 `agent:probe`，与「off = 逐字相同」自相矛盾（复核员实测 done/note/projects 三处）。

    判据：off 模式下 `TOKEN_ACTOR` **不生效**（三模式语义必须自洽：off = 完全旧行为）。
    """
    body = HELPERS + """
    # 缺 by：改前是 unattributed ⇒ off 下必须还是 unattributed
    t = await mk('off-tokactor-done')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'unattributed', await actor_of(t)      # ★ 不是 agent:probe

    t = await mk('off-tokactor-note')
    r = await c.post(f'/api/tasks/{t}/note', json={'note': 'n'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'unattributed', await actor_of(t)

    # 依赖返回值也必须是 human（off 下不因为配了 TOKEN_ACTOR 就带身份）
    import app.api.tasks_ext as te
    dep = await te.require_write_token(x_tridea_token='binding-secret')
    assert dep == 'human', dep

    # projects 侧同口径（第 ③ 层兜底仍是 unattributed）
    r = await c.post('/api/projects', json={'name': 'off-tokactor-proj', 'repo_path': 'X:/Workspace/temp/none-x'},
                     headers={'User-Agent': AGENT_UA, 'X-Tridea-Token': 'binding-secret'})
    assert r.status_code in (200, 201, 409), r.text
"""
    expect_ok(run_http_script(
        body, token="binding-secret",
        extra_env={TOKEN_ACTOR_ENV: "agent:probe"},      # ★ 只配 TOKEN_ACTOR，mode 缺省 = off
    ), "off 下 TOKEN_ACTOR 不生效")

    # 对照：mode=warn 时它**必须**生效（否则修法就是"把功能关掉"而不是"受 mode 约束"）
    body_warn = HELPERS + """
    t = await mk('warn-tokactor-done')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'agent:probe', await actor_of(t)       # mode≠off ⇒ 真身份生效
    """
    expect_ok(run_http_script(
        body_warn, token="binding-secret",
        extra_env={MODE_ENV: "warn", ALLOW_ENV: "agent:probe", TOKEN_ACTOR_ENV: "agent:probe"},
    ), "warn 下 TOKEN_ACTOR 生效（对照）")


def test_invalid_config_fails_at_startup_not_at_request():
    """**反例 2（最严重）**：非法配置必须让**进程起不来**，而不是起得来、请求期 500。

    缺陷：修前 `parse_actor_binding` 只在第一次请求时被懒调用 ⇒ mode=typo 时
    uvicorn **正常启动**、`/api/health` 200，但 `/api/agent/policy` 与所有写端点 **500**。
    这违反「非法值必须启动即报错」（任务书 ① 的硬要求）。

    做法：真的跑一次 `uvicorn`（子进程、临时库、随机端口），断言**进程退出**且日志有 ValueError。
    """
    import socket
    import time

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "startup.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env["TRIDEA_ACTOR_BINDING_MODE"] = "typo"          # ★ 非法值
        for name in (ALLOW_ENV, TOKEN_ACTOR_ENV, "TRIDEA_TOKEN"):
            env.pop(name, None)
        proc = subprocess.run(
            [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(port), "--log-level", "info"],
            cwd=BACKEND_ROOT, env=env, text=True, capture_output=True,
            timeout=90, check=False,
        )
    out = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode != 0, (
        "★ 非法配置竟然让 uvicorn 正常退出/启动成功了 —— 启动期没有校验绑定配置", out[-2000:]
    )
    assert "ValueError" in out, out[-2000:]
    assert "typo" in out, out[-2000:]                      # 实际值
    assert "TRIDEA_ACTOR_BINDING_MODE" in out, out[-2000:]  # 变量名
    assert "Application startup failed" in out or "startup" in out.lower(), out[-2000:]


def test_agent_token_cannot_forge_human_approval_batch():
    """**反例 3**：持 agent 令牌 + **省略 by** 建批 ⇒ 批次 `created_by` **不能是 human**。

    缺陷：修前 `create_approval_batch` 用 `body.get("by") or "human"`，只拒 `agent:` 前缀 ⇒
    省略 by 就绕过「建批只允许 human」这条硬闸，伪造出 human 预批准批次（复核员实测 200）。
    方案文档 §4.4 声称此面消失，实际没消。
    """
    body = HELPERS + """
    import sqlite3, uuid
    from datetime import datetime as _dt, timedelta as _td
    from app.database import DB_PATH, async_session
    from app.models.file_scan import FileEntry, FileLocation

    # 造一个可批的 location（走 ORM，最小但合法：file_entry_id 是 NOT NULL 外键）
    async with async_session() as s:
        entry = FileEntry(
            sha256=uuid.uuid4().hex * 2, size=4, ext='.txt', category='其他',
            content_text='x', content_bytes=1, truncated=False, is_text=True,
        )
        s.add(entry); await s.flush()
        loc = FileLocation(
            file_entry_id=entry.id, host_path='X:/Workspace/temp/fake-forge-probe.txt',
            rel_path='fake-forge-probe.txt', size=4,
            mtime=1700000000.0,                      # ← Float 列（不是 datetime）
            status='indexed',
        )
        s.add(loc); await s.flush()
        loc_id = loc.id
        await s.commit()

    # ① 省略 by（只有 token）—— 修前会被兜底成 human
    r = await c.post('/api/files/approval-batches',
                     json={'location_ids': [loc_id], 'note': 'forge-probe'}, headers=H())
    assert r.status_code == 422, (
        "★ 持 agent 令牌省略 by 竟然建成了批次", r.status_code, r.text)
    assert r.json()['detail']['error'] == 'agent_forbidden', r.json()

    # ② 显式 by=human 也必须被拒
    r = await c.post('/api/files/approval-batches',
                     json={'location_ids': [loc_id], 'note': 'forge-probe2', 'by': 'human'}, headers=H())
    assert r.status_code == 422, r.text

    # ③ 库里**不能**存在任何 human 建的批次
    con = sqlite3.connect(DB_PATH)
    n = con.execute("SELECT COUNT(*) FROM dispose_approval_batches WHERE created_by='human'").fetchone()[0]
    con.close()
    assert n == 0, n
"""
    expect_ok(run_http_script(
        body, token="binding-secret",
        extra_env={MODE_ENV: "enforce", ALLOW_ENV: "agent:probe", TOKEN_ACTOR_ENV: "agent:probe"},
    ), "agent 令牌不能伪造 human 批次")


def test_enforce_without_write_token_is_not_claimed_as_enforced():
    """**反例 4**：`enforce` 但未配 `TRIDEA_TOKEN` ⇒ 检查完全不跑，policy **不能**报 `enforced: true`。

    缺陷：修前 `enforced` 只看 mode ⇒ 读者会以为冒名已被拦，实际开放模式下本层根本不跑
    （没有任何令牌身份可校验）。契约不能说谎。
    """
    body = HELPERS + """
    b = (await c.get('/api/agent/policy')).json()['binding']
    assert b['mode'] == 'enforce', b              # 配置确实是 enforce
    assert b['enforced'] is False, b              # ★ 但没有写令牌 ⇒ 实际没在拦
    assert b['ineffective_reason'], b             # 必须能读到"为什么不生效"
"""
    expect_ok(run_http_script(
        body,   # ★ 注意：不给 token
        extra_env={MODE_ENV: "enforce", ALLOW_ENV: "agent:probe"},
    ), "enforce 无令牌 ⇒ 不谎报 enforced")


# ═══════════════════════════════════════════════════════════════════════════
# ⑨ 已知边界**逐类实测**（不许只写在注释里）：缺 by 时到底记成什么
# ═══════════════════════════════════════════════════════════════════════════

def test_missing_by_records_token_identity_on_task_family():
    """tasks 家族：缺 by **不**记 unattributed，而记 `TRIDEA_TOKEN_ACTOR` 那个真身份。

    这是「token 首次真携带身份」的**下游自动兑现**（`_resolve_write_actor` 一行未改，
    因为它的兜底读的正是 `require_write_token` 的返回值）。若有人把这条兜底改回恒 human，
    本用例红 —— 那正是"方案 B 的价值被悄悄退回方案 A"。
    """
    body = HELPERS + """
    import app.api.tasks_ext as te
    t = await mk('noby-task-family')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'agent:probe', await actor_of(t)     # ★ 不是 unattributed

    # 未配 TRIDEA_TOKEN_ACTOR ⇒ 退回 unattributed（方案 A 现行为，零变化）
    """
    expect_ok(run_http_script(
        body, token="binding-secret",
        extra_env={MODE_ENV: "warn", ALLOW_ENV: "agent:probe,human",
                   TOKEN_ACTOR_ENV: "agent:probe"},
    ), "缺 by 记 token 身份（tasks 家族）")

    body_neg = HELPERS + """
    t = await mk('noby-task-family-neg')
    r = await c.post(f'/api/tasks/{t}/done', json={'note': 'n'}, headers=H())
    assert r.status_code == 200, r.text
    assert await actor_of(t) == 'unattributed', await actor_of(t)    # 未配 token actor ⇒ 照旧
    """
    expect_ok(run_http_script(body_neg, token="binding-secret"), "未配 token actor ⇒ unattributed")


def test_files_writes_use_bound_actor_when_by_is_omitted():
    """省略 by 时，文件处置仍走 agent 闸，规则记录令牌身份，关批仍需人工。"""
    body = HELPERS + """
    from app.database import DB_PATH, async_session
    from app.models.file_scan import DisposeApprovalBatch, FileEntry, FileLocation, PathRule

    name = 'bound-actor-fixture.txt'
    async with async_session() as db:
        entry = FileEntry(sha256='0' * 64, size=1, ext='.txt', is_text=True)
        db.add(entry)
        await db.flush()
        loc = FileLocation(file_entry_id=entry.id, host_path=str(DB_PATH.with_name(name)),
                           rel_path=name, size=1, mtime=1700000000.0,
                           origin_kind='user_file', status='indexed')
        batch = DisposeApprovalBatch(created_by='human', status='open')
        db.add_all([loc, batch])
        await db.flush()
        loc_id, batch_id = loc.id, batch.id
        await db.commit()

    r = await c.post(f'/api/files/{loc_id}/decide', json={'action': 'delete'}, headers=H())
    assert r.status_code == 422 and r.json()['detail']['error'] == 'not_in_approval_batch', r.text

    r = await c.post('/api/files/decide-batch', json={'ids': [loc_id], 'action': 'delete'}, headers=H())
    assert r.status_code == 207, r.text
    assert r.json()['results'][0]['detail']['error'] == 'not_in_approval_batch', r.text

    r = await c.post('/api/files/path-rules', json={'name_pattern': name, 'verdict': 'ask'}, headers=H())
    assert r.status_code == 200, r.text
    async with async_session() as db:
        rule = await db.get(PathRule, r.json()['id'])
        assert rule is not None and rule.decided_by == 'agent:probe'

    r = await c.post(f'/api/files/approval-batches/{batch_id}/close', headers=H())
    assert r.status_code == 422 and r.json()['detail']['error'] == 'agent_forbidden', r.text
"""
    expect_ok(run_http_script(
        body, token="binding-secret",
        extra_env={MODE_ENV: "enforce", ALLOW_ENV: "agent:probe", TOKEN_ACTOR_ENV: "agent:probe"},
    ), "files 缺 by 使用令牌绑定身份")


def test_project_x_actor_enforce_checks_both_writes_before_side_effects():
    body = HELPERS + """
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    r = await c.post('/api/projects', json={'name': 'project binding fixture'},
                     headers=H({'X-Actor': 'agent:lead'}))
    assert r.status_code == 201, r.text
    pid = r.json()['id']
    patch_path = f'/api/projects/{pid}'
    r = await c.patch(patch_path, json={'direction': 'original'}, headers=H())
    assert r.status_code == 200 and r.json()['direction'] == 'original', r.text

    async def snapshot():
        projects = (await c.get('/api/projects')).json()['items']
        audit = (await c.get('/api/activity')).json()['items']
        return [(p['id'], p['slug'], p['direction']) for p in projects], audit

    before = await snapshot()
    assert len(before[0]) == 1 and len(before[1]) == 2, before
    assert {(a['action'], a['actor']) for a in before[1]} == {
        ('create_project', 'agent:lead'), ('update_project', 'agent:lead')
    }, before[1]

    flushes = []
    def track_flush(*_):
        flushes.append(True)
    event.listen(Session, 'before_flush', track_flush)
    try:
        for method, path, payload in [
            ('POST', '/api/projects', {'name': 'rejected fixture'}),
            ('PATCH', patch_path, {'slug': 'rejected-fixture', 'direction': 'rejected'}),
        ]:
            r = await c.request(method, path, json=payload, headers={'X-Actor': 'human'})
            assert r.status_code == 401, r.text
            for actor, reasons in [
                ('human', {'by_mismatch_token_actor'}),
                ('agent:unknown', {'by_not_in_allowlist', 'by_mismatch_token_actor'}),
            ]:
                r = await c.request(method, path, json=payload, headers=H({'X-Actor': actor}))
                assert r.status_code == 422, r.text
                detail = r.json()['detail']
                assert detail['error'] == 'actor_mismatch' and detail['by'] == actor, detail
                assert detail['token_actor'] == 'agent:lead' and set(detail['reasons']) == reasons, detail
                assert 'X-Actor' in detail['message'], detail
            r = await c.request(method, path, json=payload, headers=H({'X-Actor': 'invalid actor'}))
            assert r.status_code == 422 and 'X-Actor 不合规' in r.json()['detail'], r.text
    finally:
        event.remove(Session, 'before_flush', track_flush)
    assert not flushes and await snapshot() == before
"""
    expect_ok(run_http_script(
        body, token="binding-secret",
        extra_env={MODE_ENV: "enforce", ALLOW_ENV: "agent:lead,human", TOKEN_ACTOR_ENV: "agent:lead"},
    ), "项目 X-Actor：只拦不一致的已验证写入")


def test_project_x_actor_warn_off_and_open_preserve_writes_and_attribution():
    body = HELPERS + """
    logs = rec_logs()
    headers = H({'X-Actor': 'human'})
    r = await c.post('/api/projects', json={'name': 'compatible project fixture'}, headers=headers)
    assert r.status_code == 201, r.text
    path = f"/api/projects/{r.json()['id']}"
    r = await c.patch(path, json={'direction': 'updated'}, headers=headers)
    assert r.status_code == 200, r.text
    assert (await c.get(path)).json()['direction'] == 'updated'
    audit = (await c.get('/api/activity')).json()['items']
    assert len(audit) == 2 and {(a['action'], a['actor']) for a in audit} == {
        ('create_project', 'human'), ('update_project', 'human')
    }, audit
    warnings = [r.getMessage() for r in logs if 'actor 绑定不符' in r.getMessage()]
    assert len(warnings) == (2 if os.environ['TRIDEA_ACTOR_BINDING_MODE'] == 'warn' else 0), warnings
    assert all('X-Actor' in msg and 'by_mismatch_token_actor' in msg for msg in warnings), warnings
"""
    for mode, token in [("warn", "binding-secret"), ("off", "binding-secret"), ("enforce", None)]:
        expect_ok(run_http_script(
            body, token=token,
            extra_env={MODE_ENV: mode, ALLOW_ENV: "agent:lead,human", TOKEN_ACTOR_ENV: "agent:lead"},
        ), f"项目 X-Actor：{mode}，已设令牌={token is not None}")
