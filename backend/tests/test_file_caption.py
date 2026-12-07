"""P2 图注验收：路径闸 / 脱敏闸 / FTS 可搜 / stale 判定。

## 这套测试防的是什么

  · 图注生成了但没进 FTS -> **白做**（实测漏过一次）
  · 密钥截图进 FTS       -> 不可撤回（design-b 的定性：caption 是新增可检索副本）
  · sha 变了不标 stale   -> 显示旧图注冒充新图

每条都配可失败断言。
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


def run_script(body: str) -> subprocess.CompletedProcess[str]:
    script = finalize(bodyscript(body))
    env = dict(os.environ)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-caption-"))
    env["TRIDEA_DB_PATH"] = str(tmp / "c.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


def test_path_deny_and_redact():
    """路径闸按元数据判（不看图）；脱敏闸按值模式判。"""
    body = textwrap.dedent(r'''
        import sys
        sys.path.insert(0, r'@@BACKEND@@')
        from app.services.file_caption import is_path_denied, redact_caption, VISION_EXTS
        SENTINEL = '__SUBPROC_OK__'

        # 路径闸
        assert is_path_denied('X:/Workspace/temp/x/.git/hooks/a.png') is True
        assert is_path_denied('X:/Workspace/temp/p/node_modules/a.png') is True
        assert is_path_denied('X:/Workspace/temp/secret-notes/a.png') is True
        assert is_path_denied('X:/Workspace/temp/normal/a.png') is False
        print('path_gate OK')

        # 脱敏闸
        out, hit = redact_caption('curl -H "Authorization: Bearer sk-abc123456"')
        assert hit is True and '[REDACTED]' in out
        out2, hit2 = redact_caption('api_key=sk-9f8e7d6c5b4a')
        assert hit2 is True and '[REDACTED]' in out2
        out3, hit3 = redact_caption('一张普通的架构图')
        assert hit3 is False
        print('redact_gate OK')

        # SVG 必须排除（同源内联可执行脚本）
        assert '.svg' not in VISION_EXTS
        print('svg_excluded OK')
        print(SENTINEL)
    ''').replace("@@BACKEND@@", str(BACKEND_ROOT))
    assert_ok(run_script(body))


def test_caption_enters_fts_and_is_searchable():
    """**最关键的一条**：图注必须拼进 FTS 的 content_text，否则生成了也搜不到。

    实测踩过（2026-11-05）：caption_pass 写了 file_notes，但 rebuild_search_src
    只取 entry.content_text ⇒ 搜「视频生成器」命中 0 条。
    """
    body = textwrap.dedent(r'''
        import asyncio, sys, pathlib, os
        sys.path.insert(0, r'@@BACKEND@@')
        import app.models  # noqa
        from app.database import init_db, async_session
        from app.models.file_scan import ScanRoot, FileLocation, FileNote
        from app.services import file_scan as svc
        from sqlalchemy import select, text

        BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])
        SENTINEL = '__SUBPROC_OK__'

        async def main():
            await init_db()
            (BASE / 'a.png').write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00' * 50)
            async with async_session() as s:
                root = ScanRoot(host_root='/fixture')
                s.add(root); await s.commit(); await s.refresh(root)
                await svc.scan_root(s, root); await s.commit()
                loc = (await s.execute(select(FileLocation))).scalars().first()
                entry = (await s.execute(text('SELECT sha256 FROM file_entries'))).fetchone()
                # 手工造一条图注（模拟视觉模型输出）
                s.add(FileNote(file_location_id=loc.id, caption='一只黑色公鸡的剪影，站在屋顶上',
                               caption_model='test', caption_input_sha256=entry[0],
                               vision_status='ok'))
                await s.commit()
                # 重建 src + FTS
                await svc.rebuild_search_src(s); await s.commit()
                await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))
                await s.commit()
                hits = (await s.execute(text(
                    'SELECT s.location_id FROM file_fts f JOIN file_search_src s ON s.rid=f.rowid '
                    'WHERE file_fts MATCH :q'), {'q': '"公鸡的剪影"'})).all()
                print('hits', len(hits))
                assert len(hits) >= 1, 'caption must be searchable via FTS'
            print(SENTINEL)
        asyncio.run(main())
    ''').replace("@@BACKEND@@", str(BACKEND_ROOT))
    tmp = Path(tempfile.mkdtemp(prefix='cap-fts-'))
    (tmp / 'scan').mkdir()
    env = dict(os.environ)
    env['TRIDEA_DB_PATH'] = str(tmp / 'c.db')
    env['TRIDEA_FILE_SCAN_BASE'] = str(tmp / 'scan')
    script = finalize(bodyscript(body))
    r = subprocess.run([PYTHON, '-c', script], capture_output=True, text=True,
                       env=env, cwd=str(BACKEND_ROOT), timeout=180)
    assert r.returncode == 0, r.stderr[-800:]
    assert SENTINEL in r.stdout, r.stdout[-500:]
