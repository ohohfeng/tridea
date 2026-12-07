"""谱系完整性只读校验（scripts/check_lineage_integrity.py）的守卫。

**必须含负向对照**（卡 fd8aa1e9 的防复发）：
  · 干净夹具库 ⇒ 退出码 **0**（全绿）；
  · **人为造一个悬空父** ⇒ 脚本**必须报错且退出码非 0**，且 JSON 里点出是 dangling_parents。
「永远通过」的断言等于没有守卫 —— 所以两组都跑，且断言的是**退出码 + 违规项名**（不是「有没有输出」）。

harness：子进程 + `TRIDEA_DB_PATH` 临时库（**绝不碰 8010 生产库**）；造库走 `init_db()`（真 schema），
插行为最小 SQL（只为制造拓扑，不测写入路径）；子进程脚本走 `_subproc_harness` 的 compile + 哨兵双防线。
"""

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
SCRIPT = "scripts.check_lineage_integrity"
DANGLING_PARENT = "ca611971-0000-0000-0000-000000000000"

_DB_BODY = '''
    import asyncio
    import sqlite3

    import app.models  # noqa: F401
    from app.database import init_db

    COLS = ("(id, node_type, source_ref, project_id, root_id, parent_id, title, actor, note, "
            "branch_label, depth, is_mainline, status, merged_from, created_at)")

    async def main():
        await init_db()
        con = sqlite3.connect(os.environ['TRIDEA_DB_PATH'])
        rows = [
            ('m1', 'complete', None, None, 'm1', None, 't1', 'agent:x', '', '', 0, 1, 'active', '[]', '2026-09-01T00:00:00'),
            ('m2', 'complete', None, None, 'm1', 'm1', 't2', 'agent:x', '', '', 1, 1, 'active', '[]', '2026-09-02T00:00:00'),
            ('m3', 'complete', None, None, 'm1', 'm2', 't3', 'agent:x', '', '', 2, 1, 'active', '[]', '2026-09-03T00:00:00'),
            ('b1', 'reject', None, None, 'm1', 'm2', 'b', 'agent:x', '', '', 2, 0, 'rejected', '[]', '2026-09-04T00:00:00'),
        ]
        if os.environ.get('MAKE_DANGLING') == '1':
            # fd8aa1e9 的现场形态：父已被删、子还指着它
            rows.append(('orphan1', 'complete', None, None, 'm1', os.environ['DANGLING_PARENT'],
                         'o1', 'agent:x', '', '', 3, 0, 'active', '[]', '2026-09-05T00:00:00'))
            rows.append(('orphan2', 'complete', None, None, 'm1', 'orphan1',
                         'o2', 'agent:x', '', '', 4, 0, 'active', '[]', '2026-09-06T00:00:00'))
        if os.environ.get('MAKE_PLACEHOLDER') == '1':
            # 老板实报形态：夹具填充串（丙丙丙…）。① 节点 note（title 非空 ⇒ 只触发占位违规，
            # 不触发"空标题"告警，两条判据互不串味）；② 空标题 + 长 note（正文、非重复串
            # ⇒ 只触发告警）；③ 一张卡的 completed_note 同串（证明 tasks 列也被扫）。
            rows.append(('ph1', 'complete', None, None, 'm1', 'm2', '有标题', 'agent:x',
                         '丙' * 200, '', 2, 0, 'active', '[]', '2026-09-07T00:00:00'))
            rows.append(('et1', 'complete', None, None, 'm1', 'm2', '', 'agent:x',
                         'abcdefghij' * 12, '', 3, 0, 'active', '[]', '2026-09-08T00:00:00'))
        con.executemany('INSERT INTO lineage_nodes ' + COLS + ' VALUES (' + ','.join(['?'] * 15) + ')', rows)
        if os.environ.get('MAKE_PLACEHOLDER') == '1':
            # tasks 的 NOT NULL 列都要给（detail/depends_on/evidence/risk/risk_level 在库里是 NOT NULL）
            con.execute(
                "INSERT INTO tasks (id, title, detail, status, priority, depends_on, source, evidence,"
                " risk, risk_level, completed_note, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ('t-ph', '夹具卡', '', 'done', 3, '[]', 'human', '[]', '', 'low', '丙' * 200,
                 '2026-09-07T00:00:00', '2026-09-07T00:00:00'),
            )
        con.commit()
        con.close()
        print('DB_READY')

    asyncio.run(main())
    print(SENTINEL)
'''


def _make_db(kind: str) -> str:
    """在临时目录造夹具库，返回 db 路径。kind ∈ {'clean', 'dangling-parent', 'placeholder'}。

    clean：主线段 m1→m2→m3（皆 is_mainline）+ 挂在 m2 下的分支 b1（非主线、rejected）。
    dangling-parent：同上 + 一个 parent_id 指向**不存在节点**的节点（及其子）——
    这正是 fd8aa1e9 现场形态（删父不查子引用）；它同时让这些节点「非主线且归不进任何分支」
    ⇒ unassigned > 0（与生产事故的 41 同因）。
    """
    tmp = tempfile.mkdtemp(prefix="lineage-integrity-")
    db = str(Path(tmp) / "fixture.db")
    script = (
        "import os, sys\n"
        "sys.path.insert(0, r'" + str(BACKEND_ROOT) + "')\n"
        "sys.path.insert(0, r'" + str(TESTS_DIR) + "')\n"
        "from _subproc_harness import SENTINEL\n"
        + bodyscript(_DB_BODY, strict=True)
        + "\n"
    )
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = db
    env["PYTHONPATH"] = os.pathsep.join([str(BACKEND_ROOT), str(TESTS_DIR)])
    env["MAKE_DANGLING"] = "1" if kind == "dangling-parent" else "0"
    env["MAKE_PLACEHOLDER"] = "1" if kind == "placeholder" else "0"
    env["DANGLING_PARENT"] = DANGLING_PARENT
    proc = subprocess.run([PYTHON, "-c", finalize(script)], cwd=str(BACKEND_ROOT), env=env,
                          text=True, capture_output=True, check=False)
    assert_ok(proc, ctx="造夹具库 " + kind)
    assert "DB_READY" in proc.stdout, proc.stdout
    return db


def _run_checker(db: str, *extra: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_DB_PATH", None)          # 显式 --db 优先，避免环境变量干扰判据
    return subprocess.run(
        [PYTHON, "-m", SCRIPT, "--db", db, *extra],
        cwd=str(BACKEND_ROOT), env=env, text=True, capture_output=True, check=False,
    )


# ───────────────────────── ① 干净库 ⇒ 退出码 0（正面对照）─────────────────────────

def test_clean_fixture_exits_zero_with_all_checks_ok():
    db = _make_db("clean")
    proc = _run_checker(db, "--json")
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    data = json.loads(proc.stdout)
    assert data["ok"] is True, data
    assert data["violations"] == [], data["violations"]
    for name, chk in data["checks"].items():
        assert chk["ok"] is True, (name, chk)
    assert data["checks"]["dangling_parents"]["count"] == 0
    assert data["checks"]["unassigned_mainline_count"]["value"] == 0
    seg = data["checks"]["mainline_segments"]
    assert seg["segments"] == seg["chain_heads"]


# ───────────────────────── ② 悬空父 ⇒ 必须非零退出（负向对照）─────────────────────────

def test_dangling_parent_makes_it_fail_loud():
    """fd8aa1e9 的现场形态：删了父、没查子引用 ⇒ 脚本必须**报错且退出码非 0**。"""
    db = _make_db("dangling-parent")
    proc = _run_checker(db, "--json")
    assert proc.returncode != 0, ("悬空父却退出 0 —— 这是假绿", proc.stdout)
    assert proc.returncode == 1, proc.returncode
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert "dangling_parents" in data["violations"]

    dp = data["checks"]["dangling_parents"]
    assert dp["count"] == 1, dp
    item = dp["items"][0]
    assert item["node_id"] == "orphan1"
    assert item["parent_id"] == DANGLING_PARENT
    assert item["expected"] and item["actual"]          # 期望/实际都要有，便于贴卡

    # 同因的下游症状：非主线却归不进任何分支（生产事故里是 41）
    assert data["checks"]["unassigned_mainline_count"]["value"] > 0, data["checks"]


def test_dangling_parent_is_visible_in_human_output():
    """人读形态要能直接贴进卡：违规明细里必须出现 node id 与期望/实际。"""
    db = _make_db("dangling-parent")
    proc = _run_checker(db)
    assert proc.returncode == 1
    out = proc.stdout
    assert "悬空父" in out and "FAIL" in out
    assert "orphan1" in out and DANGLING_PARENT in out
    assert "有违规" in out and "退出码 1" in out


def test_missing_db_is_usage_error_not_pass():
    """跑不起来 ≠ 通过：库不存在 ⇒ 退出码 2（不是 0）。"""
    proc = _run_checker(str(Path(tempfile.mkdtemp()) / "nope.db"))
    assert proc.returncode == 2, (proc.returncode, proc.stdout, proc.stderr)
    assert "用法/IO 错误" in proc.stderr


# ───────────────── ④ 占位/夹具文本残留（违规）+ 空标题长 note（告警）─────────────────

def test_placeholder_residue_is_violation_and_empty_title_is_warning():
    """老板 2026-10-01 实报形态：夹具填充串（丙丙丙…）⇒ **违规**；空标题+长 note ⇒ **告警**。"""
    db = _make_db("placeholder")
    proc = _run_checker(db, "--json")
    assert proc.returncode == 1, ("占位残留却退出 0 —— 假绿", proc.stdout)
    data = json.loads(proc.stdout)
    assert "placeholder_text" in data["violations"], data["violations"]

    ph = data["checks"]["placeholder_text"]
    assert ph["count"] == 2, ph            # 节点 note 1 条 + 卡 completed_note 1 条
    by_table = {(i["table"], i["column"]): i for i in ph["items"]}
    assert ("lineage_nodes", "note") in by_table
    assert ("tasks", "completed_note") in by_table
    item = by_table[("lineage_nodes", "note")]
    assert item["id"] == "ph1"
    assert item["run"] >= 12 and item["share"] >= 0.6
    assert item["head"] and item["length"] == 200
    # 判据必须**不误报**正常文本：另一条 et1 的 note 是 'abcdefghij'×12（无长串）⇒ 不在违规里
    assert all(i["id"] != "et1" for i in ph["items"]), ph["items"]

    # 形态统计**默认不在输出/json 里**（Lead 裁决：它是常态、不是缺陷判据）⇒ 要 --verbose 才看得到
    assert "warnings" not in data, data.get("warnings")
    proc_v = _run_checker(db, "--json", "--verbose")
    assert proc_v.returncode == 1
    warn = json.loads(proc_v.stdout)["warnings"]["empty_title_long_note"]
    assert warn["count"] == 1, warn
    assert warn["items"][0]["node_id"] == "et1"
    assert warn["items"][0]["note_length"] == 120


def test_clean_db_has_no_placeholder_and_no_warning():
    db = _make_db("clean")
    proc = _run_checker(db, "--json")
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    data = json.loads(proc.stdout)
    assert data["checks"]["placeholder_text"]["count"] == 0
    assert "warnings" not in data                    # 默认连统计键都不出现
    proc_v = _run_checker(db, "--json", "--verbose")
    assert proc_v.returncode == 0
    assert json.loads(proc_v.stdout)["warnings"]["empty_title_long_note"]["count"] == 0


def test_placeholder_rule_does_not_flag_normal_text():
    """判据自身的边界（防误报）：分隔线 / 缩进 / 正常中文都不该命中。"""
    from scripts.check_lineage_integrity import _longest_run_and_share

    for text in ["------", "    indented code", "正常的一段决策理由，没有长重复串。", "aaaaaaaaaaa"]:
        run, share = _longest_run_and_share(text)
        assert not (run >= 12 and share >= 0.6), (text, run, share)

    run, share = _longest_run_and_share("丙" * 200)
    assert run == 200 and share == 1.0


# ───────────────────────── ③ 纯函数层（无 IO，快）─────────────────────────

def test_check_functions_on_synthetic_nodes():
    from scripts.check_lineage_integrity import check_dangling_parents, check_mainline_segments

    nodes = [
        {"id": "a", "parent_id": None, "is_mainline": True},
        {"id": "b", "parent_id": "a", "is_mainline": True},
        {"id": "c", "parent_id": "b", "is_mainline": False},
        {"id": "d", "parent_id": "ghost", "is_mainline": True},
    ]
    assert [x["node_id"] for x in check_dangling_parents(nodes)] == ["d"]

    seg = check_mainline_segments(nodes)
    # 主线节点 a / b / d；a 是链头；d 的父不存在 ⇒ 也是链头 ⇒ 2 段、2 链头（自洽）
    assert seg["mainline_nodes"] == 3
    assert seg["chain_heads"] == 2 and seg["segments"] == 2
    assert seg["violations"] == []

    # 环：x 的父是 y、y 的父是 x ⇒ 两者都不在任何链头下 ⇒ 不可达 ⇒ 违规
    cyclic = [
        {"id": "x", "parent_id": "y", "is_mainline": True},
        {"id": "y", "parent_id": "x", "is_mainline": True},
    ]
    seg2 = check_mainline_segments(cyclic)
    assert seg2["violations"], seg2
    assert all(v["actual"] for v in seg2["violations"])


def test_run_checks_reports_violation_names():
    from scripts.check_lineage_integrity import run_checks

    nodes = [
        {"id": "a", "node_type": "complete", "source_ref": None, "project_id": None, "root_id": "a",
         "parent_id": None, "title": "t", "branch_label": "", "depth": 0, "is_mainline": True,
         "status": "active", "merged_from": [], "created_at": "2026-09-01T00:00:00"},
        {"id": "z", "node_type": "complete", "source_ref": None, "project_id": None, "root_id": "a",
         "parent_id": "ghost", "title": "t", "branch_label": "", "depth": 1, "is_mainline": False,
         "status": "active", "merged_from": [], "created_at": "2026-09-02T00:00:00"},
    ]
    r = run_checks(nodes, {})
    assert r["checks"]["dangling_parents"]["ok"] is False
    assert r["checks"]["unassigned_mainline_count"]["value"] == 1
    # 覆盖守恒仍成立（分支 0 + 主线 1 + unassigned 1 == 2）
    assert r["checks"]["coverage_conservation"]["ok"] is True
