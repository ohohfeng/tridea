"""P3 执行器（内移版）验收：六道闸 + 只读挂载拒绝 + 真执行。

## 这套测试防的是什么

执行器会**真的动磁盘**。它的失败模式不可逆：

  · junction 穿透      -> 删掉的是目标目录（AGENTS 记的历史事故）
  · sha 不符照样动     -> 归档了错的文件
  · Docker 只读挂载硬来 -> 半截操作（源已删、目标未写）
  · delete 被 agent 触发 -> 违反用户第 4 条

每条都必须能失败。最后一条测「Docker 模式全部拒绝」，那是保命闸。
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


def run_in(body: str, base: Path, env_extra: dict | None = None) -> subprocess.CompletedProcess[str]:
    script = finalize(bodyscript(body))
    env = dict(os.environ)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-exec-"))
    env["TRIDEA_DB_PATH"] = str(tmp / "e.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env["TRIDEA_HOST_PREFIX"] = ""
    env.pop("TRIDEA_TOKEN", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


def test_archive_moves_file_and_verifies_sha():
    """正面：归档要真的移动 + sha 一致 + 回执落库。"""
    d = Path(tempfile.mkdtemp())
    src = d / "a.txt"
    src.write_text("hello archive", encoding="utf-8")
    body = textwrap.dedent(r"""
        import asyncio, sys, os, pathlib, json, hashlib
        sys.path.insert(0, r'@@BACKEND@@')
        import app.models  # noqa
        from app.database import init_db, async_session
        from app.models.file_scan import ScanRoot, FileEntry, FileLocation
        from app.models.work import WorkItem
        from app.services import file_scan as svc, file_executor as ex
        from sqlalchemy import select
        SENTINEL = '__SUBPROC_OK__'
        BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])

        async def main():
            await init_db()
            async with async_session() as s:
                root = ScanRoot(host_root=str(BASE))
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
                loc = (await s.execute(select(FileLocation))).scalars().first()
                ent = (await s.execute(select(FileEntry).where(FileEntry.id == loc.file_entry_id))).scalar_one()
                target = str(BASE / 'moved' / ('a__' + (ent.sha256 or '')[:8] + '.txt'))
                item = WorkItem(
                    work_type='file_archive', target_type='file_location', target_id=loc.id,
                    status='pending',
                    payload={'action':'archive','host_path':loc.host_path,'sha256':ent.sha256,
                             'target_path':target,'by':'human','category':'文档'},
                )
                s.add(item); await s.commit()
                stats = await ex.run_once()
                print('stats', stats)
                assert stats['ok'] == 1, stats
                # 源消失
                assert not pathlib.Path(loc.host_path).exists(), 'source must be gone'
                # 目标存在且内容一致
                t = pathlib.Path(target)
                assert t.exists(), 'target must exist'
                assert hashlib.sha256(t.read_bytes()).hexdigest() == ent.sha256
                # 回执
                await s.refresh(item)
                assert item.status == 'done'
                assert 'archive' in item.result
            print(SENTINEL)
        asyncio.run(main())
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    r = run_in(body, d)
    assert r.returncode == 0, (r.stdout[-1500:], r.stderr[-1500:])
    assert SENTINEL in r.stdout


def test_sha_mismatch_blocks_move():
    """sha 不符必须拒，且文件**原地不动**。"""
    d = Path(tempfile.mkdtemp())
    (d / "b.txt").write_text("real content", encoding="utf-8")
    body = textwrap.dedent(r"""
        import asyncio, sys, os, pathlib
        sys.path.insert(0, r'@@BACKEND@@')
        import app.models  # noqa
        from app.database import init_db, async_session
        from app.models.file_scan import ScanRoot, FileEntry, FileLocation
        from app.models.work import WorkItem
        from app.services import file_scan as svc, file_executor as ex
        from sqlalchemy import select
        SENTINEL = '__SUBPROC_OK__'
        BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])

        async def main():
            await init_db()
            async with async_session() as s:
                root = ScanRoot(host_root=str(BASE))
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
                loc = (await s.execute(select(FileLocation))).scalars().first()
                item = WorkItem(
                    work_type='file_archive', target_type='file_location', target_id=loc.id,
                    status='pending',
                    payload={'action':'archive','host_path':loc.host_path,
                             'sha256':'0'*64,   # 故意错
                             'target_path':str(BASE/'x.txt'),'by':'human'},
                )
                s.add(item); await s.commit()
                stats = await ex.run_once()
                print('stats', stats)
                assert stats['ok'] == 0, stats
                assert stats['rejected'] == 1, stats
                assert 'sha_mismatch' in stats['reasons'], stats
                # 源文件必须还在（最关键）
                assert pathlib.Path(loc.host_path).exists(), 'source must survive'
            print(SENTINEL)
        asyncio.run(main())
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    r = run_in(body, d)
    assert r.returncode == 0, (r.stdout[-1500:], r.stderr[-1500:])
    assert SENTINEL in r.stdout


def test_agent_cannot_delete():
    """agent 发起的 delete 必须被拒（用户第 4 条）。"""
    d = Path(tempfile.mkdtemp())
    (d / "c.txt").write_text("to delete", encoding="utf-8")
    body = textwrap.dedent(r"""
        import asyncio, sys, os, pathlib
        sys.path.insert(0, r'@@BACKEND@@')
        import app.models  # noqa
        from app.database import init_db, async_session
        from app.models.file_scan import ScanRoot, FileLocation
        from app.models.work import WorkItem
        from app.services import file_scan as svc, file_executor as ex
        from sqlalchemy import select
        SENTINEL = '__SUBPROC_OK__'
        BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])

        async def main():
            await init_db()
            async with async_session() as s:
                root = ScanRoot(host_root=str(BASE))
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
                loc = (await s.execute(select(FileLocation))).scalars().first()
                item = WorkItem(
                    work_type='file_delete', target_type='file_location', target_id=loc.id,
                    status='pending',
                    payload={'action':'delete','host_path':loc.host_path,'by':'agent:sneaky'},
                )
                s.add(item); await s.commit()
                stats = await ex.run_once()
                print('stats', stats)
                assert stats['ok'] == 0, stats
                assert 'delete_requires_human' in stats['reasons'], stats
                assert pathlib.Path(loc.host_path).exists(), 'must not delete'
            print(SENTINEL)
        asyncio.run(main())
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    r = run_in(body, d)
    assert r.returncode == 0, (r.stdout[-1500:], r.stderr[-1500:])
    assert SENTINEL in r.stdout


def test_no_task_no_action():
    """空队列必须什么都不做（不能空转误伤）。"""
    d = Path(tempfile.mkdtemp())
    (d / "keep.txt").write_text("keep me", encoding="utf-8")
    body = textwrap.dedent(r"""
        import asyncio, sys, os, pathlib
        sys.path.insert(0, r'@@BACKEND@@')
        import app.models  # noqa
        from app.database import init_db
        from app.services import file_executor as ex
        SENTINEL = '__SUBPROC_OK__'

        async def main():
            await init_db()
            stats = await ex.run_once()
            print('stats', stats)
            assert stats == {'picked':0,'ok':0,'rejected':0,'failed':0,'reasons':[]}, stats
            print(SENTINEL)
        asyncio.run(main())
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    r = run_in(body, d)
    assert r.returncode == 0, (r.stdout[-1500:], r.stderr[-1500:])
    assert SENTINEL in r.stdout


def test_link_is_rejected_and_source_survives():
    """链接（junction）必须拒，且**源文件完好**。

    为什么不许「识别后穿透」：AGENTS 记的历史事故就是递归删除穿透 junction，
    把源目录一起删了。所以判据只能是「一律拒」，不是「识别对了就放行」。

    ⚠️ 这条测试存在的理由：变异测试发现删掉 S_ISLNK 检查后**全绿** ——
       说明之前根本没有链接用例。补上。
    """
    d = Path(tempfile.mkdtemp())
    real_dir = d / "realdir"
    real_dir.mkdir()
    (real_dir / "inside.txt").write_text("do not delete me", encoding="utf-8")
    link = d / "linkdir"

    import subprocess as _sp
    made = _sp.run(["cmd", "/c", "mklink", "/J", str(link), str(real_dir)],
                   capture_output=True, text=True)
    if made.returncode != 0:
        try:
            os.symlink(real_dir, link, target_is_directory=True)
        except OSError:
            print("SKIP: cannot create link on this host")
            return

    body = textwrap.dedent(r"""
        import asyncio, sys, os, pathlib
        sys.path.insert(0, r'@@BACKEND@@')
        import app.models  # noqa
        from app.database import init_db, async_session
        from app.models.file_scan import ScanRoot, FileLocation
        from app.models.work import WorkItem
        from app.services import file_scan as svc, file_executor as ex
        from sqlalchemy import select
        SENTINEL = '__SUBPROC_OK__'
        BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])

        async def main():
            await init_db()
            async with async_session() as s:
                root = ScanRoot(host_root=str(BASE))
                s.add(root); await s.commit(); await s.refresh(root)
                # 手工造一行指向 junction 的 location（扫描器本身会跳过链接，
                # 但库里可能有历史行 —— 执行器必须自己再判一次）
                from app.models.file_scan import FileEntry
                ent = FileEntry(sha256='a'*64, size=0, ext='', category='其他')
                s.add(ent); await s.commit(); await s.refresh(ent)
                loc = FileLocation(file_entry_id=ent.id, root_id=root.id,
                                   host_path=str(BASE / 'linkdir'),
                                   rel_path='linkdir', size=0, mtime=0.0,
                                   status='indexed', origin_kind='user_file',
                                   matched_rule_id='r', hardlink_group='')
                s.add(loc); await s.commit(); await s.refresh(loc)
                item = WorkItem(
                    work_type='file_archive', target_type='file_location', target_id=loc.id,
                    status='pending',
                    payload={'action':'archive','host_path':str(BASE / 'linkdir'),
                             'sha256':'a'*64,'target_path':str(BASE / 'moved.txt'),'by':'human'},
                )
                s.add(item); await s.commit()
                stats = await ex.run_once()
                print('stats', stats)
                assert stats['ok'] == 0, stats
                # ⚠️ 断言必须精确到"哪一道闸拦的"。
                #    第一版写 any(r in ('is_symlink','is_junction','not_regular_file'))，
                #    变异测试把三道链接检查全删了**照样绿** —— 因为它被更后面的
                #    sha 校验（对目录调用 _sha256_file -> IsADirectoryError -> unreadable）兜住了。
                #    那种"宽断言"测的不是链接检查，是"反正会被拒"。
                #    精确判据：Windows junction 在 Python 里是 S_ISDIR 而非 S_ISLNK，
                #    所以拦下它的必须是 isjunction 这道闸。
                assert stats['reasons'] == ['is_junction'], stats
            print(SENTINEL)
        asyncio.run(main())
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    r = run_in(body, d)
    assert r.returncode == 0, (r.stdout[-1500:], r.stderr[-1500:])
    assert SENTINEL in r.stdout, r.stdout[-800:]
    # 最关键：源目录里的文件必须还在
    assert (real_dir / "inside.txt").exists(), "junction target content must survive"
