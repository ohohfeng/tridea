"""T-8：`MISSING_ACTOR_POLICY` 是**真开关**（env-first），不是"改代码才算数"的假开关。

审计员实测（Lead 转述）：`export MISSING_ACTOR_POLICY=reject` 后 note/done **仍 200 且记 unattributed**
⇒ 读者白忙，还以为开了闸。同仓里 `TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK` 是**真 env-first** ⇒ 两套口径最容易骗人。

本文件钉住（三层判据）：
  ① **"记谁/拦不拦"类结论给真实证据**：env=reject ⇒ 缺身份的写**真的 422**；不设 ⇒ 记 `unattributed`；
     env 设成垃圾值 ⇒ **启动即 RuntimeError**（不静默回落）；
  ② `policy --json` 报的是**生效值 + 来源**（不是默认值）；
  ③ 回归不破（收集数、EXIST 由外部命令保证）。
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(TESTS_DIR))

from test_cli_project_onboard import _isolated_server  # noqa: E402

UA = {"User-Agent": "python-httpx/0.28.1"}


def _api(base, method, path, **kw):
    # trust_env=False：本槽位 no_proxy 可能是坏值（含 [::1]）⇒ httpx 构造客户端就崩；
    # 而且本地隔离服务的请求**不该走代理**。
    return httpx.request(method, base + path, timeout=15, trust_env=False, **kw)


def _run_py(code: str, env_extra: dict) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_MISSING_ACTOR_POLICY", None)
    env.pop("MISSING_ACTOR_POLICY", None)
    env.update(env_extra)
    return subprocess.run([sys.executable, "-c", code], cwd=str(BACKEND_ROOT), env=env,
                          text=True, capture_output=True, check=False)


def test_default_records_unattributed():
    r = _run_py("from app.constants import MISSING_ACTOR_POLICY as p, "
                "MISSING_ACTOR_POLICY_SOURCE as s; print(p, s)", {})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "unattributed default", r.stdout


@pytest.mark.parametrize("env_name", ["TRIDEA_MISSING_ACTOR_POLICY", "MISSING_ACTOR_POLICY"])
def test_env_override_is_effective(env_name):
    """**两个名字都认** —— 裸名正是审计员实测时用的那个（不认它就又会白忙）。"""
    r = _run_py("from app.constants import MISSING_ACTOR_POLICY as p, "
                "MISSING_ACTOR_POLICY_SOURCE as s; print(p, s)", {env_name: "reject"})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == f"reject env:{env_name}", r.stdout


def test_invalid_env_fails_loud_at_import():
    """非法值 ⇒ **启动即失败**（不是静默回落）—— 回落会让读者以为闸门开了。"""
    r = _run_py("import app.constants", {"MISSING_ACTOR_POLICY": "Rejec"})
    assert r.returncode != 0, (r.returncode, r.stdout)
    assert "非法" in r.stderr and "拒绝启动" in r.stderr, r.stderr


def test_env_reject_makes_missing_identity_writes_422(tmp_path, monkeypatch):
    """① 三层判据的"记谁/拦不拦"：**env=reject ⇒ 缺身份的写真的 422**（隔离实例实测）。"""
    monkeypatch.setenv("MISSING_ACTOR_POLICY", "reject")
    with _isolated_server(str(tmp_path)) as base:
        # 批B（卡 8fe3b83b）：`reject` 下**建卡**也必须 422（缺身份不许冒充 human）——
        # 这一条是本批**新收紧**的面，顺手钉在这里（修前它 201 且 source=manual）。
        bare = _api(base, "POST", "/api/tasks", json={"title": "X"}, headers=UA)
        assert bare.status_code == 422, (bare.status_code, bare.text)
        # 要一张可用的卡，就显式自报身份（走 source 通道）
        t = _api(base, "POST", "/api/tasks", json={"title": "X", "source": "agent:e2e"},
                 headers=UA).json()
        # 不带 by 的 note ⇒ 422（缺身份被拦）
        r = _api(base, "POST", f"/api/tasks/{t['id']}/note", json={"note": "n"})
        assert r.status_code == 422, (r.status_code, r.text)
        assert "必须带身份" in r.text, r.text
        # 带 by ⇒ 照常
        ok = _api(base, "POST", f"/api/tasks/{t['id']}/note", json={"note": "n", "by": "agent:e2e"})
        assert ok.status_code == 200, ok.text
        # 项目端点同口径（X-Actor 缺失 ⇒ 422）
        p = _api(base, "POST", "/api/projects", json={"name": "SwitchProbe"})
        assert p.status_code == 422, (p.status_code, p.text)
        p2 = _api(base, "POST", "/api/projects", json={"name": "SwitchProbe"}, headers={"X-Actor": "agent:e2e"})
        assert p2.status_code == 201, p2.text


def test_policy_reports_effective_value_and_source(tmp_path, monkeypatch):
    """② `policy --json` 报**生效值 + 来源**（含 env 打开时）。"""
    def pol(base):
        return _api(base, "GET", "/api/agent/policy").json()["actors"]["missing_identity"]

    (tmp_path / "a").mkdir()          # ⚠️ _isolated_server 只建 db 文件，不建父目录
    with _isolated_server(str(tmp_path / "a")) as base:
        mi = pol(base)
        assert mi["policy"] == "unattributed" and mi["source"] == "default", mi
        assert mi["switch_kind"] == "env_first", mi
        assert mi["env_names"] == ["TRIDEA_MISSING_ACTOR_POLICY", "MISSING_ACTOR_POLICY"], mi

    monkeypatch.setenv("TRIDEA_MISSING_ACTOR_POLICY", "reject")
    (tmp_path / "b").mkdir()
    with _isolated_server(str(tmp_path / "b")) as base:
        mi = pol(base)
        assert mi["policy"] == "reject", mi                      # ← 生效值（不是默认值）
        assert mi["source"] == "env:TRIDEA_MISSING_ACTOR_POLICY", mi
