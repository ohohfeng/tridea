"""进程级日志配置（卡 e9b6ccc7 / 审计 S5·F6）—— **最小**配置，只为让应用日志在容器里可见。

## 病（实测，非推断）

容器里 `docker logs tridea` 有 15281 行，**应用 INFO 0 行**
（`Background scheduler and persistent job worker started` 命中 0）。根因：
app/main.py 里 `logger = logging.getLogger("tridea")`（:26）与
`logger.info("Background scheduler and persistent job worker started")`（:59）都在，
但**全仓没有任何 logging 配置**（`grep -rn "basicConfig|logging.config" backend/app/` 无命中）
⇒ root logger 没有 handler，INFO 记录在 `callHandlers` 里无处可去；
uvicorn 的 dictConfig 只配它自己那三个 logger（`uvicorn` / `uvicorn.error` / `uvicorn.access`）。

后果不是"少几行日志"，而是架构规则「**功能随容器启停**」**没有日志可观测性**：
调度确实在跑（`schedule.last_run_at` 与 job succeeded 都能查到），但从日志上看不出它在跑。

## 本模块做什么（以及刻意不做什么）

- 给 **root logger** 挂一个 StreamHandler（stdout）+ 级别（缺省 INFO），格式含 时间/级别/logger 名。
  为什么不只挂 `tridea`：应用侧 logger 有 `tridea` / `tridea.scheduler` /
  `tridea.tasks` …（子 logger）。挂 root ⇒ 它们沿 propagate 各被处理**一次**。
  **不重复出两行的真实原因**（Reviewer 实测更正，2026-10-01；别再照抄旧说法）：
  uvicorn 三个 logger 的 propagate 是 **三态不同** —— `uvicorn`=False（它自己挂 default handler）、
  `uvicorn.error`=**True**（自身无 handler）、`uvicorn.access`=False（自挂 access handler）。
  `uvicorn.error` 的记录上溯到父 logger `uvicorn` 就把 handler 用掉了，而 `uvicorn` 的
  `propagate=False` 让传播**到此为止** ⇒ 永远到不了 root ⇒ 与本配置不重复。
  ⚠️ 推论（写在这里做护栏）：**谁哪天把 `uvicorn` 的 propagate 放开，重复行会立刻出现** ——
  互锁用例见 tests/test_logging_config.py::test_no_duplicate_lines_after_uvicorn_dictconfig。
- **不**调用 `logging.config.dictConfig`、**不**碰 `uvicorn.*` 的 level/handler
  （uvicorn 的配置归它自己；改它就是在替上游做决定）。
- **幂等**：重复调用不叠加 handler（`uvicorn --reload`、模块被多次 import 都不翻倍）。
- 级别由 `TRIDEA_LOG_LEVEL` 覆盖（缺省 INFO）；非法值 ⇒ 回落 INFO **并如实说一句**（不静默吞）。
"""

from __future__ import annotations

import logging
import os
import sys

#: 级别覆盖用的环境变量名
LOG_LEVEL_ENV = "TRIDEA_LOG_LEVEL"
#: 缺省级别（也可写数字）
DEFAULT_LOG_LEVEL = "INFO"
#: 行格式：时间 / 级别 / logger 名 / 正文（`docker logs` 里一眼看出是谁在说）
LOG_FORMAT = "%(asctime)s %(levelname)-8s [%(name)s] %(message)s"
DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
#: 本模块装在 root logger 上的 handler 的属性名（**幂等判据**：只认自己装的那个）
HANDLER_ATTR = "_tridea_stream_handler"


def parse_log_level(raw: str | int | None = None) -> tuple[int, str | None]:
    """解析日志级别 ⇒ `(level, 警告文本或 None)`。

    取值顺序：显式入参 > 环境变量 `TRIDEA_LOG_LEVEL` > 缺省 INFO。
    接受 `DEBUG/INFO/WARNING/ERROR/CRITICAL` 或数字；**非法值回落 INFO 并给出一句话**
    （本仓的 fail-loud 习惯：降级可以，但必须留下"我降级了"的痕迹）。
    """
    if isinstance(raw, int):
        return raw, None
    text = (raw if raw is not None else os.environ.get(LOG_LEVEL_ENV, "") or "").strip()
    if not text:
        return logging.INFO, None
    upper = text.upper()
    if upper.isdigit():
        return int(upper), None
    level = logging.getLevelName(upper)
    if isinstance(level, int):
        return level, None
    return logging.INFO, (
        f"{LOG_LEVEL_ENV}={text!r} 不是合法日志级别 ⇒ 回落 {DEFAULT_LOG_LEVEL}"
        "（合法：DEBUG/INFO/WARNING/ERROR/CRITICAL 或数字）"
    )


def setup_logging(level: str | int | None = None, *, stream=None) -> logging.Logger:
    """装最小日志配置（root handler + 级别），返回 `tridea` logger 供调用方直接用。

    - **幂等**：本模块的 handler 只装一次；重复调用只更新级别（以及测试注入的 stream）。
    - `stream` 仅供测试注入（与 app/cli.py 的 `transport=` 同一惯例）；生产传 None
      ⇒ 用 `sys.stdout`（`docker logs` 两种流都会收，选 stdout 是为了与 access log 同序）。
    """
    root = logging.getLogger()
    resolved, warning = parse_log_level(level)

    handler = getattr(root, HANDLER_ATTR, None)
    if handler is None:
        handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
        handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
        setattr(root, HANDLER_ATTR, handler)
        root.addHandler(handler)
    elif stream is not None:
        handler.setStream(stream)          # 已有 handler：只换流，不新装一个（防重复行）
    handler.setLevel(resolved)

    # 应用侧 logger 都不单独设 level（见 `grep -n "setLevel" backend/app` 为 0 命中）
    # ⇒ 它们继承 root 的级别；这一行就是"默认 INFO"的落点。
    root.setLevel(resolved)

    logger = logging.getLogger("tridea")
    if warning:                            # 装完 handler 再报，保证这句话自己也看得见
        logger.warning(warning)
    return logger
