"""P3 时区统一（遗留 #1）验收测试。

铁律 7：子进程隔离（database.py 进程级 engine 绑定，不能进程内复用），
复用 P2 的 run_http_script harness。

覆盖：
1. done 接口返回的 completed_at 带时区标注（ISO 带 +00:00 / Z）——
   验证后端写入 aware UTC（tasks_ext.py）且输出层补 tzinfo（TaskResponse serializer）；
2. 列表接口 TaskResponse 的 created_at 同样带 +00:00（输出层统一标注）；
3. 写入确为 UTC（后缀 +00:00，非其它偏移）。
"""

import re
import subprocess

from test_p2_activity_cli import expect_ok, run_http_script


def _completed_at_from(proc: subprocess.CompletedProcess[str]) -> str:
    m = re.search(r"COMPLETED_AT=(.*)", proc.stdout)
    assert m, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    return m.group(1)


def test_done_completed_at_is_aware_utc():
    """done 写入 aware UTC，响应 completed_at 携带 +00:00 时区标注。"""
    script = """
    r = await c.post("/api/tasks", json={"title": "tz-p3", "status": "doing"})
    assert r.status_code in (200, 201), r.text
    tid = r.json()["id"]
    r = await c.post(f"/api/tasks/{tid}/done", json={"note": "p3 tz check", "by": "human"})
    assert r.status_code == 200, r.text
    ca = r.json().get("completed_at")
    print("COMPLETED_AT=" + (ca or ""))
    # 时区标注：aware UTC 写入 → ISO 带 +00:00 或 Z
    assert ca and ("+00:00" in ca or ca.endswith("Z")), f"completed_at not tz-aware: {ca!r}"
    # 确为 UTC（非其它偏移）
    assert ca.endswith("+00:00") or ca.endswith("Z"), f"completed_at not UTC: {ca!r}"
    """
    proc = run_http_script(script, token=None)
    expect_ok(proc)
    ca = _completed_at_from(proc)
    assert "+00:00" in ca or ca.endswith("Z"), ca


def test_task_list_created_at_annotated_utc():
    """输出层补 tzinfo：列表接口 created_at 携带 +00:00（兼容治理前 naive 数据）。"""
    script = """
    r = await c.post("/api/tasks", json={"title": "tz-p3-list"})
    assert r.status_code in (200, 201), r.text
    tid = r.json()["id"]
    r = await c.get("/api/tasks")
    assert r.status_code == 200, r.text
    item = next((t for t in r.json()["items"] if t["id"] == tid), None)
    assert item is not None, r.text
    ca = item.get("created_at")
    print("CREATED_AT=" + (ca or ""))
    assert ca and ("+00:00" in ca or ca.endswith("Z")), f"created_at not tz-aware: {ca!r}"
    """
    proc = run_http_script(script, token=None)
    expect_ok(proc)
    m = re.search(r"CREATED_AT=(.*)", proc.stdout)
    assert m, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "+00:00" in m.group(1) or m.group(1).endswith("Z"), m.group(1)
