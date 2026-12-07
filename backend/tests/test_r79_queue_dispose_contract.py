"""R79 · 「队列可交 AI 处置」不等于「真能处置」——机械判据（不碰生产库/现役写端点）。

链路：队列分桶（content_text 非空 + mtime 早于 7 天）→ /decide 的 unknown_origin 硬闸
→ 前端 catch 显示 error → 既有 precheck 测试已钉死。本测试只做源码级接线断言，
防止有人把 unknown 闸删掉却忘了队列文案还写着「可交 AI 处置」。
"""
from __future__ import annotations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
API = ROOT / "backend" / "app" / "api" / "files.py"
FRONT = ROOT / "frontend" / "src" / "pages" / "FilesPage.tsx"
DISPOSE = ROOT / "backend" / "app" / "services" / "file_dispose.py"
PRECHECK_TEST = ROOT / "backend" / "tests" / "test_file_dispose.py"

def test_01_queue_bucket_is_only_read_only_display():
    api = API.read_text(encoding="utf-8")
    assert 'SUM(CASE WHEN e.content_text IS NOT NULL AND l.mtime < :cut THEN 1 ELSE 0 END) AS agent_actionable' in api
    assert 'counts["agent_actionable"]' in api or '"agent_actionable": int(agg[1] or 0)' in api

def test_02_decide_blocks_unknown_origin_for_everyone():
    """unknown 闸对所有人拦 —— 唯一例外：批内 agent delete（人工预批准覆盖，政策 A）。

    卡 08bf3206（2026-11-14）：闸 2 的源码行加了批次覆盖守卫
    `approval_batch_id is None and ...`；本断言随契约演进更新为新模式，
    并钉死「守卫必须存在」（防有人把例外放大成全局放行）。
    """
    api = API.read_text(encoding="utf-8")
    assert 'if approval_batch_id is None and _origin == "unknown" and not loc.matched_rule_id:' in api
    assert '"error": "unknown_origin"' in api
    assert "status_code=422" in api and '"hint": "POST /api/files/path-rules' in api
    assert "含人工" in api or "谁都不行" in api

def test_03_precheck_and_frontend_error_are_wired():
    d = DISPOSE.read_text(encoding="utf-8")
    t = PRECHECK_TEST.read_text(encoding="utf-8")
    f = FRONT.read_text(encoding="utf-8")
    assert "unknown_origin" in d and "not loc.matched_rule_id" in d
    assert "r2.reason == 'unknown_origin'" in t
    i = f.index("const decideOne")
    block = f[i:f.index("const doSearch", i)]
    assert "setErr(errMsg(e))" in block, "decideOne must surface API errors"
    assert "'/api/files/' + id + '/decide'" in block
