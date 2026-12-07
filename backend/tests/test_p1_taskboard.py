"""P1 taskboard: projects/tasks CRUD smoke + Settings credential security.

Each test runs a subprocess against its own temp DB (same isolation pattern as
test_combo_source_job_idempotency.py), so module-level engine binding in the
pytest process is never polluted.
"""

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


def run_script(script_body: str) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"  # noqa: F401  (register all models for create_all)
        "from app.database import async_session, engine, init_db\n"
        "async def main():\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(script_body.strip()), "    ")
        + "\n"
        "    await engine.dispose()\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "p1.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def test_projects_tasks_crud_and_filters():
    body = textwrap.dedent(
        """
        from app.api.projects import create_project, get_project, list_projects, update_project
        from app.api.tasks import create_task, get_task, list_tasks, update_task
        from app.schemas.project import ProjectCreate, ProjectUpdate
        from app.schemas.task import TaskCreate, TaskUpdate
        from pydantic import ValidationError

        # 卡 d50be7be（批A）：list_projects / list_tasks 现在第一个参数是 `request`
        # （未声明 query 参数守卫）。本测试直调函数、不经 HTTP，故传一个空请求桩 ——
        # 桩必须真的能回答 `query_params`，否则守卫会 AttributeError（那不是守卫的错，
        # 是"直调端点"这种写法在加了 Request 形参后必须显式提供环境）。
        class _NoQuery:
            # 最小请求桩：无任何 query 参数（= 合法调用）。
            # ⚠️ 这里**不能**写三引号 docstring —— 本段整体在一个 textwrap.dedent 的
            #    三引号字符串里，内层三引号会把外层字符串提前闭合（实测 SyntaxError）。
            query_params: dict = {}

        REQ = _NoQuery()

        # init_db 二次调用 = 空库幂等（验收 2）
        await init_db()

        async with async_session() as db:
            # 新建 project → 列表可见（验收 5）
            alpha = await create_project(ProjectCreate(name="Alpha", status="active", completion=0.1), db)
            assert alpha.name == "Alpha" and alpha.slug == "alpha"
            assert alpha.status == "active"

            # slug 冲突自动加后缀
            alpha2 = await create_project(ProjectCreate(name="Alpha"), db)
            assert alpha2.slug == "alpha-2"

            listing = await list_projects(REQ, db=db)
            assert listing.total == 2
            names = {p.name for p in listing.items}
            assert names == {"Alpha"}

            # PATCH 改 status/completion → 详情一致（验收 5）
            updated = await update_project(
                alpha.id,
                ProjectUpdate(status="blocked", completion=0.42),
                db,
            )
            assert updated.status == "blocked" and abs(updated.completion - 0.42) < 1e-9
            detail = await get_project(alpha.id, db)
            assert detail.status == "blocked" and abs(detail.completion - 0.42) < 1e-9

            # 白名单校验：非法 status / completion 越界被拒（验收要点）
            try:
                ProjectCreate(name="Bad", status="bogus")
                raise AssertionError("bogus status must be rejected")
            except ValidationError:
                pass
            try:
                TaskCreate(title="t", status="bogus")
                raise AssertionError("bogus task status must be rejected")
            except ValidationError:
                pass
            try:
                TaskCreate(title="t", priority=7)
                raise AssertionError("priority>3 must be rejected")
            except ValidationError:
                pass

            # task: project_id 可空 + 按 project/status 过滤（验收 5）
            # 卡 R-20261001-14：`create_task` 现在第一个位置参数是 `response`（用于回警告头）。
            # 直调端点函数时必须给一个能收头的桩。
            class _Resp:
                headers: dict = {}

            RESP = _Resp()
            t1 = await create_task(
                TaskCreate(title="归 Alpha", project_id=alpha.id, status="doing", priority=2),
                RESP,
                db,
            )
            t2 = await create_task(
                TaskCreate(title="未归类", project_id=None, status="inbox",
                           depends_on=[t1.id], evidence=[{"type": "note", "id": "n1"}]),
                db=db,
                response=RESP,
            )
            assert t2.project_id is None

            by_project = await list_tasks(REQ, db=db, project_id=alpha.id)
            assert by_project.total == 1 and by_project.items[0].title == "归 Alpha"

            by_status = await list_tasks(REQ, db=db, status="doing")
            assert by_status.total == 1 and by_status.items[0].id == t1.id

            unassigned = await list_tasks(REQ, db=db, project_id="")
            assert unassigned.total == 1 and unassigned.items[0].id == t2.id

            # 显式置空 project_id 归位未归类（PATCH 可空）
            moved = await update_task(t1.id, TaskUpdate(project_id=None), db)
            assert moved.project_id is None
            now_unassigned = await list_tasks(REQ, db=db, project_id="")
            assert now_unassigned.total == 2

            # JSON 列 roundtrip
            got = await get_task(t2.id, db)
            assert got.depends_on == [t1.id]
            assert got.evidence == [{"type": "note", "id": "n1"}]
            print("P1-CRUD-OK")
        """
    )
    result = run_script(body)
    assert result.returncode == 0, result.stderr
    assert "P1-CRUD-OK" in result.stdout


def test_settings_key_masking_and_put_semantics():
    body = textwrap.dedent(
        """
        from app.api.settings import get_schedule_config, update_schedule_config
        from app.models.settings import ScheduleConfig
        from app.schemas.settings import ScheduleConfigUpdate
        from sqlalchemy import select

        # 卡 d50be7be（批A）：GET /api/settings/schedule 现在第一个参数是 request。
        # 直调函数时必须给一个能回答 query_params 的桩（无 query 参数 = 合法调用）。
        class _NoQuery2:
            query_params: dict = {}

        REQ = _NoQuery2()

        async with async_session() as db:
            # PUT 真实 key（验收 7：传值才替换）；探针值运行时生成，尾号 1234 供掩码断言
            mask_probe = os.urandom(6).hex() + "1234"
            resp = await update_schedule_config(
                ScheduleConfigUpdate(
                    enabled=False,
                    chat_base_url="https://example.com/v1",
                    chat_api_key=mask_probe,
                    embed_api_key="",
                ),
                db,
            )
            assert resp.has_chat_api_key is True
            assert resp.chat_api_key == ""  # 不再回传完整 key
            assert resp.chat_api_key_hint == "****1234"

            # GET 同样掩码
            got = await get_schedule_config(REQ, db)
            assert got.chat_api_key == ""
            assert got.has_chat_api_key is True
            assert got.chat_api_key_hint.endswith("1234")
            dumped = got.model_dump()
            assert mask_probe not in str(dumped)
            assert got.has_embed_api_key is False and got.embed_api_key_hint == ""

            # PUT 空 key = 不修改原值（验收 7）
            resp2 = await update_schedule_config(
                ScheduleConfigUpdate(
                    enabled=True,
                    chat_base_url="https://example.com/v1",
                    chat_api_key="",
                    embed_api_key="",
                ),
                db,
            )
            assert resp2.has_chat_api_key is True and resp2.chat_api_key_hint.endswith("1234")

            # DB 原文未被空 key 覆盖
            row = await db.scalar(select(ScheduleConfig).limit(1))
            assert row.chat_api_key == mask_probe

            # 换新 key → 替换旧值；探针值运行时生成，尾号 9999 供 hint 断言
            replacement_probe = os.urandom(6).hex() + "9999"
            resp3 = await update_schedule_config(
                ScheduleConfigUpdate(
                    enabled=True,
                    chat_base_url="https://example.com/v1",
                    chat_api_key=replacement_probe,
                    embed_api_key="",
                ),
                db,
            )
            assert resp3.chat_api_key_hint.endswith("9999")
            row = await db.scalar(select(ScheduleConfig).limit(1))
            assert row.chat_api_key == replacement_probe
            print("P1-SETTINGS-OK")
        """
    )
    result = run_script(body)
    assert result.returncode == 0, result.stderr
    assert "P1-SETTINGS-OK" in result.stdout
