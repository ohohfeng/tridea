"""P1（2026-11-05 增补）验收：字节判文本 / .git 排除 / path_rule / 415。

## 这套测试防的是什么

全部是**静默失效**：
  · 扩展名白名单漏判 -> 300+ 个文本文件 AI 读不到，但没有任何报错
  · .git 不排除     -> 队列里几百行永远不处置的噪声，统计被污染
  · path_rule 不通  -> 「判一次全组继承」退化成每个文件问一次
  · /raw 返回空串   -> AI 把 3.6MB 截图记成「空文件可删」

所以每条都配**变异测试**：把实现改坏，断言必须变红。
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


def run_script(body: str, extra_env: dict | None = None) -> subprocess.CompletedProcess[str]:
    script = finalize(bodyscript(body))
    env = dict(os.environ)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-files-p1b-"))
    env["TRIDEA_DB_PATH"] = str(tmp / "files.db")
    scanroot = tmp / "scanroot"
    scanroot.mkdir()
    env["TRIDEA_FILE_SCAN_BASE"] = str(scanroot)
    env.pop("TRIDEA_TOKEN", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True, env=env,
        cwd=str(BACKEND_ROOT), timeout=300,
    )


PRELUDE = textwrap.dedent("""
    import asyncio, os, sys, pathlib
    sys.path.insert(0, r'@@BACKEND@@')
    import app.models  # noqa: F401
    from app.database import init_db, async_session
    from app.models.file_scan import ScanRoot, FileEntry, FileLocation, PathRule, GitRepo
    from app.services import file_scan as svc
    from sqlalchemy import select, text
    BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])
    SENTINEL = '__SUBPROC_OK__'
""").replace("@@BACKEND@@", str(BACKEND_ROOT))


def test_sample_files_are_text_not_binary():
    """验收 2：`.sample`（git hook 脚本）必须被判为文本。

    这是「靠扩展名猜内容」最典型的受害者：182 个 .sample 全是纯文本，
    但扩展名白名单里没有 .sample ⇒ 全部 content_text=NULL。
    """
    body = PRELUDE + textwrap.dedent(r'''
        async def main():
            await init_db()
            hooks = BASE / 'repo' / '.git' / 'hooks'
            hooks.mkdir(parents=True)
            (hooks / 'pre-commit.sample').write_text('#!/bin/sh\necho checking\n', encoding='utf-8')
            (hooks / 'applypatch-msg.sample').write_text('#!/bin/sh\n# applypatch\n', encoding='utf-8')
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
                # .git 下的文件不建 location ⇒ 用 is_text_file 直接断言判据
                assert svc.is_text_file(str(hooks / 'pre-commit.sample')) is True, 'sample must be text'
                print('is_text_sample', True)
            print(SENTINEL)
        asyncio.run(main())
    ''')
    assert_ok(run_script(body))


def test_binary_extensions_stay_null():
    """验收 4：真二进制（png/pack/pyc）必须判二进制，不抽正文。"""
    body = PRELUDE + textwrap.dedent(r'''
        async def main():
            await init_db()
            (BASE / 'a.png').write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00' * 100)
            (BASE / 'b.pack').write_bytes(b'PACK\x00\x00\x00\x02' + b'\x00' * 100)
            (BASE / 'c.pyc').write_bytes(b'\x42\x0d\x0d\x0a' + b'\x00' * 100)
            for name in ('a.png', 'b.pack', 'c.pyc'):
                assert svc.is_text_file(str(BASE / name)) is False, name + ' must be binary'
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
                rows = (await s.execute(select(FileEntry))).scalars().all()
                binary = [e for e in rows if e.content_text is None]
                print('entries', len(rows), 'binary', len(binary))
                assert len(binary) == 3, f'expect 3 binary, got {len(binary)}'
            print(SENTINEL)
        asyncio.run(main())
    ''')
    assert_ok(run_script(body))


def test_git_files_excluded_from_locations():
    """验收 5：`.git/**` 下的文件不得建 file_location。

    判据不是「扫到了再标记」，而是「根本没建行」—— 否则队列里全是噪声。
    """
    body = PRELUDE + textwrap.dedent(r'''
        async def main():
            await init_db()
            gd = BASE / 'repo' / '.git'
            (gd / 'objects').mkdir(parents=True)
            (gd / 'config').write_text('[core]\nrepositoryformatversion = 0\n', encoding='utf-8')
            (gd / 'objects' / 'obj1').write_text('fake object', encoding='utf-8')
            (BASE / 'plain.txt').write_text('hello', encoding='utf-8')
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                res = await svc.scan_root(s, root); await s.commit()
                paths = [l.host_path for l in (await s.execute(select(FileLocation))).scalars().all()]
                print('locations', len(paths), 'git_skipped', res.git_files_skipped)
                assert not any('/.git/' in p for p in paths), 'git files leaked into locations: ' + str(paths)
                assert any('plain.txt' in p for p in paths), 'normal file must be indexed'
            print(SENTINEL)
        asyncio.run(main())
    ''')
    assert_ok(run_script(body))


def test_path_rule_inheritance():
    """验收 8：同目录 10 个文件，判 1 个 -> 其余 9 个自动命中同一条规则。

    这是「不删就越积越多」的唯一解：**判一次，全组继承**。
    """
    body = PRELUDE + textwrap.dedent(r'''
        async def main():
            await init_db()
            d = BASE / 'somejob'
            d.mkdir()
            for i in range(10):
                (d / f'f{i}.log').write_text(f'log {i}', encoding='utf-8')
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                rule = PathRule(rel_dir_prefix='somejob', origin_kind='build_artifact', verdict='ask', decided_by='human')
                s.add(rule); await s.commit(); await s.refresh(rule)
                await svc.scan_root(s, root); await s.commit()
                locs = (await s.execute(select(FileLocation))).scalars().all()
                hit = [l for l in locs if l.matched_rule_id == rule.id]
                print('total', len(locs), 'matched', len(hit))
                assert len(hit) == 10, f'expect all 10 matched, got {len(hit)}'
            print(SENTINEL)
        asyncio.run(main())
    ''')
    assert_ok(run_script(body))


def test_origin_kind_classification():
    """origin_kind 必须是纯规则可判定，且 unknown 保留给判不出的。"""
    body = PRELUDE + textwrap.dedent(r'''
        async def main():
            cases = [
                ('node_modules/foo/index.js', '.js', 'build_artifact'),
                ('proj/dist/app.js', '.js', 'build_artifact'),
                ('vendor/lib/x.c', '.c', 'vendored'),
                ('notes.md', '.md', 'unknown'),
            ]
            for rel, ext, want in cases:
                got = svc.compute_origin_kind(rel, ext)
                print(rel, '->', got)
                assert got == want, f'{rel}: expect {want}, got {got}'
            print(SENTINEL)
        asyncio.run(main())
    ''')
    assert_ok(run_script(body))


def test_root_id_filled_for_every_location():
    """root_id 必须每行都有值（多角色 3/3 判定 P1 必修）。"""
    body = PRELUDE + textwrap.dedent(r'''
        async def main():
            await init_db()
            (BASE / 'x.txt').write_text('x', encoding='utf-8')
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
                nulls = (await s.execute(text('SELECT count(*) FROM file_locations WHERE root_id IS NULL'))).fetchone()[0]
                print('root_id_null', nulls)
                assert nulls == 0, 'root_id must be filled for every location'
            print(SENTINEL)
        asyncio.run(main())
    ''')
    assert_ok(run_script(body))
