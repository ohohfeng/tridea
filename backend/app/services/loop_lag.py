"""事件循环滞后看门狗（诊断设施，卡 task-11）。

## 它回答什么问题

生产 2026-11-22 12:0x 窗口：写 p95 **1005ms**、`/api/health/ready` max **2538ms**，
同窗口日志 `database is locked` = **0** ⇒ 剩下的不是 DB 锁，而是**事件循环被同步代码
堵住**。没有归因时只能猜「大概是 git 探测 / 大概是图注候选」；本模块把「哪一段、
堵了多久、堵了几次」变成扫描结束时的一行日志。

## 口径

每 `interval`（默认 100ms）用 `loop.call_later` 排一次采样。回调迟到量
`delay_ms = now - expected` 就是这段时间里**事件循环没有被调度**的时长：

  · 纯 await 等待（网络 / 线程 / sleep）**不产生滞后** —— 看门狗自己也会被正常调度；
  · 同步代码占用事件循环 ⇒ 下一次采样迟到 ⇒ 记到**迟到那一刻的 phase** 上
    （phase 在阻塞前设置、阻塞结束后才改，所以归因是准确的）；
  · 一次长阻塞只记一个样本（不会因为后续补偿而连记多次）。

按 phase 聚合 `max_ms`（该阶段最长单次延迟）与 `count`（≥ `slow_ms` 的采样数），
扫描结束打一行 top3（phase、ms、次数）。

## 开销（默认开启的理由 / 边界）

每个 tick 只有 1 次 `call_later` + 1 次 `monotonic` + 几次属性赋值；`set_phase`
是一次全局引用查找 + 属性赋值（10 万文件扫描里约 10 万次，实测 <0.3% 时长）。
不看诊断的场合可用 `TRIDEA_SCAN_LAG_WATCHDOG=0` 关闭（行为完全 no-op）。

## 已知边界

· 只覆盖**事件循环线程**的阻塞，不覆盖工作线程里的慢（那是总时长，不是卡顿）；
· 采样窗口 100ms ⇒ 短于约 50ms 的阻塞会体现为小延迟甚至 0，不追求微秒级归因；
· 全局单实例（本仓单进程单 worker + 扫描单飞锁）：并发两次 `start` 复用同一个实例。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field

logger = logging.getLogger("tridea.scan_lag")

#: 采样周期（毫秒）。env 可调（测试用来加速）。
ENV_ENABLED = "TRIDEA_SCAN_LAG_WATCHDOG"
ENV_INTERVAL_MS = "TRIDEA_SCAN_LAG_INTERVAL_MS"
ENV_SLOW_MS = "TRIDEA_SCAN_LAG_SLOW_MS"
DEFAULT_INTERVAL_MS = 100.0
#: 多长的调度延迟才算「滞后段」（进 count；top3 排序仍按 max）。
DEFAULT_SLOW_MS = 100.0

#: phase 标签清单（卡面点名；这里只做文档 + 测试断言用，不限制运行时取值）。
PHASES = (
    "walk", "git_probe", "preload", "reaper", "upsert",
    "src_sync", "caption_load", "caption_network", "fts_sync",
)


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r 不是数字，回退默认 %s", name, raw, default)
        return default
    if value <= 0:
        logger.warning("%s=%r 必须 > 0，回退默认 %s", name, raw, default)
        return default
    return value


def enabled() -> bool:
    """默认开启（卡面要求）；`TRIDEA_SCAN_LAG_WATCHDOG=0` 关闭。"""
    return (os.environ.get(ENV_ENABLED, "1") or "").strip() not in ("0", "false", "no", "off")


@dataclass
class PhaseLag:
    max_ms: float = 0.0
    count: int = 0        # ≥ slow_ms 的采样数（"滞后段"次数）
    samples: int = 0
    total_ms: float = 0.0

    def to_dict(self) -> dict:
        return {"max_ms": round(self.max_ms, 1), "count": self.count,
                "samples": self.samples}


@dataclass
class LoopLagWatchdog:
    """单事件循环的滞后采样器（用法见 `start` / `stop` / `set_phase`）。"""

    interval: float = DEFAULT_INTERVAL_MS / 1000.0
    slow_ms: float = DEFAULT_SLOW_MS
    phase: str = "scan"
    samples: int = 0
    max_ms: float = 0.0
    phases: dict[str, PhaseLag] = field(default_factory=dict)
    _loop: asyncio.AbstractEventLoop | None = None
    _handle: asyncio.TimerHandle | None = None
    _expected: float = 0.0
    _stopped: bool = False

    # ── 生命周期 ─────────────────────────────────────────────────────────
    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if self._handle is not None or self._stopped:
            return
        self._loop = loop or asyncio.get_running_loop()
        self._expected = time.monotonic() + self.interval
        self._handle = self._loop.call_later(self.interval, self._tick)

    def _tick(self) -> None:
        now = time.monotonic()
        delay_ms = max(0.0, (now - self._expected) * 1000.0)
        self.samples += 1
        if delay_ms > self.max_ms:
            self.max_ms = delay_ms
        stat = self.phases.get(self.phase)
        if stat is None:
            stat = self.phases[self.phase] = PhaseLag()
        stat.samples += 1
        stat.total_ms += delay_ms
        if delay_ms > stat.max_ms:
            stat.max_ms = delay_ms
        if delay_ms >= self.slow_ms:
            stat.count += 1
        if self._stopped:
            return
        # 期望时刻按「本轮实际时刻」重排：一次长阻塞只记一个样本（不产生补偿性连记）。
        self._expected = now + self.interval
        self._handle = self._loop.call_later(self.interval, self._tick)

    def set_phase(self, phase: str) -> None:
        """标记当前阶段（无看门狗时由模块级 `set_phase` 做 no-op）。"""
        self.phase = phase

    def top(self, n: int = 3) -> list[tuple[str, PhaseLag]]:
        """按「该阶段最长单次延迟」降序取 top n。"""
        return sorted(self.phases.items(), key=lambda kv: (-kv[1].max_ms, kv[0]))[:n]

    def stop(self) -> dict:
        """停止采样并打一行 top3；返回原始统计（测试/报告用）。"""
        self._stopped = True
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        top = self.top(3)
        if self.samples == 0:
            logger.info("scan loop lag top3: no samples (interval=%.0fms)",
                        self.interval * 1000.0)
        elif not top:
            logger.info("scan loop lag top3: samples=%d max=%.0fms no stall >=%.0fms",
                        self.samples, self.max_ms, self.slow_ms)
        else:
            parts = " | ".join(
                f"#{i} {name} {stat.max_ms:.0f}ms x{stat.count}"
                for i, (name, stat) in enumerate(top, start=1)
            )
            logger.info(
                "scan loop lag top3: samples=%d max=%.0fms slow>=%.0fms :: %s",
                self.samples, self.max_ms, self.slow_ms, parts,
            )
        return self.stats()

    def stats(self) -> dict:
        return {
            "samples": self.samples,
            "max_ms": round(self.max_ms, 1),
            "slow_ms": self.slow_ms,
            "interval_ms": round(self.interval * 1000.0, 1),
            "phases": {name: stat.to_dict() for name, stat in self.phases.items()},
            "top": [(name, stat.to_dict()) for name, stat in self.top(3)],
        }


# ── 模块级单实例（扫描编排层 start/stop；任意代码 set_phase）────────────────
_active: LoopLagWatchdog | None = None


def start(
    *,
    interval_ms: float | None = None,
    slow_ms: float | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
) -> LoopLagWatchdog | None:
    """启动看门狗（已启动则复用，不叠第二个）。返回实例（关闭时 None）。"""
    global _active
    if not enabled():
        return None
    if _active is not None:
        return _active
    wd = LoopLagWatchdog(
        interval=(interval_ms if interval_ms is not None
                  else _env_float(ENV_INTERVAL_MS, DEFAULT_INTERVAL_MS)) / 1000.0,
        slow_ms=(slow_ms if slow_ms is not None
                 else _env_float(ENV_SLOW_MS, DEFAULT_SLOW_MS)),
    )
    wd.start(loop)
    _active = wd
    return wd


def set_phase(phase: str) -> None:
    """设置当前扫描阶段（无活动看门狗时是 no-op —— 生产外调用零副作用）。"""
    wd = _active
    if wd is not None:
        wd.phase = phase


def stop() -> dict | None:
    """停止并打 top3 日志；无活动实例时返回 None。"""
    global _active
    wd = _active
    _active = None
    if wd is None:
        return None
    try:
        return wd.stop()
    finally:
        pass


def active() -> LoopLagWatchdog | None:
    """当前活动实例（测试用；生产代码不读）。"""
    return _active