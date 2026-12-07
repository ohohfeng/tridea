"""读侧令牌开关（方案 B：敏感独立空间）—— **默认关闭**，普通实例行为逐字不变。

卡 task-2；计划 `docs/plans/2026-11-22_tridea-sensitive-vault.md` §3。

## 契约（全部可机械断言）

| 情形 | 行为 |
|---|---|
| `TRIDEA_REQUIRE_READ_TOKEN` 未设 / 空 / `0` / `false` / `off` / `no` | 关闭：读请求**原样放行**（默认值；与不存在本模块时逐字相同） |
| 同上值为 `1` / `true` / `on`（大小写不敏感，去首尾空白） | 打开 |
| 打开 + `TRIDEA_TOKEN` 已配置 + 缺/错 `X-Tridea-Token` | **401**，`detail` 与写路径**逐字一致**：`Missing or invalid X-Tridea-Token` |
| 打开 + `TRIDEA_TOKEN` 已配置 + 对令牌 | 放行（交给原有路由） |
| 打开 + `TRIDEA_TOKEN` **未配置** | **503 fail-closed**（绝不因"没人校验"而放行），并打一条 error |
| 其它非空值（如 `yes`） | **按关闭处理 + 一条 warning**（不静默；见下"残余"） |

**作用范围**：仅 `http` 请求的 **GET / HEAD**，且路径为 `/api` 或 `/api/**`。
- 豁免**恰好三条**（启动器 / 探针要用，且不暴露业务数据）：
  `/api/health`、`/api/health/live`、`/api/health/ready`（**精确匹配**，`/api/healthz`
  或 `/api/health/` 不在豁免内）；
- `OPTIONS` 一律放行（CORS 预检由外层 `CORSMiddleware` 处理）；
- 非 `/api` 路径（静态资源 `/assets/**`、SPA 路由）不受影响 —— vault 实例也 serve 同一 dist。

## 为什么是中间件，而不是给几十个读端点加 `Depends`

产品既有铁律是"读免 token"，读端点有几十个（tasks / projects / notes / search / files /
activity / handoff …）。逐端点挂依赖**必然漏**，而漏一个就是「敏感库存在一条未授权读路径」。
中间件把默认变成"全挡"，唯一需要维护的是 3 条豁免；漏的方式从"忘了挂某个端点"变成
"豁免清单写错"，而豁免清单可被测试逐项断言。写路径**完全不动**：写鉴权仍由
`app.api.tasks_ext.require_write_token` 负责（本模块对 POST/PUT/PATCH/DELETE 不介入）。

## 令牌来源：复用写路径，不另发明

校验直接 import `app.api.tasks_ext._expected_token()`（`TRIDEA_TOKEN` 环境变量优先、
回落 `Settings.TRIDEA_TOKEN`），比较方式也与写路径一致（缺失或 `!=` ⇒ 401）。
**不复制**该逻辑，避免出现"读侧一套、写侧另一套"的漂移。

## 开关为什么每次请求重读 env

`read_token_required()` 每次调用都读 `os.environ`（不在 import 期固化）。两个理由：
① 测试可在同一进程里用 monkeypatch 反复切换，无需重建 app（见 `tests/test_read_token.py`）；
② 运维语义是"改 env 重启即生效"，而不是"import 时快照"——后者会让进程内注入 env 的
   启动器/测试看到与实际部署不一致的行为。开销是一次 dict 查找，可忽略。

fail-closed 的 error 日志用**每进程一次**（`_LOGGED`），避免受保护读被反复拒绝时刷爆日志；
测试用 `reset_read_auth_state()` 显式清标记（这就是卡面允许的"显式 reset 钩子"）。

## 残余（如实登记）

- 开关值拼写错误（如 `yes`）**不会打开开关**（卡面只认 `1/true/on`），但会打 warning。
  这是刻意的边界；运维若看到"读没被保护"先查这一行警告。
- 本模块只护 HTTP 读；若将来出现 `/api/**` 的 WebSocket 端点，需要另行决定是否纳入。
"""

from __future__ import annotations

import logging
import os
from typing import Any

from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

# 令牌来源与比较方式**复用写路径**（唯一真源；不要在这里复制一份）。
from app.api.tasks_ext import _expected_token

logger = logging.getLogger("tridea.read_auth")

#: 打开读侧令牌闸的环境变量名（默认关闭）。
REQUIRE_READ_TOKEN_ENV = "TRIDEA_REQUIRE_READ_TOKEN"
#: 读侧鉴权头（与写路径 `Header(alias="X-Tridea-Token")` 同名）。
READ_TOKEN_HEADER = "X-Tridea-Token"
#: ASGI `scope["headers"]` 里是**小写 bytes**，比较时必须用 bytes 形态
#: （`b"..." == "..."` 恒 False —— 修之前就是这样静默把所有读判成"缺令牌"的）。
_READ_TOKEN_HEADER_BYTES = READ_TOKEN_HEADER.lower().encode("latin-1")
#: 401 detail —— **必须与写路径逐字一致**（`tasks_ext.py::require_write_token`）。
MISSING_TOKEN_DETAIL = "Missing or invalid X-Tridea-Token"
#: 503 detail（开关打开但没配令牌 ⇒ fail-closed，不是放行）。
TOKEN_NOT_CONFIGURED_DETAIL = "Read token required but TRIDEA_TOKEN is not configured"

_TRUTHY = frozenset({"1", "true", "on"})
_FALSY = frozenset({"", "0", "false", "off", "no"})

#: 豁免**恰好**这三个（精确匹配；启动器 `run_app.py` 与健康探针依赖它们）。
EXEMPT_PATHS = frozenset({"/api/health", "/api/health/live", "/api/health/ready"})

#: 每进程一次的提示/错误标记（key -> 已打过）。测试用 `reset_read_auth_state()` 清。
_LOGGED: set[str] = set()


def reset_read_auth_state() -> None:
    """测试钩子：清掉"每进程一次"的日志标记（生产代码不应调用）。"""
    _LOGGED.clear()


def _log_once(key: str, level: int, msg: str, *args: Any) -> None:
    """同一 key 每进程只记一次（避免被反复拒绝的读请求刷爆日志）。"""
    if key in _LOGGED:
        return
    _LOGGED.add(key)
    logger.log(level, msg, *args)


def read_token_required() -> bool:
    """读侧令牌闸是否打开。**每次调用都重读 env**（见模块 docstring）。"""
    raw = os.environ.get(REQUIRE_READ_TOKEN_ENV, "")
    value = raw.strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    # 既不是开也不是关的字面量：按关闭处理，但**不许静默**（否则运维以为开了）。
    _log_once(
        f"unrecognized:{value}",
        logging.WARNING,
        "%s=%r 不是 1/true/on，也不是 0/false/off/no ⇒ 按**关闭**处理（读请求不受令牌保护）",
        REQUIRE_READ_TOKEN_ENV,
        raw,
    )
    return False


def _header_value(scope: Scope, name_bytes: bytes) -> str | None:
    """从 ASGI headers 里取第一个匹配头（名/值都是 bytes；名字按小写比对）。"""
    for key, value in scope.get("headers") or ():
        if key.lower() == name_bytes:
            try:
                return value.decode("latin-1")
            except Exception:  # pragma: no cover - 非法字节头，按缺失处理
                return None
    return None


def is_guarded_request(scope: Scope) -> bool:
    """该请求是否落入读侧令牌闸的作用域（`/api/**` GET/HEAD，豁免清单除外）。"""
    if scope.get("type") != "http":
        return False
    if scope.get("method") not in ("GET", "HEAD"):
        return False
    path = scope.get("path") or ""
    # uvicorn 在 `scope["path"]` 里**已经拼上 root_path**（h11: full_path = root_path + path），
    # 而 Starlette 路由是**去掉 root_path** 再匹配（`get_route_path`）。这里必须同法，
    # 否则挂在反向代理前缀下的部署（`--root-path /vault`）会把受保护读整片漏掉。
    # 常规部署 root_path 为空 ⇒ 本段零影响。
    root_path = (scope.get("root_path") or "").rstrip("/")
    if root_path and (path == root_path or path.startswith(root_path + "/")):
        path = path[len(root_path):] or "/"
    if path in EXEMPT_PATHS:
        return False
    return path == "/api" or path.startswith("/api/")


class ReadTokenMiddleware:
    """纯 ASGI 中间件：开关打开时校验 `/api/**` 读请求的 `X-Tridea-Token`。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not is_guarded_request(scope) or not read_token_required():
            await self.app(scope, receive, send)
            return

        expected = _expected_token()
        if expected is None:
            # fail-closed：开关开着但没人能校验 ⇒ 503，**绝不**落回"没人校验所以放行"。
            _log_once(
                "misconfigured",
                logging.ERROR,
                "read token required but TRIDEA_TOKEN is not configured — refusing protected "
                "read %s %s (fail-closed 503)；修复：配置 TRIDEA_TOKEN（或关掉 %s）",
                scope.get("method"),
                scope.get("path"),
                REQUIRE_READ_TOKEN_ENV,
            )
            await _json_error(503, TOKEN_NOT_CONFIGURED_DETAIL)(scope, receive, send)
            return

        provided = _header_value(scope, _READ_TOKEN_HEADER_BYTES)
        if not provided or provided != expected:
            await _json_error(401, MISSING_TOKEN_DETAIL)(scope, receive, send)
            return

        await self.app(scope, receive, send)


def _json_error(status_code: int, detail: str) -> JSONResponse:
    """与 `HTTPException` 同形的错误响应（`{"detail": ...}`）。

    每次拒绝新建实例：Response 是 ASGI 可调用对象，复用同一个实例虽然通常也能工作，
    但它的 `background`/headers 状态不该跨请求共享。
    """
    return JSONResponse(status_code=status_code, content={"detail": detail})