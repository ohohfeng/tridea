"""E8（task-18）：activity detail 的凭据脱敏 —— 字段名改「词边界」判定，不做子串匹配。

缺陷（卡 bf0d2faf，非本批引入）：`services/activity.py` 原规则 `re.search("token|key|…")`
对**字段名任意子串**命中，于是 PATCH 留痕的 `changed_keys`（本次改了哪几列）整个数组
被打成 `"[REDACTED]"` —— 落库即不可读，审计线索消失。
修法：字段名按 camelCase/非字母数字切词后与**敏感词表**比对（+ 连写凭据名前后缀规则），
值级内联扫描（Bearer / key= / token:）原样保留。

本文件三条正负对照缺一不可：
  ① 正向：PATCH 后 detail 里能看到**具体列名**（API 读到 + 库里原值都读一次，证不是读取层问题）
  ② 反向：带 token / secret / api_key / password / Authorization 的 detail 键**仍被脱敏**（落库值）
  ③ 边界：键名表 key / apikey / api_key / apiKey / keys / changed_keys / monkey / keyword /
     tokens_used / accessToken / authtoken 各自结果逐条钉死
另加：值级兜底（与键名无关）仍生效、普通 detail 原样保留、16KB 降级与不可序列化路径不受影响。

harness：子进程隔离（database.py 在 import 时绑定进程级 engine）+ `TRIDEA_DB_PATH` 临时库
+ httpx.ASGITransport；**不碰真实库**（原生 sqlite 回读只读临时库）。
"""

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

sys.path.insert(0, str(BACKEND_ROOT))

from app.services.activity import redact_detail, sanitize_note  # noqa: E402
# E83/task-83：子进程 harness 统一契约（compile 防线 + 哨兵 + rc 双查）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import assert_ok, bodyscript, finalize  # noqa: E402


def run_http_script(script_body: str) -> subprocess.CompletedProcess[str]:
    """子进程内：init_db → ASGITransport 起 app → 执行脚本（变量 c = AsyncClient）。"""
    script = (
        "import asyncio, os, sys, json, sqlite3\n"
        "sys.path.insert(0, r'%s')\n"
        "import app.models\n"  # noqa: F401  (register all models)
        "from app.database import init_db\n"
        "import httpx\n"
        "async def main():\n"
        "    await init_db()\n"
        "    from app.main import app\n"
        "    transport = httpx.ASGITransport(app=app)\n"
        "    async with httpx.AsyncClient(transport=transport, base_url='http://test') as c:\n"
        + textwrap.indent(bodyscript(script_body), "        ")
        + "\n"
        "asyncio.run(main())\n"
    ) % (BACKEND_ROOT,)
    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TRIDEA_DB_PATH"] = str(Path(tmp) / "redaction.db")
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        env.pop("TRIDEA_TOKEN", None)  # 开放模式：写放行
        script = finalize(script)
        return subprocess.run(
            [PYTHON, "-c", script],
            cwd=BACKEND_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )


def expect_ok(proc: subprocess.CompletedProcess[str], marker: str) -> None:
    assert_ok(proc)
    assert marker in proc.stdout, f"missing {marker} in stdout:\n{proc.stdout}"


# ---------------------------------------------------------------------------
# ① 正向：PATCH 留痕能看到具体列名（API + 库内原值双证）
# ---------------------------------------------------------------------------

def test_patch_changed_keys_readable_end_to_end():
    """① 修前 `changed_keys` = "[REDACTED]"；修后 = 真实列名数组（库里原值同样可读）。"""
    proc = run_http_script(
        """
        t = (await c.post("/api/tasks", json={"title": "E8 正向"})).json()
        tid = t["id"]
        r = await c.patch(f"/api/tasks/{tid}", json={"title": "E8 正向-改", "priority": 1, "by": "agent:e8"})
        assert r.status_code == 200, r.text

        # (a) HTTP 读取层
        log = (await c.get("/api/activity", params={"task_id": tid, "action": "update"})).json()
        assert log["total"] == 1, log
        d = log["items"][0]["detail"]
        assert d["changed_keys"] != "[REDACTED]", d
        assert sorted(d["changed_keys"]) == ["priority", "title"], d
        assert "[REDACTED]" not in json.dumps(d, ensure_ascii=False), d
        assert d["status_changed"] is False and d["done_by"] is None, d

        # (b) 原生 sqlite 读**落库原值**（证明不是读取层修的，库里也可读）
        from app.database import DB_PATH
        with sqlite3.connect(DB_PATH) as conn:
            raw = conn.execute(
                "SELECT detail FROM activity_log WHERE task_id=? AND action='update'", (tid,)
            ).fetchone()[0]
        raw_detail = json.loads(raw)
        assert sorted(raw_detail["changed_keys"]) == ["priority", "title"], raw
        assert "[REDACTED]" not in raw, raw

        # (c) 领取那条留痕（D3 新增的 claim_* 键）也不受影响
        await c.patch(f"/api/tasks/{tid}", json={"status": "doing", "by": "agent:e8"})
        log2 = (await c.get("/api/activity", params={"task_id": tid, "action": "update"})).json()
        d2 = [i["detail"] for i in log2["items"] if i.get("from_status") == "inbox"][0]
        assert "status" in d2["changed_keys"], d2
        assert d2["claim_actor"] == "agent:e8", d2
        print("E8-POSITIVE-CHANGED-KEYS-OK")
        """
    )
    expect_ok(proc, "E8-POSITIVE-CHANGED-KEYS-OK")


# ---------------------------------------------------------------------------
# ② 反向：真凭据字段仍被打码（经 record_activity 真实落库后回读）
# ---------------------------------------------------------------------------

def test_sensitive_keys_still_redacted_in_db():
    """② 真凭据键（token/secret/api_key/password/Authorization）经落库路径仍为 [REDACTED]。"""
    proc = run_http_script(
        """
        from app.database import DB_PATH, async_session
        from app.services.activity import record_activity

        probe = os.urandom(12).hex()  # 运行时生成，值不参与断言（判据只看字段名）
        detail = {
            "token": probe,
            "api_key": probe,
            "secret": probe,
            "password": probe,
            "Authorization": "Bearer " + probe,
            "accessToken": probe,
            "session_secret": probe,
            "nested": {"secret": probe, "plain": "hello"},
            "list": [{"password": probe}, "normal"],
            # 非凭据（必须保留）
            "changed_keys": ["title", "priority"],
            "keys": ["title", "priority"],
            "tokens_used": 1234,
            "monkey": "banana",
            "keyword": "audit",
        }
        async with async_session() as db:
            await record_activity(db, actor="agent:e8", action="probe_redaction", detail=detail)
            await db.commit()

        with sqlite3.connect(DB_PATH) as conn:
            raw = conn.execute(
                "SELECT detail FROM activity_log WHERE action='probe_redaction'"
            ).fetchone()[0]
        out = json.loads(raw)

        for k in ("token", "api_key", "secret", "password", "Authorization",
                  "accessToken", "session_secret"):
            assert out[k] == "[REDACTED]", (k, out[k])
            assert probe not in raw, (k, "凭据值入痕了！")
        assert out["nested"]["secret"] == "[REDACTED]" and out["nested"]["plain"] == "hello", out
        assert out["list"][0]["password"] == "[REDACTED]" and out["list"][1] == "normal", out

        # 非凭据原样保留（修前 changed_keys 就是在这里被打死的）
        assert out["changed_keys"] == ["title", "priority"], out
        assert out["keys"] == ["title", "priority"], out
        assert out["tokens_used"] == 1234 and out["monkey"] == "banana" and out["keyword"] == "audit", out
        print("E8-NEGATIVE-SENSITIVE-KEYS-OK")
        """
    )
    expect_ok(proc, "E8-NEGATIVE-SENSITIVE-KEYS-OK")


# ---------------------------------------------------------------------------
# ③ 键名边界表（纯函数级，主进程直测）
# ---------------------------------------------------------------------------

# (键名, 期望是否脱敏, 说明) —— 与 services/activity.py 的 _is_sensitive_key 规则表一一对应
KEY_BOUNDARY_TABLE = [
    ("key",                 True,  "独立成词 → 敏感词表命中"),
    ("apikey",              True,  "连写：api+key（也在敏感词表里）"),
    ("api_key",             True,  "切词 {api,key} → key 命中"),
    ("apiKey",              True,  "camelCase 切词 {api,key}"),
    ("access_key",          True,  "切词 {access,key}"),
    ("keys",                False, "复数集合名：本仓语义是「列名清单」，非凭据（见 activity.py 规则③）"),
    ("changed_keys",        False, "★ 本卡主角：PATCH 留痕的列名数组，必须可读"),
    ("tokens_used",         False, "计数名（tokens 复数）—— 不是凭据，且是真实用量字段"),
    ("monkey",              False, "旧子串规则误伤样本（含 key 子串）"),
    ("keyword",             False, "旧子串规则误伤样本"),
    ("hockey",              False, "旧子串规则误伤样本"),
    ("accessToken",         True,  "camelCase 切词 {access,token}"),
    ("authtoken",           True,  "连写凭据名：auth+token"),
    ("accesstoken",         True,  "连写凭据名：access+token"),
    ("secretKey",           True,  "camelCase 切词 {secret,key}"),
    ("private_key",         True,  "切词 {private,key}"),
    ("Authorization",       True,  "独立成词（大小写无关）"),
    ("credentials",         True,  "复数凭据名在表内（credential/credentials）"),
    ("password",            True,  "独立成词"),
    ("user_password_hash",  True,  "切词含 password"),
    ("session_id",          False, "会话**标识**不是凭据；修前修后一致（不扩大打码面）"),
]


def test_key_name_boundary_table():
    """③ 边界表逐条钉死（顺带保证：修的是误伤，不是把凭据放行）。"""
    probe = os.urandom(12).hex()
    for name, expect_redacted, why in KEY_BOUNDARY_TABLE:
        out = redact_detail({name: probe})
        got = out[name] == "[REDACTED]"
        assert got is expect_redacted, f"{name}: 期望 redacted={expect_redacted} 实际={got}（{why}）"


def test_boundary_table_covers_the_reported_defect():
    """回归哨兵：卡 bf0d2faf 的原样本（changed_keys 数组）必须可读。"""
    out = redact_detail({"changed_keys": ["title", "priority"], "status_changed": True})
    assert out["changed_keys"] == ["title", "priority"], out
    assert out["status_changed"] is True, out
    import json as _json

    assert "[REDACTED]" not in _json.dumps(out, ensure_ascii=False), out


# ---------------------------------------------------------------------------
# 值级兜底 & 非敏感面（防「修好误伤、顺手把真凭据放行」）
# ---------------------------------------------------------------------------

def test_value_level_redaction_is_key_name_agnostic():
    """字段名再普通，字符串里的凭据**值**仍被内联打码（键名判定的兜底）。"""
    probe = "sk-" + os.urandom(12).hex()
    out = redact_detail({
        "cmd": f"curl -H 'Authorization: Bearer {probe}' http://x",
        "note_like": f"run with token={probe} done",
        "trace": f"api_key: {probe}",
    })
    assert probe not in str(out), out
    for k in ("cmd", "note_like", "trace"):
        assert "[REDACTED]" in out[k], (k, out[k])


def test_plain_detail_untouched():
    """普通 detail 原样保留（不新增打码面）。"""
    detail = {
        "endpoint": "PATCH /api/tasks/{id}",
        "title": "E8",
        "claim_actor": "agent:e8",
        "owner_hint_after": "agent:e8",
        "warnings": ["scope_conflict: 与 1a2b3c4d 共用 scope"],
        "seq": 3,
    }
    assert redact_detail(detail) == detail


def test_oversized_and_unserializable_paths_unchanged():
    """16KB 降级与不可序列化降级不受本次改动影响。"""
    out = redact_detail({"blob": "x" * 100_000})
    assert out["redacted"] is True and out["reason"] == "detail_too_large", out
    assert out["original_bytes"] > 16 * 1024

    class Weird:
        pass

    out2 = redact_detail({"obj": Weird()})
    assert out2 == {"redacted": True, "reason": "detail_not_json_serializable"}, out2

    assert redact_detail(None) is None


def test_note_pipeline_unchanged():
    """note 走同一管道：凭据值打码 + 2000 字截断（既有行为回归）。"""
    probe = "super-long-secret-value-99"
    out = sanitize_note(f"run with token={probe} done")
    assert probe not in out and "[REDACTED]" in out, out
    assert sanitize_note(None) == ""
    assert len(sanitize_note("x" * 5000)) == 2000
