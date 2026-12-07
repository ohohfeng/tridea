"""R4 后端共用底座：GET /api/files/{id}/preview（红→绿 + 变异对照）。

冻结口径：docs/plans/2026-11-05_r4-logic-design.md §2、
docs/plans/2026-11-05_r4-test-criteria.md R4-1~R4-6、lead 15:46/15:50。
只测后端公共底座；不碰任何前端 UI/A/B 选择。所有夹具用临时 DB + ASGITransport
+ 临时图片文件；不发真实 POST 写端点，不碰 8010 / 生产库 / frontend/dist。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import uuid
from datetime import datetime, timedelta
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
API_FILE = BACKEND_ROOT / "app" / "api" / "files.py"
CONTRACT_FILE = BACKEND_ROOT / "tests" / "test_query_param_contract.py"
PY = sys.executable

PNG = b"\x89PNG\r\n\x1a\n" + b"R4-PREVIEW-BYTES-" + b"x" * 96
GIF = b"GIF89a" + b"R4-GIF-BYTES-" + b"y" * 80
WEBP = b"RIFF" + b"\x00" * 4 + b"WEBP" + b"R4-WEBP-" + b"z" * 80


DETAIL_KEYS = frozenset({
    'id', 'host_path', 'rel_path', 'size', 'ext', 'category', 'status', 'decision',
    'has_text', 'truncated', 'mtime', 'first_seen', 'last_seen', 'content_age_days',
    'path_age_days', 'content_preview', 'summary', 'snippet', 'tree_path',
    'summary_stale', 'has_preview', 'preview_url', 'caption', 'caption_model',
    'caption_at', 'vision_status', 'internal_analysis',
})


def assert_detail_keys(detail):
    assert set(detail) == DETAIL_KEYS, ('unexpected detail keys', sorted(set(detail) ^ DETAIL_KEYS))


def detail_contract_script():
    """Inject this exact schema assertion into the two existing child harnesses."""
    import inspect

    return ('DETAIL_KEYS = frozenset(' + repr(sorted(DETAIL_KEYS)) + ')\n'
            + inspect.getsource(assert_detail_keys) + '\n')


def _env(tmp: Path) -> dict:
    env = dict(os.environ)
    env.update({
        "TRIDEA_DB_PATH": str(tmp / "r4.db"),
        "TRIDEA_FILE_SCAN_BASE": str(tmp / "scan"),
        "TRIDEA_TOKEN": "",
        "USERPROFILE": env.get("USERPROFILE") or ('C:' + '\\Users\\example'),
        "LOCALAPPDATA": env.get("LOCALAPPDATA") or ('C:' + '\\Users\\example\\AppData\\Local'),
        "TEMP": env.get("TEMP") or ('C:' + '\\Users\\example\\AppData\\Local\\Temp'),
        "TMP": env.get("TEMP") or ('C:' + '\\Users\\example\\AppData\\Local\\Temp'),
        "PATH": env.get("PATH") or r"C:\Windows\System32;C:\Windows",
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.pop("TRIDEA_TOKEN", None)
    return env


PRELUDE = r'''
import asyncio, os, sys, pathlib, json, sqlite3, hashlib, uuid, datetime, stat, subprocess, shutil
from datetime import timedelta
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa
from app.database import init_db, async_session
from app.models.file_scan import FileEntry, FileLocation, FileNote
from app.main import app
from sqlalchemy import event, select
import httpx

ROOT = pathlib.Path(r'@@ROOT@@')
DB = pathlib.Path(r'@@DB@@')
NOW = datetime.datetime.utcnow()
SENTINEL = '__R4_PROBE_OK__'


def write(rel, data):
    p = ROOT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def png():
    return b'\x89PNG\r\n\x1a\n' + b'R4-PREVIEW-BYTES-' + b'x' * 96


async def seed(*, rel='normal/a.png', data=None, ext='.png', size=None,
               content=b'', sha_override=None, host_override=None):
    data = png() if data is None else data
    # Each fixture gets distinct bytes; FileEntry.sha256 is unique and matches raw.
    data = data + b'#' + rel.encode('utf-8')
    p = write(rel, data)
    digest = hashlib.sha256(data).hexdigest()
    entry = FileEntry(
        id=str(uuid.uuid4()), sha256=sha_override or digest,
        size=len(data) if size is None else size, ext=ext, category='图片',
        content_text=content or None, content_bytes=len(content or b''),
        truncated=False, is_text=bool(content),
    )
    loc = FileLocation(
        id=str(uuid.uuid4()), file_entry_id=entry.id, root_id='r4',
        host_path=host_override or str(p), rel_path=rel,
        size=entry.size, mtime=NOW.timestamp(), ctime=NOW.timestamp(),
        st_dev='0', st_ino='0', hardlink_group='',
        first_seen=NOW - timedelta(days=1), last_seen=NOW,
        status='indexed', origin_kind='user_file', matched_rule_id='rule',
    )
    async with async_session() as s:
        s.add(entry); s.add(loc); await s.commit()
    return loc.id, entry.sha256, p


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')


def snapshot_db():
    con = sqlite3.connect(DB)
    out = {}
    for table in ('file_locations', 'file_entries', 'file_notes'):
        out[table] = con.execute('select * from ' + table + ' order by 1').fetchall()
    con.close()
    return out


def snapshot_disk():
    return {
        str(p.relative_to(ROOT)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns, p.stat().st_size)
        for p in sorted(ROOT.rglob('*')) if p.is_file()
    }
'''.replace('@@BACKEND@@', str(BACKEND_ROOT))


def run_script(body: str, tmp: Path, *, shadow: Path | None = None):
    script = (
        PRELUDE.replace('@@ROOT@@', str(tmp)).replace('@@DB@@', str(tmp / 'r4.db'))
        + '\nasync def main():\n'
        + '    await init_db()\n'
        + textwrap.indent(textwrap.dedent(body).strip() + '\n', '    ')
        + '\n    print(SENTINEL)\nasyncio.run(main())\n'
    )
    env = _env(tmp)
    if shadow:
        env['PYTHONPATH'] = str(shadow) + os.pathsep + str(BACKEND_ROOT)
        script = script.replace("sys.path.insert(0, r'" + str(BACKEND_ROOT) + "')",
                               "sys.path.insert(0, r'" + str(shadow) + "')")
    return subprocess.run([PY, '-B', '-c', script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


def assert_ok(r: subprocess.CompletedProcess[str]):
    assert r.returncode == 0, (r.stdout[-2500:], r.stderr[-2500:])
    assert SENTINEL in r.stdout, r.stdout[-2500:]


SENTINEL = '__R4_PROBE_OK__'


def test_r4_01_preview_returns_exact_bytes_and_headers():
    body = r'''
    lid, digest, path = await seed()
    async with client() as c:
        r = await c.get('/api/files/' + lid + '/preview')
        print('PREVIEW', r.status_code, r.headers.get('content-type'), len(r.content))
        assert r.status_code == 200, r.text[:200]
        assert r.content == path.read_bytes(), 'body must be the real disk bytes'
        assert hashlib.sha256(r.content).hexdigest() == digest
        assert r.headers['content-type'].startswith('image/png')
        assert r.headers['cache-control'] == 'private, max-age=300'
        assert r.headers['etag'] == '"' + digest + '"'
        assert r.headers['x-content-type-options'] == 'nosniff'
        assert 'inline' in r.headers['content-disposition']
        assert r.headers.get('accept-ranges') in ('bytes', 'none')
        assert 'host_path' not in r.text[:200] and str(path) not in r.text[:200]
        not_modified = await c.get('/api/files/' + lid + '/preview', headers={'If-None-Match': '"' + digest + '"'})
        print('NOT_MODIFIED', not_modified.status_code, len(not_modified.content))
        assert not_modified.status_code == 304 and not_modified.content == b''
        ranged = await c.get('/api/files/' + lid + '/preview', headers={'Range': 'bytes=0-7'})
        print('RANGE', ranged.status_code, ranged.headers.get('content-range'), ranged.content)
        assert ranged.status_code == 206 and ranged.content == png()[:8]
        assert ranged.headers['content-range'] == 'bytes 0-7/' + str(len(path.read_bytes()))
        bad_range = await c.get('/api/files/' + lid + '/preview', headers={'Range': 'bytes=999999-'})
        print('BAD_RANGE', bad_range.status_code, bad_range.json())
        assert bad_range.status_code == 416
        assert bad_range.json()['detail']['error'] == 'range_not_satisfiable'
    '''
    with tempfile.TemporaryDirectory() as d:
        assert_ok(run_script(body, Path(d)))


def test_r4_02_detail_adds_only_preview_fields():
    body = r'''
    lid, digest, path = await seed()
    text_id, _digest, _p = await seed(rel=f'note-{uuid.uuid4()}.txt', ext='.txt', content=b'hello r4')
    big_id, _d, _p2 = await seed(rel=f'big-{uuid.uuid4()}.png', data=png() + b'B' * (4 * 1024 * 1024))
    secret_id, _d3, _p3 = await seed(rel=f'secret-notes/secret-{uuid.uuid4()}.png')
    async with client() as c:
        r = await c.get('/api/files/' + lid)
        d = r.json()
        print('DETAIL_KEYS', sorted(d))
        assert_detail_keys(d)
        assert d['internal_analysis'] == {'basis': 'unavailable'}, d
        assert d['has_preview'] is True and d['preview_url'] == '/api/files/' + lid + '/preview'
        for other, want in ((text_id, False), (big_id, False), (secret_id, False)):
            q = (await c.get('/api/files/' + other)).json()
            assert_detail_keys(q)
            assert q['internal_analysis'] == {'basis': 'unavailable'}, q
            print('OTHER', other[:8], q['has_preview'], q['preview_url'])
            assert q['has_preview'] is want and q['preview_url'] is None
        # entry=None 兜底
        from sqlalchemy import delete
        async with async_session() as s:
            await s.execute(delete(FileEntry))
            await s.commit()
        q = (await c.get('/api/files/' + lid)).json()
        assert q['has_preview'] is False and q['preview_url'] is None
        assert q['internal_analysis'] == {'basis': 'unavailable'}, q
    '''
    body = detail_contract_script() + textwrap.dedent(body)
    with tempfile.TemporaryDirectory() as d:
        assert_ok(run_script(body, Path(d)))


def test_detail_schema_rejects_unknown_keys():
    import pytest

    detail = dict.fromkeys(DETAIL_KEYS)
    assert_detail_keys(detail)
    with pytest.raises(AssertionError, match='unexpected detail keys'):
        assert_detail_keys({**detail, 'unexpected_fixture_key': None})
    with pytest.raises(AssertionError, match='unexpected detail keys'):
        assert_detail_keys({key: value for key, value in detail.items() if key != 'internal_analysis'})


def test_r4_03_raw_415_contract_and_hint_fixed():
    body = r'''
    lid, digest, path = await seed()
    async with client() as c:
        r = await c.get('/api/files/' + lid + '/raw')
        print('RAW', r.status_code, r.json())
        assert r.status_code == 415
        d = r.json()['detail']
        assert set(d) == {'readable', 'kind', 'ext', 'size', 'message'}
        assert d['readable'] is False and d['kind'] == 'binary'
        assert d['ext'] == '.png' and d['size'] == len(path.read_bytes())
        blob = json.dumps(d, ensure_ascii=False)
        assert 'file show' not in blob and '--vision' not in blob
        assert '/preview' in blob and '预览与图注都是检索辅助' in blob and '外接 AI 决策前仍须自己过目原图' in blob
    src = pathlib.Path(r'@@API@@').read_text(encoding='utf-8')
    assert 'file show <id> --vision' not in src
    '''.replace('@@API@@', str(API_FILE))
    with tempfile.TemporaryDirectory() as d:
        assert_ok(run_script(body, Path(d)))


def test_r4_04_six_gates_and_unknown_query():
    body = r'''
    ok_id, digest, ok_path = await seed()
    denied_id, _d, denied_path = await seed(rel=f'secret-notes/deny-{uuid.uuid4()}.png')
    too_large_id, _d2, _p2 = await seed(rel='large.png', data=png() + b'L' * (4 * 1024 * 1024))
    text_id, _d3, _p3 = await seed(rel=f'plain-{uuid.uuid4()}.txt', ext='.txt', content=b'text')
    svg_id, _d4, _p4 = await seed(rel=f'vector-{uuid.uuid4()}.svg', ext='.svg')
    missing_id, _d5, missing_path = await seed(rel=f'gone-{uuid.uuid4()}.png')
    os.remove(missing_path)
    changed_id, _d6, changed_path = await seed(rel=f'changed-{uuid.uuid4()}.png')
    changed_path.write_bytes(png() + b'CHANGED!')
    # Windows junction / symlink; skip gracefully only if the host cannot create it.
    link_id, _d7, link_path = await seed(rel=f'linktarget-{uuid.uuid4()}.png')
    link = ROOT / f'link-{uuid.uuid4()}' / 'junction.png'
    link.parent.mkdir(parents=True, exist_ok=True)
    made = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(link.parent.parent / 'linktarget.png')],
                          capture_output=True, text=True)
    link_kind = None
    if made.returncode == 0:
        link_kind = 'junction'
    else:
        try:
            os.symlink(link_path, link)
            link_kind = 'symlink'
        except OSError:
            link_kind = None
    if link_kind:
        from app.services import file_scan as fs_service
        assert fs_service.is_link(str(link)) is True
        link_id, _d8, _lp = await seed(rel=f'unused-link-{uuid.uuid4()}.png', host_override=str(link))
    async with client() as c:
        cases = [
            ('unknown_id', 404, 'not_found'),
            ('path_denied', 403, 'path_denied'),
            ('too_large', 413, 'too_large'),
            ('not_an_image', 415, 'not_an_image'),
            ('svg', 415, 'not_an_image'),
            ('file_missing', 404, 'file_missing'),
            ('sha_mismatch', 409, 'sha_mismatch'),
        ]
        ids = {
            'unknown_id': str(uuid.uuid4()), 'path_denied': denied_id,
            'too_large': too_large_id, 'not_an_image': text_id, 'svg': svg_id,
            'file_missing': missing_id, 'sha_mismatch': changed_id,
        }
        for label, status, err in cases:
            r = await c.get('/api/files/' + ids[label] + '/preview')
            print('GATE', label, r.status_code, r.json() if r.headers.get('content-type','').startswith('application/json') else '<bytes>')
            assert r.status_code == status, (label, r.status_code, r.text[:200])
            assert r.json()['detail']['error'] == err, (label, r.json())
        if link_kind:
            r = await c.get('/api/files/' + link_id + '/preview')
            print('GATE', link_kind, r.status_code, r.json())
            assert r.status_code == 409 and r.json()['detail']['error'] == 'junction_or_link'
        q = await c.get('/api/files/' + ok_id + '/preview?path=E:/etc/passwd')
        print('UNKNOWN_QUERY', q.status_code, q.text[:200])
        assert q.status_code == 422 and 'unknown query parameter' in q.text
        assert 'path' in q.text
    '''
    with tempfile.TemporaryDirectory() as d:
        r=run_script(body, Path(d));assert_ok(r)
        assert 'GATE path_denied 403' in r.stdout and 'GATE too_large 413' in r.stdout
        assert 'GATE sha_mismatch 409' in r.stdout and 'UNKNOWN_QUERY 422' in r.stdout


def test_r4_05_mime_matrix_and_query_guard_registration():
    body = r'''
    cases = [
        ('a.png', '.png', png(), 'image/png'),
        ('a.jpg', '.jpg', png(), 'image/jpeg'),
        ('a.jpeg', '.jpeg', png(), 'image/jpeg'),
        ('a.gif', '.gif', b'GIF89a' + b'g' * 80, 'image/gif'),
        ('a.webp', '.webp', b'RIFF0000WEBP' + b'w' * 80, 'image/webp'),
    ]
    async with client() as c:
        for rel, ext, data, mime in cases:
            fixture_rel = f'{uuid.uuid4()}-{rel}'
            lid, _digest, fixture_path = await seed(rel=fixture_rel, ext=ext, data=data)
            r = await c.get('/api/files/' + lid + '/preview')
            print('MIME', ext, r.status_code, r.headers.get('content-type'))
            assert r.status_code == 200 and r.headers['content-type'].startswith(mime)
            assert r.content == fixture_path.read_bytes()
    contract = pathlib.Path(r'@@CONTRACT@@').read_text(encoding='utf-8')
    assert '("/api/files/{location_id}/preview", "GET")' in contract
    assert 'files-preview' in contract and 'previewx=1' in contract
    '''.replace('@@CONTRACT@@', str(CONTRACT_FILE))
    with tempfile.TemporaryDirectory() as d:
        assert_ok(run_script(body, Path(d)))


def test_r4_06_zero_writes_all_select():
    body = r'''
    lid, digest, path = await seed()
    denied_id, _d, _p = await seed(rel=f'secret-notes/deny-{uuid.uuid4()}.png')
    before_db, before_disk = snapshot_db(), snapshot_disk()
    from app.database import engine
    sqls = []
    def capture(conn, cursor, statement, parameters, context, executemany):
        sqls.append(statement)
    event.listen(engine.sync_engine, 'before_cursor_execute', capture)
    async with client() as c:
        for _ in range(10):
            r = await c.get('/api/files/' + lid + '/preview')
            assert r.status_code == 200
        r304 = await c.get('/api/files/' + lid + '/preview', headers={'If-None-Match': '"' + digest + '"'})
        assert r304.status_code == 304
        for _ in range(5):
            r403 = await c.get('/api/files/' + denied_id + '/preview')
            assert r403.status_code == 403
        r422 = await c.get('/api/files/' + lid + '/preview?url=x')
        assert r422.status_code == 422
    event.remove(engine.sync_engine, 'before_cursor_execute', capture)
    print('SQL_COUNT', len(sqls))
    print('ALL_SELECT', all(s.lstrip().upper().startswith('SELECT') for s in sqls))
    assert sqls and all(s.lstrip().upper().startswith('SELECT') for s in sqls), sqls
    assert not any(k in ' '.join(sqls).upper() for k in ('INSERT ', 'UPDATE ', 'DELETE ', 'CREATE ', 'DROP ', 'ALTER '))
    assert snapshot_db() == before_db, 'DB rows changed during GET preview'
    assert snapshot_disk() == before_disk, 'disk file changed during GET preview'
    '''
    with tempfile.TemporaryDirectory() as d:
        assert_ok(run_script(body, Path(d)))


def _mutant(tmp: Path, old: str, new: str) -> Path:
    shadow = tmp / ('shadow-' + str(len(list(tmp.glob('shadow-*')))))
    shutil.copytree(BACKEND_ROOT / 'app', shadow / 'app',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    target = shadow / 'app' / 'api' / 'files.py'
    src = target.read_text(encoding='utf-8')
    assert old in src, old[:120]
    target.write_text(src.replace(old, new, 1), encoding='utf-8')
    return shadow


def _mutation_probe(lid_expr: str, expected_status: int, expected_error: str):
    return r'''
    lid, digest, path = await seed(rel=f'secret-notes/x-{uuid.uuid4()}.png')
    async with client() as c:
        r = await c.get('/api/files/' + lid + '/preview')
        print('MUTATION_STATUS', r.status_code, r.json() if r.headers.get('content-type','').startswith('application/json') else '<bytes>')
        assert r.status_code == @@STATUS@@, r.text[:200]
        assert r.json()['detail']['error'] == '@@ERROR@@', r.json()
    '''.replace('@@STATUS@@', str(expected_status)).replace('@@ERROR@@', expected_error)


def test_r4_mutation_blacklist_off_is_red():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        good = run_script(_mutation_probe('', 403, 'path_denied'), tmp)
        assert_ok(good)
        shadow = _mutant(tmp, '    if file_caption.is_path_denied(loc.host_path):\n        raise _preview_error(403, "path_denied")',
                         '    pass')
        bad = run_script(_mutation_probe('', 403, 'path_denied'), tmp, shadow=shadow)
        assert bad.returncode != 0 and 'MUTATION_STATUS 200' in bad.stdout, (bad.stdout, bad.stderr)
        print('R4_MUTATION_RED[blacklist_off]')


def test_r4_mutation_size_limit_relaxed_is_red():
    probe = r'''
    lid, digest, path = await seed(rel=f'big-{uuid.uuid4()}.png', data=png() + b'B' * (4 * 1024 * 1024))
    async with client() as c:
        r = await c.get('/api/files/' + lid + '/preview')
        print('MUTATION_STATUS', r.status_code)
        assert r.status_code == 413 and r.json()['detail']['error'] == 'too_large'
    '''
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        assert_ok(run_script(probe, tmp))
        shadow = _mutant(tmp, 'PREVIEW_MAX_IMAGE_BYTES = file_caption.MAX_IMAGE_BYTES',
                         'PREVIEW_MAX_IMAGE_BYTES = 100 * 1024 * 1024')
        bad = run_script(probe, tmp, shadow=shadow)
        assert bad.returncode != 0 and 'MUTATION_STATUS 200' in bad.stdout, (bad.stdout, bad.stderr)
        print('R4_MUTATION_RED[size_limit_relaxed]')


def test_r4_mutation_link_gate_off_is_red():
    probe = r'''
    import subprocess as sp, os
    lid, digest, target = await seed(rel=f'target-{uuid.uuid4()}.png')
    link = ROOT / f'link-{uuid.uuid4()}' / 'junction.png'
    link.parent.mkdir(parents=True, exist_ok=True)
    made = sp.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)], capture_output=True, text=True)
    if made.returncode != 0:
        try: os.symlink(target, link)
        except OSError: print('SKIP_NO_LINK_PERMISSION'); return
    from app.services import file_scan as fs_service
    assert fs_service.is_link(str(link)) is True
    link_id, _d, _p = await seed(rel=f'unused-{uuid.uuid4()}.png', host_override=str(link))
    async with client() as c:
        r = await c.get('/api/files/' + link_id + '/preview')
        print('MUTATION_STATUS', r.status_code, r.json() if r.headers.get('content-type','').startswith('application/json') else '<bytes>')
        assert r.status_code == 409 and r.json()['detail']['error'] == 'junction_or_link'
    '''
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        good = run_script(probe, tmp)
        assert_ok(good)
        if 'SKIP_NO_LINK_PERMISSION' in good.stdout:
            print('R4_MUTATION_INCONCLUSIVE[link_not_creatable]')
            return
        shadow = _mutant(tmp, '    if fs_service.is_link(real) or not stat.S_ISREG(st.st_mode):\n        raise _preview_error(409, "junction_or_link")',
                         '    pass')
        bad = run_script(probe, tmp, shadow=shadow)
        assert bad.returncode != 0, (bad.stdout, bad.stderr)
        print('R4_MUTATION_RED[link_gate_off]')


def test_r4_mutation_sha_check_off_is_red():
    probe = r'''
    lid, digest, path = await seed(rel=f'changed-{uuid.uuid4()}.png')
    path.write_bytes(png() + b'CHANGED!')
    async with client() as c:
        r = await c.get('/api/files/' + lid + '/preview')
        print('MUTATION_STATUS', r.status_code, r.json() if r.headers.get('content-type','').startswith('application/json') else '<bytes>')
        assert r.status_code == 409 and r.json()['detail']['error'] == 'sha_mismatch'
    '''
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        assert_ok(run_script(probe, tmp))
        shadow = _mutant(tmp, '    if len(raw) != (entry.size or 0) or file_caption._sha256_bytes(raw) != entry.sha256:\n        raise _preview_error(409, "sha_mismatch")',
                         '    pass')
        bad = run_script(probe, tmp, shadow=shadow)
        assert bad.returncode != 0 and 'MUTATION_STATUS 200' in bad.stdout, (bad.stdout, bad.stderr)
        print('R4_MUTATION_RED[sha_check_off]')


def test_r4_mutation_fake_hint_back_is_red():
    probe = r'''
    src = pathlib.Path(r'@@API@@').read_text(encoding='utf-8')
    assert 'file show <id> --vision' not in src
    '''.replace('@@API@@', str(API_FILE))
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        assert_ok(run_script(probe, tmp))
        shadow = _mutant(tmp, '该文件没有文本正文（图片/二进制）。可用 GET /api/files/{id}/preview 查看原图字节；预览与图注都是检索辅助，不是唯一真源；外接 AI 决策前仍须自己过目原图',
                         '该文件没有文本正文（图片/二进制）。要判断内容请用 file show <id> --vision（P2）。')
        # probe reads API_FILE directly; point it at shadow through an env-free replacement.
        probe_mut = probe.replace(str(API_FILE), str(shadow / 'app' / 'api' / 'files.py'))
        bad = run_script(probe_mut, tmp)
        assert bad.returncode != 0, (bad.stdout, bad.stderr)
        print('R4_MUTATION_RED[fake_hint_back]')


def test_r4_mutation_endpoint_write_is_red():
    probe = r'''
    lid, digest, path = await seed()
    before = snapshot_db()
    async with client() as c:
        r = await c.get('/api/files/' + lid + '/preview')
        assert r.status_code == 200
    assert snapshot_db() == before, 'GET preview must not write DB'
    '''
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        assert_ok(run_script(probe, tmp))
        shadow = _mutant(tmp, '            raw = f.read()',
                         '            raw = f.read()\n    async with async_session() as _s:\n        _s.add(FileNote(file_location_id=loc.id, caption="r4-write-mutant"))\n        await _s.commit()')
        bad = run_script(probe, tmp, shadow=shadow)
        assert bad.returncode != 0, (bad.stdout, bad.stderr)
        print('R4_MUTATION_RED[endpoint_writes_db]')
