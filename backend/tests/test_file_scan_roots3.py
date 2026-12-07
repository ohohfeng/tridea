"""批次 2 完善（卡 2c50f95d）：glob 消费 / 嵌套·别名根防线 / SCAN_BASE 缝守卫 / 变异自检。

对应 tridea 卡 2c50f95d（文件巡检完善批次 2，承接 c0eec5ac）。隔离纪律与
test_file_scan_multiroot.py 相同：全部走子进程 + `TRIDEA_DB_PATH` 临时库
（X:/Workspace/temp/2026-11-14-req-derived-batch4/pytest/<label>/）+ 原生模式为主
（pop TRIDEA_HOST_PREFIX / TRIDEA_FILE_SCAN_BASE；S1 显式用缝并自证守卫）。
不碰生产库、不打 8010、不 git 提交。

用例分工：
- G1  include 命中/不命中 + exclude（含经 PATCH 管理面改 glob 的契约）+ 空 include="**/*"
- G2  默认值零行为变化（负向对照：计数=夹具硬编码值）+ 兄弟根不被防线误伤
- N1  嵌套根跳过（两个方向：代表根=父根 / 代表根=子根，防线三 look-ahead）
- N2  junction 别名根单遍历（mklink /J 建在 temp，cmd /c rmdir 摘链，绝不递归穿透）
- S1  TRIDEA_FILE_SCAN_BASE 缝守卫 warning：正向恰一条 + 单根/env 摘除两负向
- M3  变异：include 过滤失效 ⇒ G1 红（glob 判据可失败）
- M4  变异：防线三失效 ⇒ N2 红（单遍历判据可失败）
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

sys.path.insert(0, str(BACKEND_ROOT))

#: 任务卡指定的临时根（Windows 形态绝对路径；库与 fixture 都落这里，不落仓库、不落 C 盘默认）
TEMP_ROOT = Path(tempfile.mkdtemp(prefix="tridea-release-tests-"))


def _sweep_junctions(root: Path) -> None:
    """清场防呆（junction 铁律）：把 root 树里的 junction 只用 `cmd /c rmdir` 摘链。

    自管栈遍历（不用 os.walk——junction 的 walk 行为随版本漂移），遇到 junction
    先摘、绝不 scandir 进去；摘链后目标目录原样保留。
    """
    if not root.exists():
        return
    stack = [str(root)]
    while stack:
        cur = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        for e in entries:
            if os.path.isjunction(e.path):
                subprocess.run(["cmd", "/c", "rmdir", e.path], capture_output=True)
            elif e.is_dir(follow_symlinks=False):
                stack.append(e.path)


def _mkwork(label: str) -> Path:
    d = TEMP_ROOT / f"{label}-{os.getpid()}"
    if d.exists():
        _sweep_junctions(d)          # 上次异常残留的 junction 先摘链，rmtree 不许穿透
        shutil.rmtree(d)
    d.mkdir(parents=True)
    return d


def _mkfiles(root: Path, names: dict[str, str]) -> None:
    for rel, content in names.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


_PRELUDE = (
    "import asyncio, logging, os, sys\n"
    "SENTINEL = '__SUBPROC_OK__'\n"
    "BACKEND = r'@@BACKEND@@'\n"
    "sys.path.insert(0, BACKEND)\n"
    "import app.models  # noqa\n"
    "from app.database import init_db, async_session\n"
    "from app.main import app\n"
    "from app.api import files as files_api\n"
    "from app.services import file_caption, file_scan as fs_service\n"
    "from app.models.file_scan import FileEntry, FileLocation, FileScanRun, ScanRoot\n"
    "from sqlalchemy import select, func\n"
    "import httpx\n"
    "from datetime import datetime, timedelta\n"
)


def _script(body: str, backend: Path | None = None) -> str:
    backend = backend or BACKEND_ROOT
    script = (
        "import asyncio, os, sys\n"
        + _PRELUDE.replace("@@BACKEND@@", str(backend))
        + "\nasync def main():\n"
        + "    await init_db()\n"
        + textwrap.indent(bodyscript(textwrap.dedent(body).strip(), strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    return finalize(script)


def _run_py(body: str, work: Path, *, backend: Path | None = None, db_name: str = "t.db",
            env_extra: dict | None = None, timeout: int = 240) -> subprocess.CompletedProcess[str]:
    backend = backend or BACKEND_ROOT
    script = _script(body, backend)
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(work / db_name)
    env["PYTHONPATH"] = str(backend)
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_HOST_PREFIX", None)      # 原生模式：宿主路径逐字可读
    env.pop("TRIDEA_FILE_SCAN_BASE", None)   # 需要测试缝的用例显式在 env_extra 里给
    env.pop("TRIDEA_FILE_CAPTION_ENABLED", None)
    env.pop("TRIDEA_FILE_CAPTION_BATCH", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=timeout)


# ---------------------------------------------------------------------------
# G1 · glob 消费：include 命中/不命中 + exclude + 空 include_glob 视为 "**/*"
# ---------------------------------------------------------------------------

_G1_BODY = r'''
G1_RA = os.environ["G1_RA"]
async with async_session() as s:
    ra = ScanRoot(host_root=G1_RA, include_glob="**/*.md", exclude_glob="", enabled=True,
                  created_at=datetime(2026, 11, 14, 9, 0, 0))
    s.add(ra); await s.commit(); await s.refresh(ra)
    ra_id = ra.id
    run1 = FileScanRun(root_id=ra_id, status="running", started_at=datetime.utcnow())
    s.add(run1); await s.commit(); await s.refresh(run1)
    run1_id = run1.id

async def _rels():
    async with async_session() as s:
        return sorted(x.rel_path for x in (await s.execute(select(FileLocation))).scalars().all())

# ── 阶段1：include 命中（a.md）/ 不命中（b.txt、sub/c.py）────────────────
res1 = await files_api.run_scan_worker(run1_id)
assert res1["status"] == "complete", res1
assert (res1["scanned"], res1["new"]) == (1, 1), \
    ("include='**/*.md' 只放行 a.md（M3 变异把 include 改恒真 ⇒ 3≠1 红）", res1)
assert await _rels() == ["a.md"], ("include 不命中不得建 location", await _rels())

# ── 阶段2：exclude 命中（经 PATCH 管理面改 glob，一并覆盖 PATCH 契约）────
async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
    r = await c.patch(f"/api/files/roots/{ra_id}",
                      json={"include_glob": "**/*", "exclude_glob": "**/*.txt"})
    assert r.status_code == 200 and r.json()["exclude_glob"] == "**/*.txt", r.text
async with async_session() as s:
    run2 = FileScanRun(root_id=ra_id, status="running", started_at=datetime.utcnow())
    s.add(run2); await s.commit(); await s.refresh(run2)
    run2_id = run2.id
res2 = await files_api.run_scan_worker(run2_id)
assert res2["status"] == "complete", res2
assert (res2["scanned"], res2["new"]) == (2, 1), \
    ("exclude '**/*.txt' 排除 b.txt：a.md updated + c.py new", res2)
assert await _rels() == ["a.md", "sub/c.py"], await _rels()

# ── 阶段3：空 include_glob 视为 "**/*"（绝不静默解释成"什么都不收"）──────
async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
    r = await c.patch(f"/api/files/roots/{ra_id}", json={"include_glob": "", "exclude_glob": ""})
    assert r.status_code == 200 and r.json()["include_glob"] == "", r.text
async with async_session() as s:
    run3 = FileScanRun(root_id=ra_id, status="running", started_at=datetime.utcnow())
    s.add(run3); await s.commit(); await s.refresh(run3)
    run3_id = run3.id
res3 = await files_api.run_scan_worker(run3_id)
assert res3["status"] == "complete", res3
assert (res3["scanned"], res3["new"]) == (3, 1), ("空 include = 全收：b.txt 回归", res3)
assert await _rels() == ["a.md", "b.txt", "sub/c.py"], await _rels()
print(SENTINEL)
'''


def test_g1_include_exclude_and_empty_include_fallback():
    work = _mkwork("g1")
    try:
        ra = work / "rootA"
        _mkfiles(ra, {"a.md": "# A", "b.txt": "内容 B", "sub/c.py": "print('c')"})
        proc = _run_py(_G1_BODY, work, db_name="g1.db", env_extra={"G1_RA": ra.as_posix()})
        assert_ok(proc, ctx="G1 glob include/exclude")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# G2 · 默认值零行为变化（负向对照）+ 兄弟根不被防线误伤
# ---------------------------------------------------------------------------

_G2_BODY = r'''
G2_R1, G2_R2 = os.environ["G2_R1"], os.environ["G2_R2"]
CALLS = []
real_scan_root = fs_service.scan_root


async def spy_scan_root(session, root, host_prefix=None):
    CALLS.append(root.host_root)
    return await real_scan_root(session, root, host_prefix=host_prefix)


fs_service.scan_root = spy_scan_root

async with async_session() as s:
    t0 = datetime(2026, 11, 14, 10, 30, 0)
    r1 = ScanRoot(host_root=G2_R1, include_glob="**/*", exclude_glob="", enabled=True, created_at=t0)
    r2 = ScanRoot(host_root=G2_R2, include_glob="", exclude_glob="", enabled=True,
                  created_at=t0 + timedelta(seconds=1))
    s.add_all([r1, r2]); await s.flush()
    run = FileScanRun(root_id=r1.id, status="running", started_at=datetime.utcnow())
    s.add(run); await s.commit(); await s.refresh(run)
    run_id = run.id

res = await files_api.run_scan_worker(run_id)
assert res["status"] == "complete", res
# 默认（"**/*" + ""）与空串（视为 "**/*"）都是全收 —— 计数=夹具硬编码值（判据可失败）
assert len(CALLS) == 2, ("两个兄弟目录都遍历（防线不得误伤兄弟根）", CALLS)
assert (res["scanned"], res["new"]) == (5, 5), \
    ("默认 glob 下行为与未加过滤前逐字一致（R1=3 + R2=2）", res)
async with async_session() as s:
    by_root: dict[str, list[str]] = {}
    for loc in (await s.execute(select(FileLocation))).scalars().all():
        by_root.setdefault(loc.root_id, []).append(loc.rel_path)
    id_by_host = {x.host_root: x.id for x in (await s.execute(select(ScanRoot))).scalars().all()}
assert sorted(by_root[id_by_host[G2_R1]]) == ["a.md", "b.txt", "sub/c.py"], by_root
assert sorted(by_root[id_by_host[G2_R2]]) == ["d1.py", "d2.log"], by_root
print(SENTINEL)
'''


def test_g2_default_glob_zero_behavior_change():
    work = _mkwork("g2")
    try:
        r1, r2 = work / "rootOne", work / "rootTwo"
        _mkfiles(r1, {"a.md": "# A", "b.txt": "内容 B", "sub/c.py": "print('c')"})
        _mkfiles(r2, {"d1.py": "print('d1')", "d2.log": "log line"})
        proc = _run_py(_G2_BODY, work, db_name="g2.db", env_extra={
            "G2_R1": r1.as_posix(), "G2_R2": r2.as_posix()})
        assert_ok(proc, ctx="G2 default glob zero-change")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# N1 · 嵌套根跳过：父根单遍历覆盖子树；代表根=子根时同样跳过（look-ahead）
# ---------------------------------------------------------------------------

_N1_BODY = r'''
N1_PARENT, N1_CHILD = os.environ["N1_PARENT"], os.environ["N1_CHILD"]
ORDER = []
real_scan_root = fs_service.scan_root


async def spy_scan_root(session, root, host_prefix=None):
    ORDER.append(root.host_root)
    return await real_scan_root(session, root, host_prefix=host_prefix)


fs_service.scan_root = spy_scan_root

async with async_session() as s:
    t0 = datetime(2026, 11, 14, 9, 30, 0)
    parent = ScanRoot(host_root=N1_PARENT, include_glob="**/*", enabled=True, created_at=t0)
    child = ScanRoot(host_root=N1_CHILD, include_glob="**/*", enabled=True,
                     created_at=t0 + timedelta(seconds=1))
    s.add_all([parent, child]); await s.flush()
    run1 = FileScanRun(root_id=parent.id, status="running", started_at=datetime.utcnow())
    s.add(run1); await s.commit(); await s.refresh(run1)
    run1_id = run1.id; parent_id = parent.id; child_id = child.id

# ── 方向一：代表根 = 父根（生产常态：代表根恒为默认根，嵌套子根后加）──────
res1 = await files_api.run_scan_worker(run1_id)
assert res1["status"] == "complete", res1
assert ORDER == [N1_PARENT], ("被包含的子根必须被跳过（防线三 look-ahead）", ORDER)
assert (res1["scanned"], res1["new"]) == (3, 3), \
    ("父根单遍历覆盖子树 2+1=3（M4 变异防线失效 ⇒ 子根再扫一遍翻倍红）", res1)
async with async_session() as s:
    locs = (await s.execute(select(FileLocation))).scalars().all()
    assert len(locs) == 3, len(locs)
    assert all(loc.root_id == parent_id for loc in locs), \
        [(loc.rel_path, loc.root_id) for loc in locs]
    child_row = (await s.execute(select(ScanRoot).where(ScanRoot.id == child_id))).scalar_one()
    assert child_row.first_scan_at is None, ("子根从未被 scan_root 调用", child_row.first_scan_at)

# ── 方向二：代表根 = 子根（直接构造 run）—— look-ahead 必须同样跳过 ──────
ORDER.clear()
async with async_session() as s:
    run2 = FileScanRun(root_id=child_id, status="running", started_at=datetime.utcnow())
    s.add(run2); await s.commit(); await s.refresh(run2)
    run2_id = run2.id
res2 = await files_api.run_scan_worker(run2_id)
assert res2["status"] == "complete", res2
assert ORDER == [N1_PARENT], ("代表根自己是子根 ⇒ 也被跳过；父根照扫", ORDER)
# R-20261122-03：updated 只计真实变更（未变文件零写、计数 0），第二轮 updated 必须是 0
assert (res2["scanned"], res2["new"], res2["updated"]) == (3, 0, 0), \
    ("单遍历：文件归属父根，不因代表根换成子根而翻倍/改写", res2)
async with async_session() as s:
    locs = (await s.execute(select(FileLocation))).scalars().all()
    assert len(locs) == 3 and all(loc.root_id == parent_id for loc in locs), \
        [(loc.rel_path, loc.root_id) for loc in locs]
print(SENTINEL)
'''


def test_n1_nested_child_root_skipped_both_directions():
    work = _mkwork("n1")
    try:
        parent = work / "parent"
        _mkfiles(parent, {"p1.txt": "内容 p1", "child/c1.txt": "内容 c1", "child/c2.txt": "内容 c2"})
        proc = _run_py(_N1_BODY, work, db_name="n1.db", env_extra={
            "N1_PARENT": parent.as_posix(),
            "N1_CHILD": (parent / "child").as_posix(),
        })
        assert_ok(proc, ctx="N1 nested child skip")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# N2 · junction 别名根单遍历（mklink /J 建在 temp；cmd /c rmdir 摘链，绝不穿透）
# ---------------------------------------------------------------------------

_N2_BODY = r'''
N2_REAL, N2_ALIAS = os.environ["N2_REAL"], os.environ["N2_ALIAS"]
ORDER = []
real_scan_root = fs_service.scan_root


async def spy_scan_root(session, root, host_prefix=None):
    ORDER.append(root.host_root)
    return await real_scan_root(session, root, host_prefix=host_prefix)


fs_service.scan_root = spy_scan_root

async with async_session() as s:
    t0 = datetime(2026, 11, 14, 12, 0, 0)
    real_root = ScanRoot(host_root=N2_REAL, include_glob="**/*", enabled=True, created_at=t0)
    alias_root = ScanRoot(host_root=N2_ALIAS, include_glob="**/*", enabled=True,
                          created_at=t0 + timedelta(seconds=1))
    s.add_all([real_root, alias_root]); await s.flush()
    run = FileScanRun(root_id=real_root.id, status="running", started_at=datetime.utcnow())
    s.add(run); await s.commit(); await s.refresh(run)
    run_id = run.id; real_id = real_root.id; alias_id = alias_root.id

res = await files_api.run_scan_worker(run_id)
assert res["status"] == "complete", res
# junction 别名经 realpath 归一 ⇒ 与真实根相等 ⇒ 防线三跳过（先到先得，代表根=真实根）
assert ORDER == [N2_REAL], ("junction 别名根必须被跳过（字符串不同但 resolve 后相等）", ORDER)
assert (res["scanned"], res["new"]) == (1, 1), \
    ("别名不得造成第二遍遍历（M4 变异防线失效 ⇒ ORDER 出现别名 + scanned==2 红）", res)
async with async_session() as s:
    locs = (await s.execute(select(FileLocation))).scalars().all()
    assert len(locs) == 1 and locs[0].root_id == real_id, (locs, real_id)
    alias_row = (await s.execute(select(ScanRoot).where(ScanRoot.id == alias_id))).scalar_one()
    assert alias_row.first_scan_at is None, ("别名根没被 scan_root 调过", alias_row.first_scan_at)
print(SENTINEL)
'''


def test_n2_junction_alias_root_single_traversal():
    work = _mkwork("n2")
    link = work / "aliasroot"
    try:
        target = work / "realroot"
        _mkfiles(target, {"f1.txt": "内容 f1"})
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                           capture_output=True, text=True)
        assert r.returncode == 0, ("mklink /J failed", r.stdout, r.stderr)
        assert link.exists(), "junction 建好应可解析"
        proc = _run_py(_N2_BODY, work, db_name="n2.db", env_extra={
            "N2_REAL": target.as_posix(), "N2_ALIAS": link.as_posix()})
        assert_ok(proc, ctx="N2 junction alias single traversal")
    finally:
        # junction 铁律：只允许 cmd /c rmdir 摘链接（绝不递归删穿透 junction）
        if link.exists():
            rj = subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True, text=True)
            assert rj.returncode == 0, ("rmdir junction failed", rj.stdout, rj.stderr)
        assert not link.exists(), "junction 应已摘除"
        assert (work / "realroot" / "f1.txt").exists(), "摘链不得穿透到目标文件"
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# S1 · TRIDEA_FILE_SCAN_BASE 缝守卫：env 生效且 enabled 根 >1 ⇒ 每 run 恰一条 warning
# ---------------------------------------------------------------------------

_S1_BODY = r'''
records: list[str] = []


class _Capture(logging.Handler):
    def emit(self, rec):
        records.append(rec.getMessage())


lg = logging.getLogger("tridea.files")
_cap = _Capture()
lg.addHandler(_cap)
lg.setLevel(logging.INFO)


def seam_warnings():
    return [m for m in records if "多根退化为只扫代表根" in m]


RA, RB = "X:/Workspace/roots3-fake-a", "X:/Workspace/roots3-fake-b"   # env 缝会把两根都映射到 fixture 目录
async with async_session() as s:
    t0 = datetime(2026, 11, 14, 11, 30, 0)
    ra = ScanRoot(host_root=RA, include_glob="**/*", enabled=True, created_at=t0)
    rb = ScanRoot(host_root=RB, include_glob="**/*", enabled=True,
                  created_at=t0 + timedelta(seconds=1))
    s.add_all([ra, rb]); await s.flush()
    run = FileScanRun(root_id=ra.id, status="running", started_at=datetime.utcnow())
    s.add(run); await s.commit(); await s.refresh(run)
    run_id = run.id; ra_id = ra.id; rb_id = rb.id

# ── 正向：env 生效 + enabled 根 2 ⇒ 恰一条 warning（每 run 一条，不刷屏）──
res = await files_api.run_scan_worker(run_id)
assert res["status"] == "complete", res
assert len(seam_warnings()) == 1, ("缝守卫每 run 恰一条（守卫被删/重复打都会红）", seam_warnings())
assert res["scanned"] == 1, ("缝下多根退化为只扫代表根（既有去重行为不变）", res)

# ── 负向一：enabled 根降为 1 ⇒ 不打 ─────────────────────────────────────
records.clear()
async with async_session() as s:
    rb_row = (await s.execute(select(ScanRoot).where(ScanRoot.id == rb_id))).scalar_one()
    rb_row.enabled = False
    await s.commit()
    run2 = FileScanRun(root_id=ra_id, status="running", started_at=datetime.utcnow())
    s.add(run2); await s.commit(); await s.refresh(run2)
    run2_id = run2.id
res2 = await files_api.run_scan_worker(run2_id)
assert res2["status"] == "complete", res2
assert seam_warnings() == [], ("单根态不该打缝守卫", seam_warnings())

# ── 负向二：根恢复 2 个、但 env 摘除（原生模式）⇒ 不打 ──────────────────
records.clear()
os.environ.pop("TRIDEA_FILE_SCAN_BASE", None)
async with async_session() as s:
    rb_row = (await s.execute(select(ScanRoot).where(ScanRoot.id == rb_id))).scalar_one()
    rb_row.enabled = True
    await s.commit()
    run3 = FileScanRun(root_id=ra_id, status="running", started_at=datetime.utcnow())
    s.add(run3); await s.commit(); await s.refresh(run3)
    run3_id = run3.id
res3 = await files_api.run_scan_worker(run3_id)
assert res3["status"] == "complete", res3
assert seam_warnings() == [], ("env 未生效不该打缝守卫", seam_warnings())
print(SENTINEL)
'''


def test_s1_scan_base_seam_guard_warning():
    work = _mkwork("s1")
    try:
        fix = work / "fix"
        _mkfiles(fix, {"s1.txt": "内容 s1"})
        proc = _run_py(_S1_BODY, work, db_name="s1.db",
                       env_extra={"TRIDEA_FILE_SCAN_BASE": fix.as_posix()})
        assert_ok(proc, ctx="S1 seam guard warning")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# M3/M4 · 变异自检：判据必须能失败（影子副本，不改活树）
# ---------------------------------------------------------------------------

def _shadow_mutation(rel: str, old: str, new: str) -> Path:
    """影子 backend 副本 + 定点变异；锚点唯一性在父进程断言（唯一才可定点）。"""
    shadow = Path(tempfile.mkdtemp(prefix="tridea-roots3-mut-")) / "backend"
    shutil.copytree(BACKEND_ROOT / "app", shadow / "app",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    f = shadow / rel
    src = f.read_text(encoding="utf-8")
    assert src.count(old) == 1, (rel, "anchor not unique", src.count(old))
    mutated = src.replace(old, new)
    compile(mutated, f"<mutation:{rel}>", "exec")
    f.write_text(mutated, encoding="utf-8")
    return shadow


_M3_OLD = "    if not p.full_match(inc):\n        return False"
_M3_NEW = "    if False:\n        return False"          # include 过滤失效 ⇒ G1 红

_M4_OLD = "if dup_real is not None or parent_real is not None:"
_M4_NEW = "if False:"                                     # 防线三失效 ⇒ N2 红


def _mutation_red(body: str, rel: str, old: str, new: str, env_extra: dict, label: str) -> None:
    shadow = _shadow_mutation(rel, old, new)
    work = _mkwork(label)
    try:
        proc = _run_py(body, work, backend=shadow, db_name="mut.db", env_extra=env_extra)
        out = (proc.stdout or "") + (proc.stderr or "")
        assert proc.returncode != 0, f"{label}: mutation stayed GREEN (fake judge)\n{out[-1500:]}"
        assert "AssertionError" in out or SENTINEL not in (proc.stdout or ""), \
            (label, out[-1200:])
        print(f"MUTATION_RED[{label}] rc={proc.returncode}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(shadow.parent, ignore_errors=True)


def test_m3_include_filter_removed_turns_glob_red():
    """变异：include 过滤失效（恒放行）⇒ G1 的 include 命中判据必须红。"""
    work = _mkwork("m3-fix")
    try:
        ra = work / "rootA"
        _mkfiles(ra, {"a.md": "# A", "b.txt": "内容 B", "sub/c.py": "print('c')"})
        _mutation_red(_G1_BODY, "app/services/file_scan.py", _M3_OLD, _M3_NEW,
                      {"G1_RA": ra.as_posix()}, "m3_include_noop")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_m4_nested_defense_removed_turns_single_traversal_red():
    """变异：防线三失效（永不跳过）⇒ N2 junction 别名单遍历判据必须红。"""
    work = _mkwork("m4")
    link = work / "aliasroot"
    try:
        target = work / "realroot"
        _mkfiles(target, {"f1.txt": "内容 f1"})
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                           capture_output=True, text=True)
        assert r.returncode == 0, ("mklink /J failed", r.stdout, r.stderr)
        _mutation_red(_N2_BODY, "app/api/files.py", _M4_OLD, _M4_NEW,
                      {"N2_REAL": target.as_posix(), "N2_ALIAS": link.as_posix()},
                      "m4_defense_noop")
    finally:
        if link.exists():
            subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True)
        assert (work / "realroot" / "f1.txt").exists(), "摘链不得穿透到目标文件"
        shutil.rmtree(work, ignore_errors=True)
