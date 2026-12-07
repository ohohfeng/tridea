"""方案 A（真实台账只读派生视图）契约测试。

每条检查都必须能失败：写拒绝测试同时验证「同一文件用可写连接能写成功」，
否则只读守护可能只是环境本来就只读。全部离线，不联网、不读密钥、不碰真实台账。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

spec = importlib.util.spec_from_file_location("dv", SCRIPTS / "req_ledger_derived_view.py")
dv = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = dv
spec.loader.exec_module(dv)

SCHEMA = """
CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, slug TEXT);
CREATE TABLE requirement_entries (
  id INTEGER PRIMARY KEY, project_id TEXT NOT NULL, r_id TEXT, verbatim TEXT NOT NULL,
  context TEXT, source TEXT, supersedes_id TEXT, status TEXT, status_note TEXT,
  occurred_at TEXT, created_at TEXT, updated_at TEXT);
"""

P1 = "11111111-1111-1111-1111-111111111111"
P2 = "22222222-2222-2222-2222-222222222222"


def _open_rw(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.execute("INSERT INTO projects VALUES (?,?,?)", (P1, "demo-one", "demo-one"))
    con.execute("INSERT INTO projects VALUES (?,?,?)", (P2, "demo-two", "demo-two"))
    rows = [
        (1, P1, "【重复】把字幕放底部", "", "user-original", "2026-01-01", "2026-01-01"),
        (2, P1, "【重复】把字幕放底部", "", "user-original", "2026-01-02", "2026-01-02"),
        (3, P1, "【冲突】用 Docker 部署", "", "user-original", "2026-01-03", "2026-01-03"),
        (4, P1, "【冲突】不用 Docker，直接裸机", "", "user-original", "2026-01-04", "2026-01-04"),
        (5, P1, "【含糊】优化一下那个东西", "", "user-original", "2026-01-05", "2026-01-05"),
        (6, P1, "【噪声】谢谢", "", "user-original", "2026-01-06", "2026-01-06"),
        (7, P1, "独立要求：日志保留 30 天", "上下文", "user-confirmed-brief", "2026-01-07", "2026-01-07"),
        (8, P2, "【重复】封面用 1080x460", "", "user-original", "2026-01-08", "2026-01-08"),
        (9, P2, "【重复】封面用 1080x460", "", "user-original", "2026-01-09", "2026-01-09"),
        (10, P2, "独立：周报每周五发", "", "user-original", "2026-01-10", "2026-01-10"),
    ]
    for i, pid, text, ctx, src, occ, cre in rows:
        con.execute(
            "INSERT INTO requirement_entries (id, project_id, verbatim, context, source, "
            "status, occurred_at, created_at) VALUES (?,?,?,?,?, 'active', ?, ?)",
            (i, pid, text, ctx, src, occ, cre))
    con.commit()
    return con


@pytest.fixture()
def fixture_db(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "TASK_TEMP_ROOT", tmp_path.parent)
    path = tmp_path / "ledger.sqlite3"
    con = _open_rw(path)
    con.close()
    return path


@pytest.fixture()
def out_dir(tmp_path):
    return tmp_path / "out"


# ---------- 只读守护 ----------
def test_rw_connection_can_write_fixture(fixture_db):
    """前提校验：夹具库本身可写 —— 否则下面的「拒绝」可能只是环境自带只读。"""
    con = sqlite3.connect(fixture_db)
    con.execute("INSERT INTO requirement_entries (id, project_id, verbatim, status) "
                "VALUES (99, ?, 'x', 'active')", (P1,))
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM requirement_entries").fetchone()[0] == 11
    con.close()


def test_ro_authorizer_denies_every_write(fixture_db):
    log = dv.GuardLog()
    con = dv.ro_connect(fixture_db, log)
    attempts = [
        "INSERT INTO requirement_entries (id, project_id, verbatim, status) VALUES (50, '%s', 'x', 'active')" % P1,
        "UPDATE requirement_entries SET verbatim=' hacked' WHERE id=1",
        "DELETE FROM requirement_entries WHERE id=1",
        "CREATE TABLE evil (x INTEGER)",
        "DROP TABLE requirement_entries",
        "PRAGMA user_version=9",
        "PRAGMA journal_mode=WAL",
    ]
    for sql in attempts:
        with pytest.raises(sqlite3.Error):
            con.execute(sql)
    # 读仍然可用
    assert con.execute("SELECT COUNT(*) FROM requirement_entries").fetchone()[0] == 10
    assert con.execute("PRAGMA table_info(requirement_entries)").fetchall()
    con.close()
    assert len(log.denied) >= len(attempts)


def test_guard_selftest_passes_and_can_fail(tmp_path, monkeypatch):
    ok = dv.guard_selftest(tmp_path)
    assert dv.guard_ok(ok) is True
    # 变异①：只拆掉 authorizer → query_only 仍在拦，自检必须察觉（denied_actions 归零）
    def allow_all(action, arg1, arg2, dbname, trigger):
        return sqlite3.SQLITE_OK
    monkeypatch.setattr(dv, "_make_authorizer", lambda log: allow_all)
    half = dv.guard_selftest(tmp_path)
    assert dv.guard_ok(half) is False
    assert half["denied_actions"] == 0
    # 变异②：连只读连接也换掉 → 写真的成功，自检必须红（否则守护是假的）
    monkeypatch.setattr(dv, "ro_connect", lambda path, log=None: sqlite3.connect(path))
    bad = dv.guard_selftest(tmp_path)
    assert dv.guard_ok(bad) is False
    assert bad["insert"] == "NOT-DENIED"
    assert bad["delete"] == "NOT-DENIED"
    assert bad["denied_actions"] == 0


def test_row_hashes_detect_real_mutation(fixture_db):
    con = dv.ro_connect(fixture_db)
    before = dv.row_hashes(con)
    con.close()
    rw = sqlite3.connect(fixture_db)
    rw.execute("UPDATE requirement_entries SET verbatim='被改了' WHERE id=1")
    rw.commit()
    rw.close()
    con = dv.ro_connect(fixture_db)
    after = dv.row_hashes(con)
    con.close()
    assert before[1] != after[1]
    assert before[7] == after[7]


# ---------- 批次与契约 ----------
def _entries(n: int) -> list[dv.Entry]:
    return [dv.Entry(i, P1, "p", f"第{i}条要求" * 5, "", "user-original", "", "2026-01-01",
                     "active", "", "") for i in range(1, n + 1)]


def test_plan_batches_complete_and_bounded():
    entries = _entries(130)
    batches = dv.plan_batches(entries, max_entries=60, max_chars=100000)
    ids = [e.id for b in batches for e in b]
    assert sorted(ids) == list(range(1, 131))
    assert len(ids) == len(set(ids))
    assert all(len(b) <= 60 for b in batches)
    assert len(batches) == 3
    # 字符上限优先于条数
    small = dv.plan_batches(_entries(10), max_entries=60, max_chars=40)
    assert all(sum(len(e.text) for e in b) <= 40 or len(b) == 1 for b in small)


def test_validate_groups_rejects_partition_violations():
    entries = _entries(3)
    missing = {"groups": [{"ids": [1], "claim": "a", "state": "current",
                           "relation": "standalone", "flags": [], "confidence": "certain"}]}
    groups, issues = dv.validate_groups(entries, missing)
    assert issues["missing_ids"] == [2, 3]
    assert dv.partition_ok(issues) is False
    unknown = {"groups": [{"ids": [1, 2, 3, 99], "claim": "a"}]}
    _, issues2 = dv.validate_groups(entries, unknown)
    assert issues2["unknown_ids"] == [99]
    dup = {"groups": [{"ids": [1, 1, 2, 3], "claim": "a"}]}
    _, issues3 = dv.validate_groups(entries, dup)
    assert issues3["duplicate_ids"] == [1]
    assert dv.validate_groups(entries, {})[1]["missing_ids"] == [1, 2, 3]
    assert dv.validate_groups(entries, {"groups": []})[1]["missing_ids"] == [1, 2, 3]


def test_validate_groups_normalizes_language_and_quotes():
    entries = [dv.Entry(1, P1, "p", "把字幕放底部，别挡住画面", "上下文", "user-original",
                        "", "", "active", "", "")]
    parsed = {"groups": [{"ids": ["id:1"], "claim": "字幕放底部", "state": "未决",
                          "relation": "独立", "flags": "含糊", "flag_reason": "指代不明",
                          "quote": "把字幕放底部", "confidence": "确定"}]}
    groups, issues = dv.validate_groups(entries, parsed)
    assert dv.partition_ok(issues)
    g = groups[0]
    assert g["ids"] == [1]
    assert g["state"] == "unresolved" and g["relation"] == "standalone"
    assert g["flags"] == ["vague"]
    assert g["confidence"] == "needs-review"          # flags 非空强制待复核
    assert g["quote_literal"] is True
    assert any(n["field"] == "confidence" for n in g["normalizations"])


def test_validate_groups_marks_unverifiable_quote():
    entries = [dv.Entry(1, P1, "p", "原文里没有这句", "", "user-original", "", "", "active", "", "")]
    parsed = {"groups": [{"ids": [1], "claim": "x", "state": "unresolved",
                          "relation": "standalone", "flags": ["conflict"],
                          "flag_reason": "r", "quote": "模型自己编的引文", "confidence": "needs-review"}]}
    groups, _ = dv.validate_groups(entries, parsed)
    assert groups[0]["quote_literal"] is False


def test_validate_reconcile_keeps_all_flags_and_refs():
    groups = [{"ids": [1], "claim": "a", "state": "current", "relation": "standalone",
               "flags": ["conflict"], "flag_reason": "r1", "quote": "原文一", "confidence": "needs-review"},
              {"ids": [2], "claim": "b", "state": "current", "relation": "standalone",
               "flags": [], "flag_reason": None, "quote": None, "confidence": "certain"}]
    by_id = {1: dv.Entry(1, P1, "p", "原文一", "", "u", "", "", "active", "", ""),
             2: dv.Entry(2, P1, "p", "原文二", "", "u", "", "", "active", "", "")}
    parsed = {"groups": [{"group_refs": [0, 1], "claim": "合并", "state": "current",
                          "relation": "duplicate", "flags": [], "confidence": "certain"}]}
    out, issues = dv.validate_reconcile(groups, by_id, parsed)
    assert dv.partition_ok(issues)
    assert out[0]["flags"] == ["conflict"]            # 既有旗标机械并集，不静默丢
    assert out[0]["ids"] == [1, 2]
    assert out[0]["confidence"] == "needs-review"
    _, miss = dv.validate_reconcile(groups, by_id, {"groups": [{"group_refs": [0]}]})
    assert miss["missing_refs"] == [1]


# ---------- 端到端（fake） ----------
def test_fake_mode_end_to_end(fixture_db, out_dir):
    before = fixture_db.read_bytes()
    report = asyncio.run(dv.run_derived_view(fixture_db, out_dir, mode="fake"))
    after = fixture_db.read_bytes()
    assert before == after, "生产风格源库在运行期间必须逐字节不变"
    assert report["status"] == "PLUMBING-OK"
    integ = report["integrity"]
    assert integ["guard_selftest_passed"] is True
    assert integ["authorizer_denials_on_production"] == 0
    assert integ["source_existing_rows_unchanged"] is True
    assert integ["partition_complete"] is True
    assert integ["all_projects_covered"] is True
    assert integ["cross_project_violations"] == []
    assert (out_dir / dv.DERIVED_DB).is_file()
    assert (out_dir / dv.MANIFEST).is_file()
    assert (out_dir / dv.CENSUS_JSON).is_file()
    assert (out_dir / dv.CURRENT_VIEW_MD).is_file()

    t = report["census"]["totals"]
    assert t["n_entries"] == 10
    assert t["n_duplicate_groups"] == 2
    assert t["n_duplicate_entries"] == 2
    assert t["n_conflict_groups"] == 1 and t["n_conflict_entries"] == 2
    assert t["n_vague_groups"] == 1
    assert t["n_noise_groups"] == 1 and t["n_noise_entries"] == 1
    assert t["n_unassigned"] == 0
    assert t["all_input_ids_accounted"] is True
    assert t["char_saving_fraction"] is not None and 0 < t["char_saving_fraction"] < 1

    per = report["census"]["per_project"]
    assert {row["project"] for row in per.values()} == {"demo-one", "demo-two"}
    for pid, row in per.items():
        for g in row["groups"]:
            assert len(g["ids"]) >= 1

    # 派生库可独立查询：每组成员必须同项目
    con = sqlite3.connect(out_dir / dv.DERIVED_DB)
    join = con.execute(
        "SELECT COUNT(*) FROM dv_members m JOIN dv_entries e ON e.entry_id=m.entry_id "
        "JOIN dv_groups g ON g.group_key=m.group_key WHERE e.project_id<>g.project_id").fetchone()[0]
    assert join == 0
    assert con.execute("SELECT COUNT(*) FROM dv_members").fetchone()[0] == 10
    assert con.execute("SELECT COUNT(*) FROM dv_entries").fetchone()[0] == 10
    con.close()

    md = (out_dir / dv.CURRENT_VIEW_MD).read_text(encoding="utf-8")
    assert "demo-one" in md and "demo-two" in md
    # 噪声/冲突/含糊不得出现在「当前有效」清单里
    assert "谢谢" not in md and "Docker 部署" not in md


def test_out_dir_must_not_be_production(fixture_db):
    with pytest.raises(dv.DerivedViewError):
        dv.preflight(fixture_db, Path(r"X:\Workspace\tridea-data\derived"))
    with pytest.raises(dv.DerivedViewError):
        dv.preflight(Path(r"X:\Workspace\tridea-data\nope.sqlite3"), Path(r"X:\Workspace\temp"))


class _DropIdClient:
    """第一轮故意丢一个 id；hint 之后修复。"""

    def __init__(self, always: bool = False):
        self.sends = 0
        self.always = always
        self.hints = []

    async def complete(self, op, payload, *, hint=None, is_retry=False):
        assert op == "merge"
        self.sends += 1
        self.hints.append(hint)
        groups = [{"ids": [e["id"]], "claim": e["text"], "state": "current",
                   "relation": "standalone", "flags": [], "flag_reason": None,
                   "quote": None, "confidence": "certain"} for e in payload["entries"]]
        if (self.always or self.sends == 1) and len(groups) > 1:
            groups = groups[:-1]
        return {"groups": groups}, {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}


def test_repair_retry_recovers_partition(fixture_db, out_dir):
    client = _DropIdClient()
    report = asyncio.run(dv.run_derived_view(fixture_db, out_dir, mode="fake", client=client))
    assert report["status"] == "PLUMBING-OK"
    assert report["sends_total"] >= 2
    assert client.hints[1] and "完全划分" in client.hints[1]


def test_repair_failure_raises_contract_error(fixture_db, out_dir):
    client = _DropIdClient(always=True)
    with pytest.raises(dv.ContractError):
        asyncio.run(dv.run_derived_view(fixture_db, out_dir, mode="fake", client=client))


def test_census_totals_sum_per_project(fixture_db, out_dir):
    report = asyncio.run(dv.run_derived_view(fixture_db, out_dir, mode="fake"))
    t = report["census"]["totals"]
    per = report["census"]["per_project"].values()
    for key in ("n_entries", "n_groups", "n_conflict_groups", "n_vague_groups", "n_noise_groups",
                "n_superseded_entries", "current_chars"):
        assert sum(row[key] for row in per) == t[key], key
    assert len(report["census"]["conflicts"]) == t["n_conflict_groups"]
    assert len(report["census"]["vague"]) == t["n_vague_groups"]
    assert len(report["census"]["noise"]) == t["n_noise_groups"]


def test_store_import_and_incremental(fixture_db, tmp_path):
    """持久派生库：导入一次 run → 新增条目后 changed-only 只重算该项目 → 再跑 UP-TO-DATE。"""
    sdir = tmp_path / "store"
    out1 = tmp_path / "run1"
    rep1 = asyncio.run(dv.run_derived_view(fixture_db, out1, mode="fake",
                                           store_dir=sdir, allow_fake_store=True))
    assert rep1["store_write"]["projects_written"] == 2
    con = dv.store.open_store(sdir)
    assert dv.store.store_summary(con)["groups"] == rep1["census"]["totals"]["n_groups"]
    assert dv.store.store_summary(con)["members"] == 10
    p1_keys = {g["group_key"] for g in dv.store.latest_groups(con)[P1]}
    con.close()

    rw = sqlite3.connect(fixture_db)
    rw.execute("INSERT INTO requirement_entries (id, project_id, verbatim, context, source, "
               "status, created_at) VALUES (11, ?, '新增：封面改用 4K', '', 'user-original', "
               "'active', '2026-02-01')", (P2,))
    rw.commit()
    rw.close()

    # 导入路径（不调模型）也应可复现同一批组
    other = tmp_path / "store_imported"
    con = dv.store.open_store(other)
    imported = dv.store.import_run_dir(con, out1)
    assert imported["projects_written"] == 2 and imported["groups_written"] == rep1["census"]["totals"]["n_groups"]
    con.close()

    rep2 = asyncio.run(dv.run_derived_view(fixture_db, tmp_path / "run2", mode="fake",
                                           store_dir=sdir, changed_only=True, allow_fake_store=True))
    assert list(rep2["projects"].keys()) == [P2]
    assert rep2["census"]["totals"]["n_entries"] == 4   # demo-two: 3 + 1
    con = dv.store.open_store(sdir)
    latest = dv.store.latest_groups(con)
    assert {g["group_key"] for g in latest[P1]} == p1_keys      # 未变化项目原样保留
    assert dv.store.project_last_max(con)[P2] == 11
    assert dv.store.project_last_max(con)[P1] == 7
    con.close()

    rep3 = asyncio.run(dv.run_derived_view(fixture_db, tmp_path / "run3", mode="fake",
                                           store_dir=sdir, changed_only=True, allow_fake_store=True))
    assert rep3["status"] == "UP-TO-DATE" and rep3["sends_total"] == 0


def test_fake_mode_cannot_pollute_store(fixture_db, tmp_path):
    with pytest.raises(dv.DerivedViewError):
        asyncio.run(dv.run_derived_view(fixture_db, tmp_path / "o", mode="fake",
                                        store_dir=tmp_path / "store"))


def _mk_entry(eid: int, pid: str = P2, text: str = "新要求") -> "dv.Entry":
    return dv.Entry(id=eid, project_id=pid, project="demo-two", text=text, context="",
                    source="user-original", occurred_at="", created_at="2026-02-01",
                    status="active", supersedes_id="", r_id="")


def _store_groups(sdir) -> dict[str, list[dict]]:
    con = dv.store.open_store(sdir)
    out = dv.store.latest_groups(con)
    con.close()
    return out


def test_warm_start_preserves_untouched_prior_groups(fixture_db, tmp_path):
    """+1 条新条目：未受影响的旧组必须逐字段原样保留，新条目自成一组。"""
    sdir = tmp_path / "store"
    asyncio.run(dv.run_derived_view(fixture_db, tmp_path / "run1", mode="fake",
                                    store_dir=sdir, allow_fake_store=True))
    before = _store_groups(sdir)[P2]
    assert [g["ids"] for g in before] == [[8, 9], [10]]

    rw = sqlite3.connect(fixture_db)
    rw.execute("INSERT INTO requirement_entries (id, project_id, verbatim, context, source, "
               "status, created_at) VALUES (11, ?, '新增：封面改用 4K', '', 'user-original', "
               "'active', '2026-02-01')", (P2,))
    rw.commit()
    rw.close()

    rep = asyncio.run(dv.run_derived_view(fixture_db, tmp_path / "run2", mode="fake",
                                          changed_only=True, store_dir=sdir,
                                          allow_fake_store=True))
    assert rep["projects"][P2]["warm"] is True
    after = _store_groups(sdir)[P2]
    assert [g["ids"] for g in after] == [[8, 9], [10], [11]]
    for g_before, g_after in zip(before, after):
        for k in ("claim", "state", "relation", "flags", "flag_reason", "quote",
                  "quote_literal", "confidence", "ids"):
            assert g_after[k] == g_before[k], k


def test_warm_start_attaches_new_entry_and_keeps_flags(fixture_db, tmp_path):
    """新条目并入 prior 组：ids = 旧成员 ∪ 新 id；旧 flags/quote 不丢。"""
    sdir = tmp_path / "store"
    asyncio.run(dv.run_derived_view(fixture_db, tmp_path / "run1", mode="fake",
                                    store_dir=sdir, allow_fake_store=True))
    prior_p1 = _store_groups(sdir)[P1]
    vague_idx = next(i for i, g in enumerate(prior_p1) if g["flags"] == ["vague"])
    old_ids = prior_p1[vague_idx]["ids"]

    rw = sqlite3.connect(fixture_db)
    rw.execute("INSERT INTO requirement_entries (id, project_id, verbatim, context, source, "
               "status, created_at) VALUES (11, ?, ?, '', 'user-original', 'active', "
               "'2026-02-01')", (P1, f"【并入】{vague_idx} 明确：改第 3 节的『那个东西』"))
    rw.commit()
    rw.close()

    asyncio.run(dv.run_derived_view(fixture_db, tmp_path / "run2", mode="fake",
                                    changed_only=True, store_dir=sdir, allow_fake_store=True))
    after = _store_groups(sdir)[P1]
    merged = next(g for g in after if 11 in g["ids"])
    assert sorted(merged["ids"]) == sorted(old_ids + [11])
    assert merged["flags"] == ["vague"]          # 旧旗标机械保留
    assert merged["confidence"] == "needs-review"
    assert merged["quote_literal"] is True
    untouched = [g for g in after if 11 not in g["ids"]]
    assert len(untouched) == len(prior_p1) - 1


def test_validate_warm_contract_can_fail():
    prior = [{"group_key": "k0", "ids": [1, 2], "claim": "旧要求", "state": "current",
              "relation": "standalone", "flags": ["vague"], "flag_reason": "指代不明",
              "quote": "旧要求", "quote_literal": True, "confidence": "needs-review"}]
    new = [_mk_entry(3, P1, "新条目")]
    text = {1: "旧要求", 2: "旧要求", 3: "新条目"}

    # 缺新 id → partition 失败
    groups, issues = dv.validate_warm(prior, new, {"groups": []}, text)
    assert issues["missing_ids"] == [3] and not dv.partition_ok(issues)

    # 引用不存在的 prior → 失败
    _, issues = dv.validate_warm(prior, new, {"groups": [
        {"prior_refs": [9], "ids": [3], "claim": "x"}]}, text)
    assert issues["unknown_refs"] and not dv.partition_ok(issues)

    # 重复列出 prior id → 机械归一，不算错；prior 成员不重复
    groups, issues = dv.validate_warm(prior, new, {"groups": [
        {"prior_refs": [0], "ids": [1, 3], "claim": "旧要求 v2",
         "flags": [], "confidence": "certain"}]}, text)
    assert dv.partition_ok(issues)
    assert groups[0]["ids"] == [1, 2, 3]
    assert any(n["field"] == "ids" for n in issues["normalizations"])


def test_projects_filter_and_dry_plan(fixture_db, out_dir):
    report = asyncio.run(dv.run_derived_view(fixture_db, out_dir, mode="fake",
                                             projects_filter=["demo-two"]))
    assert report["census"]["totals"]["n_entries"] == 3
    assert list(report["census"]["per_project"].values())[0]["project"] == "demo-two"
    assert report["integrity"]["partition_complete"] is True