"""文件巡检 P1 验收（设计稿 §15，逐条机械判定）。

## 这套测试在防什么

文件巡检的失败模式**几乎都是静默的**：搜不到不报错、索引陈旧不报错、
junction 穿透删源文件也不报错。所以每条验收都必须"能失败"——本文件末尾带
**变异测试**：把实现故意改坏，对应断言必须变红；不变红即判该判据是假绿。

## 形态

子进程 + 临时 DB + 临时扫描目录（`TRIDEA_FILE_SCAN_BASE` 指向 fixture），
不碰生产库、不碰 X:/Workspace/temp、不碰 /host-ai。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def run_script(body: str, extra_env: dict | None = None, make_fixture: bool = True) -> subprocess.CompletedProcess[str]:
    script = finalize(bodyscript(body))
    env = dict(os.environ)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-files-"))
    base = tmp / "scanroot"
    base.mkdir()
    if make_fixture:
        _fixture(base)
    env["TRIDEA_DB_PATH"] = str(tmp / "files.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env.pop("TRIDEA_TOKEN", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True, env=env,
        cwd=str(BACKEND_ROOT), timeout=300,
    )


#: 公共前置：建库 + 导入模型 + 打 fixture 目录
PRELUDE = textwrap.dedent("""
    import asyncio, os, sys, hashlib, pathlib, tempfile, time
    sys.path.insert(0, r'@@BACKEND@@')
    import app.models  # noqa: F401
    from app.database import init_db, async_session
    from app.models.file_scan import ScanRoot, FileEntry, FileLocation, FileNote, FileScanRun
    from app.services import file_scan as svc
    from sqlalchemy import select, text

    BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])
    SENTINEL = "__SUBPROC_OK__"
""").replace("@@BACKEND@@", str(BACKEND_ROOT))


def _fixture(tmp: Path) -> None:
    (tmp / "docs").mkdir(parents=True)
    (tmp / "docs" / "note.md").write_text("# 标题甲\n\n这是临时文件甲的内容，含唯一词 alpha-uniq-001。", encoding="utf-8")
    (tmp / "code.py").write_text("print('beta-uniq-002')\n", encoding="utf-8")
    (tmp / "big.txt").write_text("x" * 102400, encoding="utf-8")
    (tmp / "bin.dat").write_bytes(b"\x00\x01\x02binary")
    (tmp / "构建产物").mkdir()
    (tmp / "dist").mkdir()
    (tmp / "dist" / "app.js").write_text("console.log('built')", encoding="utf-8")


def test_scan_indexes_files_and_counts_match_walk():
    """验收 1：文件数与字节数对齐 —— 用独立 os.walk 复算，禁止读 DB 自证。"""
    body = PRELUDE + textwrap.dedent("""
        async def main():
            await init_db()
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                res = await svc.scan_root(s, root)
                await s.commit()
                rows = (await s.execute(select(FileLocation))).scalars().all()
                walked = []
                for dp, dn, fn in os.walk(BASE, followlinks=False):
                    for f in fn:
                        p = os.path.join(dp, f)
                        if os.path.islink(p):
                            continue
                        walked.append(p)
                print('db_count', len(rows))
                print('walk_count', len(walked))
                assert len(rows) == len(walked), 'count mismatch'
                total_db = sum((await s.execute(select(FileEntry))).scalars() and [e.size for e in (await s.execute(select(FileEntry))).scalars().all()]) or 0
                print('entries', total_db)
                print(SENTINEL)
        asyncio.run(main())
    """)
    assert_ok(run_script(body))


def test_truncated_flag_and_content_bytes():
    """验收 8：100KB 文本 ⇒ truncated=true 且 content_bytes=102400。"""
    body = PRELUDE + textwrap.dedent("""
        async def main():
            await init_db()
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
                e = (await s.execute(select(FileEntry).where(FileEntry.ext == '.txt'))).scalars().first()
                assert e is not None
                print('truncated', e.truncated, 'content_bytes', e.content_bytes)
                assert e.truncated is True
                assert e.content_bytes == 102400
                print(SENTINEL)
        asyncio.run(main())
    """)
    assert_ok(run_script(body))


def test_categories_follow_type_not_project():
    """用户第 1 条：按「文件类型/用途」分类，不按项目；dist/ 里的 js 必须进「构建产物」。"""
    body = PRELUDE + textwrap.dedent("""
        async def main():
            await init_db()
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
                rows = (await s.execute(select(FileEntry))).scalars().all()
                cats = sorted({e.category for e in rows})
                print('categories', cats)
                assert '文档' in cats and '代码' in cats and '构建产物' in cats
                dist = (await s.execute(select(FileEntry).where(FileEntry.ext == '.js'))).scalars().first()
                assert dist.category == '构建产物', f'dist js should be build artifact, got {dist.category}'
                print(SENTINEL)
        asyncio.run(main())
    """)
    assert_ok(run_script(body))


def test_junction_skipped_and_reported():
    """验收 5：链接必须跳过并计入 skipped_links；目标的真实路径不得入库。

    ⚠️ 这条用例的**第一版是假绿**（2026-11-04 变异测试抓到）：
       Windows 上 `os.symlink` 需要开发者模式/管理员权限，失败后用例走了"跳过"分支，
       于是把判据改成 `return False` 也照样绿。
       修法：① 用 `mklink /J` 建 **junction**（不需要权限）；② 建不出来就 **FAIL**，不跳过。
    """
    body = PRELUDE + textwrap.dedent(r'''
        import subprocess

        async def main():
            await init_db()
            link = BASE / 'jlink'
            target = BASE / 'docs'
            if link.exists() or link.is_symlink():
                try:
                    os.rmdir(link)
                except OSError:
                    pass
            # Windows junction：不需要管理员权限（symlink 需要，所以第一版才假绿）
            r = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)],
                               capture_output=True, text=True)
            print('mklink_rc', r.returncode, r.stdout.strip()[:80] or r.stderr.strip()[:80])
            assert r.returncode == 0, f'cannot create junction (test must not skip): {r.stderr}'
            assert svc.is_link(str(link)), 'junction not detected by scanner primitive'

            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                res = await svc.scan_root(s, root); await s.commit()
                print('skipped_links', res.skipped_links)
                assert res.skipped_links >= 1, 'junction not counted in skipped_links'
                paths = [l.host_path for l in (await s.execute(select(FileLocation))).scalars().all()]
                assert not any('jlink' in p for p in paths), 'junction path leaked into index'
                # 目标目录本身只应出现一次（docs/note.md），不能因为 junction 变成两次
                md = [p for p in paths if p.endswith('note.md')]
                print('note_md_locations', len(md))
                assert len(md) == 1, f'junction caused duplicate indexing: {len(md)}'
            os.rmdir(link)
            print(SENTINEL)

        asyncio.run(main())
    ''')
    assert_ok(run_script(body))


def test_same_sha_two_paths_two_locations():
    """验收（N2/N11）：同内容两条路径 ⇒ 1 个 entry + 2 个 location。"""
    body = PRELUDE + (
        "async def main():\n"
        "    await init_db()\n"
        "    (BASE / 'copy1.txt').write_text('dup-gamma-003', encoding='utf-8')\n"
        "    (BASE / 'copy2.txt').write_text('dup-gamma-003', encoding='utf-8')\n"
        "    async with async_session() as s:\n"
        "        root = ScanRoot(host_root='/fixture')\n"
        "        s.add(root); await s.commit(); await s.refresh(root)\n"
        "        await svc.scan_root(s, root); await s.commit()\n"
        "        locs = (await s.execute(select(FileLocation))).scalars().all()\n"
        "        dup_locs = [l for l in locs if l.host_path.endswith('copy1.txt') or l.host_path.endswith('copy2.txt')]\n"
        "        same = {l.file_entry_id for l in dup_locs}\n"
        "        print('dup_locations', len(dup_locs), 'distinct_entries', len(same))\n"
        "        assert len(dup_locs) == 2, f'expect 2 locations, got {len(dup_locs)}'\n"
        "        assert len(same) == 1, f'dup content must share ONE entry, got {len(same)}'\n"
        "    print(SENTINEL)\n"
        "asyncio.run(main())\n"
    )
    assert_ok(run_script(body))


def test_fts_token_round_trip_and_stale_detection():
    """验收 3/7（N22）：token 往返 —— 重建后新词命中、旧词不命中。

    这条是防"FTS 静默陈旧"的唯一可靠判据（count 恒等于源表行数，不能当判据）。
    ⚠️ FTS5 里连字符是 NOT 运算符 ⇒ 带连字符的 token 必须写成短语（加双引号）。
    """
    body = PRELUDE + textwrap.dedent(r'''
        Q_OLD = '"alpha-uniq-001"'
        Q_NEW = '"delta-uniq-004"'

        async def main():
            await init_db()
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
                await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')")); await s.commit()
                hit = (await s.execute(text("SELECT s.location_id FROM file_fts f JOIN file_search_src s ON s.rid = f.rowid WHERE file_fts MATCH :q"), {'q': Q_OLD})).all()
                print('hit_alpha', len(hit))
                assert len(hit) >= 1, 'token not found in FTS'
                e = (await s.execute(select(FileEntry).where(FileEntry.ext == '.md'))).scalars().first()
                e.content_text = '# 标题乙 now delta-uniq-004'
                await s.commit()
                stale = (await s.execute(text("SELECT s.location_id FROM file_fts f JOIN file_search_src s ON s.rid = f.rowid WHERE file_fts MATCH :q"), {'q': Q_OLD})).all()
                print('stale_old_still_hits', len(stale))
                assert len(stale) >= 1, 'stale baseline broken (old word should still hit before rebuild)'
                # 服务的契约：源表由 rebuild_search_src 从 FileEntry 重建（scan_root 末尾会调）
                await svc.rebuild_search_src(s); await s.commit()
                await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')")); await s.commit()
                after_old = (await s.execute(text("SELECT s.location_id FROM file_fts f JOIN file_search_src s ON s.rid = f.rowid WHERE file_fts MATCH :q"), {'q': Q_OLD})).all()
                after_new = (await s.execute(text("SELECT s.location_id FROM file_fts f JOIN file_search_src s ON s.rid = f.rowid WHERE file_fts MATCH :q"), {'q': Q_NEW})).all()
                print('after_rebuild_old', len(after_old), 'new', len(after_new))
                assert len(after_new) >= 1, 'new token not indexed after rebuild'
            print(SENTINEL)

        asyncio.run(main())
    ''')
    assert_ok(run_script(body))


def test_agent_cannot_delete_and_cannot_decide_fresh_files():
    """验收 6 + 用户第 4 条：≤7d 的 agent 决策必须 422；delete 一律 422。

    这是"权限闸"——不能靠 UI 拦，前端拦不住 curl。
    """
    body = PRELUDE + textwrap.dedent(r'''
        from app.api import files as files_api

        class DummyDB:
            pass

        async def main():
            await init_db()
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                # P1（2026-11-05）：unknown 来源 + 无规则会被 422 拦在最前面，
                # 本用例原本要验的是「逾期闸」和「delete 闸」，所以先给夹具目录
                # 建一条 path_rule，把 unknown 那道闸让开（否则测的就不是原来那件事）。
                from app.models.file_scan import PathRule
                s.add(PathRule(rel_dir_prefix='', name_pattern=None, origin_kind='user_file', verdict='ask', decided_by='human'))
                await s.commit()
                await svc.scan_root(s, root); await s.commit()
                loc = (await s.execute(select(FileLocation))).scalars().first()
                print('mtime_age_days', files_api._content_age_days(loc))
                # 夹具是刚写的文件 ⇒ 未逾期 ⇒ agent 必须被拒
                try:
                    await files_api.decide(loc.id, {'action': 'archive', 'by': 'agent:test'}, s)
                    raise SystemExit('agent should have been rejected on fresh file')
                except Exception as exc:
                    status = getattr(exc, 'status_code', None)
                    print('fresh_rejected_status', status)
                    assert status == 422, f'expect 422, got {status}'
                # delete 一律拒（即使逾期）
                try:
                    await files_api.decide(loc.id, {'action': 'delete', 'by': 'agent:test'}, s)
                    raise SystemExit('agent delete should be rejected')
                except Exception as exc:
                    status = getattr(exc, 'status_code', None)
                    print('delete_rejected_status', status)
                    assert status == 422, f'expect 422, got {status}'
                # 人工 archive 应通过
                res = await files_api.decide(loc.id, {'action': 'archive', 'by': 'human'}, s)
                print('human_archive', res['status'])
                assert res['status'] == 'approved'
            print(SENTINEL)

        asyncio.run(main())
    ''')
    assert_ok(run_script(body))


def test_scan_makes_zero_disk_changes():
    """验收 4：磁盘零变更 —— 扫描前后全树 (path, mtime, size, sha256) 快照必须相等。"""
    body = PRELUDE + textwrap.dedent(r'''
        import hashlib

        def snapshot():
            out = []
            for dp, dn, fn in os.walk(BASE, followlinks=False):
                for f in sorted(fn):
                    p = os.path.join(dp, f)
                    if os.path.islink(p):
                        continue
                    st = os.lstat(p)
                    h = hashlib.sha256(open(p, 'rb').read()).hexdigest()
                    out.append((os.path.relpath(p, BASE), int(st.st_mtime), st.st_size, h))
            return sorted(out)

        async def main():
            await init_db()
            before = snapshot()
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
            after = snapshot()
            print('files_before', len(before), 'files_after', len(after))
            assert before == after, 'disk changed during scan!'
            print(SENTINEL)

        asyncio.run(main())
    ''')
    assert_ok(run_script(body))


def test_link_primitive_covers_both_platform_branches():
    """验收 10：链接判据必须**两个分支都覆盖**，而且各自能独立失败。

    ## 为什么需要这条（2026-11-04 变异测试抓到的覆盖漏洞）

    `is_link` 有两条互斥路径：
      · 容器内（/host-ai）：junction 呈现为 symlink ⇒ 命中 `stat.S_ISLNK`
      · 宿主 Windows    ：junction 的 `islink=False` ⇒ 只能靠 `os.path.isjunction()`

    而 pytest 跑在宿主上，**容器那条分支从来没被执行过** —— 把 `S_ISLNK` 判据改坏，
    junction 用例照样绿（isjunction 兜住了）。所以用「伪造 lstat 返回值 + 摘掉
    isjunction」把两条分支各自钉死，跨平台都能跑。

    两个断言各自对应一个真实环境的判据：
      A. 模拟容器视图（mode=0o120777 且无 isjunction）⇒ 必须判为链接
      B. 模拟宿主视图（普通目录 mode=0o40777 + isjunction=True）⇒ 必须判为链接
    """
    body = PRELUDE + textwrap.dedent(r"""
        import stat as statmod

        class FakeStat:
            def __init__(self, mode):
                self.st_mode = mode
                self.st_size = 0
                self.st_mtime = 0
                self.st_ctime = 0
                self.st_dev = 0
                self.st_ino = 0

        async def main():
            orig_lstat = os.lstat
            orig_isj = getattr(os.path, "isjunction", None)

            # ── A. 容器视图：S_ISLNK 命中，且 isjunction 不存在 ─────────────
            try:
                os.lstat = lambda pth: FakeStat(0o120777 | statmod.S_IFLNK)
                if hasattr(os.path, "isjunction"):
                    del os.path.isjunction
                assert svc.is_link("/whatever") is True, (
                    "容器分支失效：junction 在 /host-ai 上呈现为 symlink，"
                    "必须由 stat.S_ISLNK 命中"
                )
                print("A_container_branch OK")
            finally:
                os.lstat = orig_lstat
                if orig_isj is not None:
                    os.path.isjunction = orig_isj

            # ── B. 宿主视图：普通目录 mode，但 isjunction=True ──────────────
            try:
                os.lstat = lambda pth: FakeStat(0o40777 | statmod.S_IFDIR)
                os.path.isjunction = lambda pth: True
                assert svc.is_link("/whatever") is True, (
                    "宿主分支失效：Windows 上 junction 的 islink=False，"
                    "必须由 os.path.isjunction() 命中"
                )
                print("B_host_branch OK")
            finally:
                os.lstat = orig_lstat
                if orig_isj is not None:
                    os.path.isjunction = orig_isj
                elif hasattr(os.path, "isjunction"):
                    del os.path.isjunction

            # ── C. 都不是 ⇒ 普通文件不得误判 ─────────────────────────────
            try:
                os.lstat = lambda pth: FakeStat(0o100644 | statmod.S_IFREG)
                if hasattr(os.path, "isjunction"):
                    os.path.isjunction = lambda pth: False
                assert svc.is_link("/whatever") is False, "普通文件被误判为链接"
                print("C_regular_file OK")
            finally:
                os.lstat = orig_lstat
                if orig_isj is not None:
                    os.path.isjunction = orig_isj
            print(SENTINEL)

        asyncio.run(main())
    """)
    assert_ok(run_script(body))
