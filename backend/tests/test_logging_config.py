"""卡 e9b6ccc7 / 审计 S5·F6：应用日志可见性的守卫（**不依赖容器**）。

背景见 app/logging_setup.py 的 docstring：容器里 `docker logs tridea` 有 15281 行、
应用 INFO **0 行** —— root logger 没有 handler，`logger.info` 全部被丢弃，
于是「功能随容器启停」这条规则没有日志可观测性。

本文件分两层：
  · 单元层：直接调配置函数，断言 level / handler / 格式 / env 覆盖 / 幂等（不碰真实服务）；
  · 端到端层：子进程跑**真 uvicorn** 与**真 lifespan**，断言两条生命周期打点**真的会打印出来**
    （Lead 的容器侧终验是 `docker logs | grep -c ...`，这里用同一条判据在本地先证）。
"""

import contextlib
import io
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.logging_setup import (  # noqa: E402
    HANDLER_ATTR,
    LOG_FORMAT,
    LOG_LEVEL_ENV,
    parse_log_level,
    setup_logging,
)

PYTHON = sys.executable
APP_UA = "python-httpx/0.28.1"
STARTUP_LINE = "Background scheduler, job worker, and file executor started"
SHUTDOWN_LINE = "Background scheduler, job worker, file executor, and shared HTTP clients stopped"


# ---------------------------------------------------------------------------
# 单元层
# ---------------------------------------------------------------------------

def test_info_reaches_the_stream_with_time_level_and_logger_name(monkeypatch):
    """配置后 INFO 必须真的落到流上，且格式含 时间 / 级别 / logger 名。"""
    monkeypatch.delenv(LOG_LEVEL_ENV, raising=False)
    buf = io.StringIO()
    setup_logging(stream=buf)
    logging.getLogger("tridea.probe").info("hello-probe")

    out = buf.getvalue()
    assert "hello-probe" in out, out
    assert re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", out), out      # 时间
    assert "INFO" in out, out                                               # 级别
    assert "[tridea.probe]" in out, out                                     # logger 名


def test_tridea_logger_is_info_and_has_a_handler(monkeypatch):
    """`tridea` logger 的**生效级别** ≥ INFO 且**有可用 handler**。

    注意判据用 `getEffectiveLevel()` / `hasHandlers()` 而不是 `logger.handlers`：
    handler 挂在 **root** 上（应用 logger 沿 propagate 上溯），这正是"不重复出两行"的原因 ——
    `tridea` 自己的 handlers 列表为空是**设计**，不是漏配。
    """
    monkeypatch.delenv(LOG_LEVEL_ENV, raising=False)
    setup_logging()
    lg = logging.getLogger("tridea")
    assert lg.getEffectiveLevel() == logging.INFO
    assert lg.hasHandlers() is True, "配置后 tridea 仍然没有可用 handler"


@pytest.mark.parametrize("value,expected", [
    ("DEBUG", logging.DEBUG),
    ("info", logging.INFO),
    ("WARNING", logging.WARNING),
    ("ERROR", logging.ERROR),
    ("10", 10),
])
def test_env_var_overrides_level(monkeypatch, value, expected):
    """`TRIDEA_LOG_LEVEL` 覆盖生效（大小写不敏感、也收数字）—— 级别不许写死。"""
    monkeypatch.setenv(LOG_LEVEL_ENV, value)
    setup_logging()
    assert logging.getLogger("tridea").getEffectiveLevel() == expected


def test_missing_env_var_defaults_to_info(monkeypatch):
    monkeypatch.delenv(LOG_LEVEL_ENV, raising=False)
    setup_logging()
    assert logging.getLogger("tridea").getEffectiveLevel() == logging.INFO


def test_invalid_level_falls_back_to_info_and_says_so(monkeypatch):
    """非法值 ⇒ 回落 INFO，但**不静默**（本仓 fail-loud 习惯：降级要留痕）。"""
    monkeypatch.setenv(LOG_LEVEL_ENV, "LOUD")
    buf = io.StringIO()
    setup_logging(stream=buf)
    assert logging.getLogger("tridea").getEffectiveLevel() == logging.INFO
    out = buf.getvalue()
    assert "不是合法日志级别" in out, out
    assert "LOUD" in out, out


def _our_handlers() -> list:
    """root 上"属于本模块"的 handler（判据用**格式器**，不用对象身份）。

    ⚠️ 为什么不用 `getattr(root, HANDLER_ATTR) is h`：那写法只返回一个对象、用 `is` 比较，
    len 只能是 0/1 ⇒ **结构上不可能计数重复**，是近乎恒真的断言（Reviewer 指出）。
    按格式器认领才有判别力：真叠加了第二个同款 handler，这里就会是 2。
    """
    return [h for h in logging.getLogger().handlers
            if isinstance(h, logging.StreamHandler)
            and h.formatter is not None and h.formatter._fmt == LOG_FORMAT]


def test_repeated_setup_does_not_duplicate_handlers_or_lines():
    """幂等：**handler 数不因重复调用而增加**、一条记录只出一行（防"每行打两遍"）。"""
    root = logging.getLogger()
    buf = io.StringIO()
    setup_logging(stream=buf)
    installed = len(root.handlers)                 # 第一次调用后（可能新装、也可能早已装）

    setup_logging(stream=buf)
    setup_logging()
    setup_logging(stream=buf)

    assert len(root.handlers) == installed, (
        "重复调用叠加了 handler：" + str(installed) + " -> " + str(len(root.handlers)))
    assert len(_our_handlers()) == 1, [type(h).__name__ for h in root.handlers]
    assert getattr(root, HANDLER_ATTR, None) in root.handlers   # 且是我们那个对象（成员判断）

    buf.seek(0)
    buf.truncate(0)
    logging.getLogger("tridea.dup").info("one-line-only")
    assert buf.getvalue().count("one-line-only") == 1, buf.getvalue()


def test_parse_log_level_returns_warning_text_only_for_invalid_values(monkeypatch):
    monkeypatch.delenv(LOG_LEVEL_ENV, raising=False)
    assert parse_log_level(None) == (logging.INFO, None)
    assert parse_log_level("debug") == (logging.DEBUG, None)
    level, warn = parse_log_level("NOPE")
    assert level == logging.INFO and warn is not None


def test_no_duplicate_lines_after_uvicorn_dictconfig():
    """**在 uvicorn 的 dictConfig 之后**验「不重复出两行」—— 与 logging_setup 的注释互锁。

    为什么必须有这条（Reviewer 二轮）：此前没有任何用例在 uvicorn 配置**在场**的情况下验重复性，
    注释里那句"不会重复"没有测试兜着；谁哪天放开 `uvicorn` 的 propagate，测试也不会红。
    顺序也与真实启动一致：uvicorn 先 configure_logging（**再** import app ⇒ 本模块的配置后到）。

    前置断言（三态 propagate）：**照抄会红** —— uvicorn=False / uvicorn.error=True / uvicorn.access=False。
    """
    import logging.config

    from uvicorn.config import LOGGING_CONFIG

    logging.config.dictConfig(LOGGING_CONFIG)          # 模拟 uvicorn 起服务时的配置
    assert LOGGING_CONFIG.get("disable_existing_loggers") is False, "uvicorn 改了这条，底下判据要重审"

    # 三态前置断言：注释与测试互锁，谁改坏了都会红
    assert logging.getLogger("uvicorn").propagate is False
    assert logging.getLogger("uvicorn.error").propagate is True, (
        "uvicorn.error 的 propagate 变了 —— 重复行的成因分析要重写（见 logging_setup docstring）")
    assert logging.getLogger("uvicorn.access").propagate is False

    buf = io.StringIO()
    setup_logging(stream=buf)                          # 本模块在 uvicorn 之后配置（真实顺序）
    # uvicorn 的 default handler 本来写 stderr；为了在同一流上判重，把它也指到 buf
    for h in logging.getLogger("uvicorn").handlers:
        h.setStream(buf)

    logging.getLogger("tridea.probe").info("app-line-once")
    logging.getLogger("uvicorn.error").warning("uvicorn-line-once")

    out = buf.getvalue()
    assert out.count("app-line-once") == 1, out
    assert out.count("uvicorn-line-once") == 1, out


def test_uvicorn_loggers_are_left_alone(monkeypatch):
    """**不碰 uvicorn 的配置**：三个 logger 的 propagate/level 不被本模块改写。"""
    monkeypatch.delenv(LOG_LEVEL_ENV, raising=False)
    before = {}
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        before[name] = (lg.level, lg.propagate, len(lg.handlers))
    setup_logging()
    for name, snapshot in before.items():
        lg = logging.getLogger(name)
        assert (lg.level, lg.propagate, len(lg.handlers)) == snapshot, (name, snapshot)


# ---------------------------------------------------------------------------
# 端到端层（子进程；不依赖容器）
# ---------------------------------------------------------------------------

def _child_env(db_path: Path, extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
    env["TRIDEA_DB_PATH"] = str(db_path)
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    env.pop("TRIDEA_TOKEN", None)
    env.pop(LOG_LEVEL_ENV, None)
    if extra:
        env.update(extra)
    return env


def _run_child(script_body: str, *, env_extra=None):
    with tempfile.TemporaryDirectory() as tmp:
        env = _child_env(Path(tmp) / "log.db", env_extra)
        return subprocess.run([PYTHON, "-c", script_body], cwd=str(BACKEND_ROOT),
                              env=env, text=True, capture_output=True, check=False)


def test_app_main_actually_wires_the_config_at_import():
    """真入口：`import app.main` 之后 `tridea` 的生效级别由 env 决定（缺省 INFO）。

    这条钉的是"**接线**"，不是"函数对不对"——单元层已经证明后者。
    """
    script = ("import sys; sys.path.insert(0, r'%s'); "
              "import logging, app.main; "
              "print('EFFECTIVE', logging.getLogger('tridea').getEffectiveLevel())" % BACKEND_ROOT)

    proc = _run_child(script)
    assert proc.returncode == 0, proc.stderr
    assert "EFFECTIVE 20" in proc.stdout, proc.stdout

    proc2 = _run_child(script, env_extra={LOG_LEVEL_ENV: "WARNING"})
    assert proc2.returncode == 0, proc2.stderr
    assert "EFFECTIVE 30" in proc2.stdout, proc2.stdout


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_real_uvicorn_prints_the_startup_line():
    """真 uvicorn 子进程（uvicorn 自己的 dictConfig 在场）⇒ 启动行必须出现在 stdout。

    这就是 Lead 那条容器侧判据 `docker logs tridea | grep -c ...` 的本地等价物。
    """
    import httpx

    port = _free_port()
    with tempfile.TemporaryDirectory() as tmp:
        env = _child_env(Path(tmp) / "uvicorn.db")
        proc = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port),
             "--log-level", "warning"],
            cwd=str(BACKEND_ROOT), env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.time() + 45
            ready = False
            while time.time() < deadline and not ready:
                try:
                    with httpx.Client(trust_env=False, timeout=2) as hc:
                        ready = hc.get("http://127.0.0.1:%d/api/health" % port).status_code == 200
                except httpx.HTTPError:
                    time.sleep(0.3)
            assert ready, "隔离 uvicorn 没起来"
        finally:
            proc.terminate()
            try:
                out, _ = proc.communicate(timeout=20)
            except subprocess.TimeoutExpired:            # pragma: no cover
                proc.kill()
                out, _ = proc.communicate()
    assert STARTUP_LINE in out, out[-2000:]


def test_lifespan_prints_both_startup_and_shutdown_lines():
    """真 lifespan 跑一遍：启动行与停止行**都**要出现（补偿审计第 4 条）。"""
    script = (
        "import asyncio, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "from app.database import init_db\n"
        "async def main():\n"
        "    from app.main import app, lifespan\n"
        "    async with lifespan(app):\n"
        "        pass\n"
        "asyncio.run(main())\n"
    ) % BACKEND_ROOT
    proc = _run_child(script)
    assert proc.returncode == 0, proc.stderr
    assert STARTUP_LINE in proc.stdout, proc.stdout
    assert SHUTDOWN_LINE in proc.stdout, proc.stdout
    # 顺带：应用 INFO 真的可见（调度器那一条也是 INFO ⇒ 修前必然 0 行）
    assert "INFO" in proc.stdout, proc.stdout


def test_level_env_gates_the_lifespan_lines():
    """`TRIDEA_LOG_LEVEL=WARNING` ⇒ 两条 INFO 生命周期行**不出现**（证明 env 真的在管输出，
    而不是"配置函数算了个数但没人用"）。"""
    script = (
        "import asyncio, sys\n"
        "sys.path.insert(0, r'%s')\n"
        "from app.database import init_db\n"
        "async def main():\n"
        "    from app.main import app, lifespan\n"
        "    async with lifespan(app):\n"
        "        pass\n"
        "asyncio.run(main())\n"
    ) % BACKEND_ROOT
    proc = _run_child(script, env_extra={LOG_LEVEL_ENV: "WARNING"})
    assert proc.returncode == 0, proc.stderr
    assert STARTUP_LINE not in proc.stdout, proc.stdout
    assert SHUTDOWN_LINE not in proc.stdout, proc.stdout
