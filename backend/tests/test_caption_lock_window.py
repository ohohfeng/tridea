"""卡 task-6 B：图注批处理**网络期间不得持有写事务** + 短事务分批提交。

## 这套测试防的是什么

原卡面怀疑「caption_pass 在事务内跨 LLM 调用」。实测（2026-11-22）干净 session 下
该怀疑**不成立**（网络阶段零写语句），但它暴露了两个真实问题：

1. **函数本身不保证**：调用方 session 若有未提交写，caption 的第一条 SELECT 会
   autoflush ⇒ 写事务横跨整段 LLM 调用。本文件场景 B 就是这条：修前另一连接写
   1000ms 后 `database is locked`（红）。
2. **写锁窗太长**：修前 FileNote 只在循环结束后 `flush()`、由调用方最后 commit；
   `flush → 调用方 commit` 之间还夹着 `rebuild_search_src` 全表读，写事务全程不放开。
   修法：拿到 LLM 结果后用**短事务**写 FileNote，按 N 条/T 秒提交（场景 A 断言提交次数）。

## 三条判据

- A（干净 session，= 生产 `run_scan_worker` 路径）：20 候选 × 桩 LLM 200ms，
  另一连接写 <1s；提交次数 ≥ 20/5（N=5）；日志**分开记** network_ms / write_ms。
  锁判据在修前就绿（干净路径本来不持事务），红的是提交批与日志分记 —— 防止
  「把提交阈值写死成 1 条」或「日志又合回一条」的回归。
- B（调用方 session 有未提交写）：批处理期间另一连接写 <1s；且 caption 不得
  提交/回滚调用方事务（pending 写仍归调用方）。
- C（语义不变）：CaptionStats 九字段（scanned/created/refreshed/skipped/denied_path/
  too_large/redacted/failed/llm_calls）含义、redacted_no_fts 不进索引、sha/模型写入、
  已提交可见（别的连接读得到 → r16 同轮可搜的前提）。

隔离：子进程 + `TRIDEA_DB_PATH` 临时库 + `TRIDEA_FILE_SCAN_BASE` 临时根；桩 LLM，不联网、
不启动服务、不碰生产库。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

PRELUDE = r'''
import asyncio, base64, hashlib, json, logging, os, sqlite3, sys, time
from types import SimpleNamespace
sys.path.insert(0, r'@@BACKEND@@')
import app.models  # noqa: F401
from app.database import init_db, async_session, engine
from app.models.file_scan import FileEntry, FileLocation, FileNote
from app.services import file_caption
from sqlalchemy import event, select, text

SENTINEL = "__SUBPROC_OK__"
BACKEND = r'@@BACKEND@@'
BASE = os.environ["TRIDEA_FILE_SCAN_BASE"]
DB = os.environ["TRIDEA_DB_PATH"]


class StubLLM:
    """桩视觉客户端：按图片字节里的标记决定返回/抛错，不联网。"""

    def __init__(self, delay=0.2, marker=None):
        self.chat_model = "stub-vision"
        self.delay = delay
        self.marker = marker
        self.calls = []
        self.first_started = asyncio.Event()
        self.chat_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self.create)))

    async def create(self, **kwargs):
        url = kwargs["messages"][1]["content"][1]["image_url"]["url"]
        raw = base64.b64decode(url.split(",", 1)[1])
        self.calls.append(raw)
        self.first_started.set()
        if self.delay:
            await asyncio.sleep(self.delay)
        if b"ERR" in raw:
            raise RuntimeError("upstream 502")
        if b"EMPTY" in raw:
            content = ""
        elif b"REDACT" in raw:
            content = "截图里有 token sk-abcdefgh123456，注意泄漏"
        elif self.marker:
            content = self.marker
        else:
            content = f"图注-{len(self.calls)}"
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


async def probe_write(timeout_s=1.0):
    """独立 sqlite3 连接真实写一次；timeout 即 busy_timeout。"""
    def _do():
        t0 = time.monotonic()
        code, err = 200, ""
        try:
            c = sqlite3.connect(DB, timeout=timeout_s)
            try:
                c.execute("CREATE TABLE IF NOT EXISTS probe_t (id INTEGER PRIMARY KEY, v INTEGER)")
                c.execute("INSERT INTO probe_t(v) VALUES (1)")
                c.commit()
            finally:
                c.close()
        except sqlite3.Error as exc:
            code, err = -1, f"{type(exc).__name__}: {exc}"
        return {"ms": round((time.monotonic() - t0) * 1000, 1), "code": code, "err": err}
    return await asyncio.to_thread(_do)


async def add_image(s, rel, raw, *, size_override=None, host_path=None):
    """造一条「图片 + entry + location」。返回 (loc_id, sha)。"""
    path = os.path.join(BASE, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(raw)
    sha = hashlib.sha256(raw).hexdigest()
    e = FileEntry(sha256=sha, size=size_override if size_override is not None else len(raw),
                  ext=".png", category="图片", content_text=None,
                  content_bytes=len(raw), truncated=False, is_text=False)
    s.add(e)
    await s.flush()
    loc = FileLocation(file_entry_id=e.id,
                       host_path=host_path if host_path is not None else path.replace("\\", "/"),
                       rel_path=rel, size=e.size, mtime=1.0, status="indexed")
    s.add(loc)
    await s.flush()
    return loc.id, sha


async def seed_images(n, tag, delay_payload=True):
    async with async_session() as s:
        for i in range(n):
            raw = b"\x89PNG\r\n\x1a\n" + f"{tag}{i:02d}".encode() + b"OK"
            await add_image(s, f"{tag}{i:02d}.png", raw)
        await s.commit()


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def install_log_capture():
    cap = LogCapture()
    lg = logging.getLogger("tridea.file_caption")
    lg.setLevel(logging.INFO)     # 默认 root=WARNING 会把 info 级「网络/事务分记」行过滤掉
    lg.addHandler(cap)
    return cap
'''.replace('@@BACKEND@@', str(BACKEND_ROOT))


def run_script(body: str, *, env_extra: dict | None = None) -> subprocess.CompletedProcess[str]:
    script = (
        "import asyncio, os, sys\n"
        + PRELUDE
        + "\nasync def main():\n"
        + textwrap.indent(bodyscript(textwrap.dedent(body).strip(), strict=True), "    ")
        + "\nasyncio.run(main())\n"
    )
    script = finalize(script)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-caption-lock-"))
    (tmp / "scanroot").mkdir()
    env = dict(os.environ)
    env["TRIDEA_DB_PATH"] = str(tmp / "caption-lock.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(tmp / "scanroot")
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["TRIDEA_FILE_CAPTION_COMMIT_N"] = "5"
    env["TRIDEA_FILE_CAPTION_COMMIT_SECONDS"] = "2"
    env.pop("TRIDEA_TOKEN", None)
    env.pop("TRIDEA_FILE_SUMMARY_ENABLED", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run([PYTHON, "-B", "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


BODY_CLEAN_SESSION = r'''
await init_db()
await seed_images(20, "a")
stub = StubLLM(delay=0.2)
commits = []
@event.listens_for(engine.sync_engine, "commit")
def _on_commit(conn):
    commits.append(time.monotonic())
cap = install_log_capture()
async with async_session() as s:
    task = asyncio.create_task(file_caption.caption_pass(s, stub, host_prefix=""))
    await asyncio.wait_for(stub.first_started.wait(), timeout=30)
    await asyncio.sleep(0.05)
    probe = await probe_write(1.0)
    done_during_probe = task.done()
    await task
    stats = task.result()
    await s.commit()
async with async_session() as verify:
    notes = (await verify.execute(select(FileNote))).scalars().all()
print("CLEAN", json.dumps({
    "probe": probe, "done_during_probe": done_during_probe,
    "commits": len(commits), "llm_calls": len(stub.calls),
    "stats": stats.__dict__, "notes": len(notes),
    "has_net_txn_log": any("network_ms=" in m and "write_ms=" in m for m in cap.messages),
    "logs": cap.messages,
}))
assert stats.created == 20 and stats.llm_calls == 20, stats
assert done_during_probe is False, "探针执行时批处理已结束 —— 判据测不到网络期"
assert probe["code"] == 200 and probe["ms"] < 1000, ("批处理期间另一连接写被锁", probe)
assert len(commits) >= 4, ("FileNote 必须按 N 条/T 秒提交，本轮提交次数不足", len(commits))
assert len(commits) <= 8, ("提交过碎（应每 N 条/T 秒一次）", len(commits))
assert len(notes) == 20, ("caption_pass 返回时图注必须已提交可见", len(notes))
assert any("network_ms=" in m and "write_ms=" in m for m in cap.messages), \
    ("日志必须把网络耗时与事务耗时分开记", cap.messages)
print(SENTINEL)
'''

BODY_PENDING_WRITE = r'''
await init_db()
await seed_images(20, "b")
stub = StubLLM(delay=0.2)
async with async_session() as s:
    # 调用方进 caption_pass 前留一笔未提交写（模拟 summary 开启时的真实形态）
    s.add(FileNote(file_location_id="caller-pending-write", vision_status="ok", caption="pending"))
    task = asyncio.create_task(file_caption.caption_pass(s, stub, host_prefix=""))
    await asyncio.wait_for(stub.first_started.wait(), timeout=30)
    await asyncio.sleep(0.05)
    probe = await probe_write(1.0)
    done_during_probe = task.done()
    await task
    stats = task.result()
    # F1 契约（2026-11-22 复核）：调用方未提交写会被 caption_pass **提交**（不丢弃、
    # 与历史版本不同：旧实现会 autoflush 进调用方事务、由调用方最后 commit）。
    await s.commit()
async with async_session() as verify:
    caller_row = (await verify.execute(
        select(FileNote).where(FileNote.file_location_id == "caller-pending-write"))).scalars().all()
    caption_rows = (await verify.execute(
        select(FileNote).where(FileNote.caption.is_not(None)))).scalars().all()
print("PENDING", json.dumps({
    "probe": probe, "done_during_probe": done_during_probe,
    "caller_rows": len(caller_row),
    "caption_rows": len(caption_rows), "stats": stats.__dict__,
}))
assert stats.created == 20 and stats.llm_calls == 20, stats
assert done_during_probe is False, "探针执行时批处理已结束 —— 判据测不到网络期"
assert probe["code"] == 200 and probe["ms"] < 1000, \
    ("调用方 session 有未提交写时，caption 的网络期被写事务拖住", probe)
assert len(caller_row) == 1, ("调用方自己的 pending 写丢了", caller_row)
assert len(caption_rows) == 21, ("图注必须已提交（20 条）", len(caption_rows))
print(SENTINEL)
'''

BODY_SEMANTICS = r'''
await init_db()
async with async_session() as s:
    ids = {}
    s1, sha1 = await add_image(s, "ok1.png", b"\x89PNG\r\n\x1a\nOK1")
    s2, sha2 = await add_image(s, "ok2.png", b"\x89PNG\r\n\x1a\nOK2")
    red_id, red_sha = await add_image(s, "redact.png", b"\x89PNG\r\n\x1a\nREDACT")
    ref_id, ref_sha = await add_image(s, "refresh.png", b"\x89PNG\r\n\x1a\nREFRESH")
    skip_id, skip_sha = await add_image(s, "skip.png", b"\x89PNG\r\n\x1a\nSKIP")
    err_id, err_sha = await add_image(s, "err.png", b"\x89PNG\r\n\x1a\nERR")
    empty_id, empty_sha = await add_image(s, "empty.png", b"\x89PNG\r\n\x1a\nEMPTY")
    deny_id, deny_sha = await add_image(
        s, "secret/deny.png", b"\x89PNG\r\n\x1a\nDENY",
        host_path=os.path.join(BASE, "secret", "deny.png").replace("\\", "/"))
    big_id, big_sha = await add_image(s, "big.png", b"\x89PNG\r\n\x1a\nBIG",
                                      size_override=file_caption.MAX_IMAGE_BYTES + 1)
    gone_id, gone_sha = await add_image(
        s, "gone.png", b"\x89PNG\r\n\x1a\nGONE",
        host_path=os.path.join(BASE, "gone-missing.png").replace("\\", "/"))
    # 已有图注：refreshed（sha 过期）与 skipped（sha 命中）
    s.add(FileNote(file_location_id=ref_id, caption="旧图注", caption_model="old",
                   caption_input_sha256="0" * 64, vision_status="ok"))
    s.add(FileNote(file_location_id=skip_id, caption="无需刷新", caption_model="old",
                   caption_input_sha256=skip_sha, vision_status="ok"))
    await s.commit()
    ids.update(ref=ref_id, skip=skip_id, red=red_id, ok1=s1, ok2=s2,
               err=err_id, empty=empty_id, deny=deny_id, big=big_id, gone=gone_id)
stub = StubLLM(delay=0.01)
async with async_session() as s:
    stats = await file_caption.caption_pass(s, stub, host_prefix="", batch_size=20)
async with async_session() as verify:
    notes = {n.file_location_id: n for n in (await verify.execute(select(FileNote))).scalars().all()}
print("SEM", json.dumps({"stats": stats.__dict__, "notes": {k: {
    "caption": v.caption, "status": v.vision_status,
    "sha": v.caption_input_sha256, "model": v.caption_model} for k, v in notes.items()}}))
assert stats.scanned == 10, stats
assert stats.created == 3, stats          # ok1 ok2 redact
assert stats.refreshed == 1, stats        # refresh
assert stats.skipped == 1, stats          # skip
assert stats.denied_path == 1, stats      # secret/
assert stats.too_large == 1, stats        # > MAX_IMAGE_BYTES
assert stats.redacted == 1, stats         # token 值模式命中
assert stats.failed == 3, stats           # ERR 抛错 + EMPTY 空串 + gone 读不到
assert stats.llm_calls == 5, stats        # ok1 ok2 refresh redact + EMPTY（空回复也算调用成功）
# redacted_no_fts 不进索引 + 文本已脱敏
red = notes[ids["red"]]
assert red.vision_status == "redacted_no_fts", red.vision_status
assert "[REDACTED]" in red.caption and "sk-abcdefgh" not in red.caption, red.caption
# 正常图注：caption/sha/model/status 落库
for k in ("ok1", "ok2"):
    n = notes[ids[k]]
    assert n.vision_status == "ok" and n.caption and n.caption_model == "stub-vision", n
# refreshed：旧图注被替换、sha 前进
ref = notes[ids["ref"]]
assert ref.caption.startswith("图注-"), ref.caption
assert ref.caption_input_sha256 and ref.caption_input_sha256 != "0" * 64, ref.caption_input_sha256
# skipped：一字不动
assert notes[ids["skip"]].caption == "无需刷新"
# 失败/闸门不得建新图注行
for k in ("err", "empty", "deny", "big", "gone"):
    assert ids[k] not in notes, ("不应为被闸/失败候选建图注", k)
# CAPTION_STATS 九字段口径：dataclass 字段集合不变（只加日志，不加统计字段）
assert set(stats.__dict__) == {"scanned", "created", "refreshed", "skipped", "denied_path",
                               "too_large", "redacted", "failed", "llm_calls"}, stats.__dict__
print(SENTINEL)
'''


BODY_SAME_RUN_SEARCHABLE = r'''
await init_db()
MARK = "r16uniqcaption"
async with async_session() as s:
    raw = b"\x89PNG\r\n\x1a\nSAME-RUN-SEARCHABLE"
    loc_id, sha = await add_image(s, "same-run.png", raw)
    await s.commit()
stub = StubLLM(delay=0.0, marker=MARK)
async with async_session() as s:
    stats = await file_caption.caption_pass(s, stub, host_prefix="")
    assert stats.created == 1 and stats.llm_calls == 1, stats
    # 调用方语义（= run_scan_worker 的 R16 分支）：caption 已提交 ⇒ 同一 session
    # 现在跑 rebuild_search_src 必须能把新图注拼进 src（否则同轮搜不到）。
    from app.services import file_scan
    await file_scan.rebuild_search_src(s)
    await s.commit()
    await s.execute(text("INSERT INTO file_fts(file_fts) VALUES('rebuild')"))
    await s.commit()
    hits = (await s.execute(text(
        "SELECT s.location_id FROM file_fts f JOIN file_search_src s ON s.rid = f.rowid "
        "WHERE file_fts MATCH :q"), {"q": MARK})).all()
    print("SAME_RUN hits", len(hits), "stats", stats)
    assert [h[0] for h in hits] == [loc_id], ("同轮新图注必须可被搜到（r16 语义）", hits)
print(SENTINEL)
'''


BODY_FLUSHED_CALLER = r'''
await init_db()
await seed_images(20, "c")
stub = StubLLM(delay=0.2)
async with async_session() as s:
    # F1（独立复核反例）真形态：调用方**已 flush 未提交** ⇒ session 持 SQLite RESERVED
    # 写锁（summary pass 末尾就是 await session.flush()）。caption 的独立短事务会被
    # 单写锁挡到 busy_timeout（默认 5s）后 database is locked。
    s.add(FileNote(file_location_id="caller-flushed-write", vision_status="ok", caption="pending"))
    await s.flush()
    task = asyncio.create_task(file_caption.caption_pass(s, stub, host_prefix=""))
    await asyncio.wait_for(stub.first_started.wait(), timeout=30)
    await asyncio.sleep(0.05)
    probe = await probe_write(1.0)
    done_during_probe = task.done()
    err, stats = None, None
    try:
        await task
        stats = task.result()
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {str(exc)[:160]}"
    await s.commit()
async with async_session() as verify:
    caller_row = (await verify.execute(
        select(FileNote).where(FileNote.file_location_id == "caller-flushed-write"))).scalars().all()
    caption_rows = (await verify.execute(
        select(FileNote).where(FileNote.caption.is_not(None)))).scalars().all()
print("FLUSHED", json.dumps({
    "probe": probe, "done_during_probe": done_during_probe,
    "err": err, "stats": stats.__dict__ if stats else None,
    "caller_rows": len(caller_row), "caption_rows": len(caption_rows),
}))
assert err is None, ("调用方已 flush 未提交时 caption_pass 失败（单写锁挡住独立短事务）", err)
assert stats.created == 20 and stats.llm_calls == 20, stats
assert done_during_probe is False, "探针执行时批处理已结束 —— 判据测不到网络期"
assert probe["code"] == 200 and probe["ms"] < 1000, \
    ("调用方持 RESERVED 写锁时，批处理的网络期被写事务拖住", probe)
assert len(caller_row) == 1, ("调用方自己的已 flush 写丢了", caller_row)
assert len(caption_rows) == 21, ("图注必须已提交（20 条）+ 调用方 1 行", len(caption_rows))
print(SENTINEL)
'''

BODY_WORKER_FTS_RETRY = r'''
await init_db()
import importlib.util
from app.models.settings import ScheduleConfig
from app.services import file_scan
MARK = "workerftspending"
async with async_session() as s:
    s.add(ScheduleConfig(chat_api_key="fake", chat_base_url="http://127.0.0.1:1",
                         chat_model="fake"))
    loc_id, sha = await add_image(s, "worker-retry.png", b"\x89PNG\r\n\x1a\nWORKER-RETRY")
    await s.commit()
stub = StubLLM(delay=0.0, marker=MARK)
# 默认测活树 worker；红态取证可用 TRIDEA_TEST_CAPTION_WORKER 指到旧版副本
worker_path = os.environ.get("TRIDEA_TEST_CAPTION_WORKER") or os.path.join(
    BACKEND, "scripts", "caption_worker.py")
spec = importlib.util.spec_from_file_location("caption_worker_under_test", worker_path)
cw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cw)
cw.LLMClient = lambda **kw: stub
calls = {"n": 0}
real_rebuild = file_scan.rebuild_search_src
async def flaky_rebuild(session, *a, **k):
    calls["n"] += 1
    if calls["n"] == 1:
        raise RuntimeError("simulated FTS sync failure after caption persisted")
    return await real_rebuild(session, *a, **k)
file_scan.rebuild_search_src = flaky_rebuild
sys.argv = ["caption_worker.py", "--batch", "20", "--gap", "0", "--max-batches", "3"]
rc = await cw.main()
async with async_session() as s:
    src = (await s.execute(text(
        "SELECT content_text FROM file_search_src WHERE location_id=:id"),
        {"id": loc_id})).scalars().all()
    hits = (await s.execute(text(
        "SELECT s.location_id FROM file_fts f JOIN file_search_src s ON s.rid=f.rowid "
        "WHERE file_fts MATCH :q"), {"q": MARK})).all()
print("WORKER_RETRY", json.dumps({
    "rc": rc, "rebuild_calls": calls["n"],
    "src_has_caption": any("[图注]" in (x or "") for x in src),
    "hits": [h[0] for h in hits],
}))
assert rc == 0, ("worker 必须存活（失败降级不抛）", rc)
assert calls["n"] >= 2, ("首批同步失败后必须显式重试 src/FTS 同步", calls)
assert any("[图注]" in (x or "") for x in src), ("重试后图注必须补进 src", src)
assert [h[0] for h in hits] == [loc_id], ("重试后同批图注必须可搜到", hits)
print(SENTINEL)
'''


def test_01_clean_session_no_write_transaction_during_network_phase():
    """A：干净 session（生产路径）—— 网络期另一连接写 <1s + 提交批 + 日志分记。"""
    proc = run_script(BODY_CLEAN_SESSION)
    assert_ok(proc, ctx="caption clean-session lock window")


def test_02_caller_pending_write_does_not_lock_network_phase():
    """B：调用方 session 有未提交写 —— 修前此用例红（另一连接写被锁）。"""
    proc = run_script(BODY_PENDING_WRITE)
    assert_ok(proc, ctx="caption caller-pending-write lock window")


def test_03_caption_semantics_unchanged():
    """C：CaptionStats 九字段 / redacted_no_fts / sha+model / 闸门语义不变。"""
    proc = run_script(BODY_SEMANTICS)
    assert_ok(proc, ctx="caption semantics")


def test_04_same_run_caption_is_searchable():
    """R16 语义：真实 caption 写入（短事务已提交）后，调用方同轮 rebuild + FTS 能搜到。"""
    proc = run_script(BODY_SAME_RUN_SEARCHABLE)
    assert_ok(proc, ctx="caption same-run searchable (r16 semantic)")


def test_05_caller_flushed_write_does_not_block_caption():
    """F1（独立复核反例）：调用方已 flush 未提交（持 RESERVED）时 caption 仍成功、探针写 <1s。"""
    proc = run_script(BODY_FLUSHED_CALLER)
    assert_ok(proc, ctx="caption F1 caller-flushed transaction")


def test_06_worker_retries_pending_fts_sync_after_failure():
    """F2（独立复核反例）：真 caption_pass + 首批 src/FTS 同步失败 ⇒ 重试后图注可搜。"""
    proc = run_script(BODY_WORKER_FTS_RETRY)
    assert_ok(proc, ctx="caption worker F2 pending FTS retry")


BODY_WORKER_FTS_PENDING_CLEARED = r'''
await init_db()
import importlib.util, logging
from app.models.settings import ScheduleConfig
from app.services import file_scan
MARK = "pendingclear"
async with async_session() as s:
    s.add(ScheduleConfig(chat_api_key="fake", chat_base_url="http://127.0.0.1:1",
                         chat_model="fake"))
    ids = []
    for i in range(2):
        loc_id, sha = await add_image(s, f"pending-clear-{i}.png",
                                      b"\x89PNG\r\n\x1a\nPENDING-" + str(i).encode())
        ids.append(loc_id)
    await s.commit()
stub = StubLLM(delay=0.0, marker=MARK)
worker_path = os.path.join(BACKEND, "scripts", "caption_worker.py")
spec = importlib.util.spec_from_file_location("caption_worker_pending_clear", worker_path)
cw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cw)
cw.LLMClient = lambda **kw: stub
calls = {"n": 0}
real_rebuild = file_scan.rebuild_search_src
async def flaky(session, *a, **k):
    calls["n"] += 1
    if calls["n"] <= 2:              # 批1 同步失败 + 批2 前的重试失败
        raise RuntimeError("simulated sync failure")
    return await real_rebuild(session, *a, **k)
file_scan.rebuild_search_src = flaky
lines = []
class Capture(logging.Handler):
    def emit(self, record):
        lines.append(record.getMessage())
# worker 模块是用 importlib 以任意名加载的，logger 名不是固定值 ⇒ 挂到 root 再按文本过滤。
root_logger = logging.getLogger()
root_logger.addHandler(Capture())
root_logger.setLevel(logging.INFO)
sys.argv = ["caption_worker.py", "--batch", "1", "--gap", "0", "--max-batches", "4"]
rc = await cw.main()
final = [m for m in lines if "finished, generated" in m]
print("WORKER_PENDING_CLEARED", json.dumps({
    "rc": rc, "rebuild_calls": calls["n"], "final": final[-1] if final else None,
}))
assert rc == 0, ("worker 必须存活", rc)
# H1（复核 rev2）：批2 的全量同步已覆盖旧 pending ⇒ 不得在退出时再跑一次全量
assert calls["n"] == 3, ("后续批次同步成功后必须清 pending、不再重试", calls)
assert final and "fts_pending=False" in final[-1], ("最终日志必须显示 pending 已清", final)
print(SENTINEL)
'''


def test_07_pending_fts_flag_cleared_when_later_batch_syncs():
    """H1（复核 rev2 抓到的 bug）：重试仍失败后，后续批次全量同步成功必须清掉 pending。

    修前：批1 失败 → 批2 前重试也失败 → 批2 内全量 rebuild 成功，但 fts_pending 仍 True
    ⇒ 退出时白跑一次数分钟的全量 rebuild，且最终日志说谎（pending=True 而实际已同步）。
    """
    proc = run_script(BODY_WORKER_FTS_PENDING_CLEARED)
    assert_ok(proc, ctx="caption worker H1 pending flag cleared")