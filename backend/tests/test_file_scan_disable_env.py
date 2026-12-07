"""TRIDEA_FILE_SCAN_DISABLED 临时刹车：置位时不入队 file_scan。

为什么有这条：旧版全量扫描会长时间独占写锁（2026-11-22 实测 46,873 文件、
7–21 分钟；期间写请求 503、读请求超时、/api/health/ready 变 false）。
增量版本上线前用该 env 停机，避免每次重启又触发一次全量扫描。

判据要能失败：把 guard 删掉后，本测试会走到 db.execute(None) 直接报错。
"""
from __future__ import annotations

import asyncio

from app.engine import scheduler as sch


class _Cfg:
    file_scan_enabled = True
    file_scan_interval_hours = 0
    file_scan_last_run_at = None


def test_env_switch_prevents_enqueue(monkeypatch):
    called = []

    async def boom(*a, **kw):
        called.append(1)
        raise AssertionError("create_job must not be reached when the switch is on")

    monkeypatch.setattr(sch, "create_job", boom)
    monkeypatch.setenv("TRIDEA_FILE_SCAN_DISABLED", "1")
    assert asyncio.run(sch.enqueue_scheduled_file_scan(None, _Cfg())) is False
    assert called == []


def test_switch_accepts_other_truthy_spellings(monkeypatch):
    monkeypatch.setenv("TRIDEA_FILE_SCAN_DISABLED", "on")
    assert asyncio.run(sch.enqueue_scheduled_file_scan(None, _Cfg())) is False


def test_disabled_config_still_returns_false_without_env(monkeypatch):
    class Off(_Cfg):
        file_scan_enabled = False

    monkeypatch.delenv("TRIDEA_FILE_SCAN_DISABLED", raising=False)
    assert asyncio.run(sch.enqueue_scheduled_file_scan(None, Off())) is False


def test_env_absent_does_not_short_circuit(monkeypatch):
    """反向对照：env 不在时不许被 guard 拦下（应继续走到 db 访问）。"""
    monkeypatch.delenv("TRIDEA_FILE_SCAN_DISABLED", raising=False)

    class _Db:
        async def execute(self, *a, **kw):
            raise RuntimeError("reached db access as expected")

    try:
        asyncio.run(sch.enqueue_scheduled_file_scan(_Db(), _Cfg()))
    except RuntimeError as exc:
        assert "reached db access" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("guard must not swallow the normal path")