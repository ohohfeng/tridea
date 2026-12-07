"""删除暂存安全集成测试：走人工批次、decide、run_once 与隔离磁盘。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import textwrap
import uuid
import tempfile
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TASK_TEMP_ROOT = Path(os.environ.get('TRIDEA_STAGING_TEST_ROOT',
                                    tempfile.mkdtemp(prefix="tridea-release-staging-")))
RUNTIME_ROOT = TASK_TEMP_ROOT / "runtime"
PYTHON = sys.executable


def _runtime(name: str) -> tuple[Path, dict[str, str]]:
    """每个隔离子进程有自己的 DB、扫描树、暂存树和用户临时目录。"""
    root = RUNTIME_ROOT / f"{name[:24]}-{uuid.uuid4().hex[:12]}"
    for child in ("scan", "pending", "tmp", "local", "roaming"):
        (root / child).mkdir(parents=True, exist_ok=True)
    env = {
        key: os.environ[key]
        for key in ("PATH", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT")
        if os.environ.get(key)
    }
    env.update({
        "TRIDEA_DB_PATH": str(root / "test.db"),
        "TRIDEA_FILE_SCAN_BASE": str(root / "scan"),
        "TRIDEA_HOST_PREFIX": "",
        "TRIDEA_PENDING_DELETE_DIR": str(root / "pending"),
        "TEMP": str(root / "tmp"),
        "TMP": str(root / "tmp"),
        "TMPDIR": str(root / "tmp"),
        "USERPROFILE": str(root),
        "LOCALAPPDATA": str(root / "local"),
        "APPDATA": str(root / "roaming"),
        "HOME": str(root),
        "PYTHONPATH": str(BACKEND_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return root, env


def _run(body: str, *, name: str) -> subprocess.CompletedProcess[str]:
    root, env = _runtime(name)
    script = (
        "import asyncio, os, pathlib, sys, json, hashlib\n"
        f"sys.path.insert(0, {str(BACKEND_ROOT)!r})\n"
        "import app.models\n"
        "from app.database import init_db, async_session\n"
        "from app.models.file_scan import FileEntry, FileLocation\n"
        "from app.models.work import WorkItem\n"
        "from app.services import file_executor as ex\n"
        "from sqlalchemy import select\n"
        "from pathlib import Path\n"
        "from datetime import datetime, timedelta, timezone\n"
        "BASE = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])\n"
        "SENTINEL = '__SUBPROC_OK__'\n"
        "async def make_client():\n"
        "    from app.main import app\n"
        "    import httpx\n"
        "    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')\n"
        "async def approved_file():\n"
        "    data = b'approved stage fixture' * 65536\n"
        "    src = BASE / 'candidate.exe'\n"
        "    src.write_bytes(data)\n"
        "    async with async_session() as s:\n"
        "        entry = FileEntry(sha256=hashlib.sha256(data).hexdigest(), size=len(data), ext='.exe', category='其他')\n"
        "        s.add(entry); await s.flush()\n"
        "        loc = FileLocation(file_entry_id=entry.id, host_path=str(src), rel_path=src.name, size=len(data), mtime=0, status='indexed', origin_kind='unknown')\n"
        "        s.add(loc); await s.commit()\n"
        "    async with await make_client() as c:\n"
        "        r = await c.post('/api/files/approval-batches', json={'location_ids':[loc.id], 'by':'human'})\n"
        "        assert r.status_code == 200, r.text\n"
        "        r = await c.post(f'/api/files/{loc.id}/decide', json={'action':'delete','by':'agent:staging-test'})\n"
        "        assert r.status_code == 200, r.text\n"
        "    return src, data, loc.id, r.json()['work_id']\n"
        "async def main():\n"
        "    await init_db()\n"
        + textwrap.indent(bodyscript(body, strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script_path = root / "script.py"
    script_path.write_text(finalize(script), encoding="utf-8")
    proc = subprocess.run(
        [PYTHON, str(script_path)], cwd=str(BACKEND_ROOT), env=env,
        capture_output=True, text=True, timeout=180,
    )
    (root / "stdout.txt").write_text(proc.stdout, encoding="utf-8")
    (root / "stderr.txt").write_text(proc.stderr, encoding="utf-8")
    (root / "command.json").write_text(json.dumps({
        "args": proc.args, "cwd": str(BACKEND_ROOT), "env_names": sorted(env),
        "exit_code": proc.returncode,
    }, indent=2), encoding="utf-8")
    return proc


def test_unc_share_root_canonicalization_ignores_root_trailing_separator():
    from app.services.file_staging_windows import _canonical

    share_root = r"\\server\share"
    assert _canonical(share_root) == _canonical(share_root + "\\")
    extended_root = "\\\\?\\UNC\\" + share_root[2:] + "\\"
    assert _canonical(share_root) == _canonical(extended_root)


def test_pinned_unc_share_root_matches_child_parent_spelling():
    import ntpath

    from app.services.file_staging_windows import DirectoryChain, _PinnedDirectory

    chain = object.__new__(DirectoryChain)
    pinned_root = _PinnedDirectory(r"\\server\share", handle=1, volume=0, file_id=0)
    chain._handles = [pinned_root]

    assert chain._pinned(ntpath.dirname(r"\\server\share\child")) is pinned_root


def test_device_namespace_and_drive_roots_keep_their_existing_canonical_spelling():
    import ntpath

    from app.services.file_staging_windows import _canonical

    device_root = "\\\\.\\E:\\"
    drive_root = "C:\\"
    assert _canonical(device_root) == ntpath.normcase(ntpath.normpath(device_root))
    assert _canonical(drive_root) == ntpath.normcase(ntpath.normpath(drive_root))


def test_approved_agent_delete_stages_unique_files_and_records_seven_day_receipts():
    """碰撞不得覆盖对象；同 SHA 不同路径仍各有自己的暂存回执。"""
    body = r'''
stage = pathlib.Path(os.environ['TRIDEA_PENDING_DELETE_DIR'])
ex.PENDING_DELETE_DIR = str(stage)
data = b"same bytes from two distinct paths"
sha = hashlib.sha256(data).hexdigest()
sources = [BASE / "one" / "same.txt", BASE / "two" / "same.txt"]
for source in sources:
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(data)
# 预置两个碰撞目标；任何一份都不能被覆盖。
(stage / "same.txt").write_bytes(b"keep existing basename")
sha_collision = stage / f"same__{sha[:8]}.txt"
sha_collision.write_bytes(b"keep existing sha-name")
async with async_session() as s:
    entry = FileEntry(sha256=sha, size=len(data), ext=".txt", category="文档",
                      content_text="same", content_bytes=len(data), is_text=True)
    s.add(entry); await s.flush()
    locs = []
    for source in sources:
        loc = FileLocation(
            file_entry_id=entry.id, host_path=str(source), rel_path=source.name,
            size=len(data), mtime=0, status="indexed", origin_kind="unknown",
            matched_rule_id=None, hardlink_group=None,
        )
        s.add(loc); await s.flush(); locs.append(loc)
    await s.commit()
ids = [loc.id for loc in locs]
async with await make_client() as c:
    batch = await c.post("/api/files/approval-batches",
                         json={"location_ids": ids, "note": "synthetic approval", "by": "human"})
    assert batch.status_code == 200, batch.text
    assert batch.json()["created_by"] == "human", batch.json()
    for lid in ids:
        decided = await c.post(f"/api/files/{lid}/decide",
                               json={"action": "delete", "by": "agent:staging-test",
                                     "reason": "synthetic approved deletion"})
        assert decided.status_code == 200, decided.text
        assert decided.json()["queued"] is True, decided.json()
stats = await ex.run_once()
assert stats["ok"] == 2 and stats["rejected"] == 0 and stats["failed"] == 0, stats
assert all(not source.exists() for source in sources), sources
assert (stage / "same.txt").read_bytes() == b"keep existing basename"
assert sha_collision.read_bytes() == b"keep existing sha-name"
async with async_session() as s:
    saved_locs = [await s.get(FileLocation, lid) for lid in ids]
    items = (await s.execute(select(WorkItem).where(WorkItem.target_id.in_(ids)))).scalars().all()
assert all(loc.status == "executed" for loc in saved_locs), saved_locs
assert all(loc.archived_to for loc in saved_locs), saved_locs
assert len({loc.archived_to for loc in saved_locs}) == 2, saved_locs
assert len({Path(loc.archived_to).name for loc in saved_locs}) == 2, saved_locs
assert len(items) == 2 and all(item.status == "done" for item in items), items
receipts = [json.loads(item.result) for item in items]
for receipt in receipts:
    assert receipt["action"] == "delete_staged", receipt
    assert receipt["src"] in {str(p) for p in sources}, receipt
    assert receipt["sha256"] == sha and receipt["size"] == len(data), receipt
    assert Path(receipt["dst"]).read_bytes() == data, receipt
    staged_at = datetime.fromisoformat(receipt["staged_at"].replace("Z", "+00:00"))
    not_before = datetime.fromisoformat(receipt["delete_not_before"].replace("Z", "+00:00"))
    assert not_before - staged_at == timedelta(days=7), receipt
    assert staged_at.tzinfo == timezone.utc, receipt
print(SENTINEL)
'''
    proc = _run(body, name="approved-collision")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout, proc.stdout[-1000:]


@pytest.mark.parametrize("cross_error", ["exdev", "win17"])
def test_cross_device_copy_locks_both_files_and_verifies_before_source_removal(cross_error):
    """仅注入跨卷错误，实际读写、核验、handle disposition 与 close 均真实执行。"""
    body = r'''
import errno, ctypes
src, data, lid, wid = await approved_file()
stage = pathlib.Path(os.environ['TRIDEA_PENDING_DELETE_DIR'])
original_rename = ex._WindowsLockedFile.rename_no_replace
attempted = []
def rename(handle, destination):
    if handle.path == str(src):
        if CROSS_ERROR == "exdev":
            raise OSError(errno.EXDEV, "synthetic cross-device")
        raise ctypes.WinError(17)
    return original_rename(handle, destination)
ex._WindowsLockedFile.rename_no_replace = rename
original_delete = ex._WindowsLockedFile.mark_delete
def mark_delete(handle):
    if handle.path == str(src):
        # 最终删除源前，源与已经写完的目标均应还被本执行器锁定。
        destinations = [p for p in stage.iterdir() if p.is_file()]
        assert len(destinations) == 1, destinations
        for p in (src, destinations[0]):
            try:
                with open(p, "wb") as file:
                    file.write(b"must not overwrite")
            except PermissionError as exc:
                attempted.append((str(p), getattr(exc, "winerror", None)))
            else:
                raise AssertionError(f"LOCK_MISSING {p}")
        try:
            os.replace(src, BASE / "stolen.exe")
        except PermissionError:
            pass
        else:
            raise AssertionError("SOURCE_RENAME_WAS_NOT_BLOCKED")
    return original_delete(handle)
ex._WindowsLockedFile.mark_delete = mark_delete
stats = await ex.run_once()
assert stats['ok'] == 1 and stats['failed'] == 0, stats
assert len(attempted) == 2, attempted
assert not src.exists(), "source path must be removed only after verified copy"
async with async_session() as s:
    item = await s.get(WorkItem, wid)
    loc = await s.get(FileLocation, lid)
assert item.status == 'done' and loc.status == 'executed', (item.status, loc.status)
receipt = json.loads(item.result)
assert receipt['method'] == 'verified_copy', receipt
assert receipt['source_removed'] is True, receipt
assert receipt['sha256'] == hashlib.sha256(data).hexdigest(), receipt
assert receipt['size'] == len(data), receipt
assert Path(receipt['dst']).read_bytes() == data, receipt
assert loc.archived_to == receipt['dst'], loc.archived_to
print(SENTINEL)
'''.replace("CROSS_ERROR", repr(cross_error))
    proc = _run(body, name=f"copy-{cross_error}")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout, proc.stdout[-1000:]


@pytest.mark.parametrize("case", ["source_parent", "target_parent", "hardlink", "terminal", "db_group"])
def test_execution_rechecks_links_and_terminal_or_shared_locations(case):
    body = r'''
src, data, lid, wid = await approved_file()
stage = Path(os.environ['TRIDEA_PENDING_DELETE_DIR'])
reason = {"source_parent":"source_is_reparse", "target_parent":"target_is_reparse",
          "hardlink":"hardlink_shared", "terminal":"terminal_state",
          "db_group":"hardlink_group_shared"}[CASE]
if CASE.endswith("parent"):
    import subprocess
    actual = BASE / "actual"
    actual.mkdir()
    link = BASE / "linked"
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(actual)], capture_output=True)
    assert made.returncode == 0, made.stderr
    if CASE == "source_parent":
        replacement = actual / src.name
        replacement.write_bytes(data)
        async with async_session() as s:
            item = await s.get(WorkItem, wid)
            loc = await s.get(FileLocation, lid)
            item.payload = {**item.payload, 'host_path':str(link / src.name)}
            loc.host_path = str(link / src.name)
            await s.commit()
    else:
        ex.PENDING_DELETE_DIR = str(link / 'pending')
elif CASE == "hardlink":
    os.link(src, BASE / 'other.exe')
elif CASE == "terminal":
    async with async_session() as s:
        loc = await s.get(FileLocation, lid)
        loc.status = 'disposed'
        await s.commit()
else:
    async with async_session() as s:
        loc = await s.get(FileLocation, lid)
        loc.hardlink_group = 'changed-group'
        s.add(FileLocation(file_entry_id=loc.file_entry_id, host_path=str(BASE / 'db-only.exe'),
                           status='indexed', hardlink_group='changed-group'))
        await s.commit()
stats = await ex.run_once()
assert stats['ok'] == 0 and reason in stats['reasons'], stats
assert src.read_bytes() == data
assert not list(stage.iterdir()), list(stage.iterdir())
async with async_session() as s:
    item = await s.get(WorkItem, wid)
assert item.status == 'failed' and reason in item.result, item.result
if CASE.endswith("parent"):
    assert link.is_junction()
    removed = subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True)
    assert removed.returncode == 0, removed.stderr
    assert actual.is_dir(), 'junction target must survive'
print(SENTINEL)
'''.replace("CASE", repr(case))
    proc = _run(body, name=f"execution-{case}")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout


@pytest.mark.parametrize("fault", ["sha", "length", "no_space", "flush", "writer_close",
                                 "remove", "source_close", "target_close", "source_changed", "mapped_source"])
def test_cross_device_faults_never_report_done_and_preserve_a_verified_copy(fault):
    """注入文件系统边界故障；只准清自己创建的未验证partial。"""
    body = r'''
import errno
src, data, lid, wid = await approved_file()
stage = Path(os.environ['TRIDEA_PENDING_DELETE_DIR'])
keep = stage / 'not-ours.txt'
keep.write_bytes(b'not ours')
real_rename = ex._WindowsLockedFile.rename_no_replace
def rename(handle, destination):
    if handle.path == str(src):
        raise OSError(errno.EXDEV, 'synthetic cross device')
    return real_rename(handle, destination)
ex._WindowsLockedFile.rename_no_replace = rename
real_as_file = ex._WindowsLockedFile.as_file
class FaultWriter:
    def __init__(self, file): self.file = file
    def __getattr__(self, attr): return getattr(self.file, attr)
    def __enter__(self): return self
    def __exit__(self, typ, val, tb):
        self.file.close()
        if FAULT == 'writer_close': raise OSError(errno.EIO, 'synthetic writer close')
    def write(self, value):
        if FAULT == 'no_space': raise OSError(errno.ENOSPC, 'synthetic no space')
        if FAULT == 'length': return len(value)  # 磁盘长度必须独立检查，不能信write返回值。
        if FAULT == 'sha': return self.file.write(b'?' * len(value))
        return self.file.write(value)
def as_file(handle, mode):
    file = real_as_file(handle, mode)
    if handle.path != str(src) and mode == 'r+b':
        return FaultWriter(file)
    return file
ex._WindowsLockedFile.as_file = as_file
real_flush = ex._WindowsLockedFile.flush
mapped = None
if FAULT == 'mapped_source':
    import mmap
    with open(src, 'r+b') as file:
        mapped = mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_WRITE)
def flush(handle):
    if FAULT == 'flush': raise OSError(errno.EIO, 'synthetic flush failure')
    if FAULT == 'mapped_source':
        mapped[0:1] = b'!'
        mapped.flush()
    return real_flush(handle)
ex._WindowsLockedFile.flush = flush
real_delete = ex._WindowsLockedFile.mark_delete
def mark_delete(handle):
    if handle.path == str(src) and FAULT == 'remove':
        raise PermissionError(errno.EACCES, 'synthetic source remove denied')
    return real_delete(handle)
ex._WindowsLockedFile.mark_delete = mark_delete
real_close = ex._WindowsLockedFile.close
failed_close = []
def close(handle):
    source_case = FAULT == 'source_close' and handle.path == str(src)
    target_case = FAULT == 'target_close' and handle.path != str(src)
    if (source_case or target_case) and not failed_close:
        failed_close.append(handle.path)
        raise OSError(errno.EIO, 'synthetic handle close result unknown')
    return real_close(handle)
ex._WindowsLockedFile.close = close
if FAULT == 'source_changed':
    original_lstat = ex.os.lstat
    reads = []
    def lstat(path, *a, **kw):
        st = original_lstat(path, *a, **kw)
        if str(path) == str(src):
            reads.append(str(path))
            if len(reads) > 3:
                class Changed:
                    def __getattr__(self, name): return getattr(st, name)
                    st_ino = st.st_ino + 1
                return Changed()
        return st
    ex.os.lstat = lstat
stats = await ex.run_once()
if mapped is not None: mapped.close()
assert stats['ok'] == 0 and stats['failed'] == 1, stats
async with async_session() as s:
    item = await s.get(WorkItem, wid)
    loc = await s.get(FileLocation, lid)
assert item.status == 'failed' and loc.status == 'approved', (item.status, loc.status)
receipt = json.loads(item.result)
if FAULT == 'mapped_source':
    # Windows保留的可写mapping本身阻挡exclusive CreateFile，而非等copy后才发现。
    assert receipt['reason'] == 'stage_failed' and receipt['detail']['winerror'] == 32, receipt
else:
    assert receipt['reason'] in {'copy_failed','copy_verify_failed','source_changed','source_remove_failed',
                                  'source_removal_unconfirmed','target_close_failed'}, receipt
assert keep.read_bytes() == b'not ours'
other = [p for p in stage.iterdir() if p != keep]
if FAULT in ('remove', 'source_close', 'target_close'):
    assert len(other) == 1 and other[0].read_bytes() == data, (other, receipt)
    assert receipt['detail']['verified_copy'] is True, receipt
    if FAULT == 'remove': assert src.read_bytes() == data
else:
    assert src.read_bytes() == data, receipt
    assert not other, (other, receipt)
print(SENTINEL)
'''.replace("FAULT", repr(fault))
    proc = _run(body, name=f"copy-fault-{fault}")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout


@pytest.mark.parametrize("fault", ["permission", "io", "readonly", "existing_writer", "size", "sha"])
def test_non_cross_device_failures_preserve_source_without_copying(fault):
    body = r'''
import errno, stat
src, data, lid, wid = await approved_file()
stage = Path(os.environ['TRIDEA_PENDING_DELETE_DIR'])
held = None
if FAULT == 'readonly':
    os.chmod(src, stat.S_IREAD)
elif FAULT == 'existing_writer':
    held = open(src, 'r+b')
elif FAULT in ('sha', 'size'):
    async with async_session() as s:
        item = await s.get(WorkItem, wid)
        item.payload = {**item.payload, ('sha256' if FAULT == 'sha' else 'size'): ('0'*64 if FAULT == 'sha' else len(data)+1)}
        await s.commit()
else:
    def rename(handle, destination):
        code = errno.EACCES if FAULT == 'permission' else errno.EIO
        raise OSError(code, 'not a cross-device error')
    ex._WindowsLockedFile.rename_no_replace = rename
stats = await ex.run_once()
if held: held.close()
if FAULT == 'readonly': os.chmod(src, stat.S_IREAD | stat.S_IWRITE)
assert stats['ok'] == 0 and stats['failed'] + stats['rejected'] == 1, stats
assert src.read_bytes() == data
assert not list(stage.iterdir()), list(stage.iterdir())
async with async_session() as s:
    item = await s.get(WorkItem, wid)
assert item.status == 'failed', item.status
print(SENTINEL)
'''.replace("FAULT", repr(fault))
    proc = _run(body, name=f"no-copy-{fault}")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout


@pytest.mark.parametrize("value", ["", "   ", "relative/pending", "E:relative", "\\rooted"])
def test_invalid_explicit_configuration_fails_closed_through_run_once(value):
    body = r'''
src, data, lid, wid = await approved_file()
stage = Path(os.environ['TRIDEA_PENDING_DELETE_DIR'])
ex.PENDING_DELETE_DIR = VALUE
stats = await ex.run_once()
assert stats['ok'] == 0 and stats['reasons'] == ['invalid_pending_delete_dir'], stats
assert src.read_bytes() == data
assert not list(stage.iterdir()), list(stage.iterdir())
print(SENTINEL)
'''.replace("VALUE", repr(value))
    proc = _run(body, name="invalid-config")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="CMD single-key loader contract")
def test_native_launcher_passes_synthetic_env_key_to_new_process():
    """只执行取出的单键加载语句，绝不执行真实 launcher 或读取真实 .env。"""
    source = (BACKEND_ROOT / "run-native.bat").read_bytes()
    source.decode("ascii")
    text = source.decode("ascii")
    start = text.index('REM Pending-delete staging:')
    finish = text.index('\n:pending_delete_configured', start) + len('\n:pending_delete_configured')
    loader = text[start:finish]
    assert 'TRIDEA_PENDING_DELETE_ENV_FILE=' in loader
    root, env = _runtime("native-env")
    target = root / "staging with spaces"
    dot_env = root / "synthetic.env"
    dot_env.write_text(f"UNRELATED_SETTING=discard-me\nTRIDEA_PENDING_DELETE_DIR={target}\n", encoding="ascii")
    # 文件位置由公开环境接口选择；真实loader bytes保持不改。
    env["TRIDEA_PENDING_DELETE_ENV_FILE"] = str(dot_env)
    probe = root / "probe.py"
    probe.write_text(
        "import os\nfrom app.services import file_executor as ex\n"
        f"assert ex.PENDING_DELETE_DIR == {str(target)!r}, ex.PENDING_DELETE_DIR\n"
        "print('__SUBPROC_OK__')\n", encoding="ascii",
    )
    command = root / "synthetic-loader.bat"
    command.write_text(
        f'@echo off\nsetlocal\n{loader}\n'
        f'"{PYTHON}" "{probe}"\nexit /b %errorlevel%\n', encoding="ascii",
    )
    env.pop("TRIDEA_PENDING_DELETE_DIR")
    proc = subprocess.run(["cmd", "/d", "/c", str(command)], env=env, cwd=str(root),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert SENTINEL in proc.stdout and "discard-me" not in proc.stdout + proc.stderr


@pytest.mark.parametrize("value", [None, r"\\synthetic-server\share\pending", r"X:\synthetic\pending"])
def test_fresh_process_consumes_default_or_explicit_absolute_configuration(value):
    root, env = _runtime("config-import")
    if value is None:
        env.pop("TRIDEA_PENDING_DELETE_DIR")
        data_root = Path(env["LOCALAPPDATA"]) / "Tridea" if sys.platform == "win32" else root / ".tridea"
        expected = str(data_root / "pending-delete")
    else:
        env["TRIDEA_PENDING_DELETE_DIR"] = value
        expected = value
    body = (
        "from app.services import file_executor as ex\n"
        f"assert ex.PENDING_DELETE_DIR == {expected!r}, ex.PENDING_DELETE_DIR\n"
        f"assert ex._configured_pending_delete_dir(ex.PENDING_DELETE_DIR) == {os.path.normpath(expected)!r}\n"
        "print('__SUBPROC_OK__')"
    )
    proc = subprocess.run([PYTHON, "-c", finalize(bodyscript(body, strict=True))],
                          cwd=str(BACKEND_ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert SENTINEL in proc.stdout


def test_absent_native_env_file_retains_the_documented_default():
    root, env = _runtime('missing-native-env-file')
    env.pop('TRIDEA_PENDING_DELETE_DIR', None)
    env['TRIDEA_PENDING_DELETE_ENV_FILE'] = str(root / 'does-not-exist.env')
    data_root = Path(env["LOCALAPPDATA"]) / "Tridea" if sys.platform == "win32" else root / ".tridea"
    expected = str(data_root / "pending-delete")
    body = (
        'from app.services import file_executor as ex\n'
        f"assert ex.PENDING_DELETE_DIR == {expected!r}, ex.PENDING_DELETE_DIR\n"
        "print('__SUBPROC_OK__')"
    )
    proc = subprocess.run([PYTHON, '-c', finalize(bodyscript(body, strict=True))],
                          cwd=str(BACKEND_ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert SENTINEL in proc.stdout


def test_invalid_stage_configuration_does_not_block_keep_or_archive_work():
    body = r'''
src, data, lid, wid = await approved_file()
ex.PENDING_DELETE_DIR = 'invalid-relative-staging'
async with async_session() as s:
    item = await s.get(WorkItem, wid)
    item.payload = {**item.payload, 'action':'archive', 'target_path':str(BASE / 'archived.exe')}
    await s.commit()
stats = await ex.run_once()
assert stats['ok'] == 1, stats
assert (BASE / 'archived.exe').read_bytes() == data and not src.exists()
print(SENTINEL)
'''
    proc = _run(body, name="invalid-config-archive")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout


def test_racing_destination_collision_cannot_overwrite_existing_object():
    body = r'''
src, data, lid, wid = await approved_file()
original = ex._WindowsLockedFile.rename_no_replace
raced = []
def rename(handle, destination):
    if not raced:
        Path(destination).write_bytes(b'racing owner must survive')
        raced.append(Path(destination))
    return original(handle, destination)
ex._WindowsLockedFile.rename_no_replace = rename
stats = await ex.run_once()
assert stats['ok'] == 1, stats
assert raced[0].read_bytes() == b'racing owner must survive', raced
async with async_session() as s:
    item = await s.get(WorkItem, wid)
receipt = json.loads(item.result)
assert Path(receipt['dst']) != raced[0], receipt
assert Path(receipt['dst']).read_bytes() == data
assert not src.exists()
print(SENTINEL)
'''
    proc = _run(body, name="racing-collision")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout


def test_no_payload_hash_or_size_computes_and_checks_live_bytes_before_copy():
    body = r'''
import errno
src, data, lid, wid = await approved_file()
async with async_session() as s:
    item = await s.get(WorkItem, wid)
    item.payload = {**item.payload, 'sha256':None, 'size':None}
    await s.commit()
def rename(handle, destination): raise OSError(errno.EXDEV, 'synthetic cross-device')
ex._WindowsLockedFile.rename_no_replace = rename
stats = await ex.run_once()
assert stats['ok'] == 1, stats
async with async_session() as s: item = await s.get(WorkItem, wid)
receipt = json.loads(item.result)
assert receipt['sha256'] == hashlib.sha256(data).hexdigest(), receipt
assert receipt['size'] == len(data), receipt
assert Path(receipt['dst']).read_bytes() == data and not src.exists()
print(SENTINEL)
'''
    proc = _run(body, name="missing-hash-size")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout


def test_unauthorized_agent_work_cannot_touch_disk_or_claim_a_batch():
    body = r'''
src, data, lid, wid = await approved_file()
async with async_session() as s:
    item = await s.get(WorkItem, wid)
    item.payload = {**item.payload, 'approval_batch_id':None}
    await s.commit()
stats = await ex.run_once()
assert stats['rejected'] == 1 and stats['reasons'] == ['invalid_batch_authorization'], stats
assert src.read_bytes() == data
assert not list(Path(os.environ['TRIDEA_PENDING_DELETE_DIR']).iterdir())
async with async_session() as s: item = await s.get(WorkItem, wid)
assert item.status == 'failed', item.status
print(SENTINEL)
'''
    proc = _run(body, name="unauthorized-agent")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout


@pytest.mark.parametrize("mode", ["same", "copy"])
@pytest.mark.parametrize("component", ["stage", "ancestor", "source_parent"])
def test_directory_swap_is_blocked_at_the_native_file_action(mode, component):
    """真实rename/junction替换攻击必须被持目录handle阻断，原文件API仍真正执行。"""
    body = r'''
import errno, subprocess
src, data, lid, wid = await approved_file()
tree = BASE.parent / 'target-tree'
stage = tree / 'stage'
stage.mkdir(parents=True)
ex.PENDING_DELETE_DIR = str(stage)
outside = BASE.parent / 'synthetic-outside'
outside.mkdir()
(outside / 'stage').mkdir()
marker = outside / 'untouched.txt'
marker.write_bytes(b'outside must survive')
component = stage if COMPONENT == 'stage' else (tree if COMPONENT == 'ancestor' else BASE)
saved = component.with_name(component.name + '-saved')
attempts = []
native_actions = []
def swap_then_run(action):
    try:
        component.rename(saved)
    except OSError as exc:
        attempts.append(('blocked', getattr(exc, 'winerror', None)))
        return action()
    linked = False
    try:
        made = subprocess.run(['cmd','/c','mklink','/J',str(component),str(outside)], capture_output=True)
        assert made.returncode == 0, made.stderr
        linked = True
        attempts.append(('swapped', None))
        return action()
    finally:
        if linked:
            assert component.is_junction(), component
            removed = subprocess.run(['cmd','/c','rmdir',str(component)], capture_output=True)
            assert removed.returncode == 0, removed.stderr
        saved.rename(component)
original_rename = ex._WindowsLockedFile.rename_no_replace
original_init = ex._WindowsLockedFile.__init__
def rename(handle, destination):
    if MODE == 'copy': raise OSError(errno.EXDEV, 'synthetic cross-device')
    def action():
        native_actions.append('rename')
        return original_rename(handle, destination)
    return swap_then_run(action)
def initialize(handle, path, **kwargs):
    if kwargs.get('create_new'):
        def action():
            native_actions.append('CREATE_NEW')
            return original_init(handle, path, **kwargs)
        return swap_then_run(action)
    return original_init(handle, path, **kwargs)
ex._WindowsLockedFile.rename_no_replace = rename
ex._WindowsLockedFile.__init__ = initialize
stats = await ex.run_once()
assert attempts and attempts[0][0] == 'blocked', (attempts, stats)
assert attempts[0][1] in (5, 32, 33), attempts
assert native_actions == ['rename' if MODE == 'same' else 'CREATE_NEW'], native_actions
assert stats['ok'] == 1, stats
async with async_session() as s: item = await s.get(WorkItem, wid)
receipt = json.loads(item.result)
assert Path(receipt['dst']).parent == stage and Path(receipt['dst']).read_bytes() == data, receipt
assert marker.read_bytes() == b'outside must survive'
assert {p.name for p in outside.iterdir()} == {'stage','untouched.txt'}, list(outside.iterdir())
assert not src.exists()
print(SENTINEL)
'''.replace("MODE", repr(mode)).replace("COMPONENT", repr(component))
    proc = _run(body, name=f"r2-dir-swap-{mode}-{component}")
    assert proc.returncode == 0, (proc.stdout[-3500:], proc.stderr[-3500:])
    assert SENTINEL in proc.stdout


@pytest.mark.parametrize("spelling", ["slash-question", "slash-dot", "back-question", "mixed-dot"])
def test_device_namespace_spellings_fail_closed_before_disk_actions(spelling):
    body = r'''
src, data, lid, wid = await approved_file()
runtime = BASE.parent
logical = runtime / "device-stage"
plain = str(logical).replace("\\", "/")
ex.PENDING_DELETE_DIR = {
    "slash-question": "//?/" + plain,
    "slash-dot": "//./" + plain,
    "back-question": "\\\\?\\" + str(logical),
    "mixed-dot": "/\\./" + plain,
}[SPELLING]
# Invalid configuration must fail before target-path inspection, let alone a write.
# Only the exact, already-created source may reach the real precheck. The trap does
# not repeat the product's namespace normalization and never permits a target API.
assert logical.is_relative_to(runtime) and runtime.is_relative_to(TASK_ROOT)
disk_attempts = []
def guarded_makedirs(path, *args, **kwargs):
    disk_attempts.append(('mkdir', str(path)))
    raise AssertionError('INVALID_CONFIG_REACHED_TARGET_MKDIR')
ex.os.makedirs = guarded_makedirs
original = ex._path_has_reparse_component
def guarded_reparse(path, **kw):
    if str(path) != str(src):
        disk_attempts.append(('inspect', str(path)))
        raise AssertionError('INVALID_CONFIG_REACHED_TARGET_INSPECTION')
    return original(path, **kw)
ex._path_has_reparse_component = guarded_reparse
stats = await ex.run_once()
assert stats['ok'] == 0 and stats['reasons'] == ['invalid_pending_delete_dir'], stats
assert disk_attempts == [], disk_attempts
assert src.read_bytes() == data
assert not logical.exists()
print(SENTINEL)
'''.replace("SPELLING", repr(spelling)).replace("TASK_ROOT", repr(str(TASK_TEMP_ROOT)))
    proc = _run(body, name="r2-device-config")
    assert proc.returncode == 0, (proc.stdout[-2500:], proc.stderr[-2500:])
    assert SENTINEL in proc.stdout


def test_create_new_metadata_failure_cleans_only_its_exact_owned_handle():
    body = r'''
import errno
src, data, lid, wid = await approved_file()
stage = Path(os.environ['TRIDEA_PENDING_DELETE_DIR'])
keep = stage / 'not-ours.txt'
keep.write_bytes(b'keep me')
def rename(handle, destination): raise OSError(errno.EXDEV, 'synthetic cross-device')
ex._WindowsLockedFile.rename_no_replace = rename
original = ex._WindowsLockedFile._get_info
metadata_attempted = []
def query(handle):
    if Path(handle.path).parent == stage:
        metadata_attempted.append(handle.path)
        raise OSError(errno.EIO, 'synthetic metadata query failed after CREATE_NEW')
    return original(handle)
ex._WindowsLockedFile._get_info = query
stats = await ex.run_once()
assert metadata_attempted, 'fault must occur after exact destination CREATE_NEW'
assert stats['ok'] == 0 and stats['failed'] == 1, stats
assert src.read_bytes() == data
assert list(stage.iterdir()) == [keep], list(stage.iterdir())
assert keep.read_bytes() == b'keep me'
async with async_session() as s: item = await s.get(WorkItem, wid)
receipt = json.loads(item.result)
assert receipt['detail']['dst'] == metadata_attempted[0], receipt
print(SENTINEL)
'''
    proc = _run(body, name="r2-metadata-failed")
    assert proc.returncode == 0, (proc.stdout[-3500:], proc.stderr[-3500:])
    assert SENTINEL in proc.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="CMD single-key loader contract")
@pytest.mark.parametrize('kind', ['empty', 'missing', 'priority', 'unc', 'unicode',
                                 'prefix-missing', 'dotenv-unicode'])
def test_native_configuration_presence_priority_and_path_spelling(kind):
    root, env = _runtime('r2-native-presence')
    bat = (BACKEND_ROOT / 'run-native.bat').read_text(encoding='ascii')
    start = bat.index('REM Pending-delete staging:')
    finish = bat.index('\n:pending_delete_configured', start) + len('\n:pending_delete_configured')
    block = bat[start:finish]
    inherited = '' if kind == 'empty' else str(root / 'environment chosen')
    configured = str(root / 'file chosen')
    if kind == 'unc': inherited = r'\\synthetic-server\share\pending with spaces'
    if kind == 'unicode': inherited = str(root / '待删 暂存')
    if kind == 'dotenv-unicode': configured = str(root / '待删 暂存')
    if kind in ('missing', 'prefix-missing', 'dotenv-unicode'):
        env.pop('TRIDEA_PENDING_DELETE_DIR', None)
        if kind == 'prefix-missing': env['TRIDEA_PENDING_DELETE_DIR_OLD'] = str(root / 'old path')
        expected = configured
    else:
        env['TRIDEA_PENDING_DELETE_DIR'] = inherited
        expected = inherited
    dot_env = root / 'synthetic.env'
    dot_env.write_text('TRIDEA_PENDING_DELETE_DIR=' + configured + '\n', encoding='utf-8')
    env['TRIDEA_PENDING_DELETE_ENV_FILE'] = str(dot_env)
    probe = root / 'probe.py'
    probe.write_text(
        'import os\nfrom app.services import file_executor as ex\n'
        f'assert ex.PENDING_DELETE_DIR == {expected!r}, repr(ex.PENDING_DELETE_DIR)\n'
        "print('__SUBPROC_OK__')\n", encoding='utf-8')
    command = root / 'synthetic-loader.bat'
    command.write_text(f'@echo off\nsetlocal\nchcp 936 >nul\n{block}\n"{PYTHON}" "{probe}"\nexit /b %errorlevel%\n', encoding='ascii')
    proc = subprocess.run(['cmd','/d','/c',str(command)], cwd=str(root), env=env,
                          capture_output=True, text=True, timeout=60,
                          creationflags=subprocess.CREATE_NO_WINDOW)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert SENTINEL in proc.stdout


def test_runtime_root_can_be_redirected_for_an_isolated_gate():
    root, env = _runtime('r2-runtime-owner')
    redirect = root / 'gate-owned-runtime'
    env['TRIDEA_STAGING_TEST_ROOT'] = str(redirect)
    script = (
        'import runpy\nfrom pathlib import Path\n'
        f'scope=runpy.run_path({str(Path(__file__))!r})\n'
        "created, env = scope['_runtime']('redirected-child')\n"
        f'assert Path(created).is_relative_to({str(redirect)!r}), created\n'
        "print('__SUBPROC_OK__')\n")
    proc = subprocess.run([PYTHON,'-c',finalize(script)], cwd=str(BACKEND_ROOT), env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert SENTINEL in proc.stdout
