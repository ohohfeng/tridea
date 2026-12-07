"""8e9e82a9：App Spec 列表接口瘦身 + 真分页（八项清单 S7 残留）。

覆盖验收（任务卡 8e9e82a9）：
① GET /api/ai/specs items 不含 spec_markdown 全文（响应体瘦身）；
② 每条含 summary 纯文本（后端确定性产出，剥 markdown 标记、120 字封顶）；
③ 分页参数 page/size 生效（total 恒定、跨页集合不重叠）；
④ 详情 GET /api/ai/specs/{id} 仍保留 spec_markdown 全文；
⑤ 列表项与详情字段命名一致（snake_case 全链路，project_id 等核心字段全在）。

测试策略：与 T-48b 同款子进程隔离 harness（TRIDEA_DB_PATH 临时库，不写真实库）。
"""

import subprocess
import sys
import textwrap
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

VERIFY_SCRIPT = """
import asyncio, sys
sys.path.insert(0, r'%(root)s')
import app.models  # noqa: F401  注册模型到 Base.metadata，否则 create_all 建空库
from app.database import init_db

MD = %(md)s


async def main():
    await init_db()
    from app.main import app
    import httpx
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:
        proj = (await c.post('/api/projects', json={'name': 'SpecSlimProj'})).json()
        ids = []
        for i in range(3):
            body = {
                'name': f'测试方案{i}',
                'spec_markdown': MD,
                'tech_stack': [{'name': 'sqlite', 'registry': 'builtin'}],
                'by': 'agent:hermes-cron',
                'project_id': proj['id'],
            }
            r = await c.post('/api/ai/specs/ingest', json=body)
            assert r.status_code == 201, r.text
            ids.append(r.json()['id'])

        # ① 列表不含 spec_markdown
        r = await c.get('/api/ai/specs')
        lst = r.json()
        assert r.status_code == 200, r.text
        assert lst['total'] == 3, lst
        for it in lst['items']:
            assert 'spec_markdown' not in it, '列表项泄漏 markdown: %%s' %% sorted(it.keys())
        print('PASS 1 items 无 markdown')

        # ② summary 纯文本 + 120 封顶 + 字段一致
        it0 = lst['items'][0]
        assert it0['summary'], it0
        assert '#' not in it0['summary'] and '*' not in it0['summary'], it0['summary']
        assert len(it0['summary']) <= 121, len(it0['summary'])
        assert it0['project_id'] == proj['id'], it0
        for k in ('project_id', 'role', 'attempt_count', 'truncated', 'thread_id',
                  'user_prompt', 'status', 'created_at', 'name', 'id', 'doc_path',
                  'feasibility_score', 'combo_id', 'parent_spec_id'):
            assert k in it0, '列表项缺字段 %%s' %% k
        print('PASS 2 summary + 14 字段一致')

        # ③ 分页参数生效
        r1 = await c.get('/api/ai/specs', params={'page': 1, 'size': 2})
        r2 = await c.get('/api/ai/specs', params={'page': 2, 'size': 2})
        p1, p2 = r1.json(), r2.json()
        assert p1['total'] == 3 and p2['total'] == 3, (p1['total'], p2['total'])
        assert len(p1['items']) == 2 and len(p2['items']) == 1, (len(p1['items']), len(p2['items']))
        ids1 = {i['id'] for i in p1['items']}
        ids2 = {i['id'] for i in p2['items']}
        assert ids1.isdisjoint(ids2), '分页重叠'
        print('PASS 3 分页生效无重叠')

        # ④ 详情仍有全文
        r = await c.get('/api/ai/specs/%%s' %% ids[0])
        d = r.json()
        assert r.status_code == 200
        assert 'spec_markdown' in d and d['spec_markdown'] == MD, sorted(d.keys())
        print('PASS 4 详情保留全文')

    print('ALL PASS')

asyncio.run(main())
"""


def run_http_script() -> subprocess.CompletedProcess[str]:
    from tests.test_t48b_lock_gaps import GOOD_MD  # 复用同款完整 md（≥500 字校验）

    script = VERIFY_SCRIPT % {"root": str(BACKEND_ROOT), "md": repr(GOOD_MD)}
    import os
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        import subprocess as sp

        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "spec_slim.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)
        return sp.run(
            [PYTHON, "-c", script], cwd=BACKEND_ROOT, env=env,
            text=True, capture_output=True, check=False,
        )


def test_specs_list_slim_contract():
    proc = run_http_script()
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "ALL PASS" in proc.stdout
    for marker in ("PASS 1 items 无 markdown", "PASS 2 summary + 14 字段一致",
                   "PASS 3 分页生效无重叠", "PASS 4 详情保留全文"):
        assert marker in proc.stdout, marker
