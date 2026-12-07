"""tridea CLI —— agent / 人共用的薄客户端（§7.2 定案：CLI 走 HTTP API，不直连 DB）。

设计原则（§7.3）：
- 输出稳定可解析：默认人类可读，--json 给 agent；
- 读免 token，写需 token（TRIDEA_TOKEN / agent.json 配置后强制）；
- 写操作强制 --by（human 默认），全部落 activity_log（含 detail 轨迹 §11 #9）；
- done 必须 --note（空拒绝）—— 账本纪律；
- fail-loud：失败非零退出 + 错误信息，不静默吞。

自包含单文件：仅依赖标准库 + httpx（后端 venv 已有）+ 仓内**叶子常量模块**
app/services/evidence_prefixes.py（evidence 前缀约定的唯一真源；它不拖 Web 框架）。
transport 参数仅为测试注入保留（httpx.MockTransport），生产恒为 None。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover
    print("tridea CLI requires httpx: pip install httpx", file=sys.stderr)
    sys.exit(2)

# T-49：actor 白名单（human | agent:<name>）与后端 schema 共用同一判据。
# CLI 在本地提前校验（非法 → 退出码 2，不发请求），避免 422 往返。
try:  # pragma: no cover - 后端包在 CLI 同 venv 内可用
    from app.schemas.insight import is_valid_actor
except Exception:  # 极端：脱离后端包时退回本地弱校验
    # ⚠️ 本兜底必须与后端判据**逐字同期**（E86/卡 9663d508：<name> 也限字符集与长度）。
    # 不一致的后果是不对称的：本地更松 ⇒ 白跑一次 422；本地更严 ⇒ **拦住服务端认的值**。
    import re as _re
    _ACTOR_RE = _re.compile(r"^(human|agent:[A-Za-z0-9._:-]{1,64})$")
    def is_valid_actor(value):  # type: ignore
        return bool(_ACTOR_RE.match((value or "").strip()))


# W5b（卡 0ad57557 / 审计 F-10）：evidence 前缀约定的**唯一真源**在叶子模块里，
# 本文件与后端 tasks_ext.py 都读它 —— **不留本地字面量兜底**（兜底就是第二份真源，
# 正是"改一处漏一处 ⇒ 静默不一致"的成因）。叶子模块不 import FastAPI/SQLAlchemy，
# 所以 CLI 的启动路径不会被拖进 Web 框架（守卫见 tests/test_evidence_prefix_parity.py）。
from app.services.repo_paths import (
    looks_like_msys_rewrite,
    normalize_repo_path,
    repo_path_for_storage,
    same_repo_path,
)
from app.services.evidence_prefixes import EVIDENCE_PREFIXES, EVIDENCE_OTHER_GROUP

# req-ledger（卡 40175b4c）：status 词表 / source 白名单 —— 单一来源 app.constants
# （纯叶子数据模块、零依赖，与 evidence_prefixes 同一引用纪律；CLI 不另抄一份字面量）。
from app.constants import (
    PAGE_SIZE_MAX,
    REQ_SOURCES as _REQ_SOURCES,
    REQ_STATUSES as _REQ_STATUSES,
    TASK_STATUS_TERMINAL,
)

# WS-T1：note 的 kind / status 词表 —— **唯一来源 app.schemas.note**。
# CLI 只用来做**本地预检**（拼错值 ⇒ exit 2、不发请求）。
# ⚠️ 2026-10-21：此前写成 `try/except` + 兜底字面量，等于**第二份词表** ——
#    实测直接 import 完全可行（无循环导入），兜底只会让 schema 改了它静默漂移
#    （本仓「双源必然漂移」是写进规则的）。故改为直连。
from app.schemas.note import NOTE_KINDS, NOTE_STATUSES

# MAW task-2：waiting_on 值域 —— 单一来源 app.schemas.task（TaskCreate/TaskUpdate 的
# 服务端判据同源）；CLI 只用来做本地预检（拼错值 ⇒ exit 2、不发请求），不另抄字面量。
from app.schemas.task import WAITING_ON_VALUES


# ---------------------------------------------------------------------------
# no_proxy / NO_PROXY 清洗（P0-A）——**必须**在构造 httpx client 之前跑
# ---------------------------------------------------------------------------
#
# ## 为什么需要（实测根因，httpx 0.28.1）
#
# httpx.Client(...) 在 `_client.py:686` 调 `get_environment_proxies()`，后者把 no_proxy
# 的每一项翻成一条 URLPattern。落到**最后那个 else 分支**的项会被拼成 'all://*<item>'，
# 而 URLPattern.__init__ 里 URL(...) 会**当场解析端口**：
#
#     all://*[::1]      -> InvalidURL: Invalid port: ':1]'     <- 崩
#     all://*myhost:bad -> InvalidURL: Invalid port: 'bad'     <- 崩
#     all://localhost   -> OK
#     all://127.0.0.1   -> OK
#     all://192.0.2.0/8  -> OK
#     all://[::1]       -> OK（合法的 IPv6 写法走 is_ipv6_hostname 分支）
#     all://*example.com-> OK
#
# => **只有落到 else 分支的项会崩**，而是否落 else 由该分支的守卫决定。
# 实测（守门用例 tests/test_cli_entry_and_sanitize.py::test_probe_matches_what_httpx_actually_does）：
# **任何含 ':' 的项都不会落 else** —— '://' / IPv4 / IPv6 / localhost 四个前缀守卫
# 已经把它们全部接走；反之不含 ':' 的项一律落 else。
#
# ## 触发场景（本仓的真实环境差异，不是假想）
#
# DSH 的工具子进程会把 no_proxy/NO_PROXY 还原成 'localhost,127.0.0.1,::1,[::1]'
# —— 机器级环境变量（HKCU\Environment = 'localhost,127.0.0.1'）**是对的**，污染只发生在
# 子进程里。于是**每个经 DSH shell 调 CLI 的 agent**都撞 httpx.InvalidURL，
# 只能靠人工 'export no_proxy=127.0.0.1,localhost' 绕过（本仓 AGENTS.md 记着这个坑）。
#
# ## 本函数做什么 / 不做什么
#
# 做的：**只在 CLI 自己进程内**把 httpx 解析不了的项滤掉 => 没有人工干预时 CLI 也能跑
#       （这正是「AI 能顺手用」的前提）。
# 不做的：**不改 DSH 代码、不改机器环境变量**（老板 2026-09-22 已拍板保持 A 方案）；
#       也**不改任何文件**，只动本进程的 os.environ，随进程结束消失。

# no_proxy 护栏已抽到共享模块 app/no_proxy_guard.py（卡 R-20260929）。
# 理由：同一份实现原先只护着 CLI，而 app/ai/llm.py 与 app/ai/searcher.py 的模块级
# httpx 客户端同样会被毒化的 no_proxy 打崩；抽成共享模块后只有一份判据，不会漂移。
from app.no_proxy_guard import (  # noqa: E402
    _fault_probe,
    _no_proxy_dropped,
    _no_proxy_item_ok,
    # _pattern_ok 一并转出：它是 sanitize 判据的底层探针，既有守卫用例
    # （test_cli_entry_and_sanitize.py 的「出错时不许改 env」那条）会 monkeypatch
    # app.cli._pattern_ok 注入异常；不转出那条用例就 import 不到。
    # 实测：抽模块时漏了它，那条用例当场 AttributeError。
    _pattern_ok,
    sanitize_no_proxy_env,
)

def _agent_config_path() -> Path:
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / "Tridea" / "agent.json"
    return Path.home() / ".tridea" / "agent.json"


def load_agent_config() -> dict:
    """agent.json 优先级低于环境变量；文件缺失不是错误（回落默认 localhost）。"""
    # 默认端口 8010 —— 与 X:\Workspace\PORT-MANAGEMENT.md 登记一致（此前误写 8000，
    # 外部 agent 按默认值调用必 404，2026-09-10 外置 agent 实测发现）。
    cfg: dict[str, Any] = {"base_url": "http://127.0.0.1:8010", "token": None}
    path = _agent_config_path()
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("base_url"):
                cfg["base_url"] = data["base_url"]
            if data.get("token"):
                cfg["token"] = data["token"]
        except (json.JSONDecodeError, OSError):
            pass  # 坏文件不致命，env 还能覆盖
    if os.environ.get("TRIDEA_BASE_URL"):
        cfg["base_url"] = os.environ["TRIDEA_BASE_URL"]
    if os.environ.get("TRIDEA_TOKEN"):
        cfg["token"] = os.environ["TRIDEA_TOKEN"]
    return cfg


class Client:
    def __init__(self, transport=None):
        cfg = load_agent_config()
        self.base_url = cfg["base_url"].rstrip("/")
        self.token = cfg["token"]
        self._http = httpx.Client(
            base_url=self.base_url,
            transport=transport,
            timeout=10.0,
        )

    def request(self, method: str, path: str, *, json_body: dict | None = None,
                params: dict | None = None, headers: dict | None = None) -> httpx.Response:
        """发一个请求。

        ⚠️ 卡 cli-delete：新增 `headers` 形参（**向后兼容**，缺省 None = 行为逐字不变）。
        为什么需要：**项目端点的审计 actor 走 `X-Actor` 请求头**，而任务端点走 body 的 `by`
        （见 `app/api/projects.py::_audit_actor` 与 `app/schemas/project.ProjectUpdate`
        的 `extra="forbid"`）—— 两种实体口径不同，CLI 必须能发头。
        修前只能发 body ⇒ `project archive --by` 会 422（本卡验收测试当场抓到）。
        """
        h: dict[str, str] = {}
        if self.token:
            h["X-Tridea-Token"] = self.token
        if headers:
            h.update(headers)
        return self._http.request(method, path, json=json_body, params=params, headers=h)

    def close(self):
        self._http.close()


# E85/卡 66061904：**错误输出也要尊重 `--json`**。
# 本标志由 `main()` 预扫 argv 置位、`_cli_main()` 按合并后的 `args.json` 覆盖并在退出前复位。
_JSON_ERRORS = False


class CliError(SystemExit):
    """fail-loud：非零退出 + stderr 消息。exit code 语义：2=用法错，3=认证，4=冲突，1=其他。

    E85/卡 66061904：错误输出**跟随 `--json`**。修前错误恒为人读串 `error: <msg>`，
    agent 拿到失败原因只能正则啃 stderr（而成功路径早就 `--json` 透传）——
    "同一套 CLI 两种脾气"。修后 JSON 模式下印**单行 JSON**，与成功路径同族：

        {"ok": false, "error": {"message": "...", "exit_code": 2}}

    ⚠️ 为什么读模块级标志而不是加形参：本文件有 **52 处** `raise CliError(...)`，
    加形参就得逐处改，**漏一处 = agent 在那条路径上又拿到人读串**（正是本卡要消灭的形态）。
    口径只在 `main()` / `_cli_main()` 两处置位与复位，不泄漏到同进程的下一次调用。
    ⚠️ argparse 的**用法错**不抛本异常（`parser.error()` 直接 sys.exit(2)），
    它们由 `CliArgumentParser.error()` 覆盖，见那里的注释。
    """

    def __init__(self, message: str, code: int = 1):
        super().__init__(code)
        if _JSON_ERRORS:
            print(
                json.dumps(
                    {"ok": False, "error": {"message": message, "exit_code": code}},
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
        else:
            print(f"error: {message}", file=sys.stderr)


def _raise_for_status(resp: httpx.Response) -> dict:
    if resp.status_code < 400:
        try:
            return resp.json() if resp.content else {}
        except json.JSONDecodeError:
            return {}
    try:
        detail = resp.json().get("detail", resp.text)
    except (json.JSONDecodeError, ValueError):
        detail = resp.text
    if resp.status_code == 401:
        raise CliError(f"unauthorized (401): {detail}", code=3)
    if resp.status_code == 409:
        raise CliError(f"conflict (409): {detail}", code=4)
    if resp.status_code == 422:
        raise CliError(f"invalid arguments (422): {detail}", code=2)
    raise CliError(f"HTTP {resp.status_code}: {detail}", code=1)


# ---------------------------------------------------------------------------
# task 命令组
# ---------------------------------------------------------------------------

PRIORITY_ALIASES = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

# T-54：结算复核契约（与后端 `check_method` 枚举同源）。
# CLI 本地先校验 → code=2 且不发请求（与 note judge --force-reassign 同纪律：
# 用法错不消耗一次往返，也不会在服务端留下半条脏 activity）。
CHECK_METHODS = ("test", "probe", "dom", "pixel", "readback", "manual")
# W5b：派生自唯一真源（原来这里另写一份字面量 —— parity 只守了 3 处，漏掉的就是它）。
CHECK_EVIDENCE_PREFIXES = EVIDENCE_PREFIXES


def _parse_check_evidence(raw: str) -> str:
    """复核证据引用：只判前缀（note:|doc:|commit:|file:），原样透传。

    前缀之外的正文是调用方的事实陈述——CLI 不解释、不规范写（引用真伪由复核人
    按引用自己核对：`commit:<sha>` 的存在性只有仓库侧能判，CLI 谎报「已核实」最坏）。
    大小写**不放宽**：本地放过 `Doc:x` 只会换来一次 422 往返，fail-fast 更省事。
    """
    ref = (raw or "").strip()
    prefix = ref.split(":", 1)[0] if ":" in ref else ""
    if prefix not in CHECK_EVIDENCE_PREFIXES:
        raise CliError(
            f"--check-evidence 前缀必须是 {'|'.join(CHECK_EVIDENCE_PREFIXES)}:，got {raw!r}",
            code=2,
        )
    return ref


def _put_identity(body: dict, by, *, key: str = "by") -> dict:
    """把调用方身份放进**写请求体**：by 为 None / 空串 ⇒ **不放这个键**。

    为什么不能靠 argparse 的缺省值（卡 0ad57557 · F8）：服务端的判据是
    **key 在不在请求体里**（Pydantic model_fields_set），**不看值** —— 默认值 "human"
    让 key 永远在，于是那条「写操作未携带操作者身份」的每进程一次 warning
    在这条命令上**永远不触发**（身份静默退化成 human，没人说话）。
    ⇒ 缺省一律 None、body 一律走本函数；于是「显式 --by human」与「压根没给」
    **可区分**（这正是服务端判据依赖的差别）。

    key 只在建卡路径上不同：建卡端点的身份通道是 body 里的 source
    （见 app/api/tasks.py::create_task 的 _identity_declared 注释），不是 by。
    """
    if by:
        body[key] = by
    return body


def _parse_priority(v: str) -> int:
    v = v.strip().upper()
    if v in PRIORITY_ALIASES:
        return PRIORITY_ALIASES[v]
    if v.isdigit() and 0 <= int(v) <= 3:
        return int(v)
    raise CliError(f"priority must be P0-P3 (or 0-3), got {v!r}", code=2)


# ---------------------------------------------------------------------------
# task ready —— 「现在能开工」消费入口（MAW task-2）
# ---------------------------------------------------------------------------

# 空集与尾行提示是**固定文案**：agent 靠它机器判别分支（有卡/无卡、下一步 claim 谁），
# 改动文案 = 破坏下游解析 —— 要改就同步改 tests/test_cli_ready.py 的断言。
_READY_EMPTY_LINE = "# ready 空：没有当前可执行的卡"
_READY_NEXT_STEP = (
    "# 下一步：tridea task claim {tid8} --by agent:<你> —— ready=现在可执行；"
    "等拍板/等条件的卡不在列（task ls --status inbox 全量）"
)


def _age_label(created_at, *, now: datetime) -> str:
    """created_at → 相对天数标签：<1d = 今天；其余 `Nd`（向下取整）。

    解析不了 ⇒ `'?'` —— **不谎报**（宁可一个无信息量的占位，也不编一个天数出来）。
    """
    try:
        dt = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        days = (now - dt).total_seconds() / 86400.0
    except (ValueError, TypeError):
        return "?"
    if days < 1:
        return "今天"
    return f"{int(days)}d"


def _parse_wait_flag(raw, *, allow_none: bool):
    """`--wait` 的本地预检（非法 ⇒ code=2、不发请求 —— 与 --check-method 同纪律）。

    human/condition 原样返回（进 body["waiting_on"]）；update 的 none ⇒ 返回 None，
    调用方必须把它作为**显式键**放进 body：服务端 PATCH 是 exclude_unset 语义
    （`api/tasks.py::update_task` 的 update_data），省略键 = 不清空，
    只有显式 `"waiting_on": null` 才清空（卡回 ready 面）。
    值域真源 = app.schemas.task.WAITING_ON_VALUES（与服务端共用一份，不另抄字面量）。
    """
    value = (raw or "").strip()
    if allow_none and value == "none":
        return None
    if value in WAITING_ON_VALUES:
        return value
    if allow_none:
        raise CliError(
            f"--wait must be human|condition|none（none = 清空等待标记，卡回 ready 面）, got {raw!r}",
            code=2,
        )
    raise CliError(
        f"--wait must be human|condition（清空等待标记走 task update --wait none）, got {raw!r}",
        code=2,
    )


def cmd_task_ready(args, client: Client) -> None:
    """`task ready`：`GET /api/tasks?ready=1` 的薄客户端消费入口（MAW task-2）。

    排序 / 过滤口径（P0→创建老→id；status∈{inbox,planned} ∧ waiting_on 空 ∧ 依赖全满足）
    **全在服务端**，CLI 只翻译不重述 —— 重述就是第二份真相源（与 stats criterion 同纪律）。
    人读输出 agent 与 human 都打（这是消费入口，必须触达 agent）；仅 --json 只透传响应。
    """
    if args.n < 1:
        raise CliError(f"-n must be >= 1, got {args.n}", code=2)
    params = {"ready": "1", "size": min(args.n, PAGE_SIZE_MAX)}
    resp = _raise_for_status(client.request("GET", "/api/tasks", params=params))
    if args.json:
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return
    items = resp.get("items") or []
    if not items:
        print(_READY_EMPTY_LINE)
        return
    now = datetime.now(timezone.utc)
    for t in items:
        print(f"{t['id'][:8]}  P{t['priority']}  "
              f"{_age_label(t.get('created_at'), now=now)}  {t['title']}")
    # 尾行固定指路：首张 = 排序最前（P0 里创建最早）= 最该先 claim 的那张。
    print(_READY_NEXT_STEP.format(tid8=items[0]["id"][:8]))


def cmd_task(args, client: Client) -> None:
    # 板上/UI 显示 8 位前缀，API 只认完整 uuid —— 在入口统一解析一次（add/ls 无 task_id，跳过）。
    if getattr(args, "task_id", None):
        args.task_id = _resolve_task_id(client, args.task_id)
    if args.sub == "add":
        # 建卡的身份通道是 `source`（不是 `by`；TaskCreate 的 extra="forbid" 会让塞 by 直接 422）。
        # F8 时代这里**恒发** source（缺省 "human"），理由是"既不丢 provenance、也不吃掉那条 warning"。
        #
        # ⚠️ 卡 8fe3b83b（批B）改了这条：**缺省不再发 source**。
        #   因为恒发 "human" 等于**替调用方声称了一个身份** —— 而 `--by` 没给时，
        #   "谁建的这张卡"事实上是未知的（D/卡 bed2eb02 已对 PATCH/done/note 采用
        #   "缺身份记 unattributed，绝不冒充 human"）。建卡走同一口径：
        #     · 带 `--by` ⇒ 发 `source=<by>`（agent:<name> 是身份；human 是明确声称的人）；
        #     · 不带 `--by` ⇒ **不发 source 键** ⇒ 服务端记 `unattributed`（可 grep 捞全），
        #       或按 `MISSING_ACTOR_POLICY="reject"` 直接 422。
        #   前端 UI 建卡走的是另一条判据（浏览器 UA / X-Tridea-Client: ui ⇒ "manual"，
        #   卡面文案与角标逐像素不变），所以真人从界面建卡**不受影响**。
        body: dict[str, Any] = {"title": args.title}
        _explicit_source = getattr(args, "source", None)
        if _explicit_source and args.by:
            # `source` 是建卡端点的唯一身份通道；同给会让来源与身份抢同一个字段。
            # 宁可显式拒绝（exit 2、零 POST），也不静默把人身份降成 human。
            raise CliError(
                "--source 与 --by 互斥：建卡只有一个 source 字段（它既是来源类型也是身份通道）。"
                "要 provenance 就只给 --source；要声明 agent 身份就只给 --by。",
                code=2,
            )
        if _explicit_source:
            body["source"] = _explicit_source
        elif args.by:
            body["source"] = args.by
        # 卡 2a942477 / A5+A6（老板 2026-10-04 授权「零流量对象可开工」）：
        # `depends_on`（0/263）与 `write_scopes`（2 张卡）此前**没有任何写入口** ——
        # 端点与渲染早就齐了（`TaskCreate` 收这两个字段、看板/今日页都在渲染），
        # 缺的正是"挂卡时能填"。决策文档对 A5/A6 的结论就是「**接上**：缺的是默认填法」。
        if getattr(args, "depends_on", None):
            body["depends_on"] = [x.strip() for x in args.depends_on.split(",") if x.strip()]
        if getattr(args, "write_scope", None):
            body["write_scopes"] = [x.strip() for x in args.write_scope.split(",") if x.strip()]
        if getattr(args, "start", False):
            # M1：一次请求写完"开始干活"——status=doing（入口态，不违反 F-01 的"建卡不得直落终态"）
            # + owner_hint（谁开工谁归属；未给 --owner 时用 by，都没有则 human）。
            body["status"] = "doing"
            body["owner_hint"] = args.owner if args.owner is not None else (args.by or "human")
        if args.project:
            # fa8fe32b：别名 → uuid 解析（与 insight add / spec create|write 同源）。
            # 直接透传名称会被后端 _ensure_project 400 "Project not found"。
            _pid = _resolve_project_ref(client, args.project)
            # 老板 2026-10-01 裁决 R-20261001-14 ⑤：**回退成「只警告不拦」**。
            # 原实现（B，P2 复核裁决）在发 POST **之前**就拒（exit 2，零 POST）。
            # 现改为：照常发 POST，但**把人读警告打出来** —— 判据仍是"看得见"，只是不再挡路。
            # 服务端同时把警告落进 activity.detail 并回 `X-Tridea-Warning` 头（库里有痕）。
            _proj = _raise_for_status(client.request("GET", f"/api/projects/{_pid}"))
            if (_proj.get("status") or "") == "archived":
                print(
                    f"# ⚠️ 项目 {_proj.get('slug','')}（{_proj.get('name','')}）**已归档** —— 仍会挂卡（只警告不拦）；"
                    f"若这不是有意为之，先取消归档（界面「项目」页改回 active）。",
                    file=sys.stderr,
                )
            body["project_id"] = _pid
        if args.priority is not None:
            body["priority"] = _parse_priority(args.priority)
        if args.due:
            body["due_at"] = args.due
        if args.detail:
            body["detail"] = args.detail
        if args.owner is not None:
            body["owner_hint"] = args.owner
        if getattr(args, "wait", None) is not None:
            # MAW task-2：等待标记（human=等拍板 / condition=等外部条件）。不给 ⇒ 不发键
            # （服务端 null = 无等待）；非法值本地 code=2、零 POST（与 --check-method 同纪律）。
            body["waiting_on"] = _parse_wait_flag(args.wait, allow_none=False)
        resp = _raise_for_status(client.request("POST", "/api/tasks", json_body=body))
        _emit_task(resp, json_mode=args.json)
        # MAW task-2：建卡同源提示 —— 服务端 similar_open 非空 ⇒ 逐条打一行人读提示。
        # agent 与 human 都打（这是消费入口的一部分，必须触达 agent）；--json 时不打：
        # 结构化数据已在响应里，提示行混进 stdout 会破坏「整段可解析 JSON」契约。
        if not args.json:
            _print_similar_open_hints(resp)
            # MAW task-8（卡 7522796d）：挂账清单并入提示 —— 与 similar_open 同口径
            # （agent 与 human 都打；--json 不打，保「整段可解析 JSON」契约）。
            _print_ledger_hints(resp)
        if getattr(args, "start", False) and not args.json:
            # M1：让人一眼看到"这次真的挂上进行中了"（--json 时不加人读行，免得破坏机器可读）
            print(f"# 已挂进行中（doing）；归属 {resp.get('owner_hint') or '-'}"
                  f" —— 一次请求写完（status + owner_hint），不用再敲一次")
        elif not args.json and resp.get("status") == "inbox":
            _print_add_inbox_hint(resp)
        return

    if args.sub == "ready":
        cmd_task_ready(args, client)
        return

    if args.sub == "stats":
        # P1：接上 `GET /api/tasks/stats`（聚合计数，只读）。
        # ⚠️ 为什么要这条命令：修前拿全库计数只有「拉列表本地数」一条路，而 `task ls --json`
        #   在真实板面上是 **199,863 B**（size 上限 200 还会把 60 张说成 31 张），
        #   而本端点 **646 B** —— 310 倍差距，不是风格问题，是 agent 会不会用它的问题。
        # ⚠️ `criterion` **原样透传、一个字都不重述**：那是本端点的口径自述（唯一实现源 =
        #   `app/api/tasks.py::_CRITERION`）。CLI 重述就等于造第二份真相源，两份必然漂移
        #   —— 与 policy 侧「只给指针、不抄判据」同一条纪律（`test_t81_stats_in_policy.py` 钉着）。
        params: dict[str, Any] = {}
        if args.project:
            # 同 ls：@BT@-p@BT@ 统一解析（否则 slug 会静默零 —— stats 上表现为所有计数为空）
            params["project_id"] = _resolve_project_ref(client, args.project)
        if args.recent_days is not None:
            params["recent_days"] = args.recent_days
        resp = _raise_for_status(client.request("GET", "/api/tasks/stats", params=params))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        _print_task_stats_human(resp)
        return

    if args.sub == "ls":
        params: dict[str, Any] = {"page": args.page, "size": args.size}
        if args.project:
            # P2（卡 f7fd8008）：@BT@-p@BT@ 走**与写路径同一条解析**（slug / name / id 前缀 / uuid）。
            # ⚠️ 修前直接把值当 @BT@project_id@BT@ 透传 ⇒ 传 **slug** 时服务端按 uuid 精确匹配、
            #    **一条都不命中却不报错**（实测 @BT@task ls -p <slug>@BT@ ⇒ @BT@total=0@BT@、exit 0；
            #    传 uuid 才 @BT@total=1@BT@）—— 「静默归零」，与审计 F4 同族。
            #    这正是"立项闭环的自检命令会说谎"的根因：which 给的是 slug，而读路径只认 uuid。
            params["project_id"] = _resolve_project_ref(client, args.project)
        if args.status:
            params["status"] = args.status
        # M2：来源前缀筛选。缺省 None ⇒ **不发这个键**（不发 ≠ 发空串：前者是"不筛"，
        # 后者依赖服务端把空串当不筛；透传口径与 source/status 完全一致）。
        if getattr(args, "source_prefix", None):
            params["source_prefix"] = args.source_prefix
        resp = _raise_for_status(client.request("GET", "/api/tasks", params=params))
        items = resp.get("items", [])
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"total={resp.get('total', len(items))}")
            for t in items:
                due = f" due={t['due_at']}" if t.get("due_at") else ""
                print(f"[{t['id'][:8]}] {t['status']:>7} P{t['priority']} {t['title']}{due}")
        return

    if args.sub == "show":
        resp = _raise_for_status(client.request("GET", f"/api/tasks/{args.task_id}"))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            _print_task_human(resp)
        return

    if args.sub == "done":
        if not args.note or not args.note.strip():
            # 双保险：服务端也拒绝（422），这里提前给出更友好的失败
            raise CliError("--note is required for task done (evidence discipline)", code=2)
        body: dict[str, Any] = {"note": args.note}
        _put_identity(body, args.by)          # F8：不给 --by ⇒ 不发 by 键
        if args.expect_status:
            body["expect_status"] = args.expect_status
        # T-54：结算复核三旗标（全部可选）。本地预检走完再发请求 ——
        # 「缺复核字段」是**软**默认（服务端 200 + 卡面标「未复核」），
        # 只有形态错才在这里拦下：后端开关打开后同类错误才升级为 422。
        checked_by = getattr(args, "checked_by", None)
        if checked_by is not None:
            checked_by = checked_by.strip()
            if not is_valid_actor(checked_by):
                raise CliError("--checked-by must be 'human' or 'agent:<name>'", code=2)
            body["checked_by"] = checked_by
        check_method = getattr(args, "check_method", None)
        if check_method is not None:
            check_method = check_method.strip()
            if check_method not in CHECK_METHODS:
                raise CliError(
                    f"--check-method must be one of {'|'.join(CHECK_METHODS)}, got {check_method!r}",
                    code=2,
                )
            body["check_method"] = check_method
        if args.check_evidence:
            body["check_evidence"] = [_parse_check_evidence(raw) for raw in args.check_evidence]
        resp = _raise_for_status(
            client.request("POST", f"/api/tasks/{args.task_id}/done", json_body=body)
        )
        _emit_task(resp, prefix="done", json_mode=args.json)
        return

    if args.sub == "note":
        if not args.note or not args.note.strip():
            raise CliError("--note is required", code=2)
        note_body: dict[str, Any] = {"note": args.note}
        _put_identity(note_body, args.by)     # F8：缺省不发 by（同 done）
        resp = _raise_for_status(
            client.request("POST", f"/api/tasks/{args.task_id}/note",
                           json_body=note_body)
        )
        _emit_task(resp, prefix="note", json_mode=args.json)
        if not args.json:
            _print_note_next_step(resp, args.note)
        return

    if args.sub == "claim":
        # E72/task-72：**原子领取**（一次请求写完三件事，不给"漏半步"的机会）。
        # 语义 = status→doing + owner_hint→领取者 + by→领取者，单个 PATCH 完成
        # （一个事务 ⇒ 全部成功或全部不动）；护栏全部复用服务端既有实现：
        #   · 非归属 agent 领取 ⇒ 422 且必须带 --override-reason（越权只留痕、产权不动）
        #   · is_claim 只在 from_status != doing 时成立 ⇒ 重复 claim 不再校验归属、不再写归属；
        #     **但 body 里带着 status ⇒ `changed_keys` 含 status ⇒ 仍会记一条 `update doing→doing`**
        #     （2026-09-24 隔离实例实测；原注释写"不会重复留痕"是过度承诺，已改准）
        #   · 写作用域冲突警告照旧随响应返回
        # ⚠️ 与 `work claim` 的区别：那一个是**工作项队列**（`work_items`，另一套对象与状态机），
        #    本命令领取的是**任务卡**（`tasks`）。两者互不影响，别混用。
        if not args.by:
            raise CliError(
                "claim requires --by（human | agent:<name> | env:<machine>）——"
                "领取要落归属，身份不能默认",
                code=2,
            )
        # ⚠️ **不显式传 owner_hint**：归属的写入交给服务端既有的"谁领谁的"规则 ——
        #    那条规则的四处口径正好覆盖本命令要的三种情形：① 空归属/归属≠领取者 ⇒ 自动写领取者
        #    ② 归属者本人领取（值相同）⇒ 不写（无噪声）③ **越权领取 ⇒ 不写**（产权不动，
        #    否则越权者一领就变成归属者，done 的 owner_mismatch 与实现者判据双双失效）。
        #    显式传 `owner_hint` 会走"显式值优先"分支**绕过 ③** —— 实测踩到过，故这里刻意不传。
        body: dict[str, Any] = {"status": "doing", "by": args.by}
        if args.override_reason is not None:
            body["override_reason"] = args.override_reason
        resp = _raise_for_status(
            client.request("PATCH", f"/api/tasks/{args.task_id}", json_body=body)
        )
        _emit_task(resp, prefix="claim", json_mode=args.json)
        if not args.json:
            print(f"owner_hint={resp.get('owner_hint')}  status={resp.get('status')}  by={args.by}")
        return

    if args.sub == "update":
        body: dict[str, Any] = {}
        if args.priority is not None:
            body["priority"] = _parse_priority(args.priority)
        if args.status:
            body["status"] = args.status
        if args.estimate is not None:
            body["estimate_hours"] = args.estimate
        if args.detail is not None:
            body["detail"] = args.detail
        if args.owner is not None:
            body["owner_hint"] = args.owner
        # 卡 2a942477 / A5+A6：`depends_on` / `write_scopes` 的**改**入口（与 add 同源）。
        if getattr(args, "depends_on", None):
            body["depends_on"] = [x.strip() for x in args.depends_on.split(",") if x.strip()]
        if getattr(args, "write_scope", None):
            body["write_scopes"] = [x.strip() for x in args.write_scope.split(",") if x.strip()]
        if getattr(args, "wait", None) is not None:
            # MAW task-2：--wait none ⇒ body **显式带 null 键**。update 的 body 组装是
            # 「给了才带」模式，而服务端 PATCH 走 exclude_unset —— 省略键 = 不清空，
            # 只有显式 `"waiting_on": None` 才清空（卡回 ready 面）。
            # 注意 `{"waiting_on": None}` 非空 dict ⇒ 下方 nothing-to-update 守卫不受影响。
            body["waiting_on"] = _parse_wait_flag(args.wait, allow_none=True)
        if args.override_reason is not None:
            body["override_reason"] = args.override_reason
        # by 透传（与 done/note 同纪律）；仅在有实际字段变更时带上，保持 nothing-to-update 检查有效。
        # F8：显式给了才带（走 _put_identity）—— 缺省塞 "human" 会让服务端的身份信号
        # 永远看不到「没给身份」。
        if body:
            _put_identity(body, args.by)
        if not body:
            raise CliError("nothing to update: use --priority/--status/--estimate/--detail", code=2)
        resp = _raise_for_status(
            client.request("PATCH", f"/api/tasks/{args.task_id}", json_body=body)
        )
        _emit_task(resp, prefix="update", json_mode=args.json)
        return

    if args.sub == "drop":
        body: dict[str, Any] = _put_identity({"status": "dropped"}, args.by)
        if args.reason:
            body["detail"] = f"废弃理由：{args.reason}"
        resp = _raise_for_status(
            client.request("PATCH", f"/api/tasks/{args.task_id}", json_body=body)
        )
        _emit_task(resp, prefix="drop", json_mode=args.json)
        return

    if args.sub == "log":
        params = {"task_id": args.task_id, "size": args.size}
        resp = _raise_for_status(client.request("GET", "/api/activity", params=params))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"total={resp.get('total', 0)}")
            for r in resp.get("items", []):
                flow = ""
                if r.get("from_status") or r.get("to_status"):
                    flow = f" {r.get('from_status') or '∅'}→{r.get('to_status') or '∅'}"
                print(f"{r['created_at'][:19]} [{r['actor']}] {r['action']}{flow}")
                if r.get("note"):
                    print(f"    {r['note']}")
        return

    if args.sub == "handoff":
        cmd_task_handoff(args, client)
        return

    if args.sub == "review":
        cmd_task_review(args, client)
        return

    if args.sub == "steps":
        cmd_task_steps(args, client)
        return

    raise CliError(f"unknown task subcommand {args.sub!r}", code=2)


def _print_task_human(t: dict) -> None:
    print(f"id: {t['id']}")
    print(f"title: {t['title']}")
    print(f"status: {t['status']}  priority: P{t['priority']}  source: {t.get('source', '')}")
    if t.get("detail"):
        print(f"detail: {t['detail']}")
    if t.get("due_at"):
        print(f"due: {t['due_at']}")
    print(f"created: {t['created_at']}")


def _print_task_stats_human(resp: dict) -> None:
    """`task stats` 的人读形态（与 policy 的「分段 + 逐行」同族，不另造一种排版）。

    `criterion` 逐字打印 —— 那是端点的口径自述（唯一实现源 `_CRITERION`），
    CLI **只搬运不解释**：这里出现的是响应里那个字符串本身，不是它的复述。
    """
    by_status = resp.get("by_status") or {}
    print(f"open_total={resp.get('open_total')}  statuses={len(by_status)}")
    for st, cnt in by_status.items():
        print(f"  {st:<9} {cnt:>6}")
    uc = resp.get("unchecked_done") or {}
    print(f"unchecked_done: total={uc.get('total')} recent={uc.get('recent')} "
          f"old={uc.get('old')} (recent_days={uc.get('recent_days')})")
    # fb429386：政策分桶 —— pre = 政策前必然无凭据（不是缺口）；post = **真缺口**
    if "post_policy" in uc:
        print(f"  政策分桶: pre_policy={uc.get('pre_policy')}（政策前·无需补） "
              f"post_policy={uc.get('post_policy')}（**政策后·要求补**） "
              f"policy_since={uc.get('policy_since')}")
    # M3（卡 00993176）：**从未经过 doing 的完成卡** —— 纪律指标，长期可见。
    # 逐字透传端点自述（criterion），CLI 只搬运不解释（与上面 unchecked_done 同族）。
    nd = resp.get("never_doing_done") or {}
    if nd:
        pct = nd.get("pct")
        print(f"never_doing_done: {nd.get('never_doing')}/{nd.get('done_total')}"
              + (f"（{pct}%）" if pct is not None else "（分母为 0，无法算比例）")
              + " —— 完成卡里从未挂过「进行中」的（判据见下方 criterion）")
    # P1f（老板 2026-10-05）：**旧未结卡** —— 让「该有人看一眼了」在 CLI 上直接可见。
    # ⚠️ 它**只度量、不判定**：不自动关卡（关卡判据是「对当前代码机械核对」+ 附证据，见 P1f）。
    so = resp.get("stale_open") or {}
    if so:
        _pct = so.get("pct")
        _suffix = f"（{_pct}%）" if _pct is not None else "（分母为 0，无法算比例）"
        print(f"stale_open: {so.get('total')}/{resp.get('open_total')}{_suffix}"
              f" 张未结卡挂了超过 {so.get('stale_days')} 天 —— 该有人看一眼了")
        for o in (so.get("oldest") or [])[:5]:
            print(f"    {o.get('age_days')}d {o.get('status'):<8} {o.get('id')}  {(o.get('title') or '')[:44]}")
    # Baseline drift is a measurement; changing the human baseline requires an explicit action.
    bs = resp.get("baseline_stale") or {}
    if bs.get("total"):
        print(f"baseline_stale: {bs.get('total')} 个项目的**人工基线与本机 tag 不一致**（该复核了）")
        for it in (bs.get("items") or [])[:6]:
            print(f"    {it.get('project'):<24} 基线 {it.get('known_version')}  ≠ 本机 {it.get('local_tag')}")
    criterion = resp.get("criterion") or {}
    if criterion:
        print("criterion（端点自述，逐字透传）:")
        for key, sentence in criterion.items():
            print(f"  {key}: {sentence}")


def _emit_task(resp: dict, prefix: str = "", json_mode: bool = False) -> None:
    """`task` 写命令（add / done / note / update）的**唯一**输出口。

    E6（卡 ebef5119）：修前本函数**只印人读行**、且签名里没有 `args`，于是四个写命令
    的 `--json` 被静默忽略（实测：`task add --json` → `[8744d5c4] inbox xxx`，与不带
    `--json` 逐字相同）；而 `ls` / `show` / `log` / `handoff` / `steps` 是在各自调用点
    手写 `if args.json: print(json.dumps(resp, ...))` —— **不是漏接一个参数，而是两条
    独立实现**：读命令各自实现 JSON 分支，写命令共用这个"出生就只有人读形态"的助手。

    `json_mode=True` 时**原样透传响应**（`json.dumps(resp, ensure_ascii=False, indent=2)`），
    不额外包一层 `{"ok": true, "task": {...}}`：本仓既有 20+ 处 `--json` 分支全是
    "原始响应透传"，且这四个端点的响应与 `task show` 同为 `TaskResponse` ——
    透传后 agent **一套解包逻辑通吃读写命令**；包装层会造出第三套形状，
    那正是本卡要消灭的"同一套 CLI 两种脾气"。
    """
    if json_mode:
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return
    label = f"{prefix} " if prefix else ""
    print(f"{label}[{resp['id'][:8]}] {resp['status']} {resp['title']}")
    # M2（卡 00993176）：**从未经过 doing 就结算** ⇒ CLI 也要看得见（服务端已回显 never_doing）。
    # 为什么放这里：这是四个写命令**唯一**输出口 ⇒ 一处接上，done/drop 都覆盖，不会漏。
    # 软限制：不阻断（响应已经 200），但**绝不允许静默** —— 那正是这条纪律 86% 失守的原因。
    if resp.get("never_doing"):
        print("⚠️  这张卡**从未经过 doing**（账本里没有 to_status='doing' 的行）—— "
              "「开工即挂进行中」没做到。")
        print("   下次：`tridea task add --start …`（建卡即 doing + 归属），或先 `task claim` 再干活。")
        print("   （软限制：本次结算有效，只做可见性；历史不回填 —— 倒填 doing 行等于编造审计）")


#: note 文本命中这些词 ⇒ 额外给「若已完成 → task done」的指路。
#: **只用于措辞，不用于判定**：是否真完成仍由人看卡面决定 —— 不因为一个词改状态/拒绝写入。
_NOTE_COMPLETION_HINTS = ("完成", "交付", "已修", "修好", "结案", "已解决", "已上线", "已部署")


def _print_note_next_step(resp: dict, note_text: str) -> None:
    """task note 成功后的一行「下一步」提醒（人类模式；--json 分支不调用）。

    背景（2026-10-27 待分拣治理）：note **不改变状态**。用 note 汇报进度/完成却忘了
    claim/done，卡就会一直停在 inbox —— 现测 39 张 inbox 里 17 张 latest 是 note/update。
    本函数只**打印一行指路**：不自动改状态、不拒绝写入、不改变退出码。
    """
    status = resp.get("status") or ""
    if status in TASK_STATUS_TERMINAL:
        return
    tid = resp.get("id", "")[:8]
    if status in ("inbox", "planned"):
        next_step = f"tridea task claim {tid} --by …"
        if any(word in (note_text or "") for word in _NOTE_COMPLETION_HINTS):
            next_step += f"；若已完成 → tridea task done {tid} --note …"
    else:  # doing：已领取，下一步只能是结算（或继续干）
        next_step = f"tridea task done {tid} --note … --checked-by … --check-method …"
    print(f"# note 不改状态（当前 {status}）—— 下一步：{next_step}")


def _print_add_inbox_hint(resp: dict) -> None:
    """task add 建在 inbox 后的一行提醒（人类模式；--start / --json 不调用）。"""
    tid = resp.get("id", "")[:8]
    print(f"# 本卡为 inbox（未开工）；马上做请 tridea task claim {tid} --by … "
          f"或建卡时用 --start。")


def _print_similar_open_hints(resp: dict) -> None:
    """建卡同源提示（MAW task-2；agent 与 human 都打 —— 消费入口的一部分）。

    服务端 `similar_open` 非空（同项目 open 卡标题相似 top3，阈值 0.6）⇒ 逐条一行。
    提示**不拦截**（带它仍 201），CLI 也不判重 —— 判据真源在
    `app/api/tasks.py::_similar_open_cards`，这里只搬运响应里的既成数据。
    仅 --json 不打（提示行混进 stdout 会破坏「整段可解析 JSON」契约，见 _emit_task）。
    """
    for s in resp.get("similar_open") or []:
        print(
            f"# 疑似同源：{s['id'][:8]} {s['title']}（相似度 {s['ratio']:.2f}）"
            f"—— 考虑并入该卡或并入挂账清单卡（steps 承载），勿重复立卡"
        )


def _print_ledger_hints(resp: dict) -> None:
    """建卡挂账清单并入提示（MAW task-8 卡 7522796d；agent 与 human 都打）。

    服务端 `ledger_hints` 非空（同项目「挂账清单：」前缀 open 卡 ≤3）⇒ 逐条一行。
    提示**不拦截**（带它仍 201），CLI 也不判重 —— 判据真源在
    `app/api/tasks.py::_ledger_hints_cards`，这里只搬运响应里的既成数据。
    仅 --json 不打（提示行混进 stdout 会破坏「整段可解析 JSON」契约，同 _print_similar_open_hints）。
    """
    for h in resp.get("ledger_hints") or []:
        hid = h["id"][:8]
        print(
            f"# 该项目已有挂账清单卡 {hid}「{h['title']}」"
            f"——同主题后续缺口请 task steps add {hid} 并入，勿新建散卡"
        )


# ---------------------------------------------------------------------------
# task handoff（L6 交接：接手包 = 卡 + 步骤 + 最近 activity + 引用清单）
# ---------------------------------------------------------------------------

# evidence 分组的前缀顺序（与后端 group_evidence 同源；other 单列在末尾）。
# W5b：**由唯一真源派生**，不再各写一份字面量（原来这处漏改 = 分组整条不显示）。
EVIDENCE_PREFIX_ORDER = tuple(EVIDENCE_PREFIXES) + (EVIDENCE_OTHER_GROUP,)

#: 本 CLI **认识**的前缀（= 顺序表去掉 other 兜底组）。派生而非另写一份字面量。
_EVIDENCE_KNOWN_PREFIXES = frozenset(EVIDENCE_PREFIXES)
#: evidence 里不是分组的元键（raw = 服务端给的**原样全量**，不是组）。
_EVIDENCE_META_KEYS = frozenset({"raw"})
#: 「服务端分组里根本找不到」的条目的兜底组名（只在本 CLI 兜底时出现，不是服务端契约）。
_UNGROUPED_GROUP = "(未分组)"
_UNKNOWN_PREFIX_SUFFIX = "  ← 未识别前缀，原样展示"
_UNGROUPED_SUFFIX = "  ← 服务端分组里没有，按 raw 兜底展示"


def _evidence_group_keys(ev: dict) -> tuple[str, ...]:
    """人读渲染要遍历的分组键 = **已知顺序 ∪ 服务端实际返回的组键**。

    背景（卡 0ad57557 / 审计 F-10）：旧实现只按本地的 EVIDENCE_PREFIX_ORDER 去
    服务端分组里取值 —— 服务端先加了第 6 个前缀而 CLI 未同步时，该组**整条不显示**，
    表头却仍按 raw 计数（"evidence: 2 条" 却只打印 1 条），且 exit=0 零信号。
    这里把服务端的组键并进来：未知键排在已知键之后，按 other 同款降级**原样展示**。
    只认**列表值**的键（raw 是元键，不是分组）。
    """
    known = list(EVIDENCE_PREFIX_ORDER)
    seen = set(known) | set(_EVIDENCE_META_KEYS)
    extra = [k for k, v in ev.items() if k not in seen and isinstance(v, list)]
    return tuple(known) + tuple(extra)


def _unclaimed_refs(raw: list, grouped: dict, group_keys) -> list:
    """raw 里**没被任何分组认领**的条目（保持顺序；重复条目按多重集核销）。

    服务端 raw 是权威全量：分组少给了条目的话，这里把它们捞出来照打，
    使表头计数与实际打印条数**恒等**（口径：宁可按 raw 兜底，也不静默丢条）。
    """
    pool: list = []
    for p in group_keys:
        pool.extend(grouped[p])
    leftover: list = []
    for ref in raw:
        try:
            pool.remove(ref)
        except ValueError:
            leftover.append(ref)
    return leftover

_STEP_MARK = {"done": "[x]", "in_progress": "[>]", "failed": "[!]", "pending": "[ ]"}


def _repo_root() -> Path:
    """仓根推导（与 cmd_skill 同源：backend/app/cli.py → parents[2]）。"""
    return Path(__file__).resolve().parents[2]


def _doc_exists(ref) -> bool | None:
    """doc: 引用 → 仓内相对路径是否存在。

    None = 无法判定（空路径以外的绝对/盘符路径、含 .. 的越界路径）——
    不越出仓根做存在性探测，也不把「判不了」伪装成 false。
    """
    raw = ref.split(":", 1)[1] if isinstance(ref, str) and ":" in ref else ref
    if not isinstance(raw, str):
        return None
    rel = raw.strip().replace("\\", "/")
    if not rel:
        return False
    if rel.startswith("/") or (len(rel) > 1 and rel[1] == ":"):
        return None
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return None
    return _repo_root().joinpath(*parts).is_file()


def _handoff_docs(payload: dict) -> dict:
    """CLI 侧长文存在性：{doc:<ref>: true|false|null}。

    端点里 docs 字段恒为 null（后端容器看不到仓内文件，D2/D4）——存在性只有
    宿主机上的 CLI 能判，故由这里补齐，不假装端点已核实。
    """
    refs = (payload.get("evidence") or {}).get("doc") or []
    return {str(r): _doc_exists(r) for r in refs}


def _print_handoff_human(payload: dict, docs: dict) -> None:
    card = payload.get("card") or {}
    steps = payload.get("steps") or {}
    step_items = steps.get("items") or []
    summary = steps.get("summary") or {}

    print(f"id: {card.get('id')}")
    print(f"title: {card.get('title')}")
    print(f"status: {card.get('status')}  priority: P{card.get('priority')}  "
          f"source: {card.get('source', '')}")
    for key, label in (("owner_hint", "owner"), ("due_at", "due"), ("detail", "detail")):
        if card.get(key):
            print(f"{label}: {card[key]}")
    if card.get("status") in ("done", "dropped"):
        print(f"completed_note: {card.get('completed_note') or ''}  "
              f"(done_by={card.get('done_by')})")

    print(f"steps: done={summary.get('done', 0)}/{summary.get('total', len(step_items))}"
          f"  pending={summary.get('pending', 0)}"
          f"  in_progress={summary.get('in_progress', 0)}"
          f"  failed={summary.get('failed', 0)}")
    for s in step_items:
        print(f"  {_STEP_MARK.get(s.get('status'), '[ ]')} #{s.get('seq')} "
              f"{s.get('status')} {s.get('title')}")

    act = payload.get("activity") or {}
    act_items = act.get("items") or []
    print(f"activity: {len(act_items)}/{act.get('total', 0)} 条（最新在前）")
    for r in act_items:
        flow = ""
        # 只在状态真变化时画箭头：note/日志类写入端恒 from == to（取的是卡当前状态），
        # 画成 planned→planned 是语义噪音，读起来像状态迁移（挂账 a）。
        if (r.get("from_status") or r.get("to_status")) and r.get("from_status") != r.get("to_status"):
            flow = f" {r.get('from_status') or '∅'}→{r.get('to_status') or '∅'}"
        print(f"  {(r.get('created_at') or '')[:19]} [{r.get('actor')}] "
              f"{r.get('action')}{flow}")
        if r.get("note"):
            print(f"      {r['note']}")

    ev = payload.get("evidence") or {}
    # 遍历键 = 已知顺序 ∪ **服务端实际返回的组键**（F-10：只认本地顺序 ⇒ 服务端新增分组
    # 会被整条丢弃，且表头计数照旧 —— 声明 2 条却只显示 1 条、exit=0 零信号）。
    group_keys = _evidence_group_keys(ev)
    grouped = {p: list(ev.get(p) or []) for p in group_keys}
    raw = ev.get("raw")
    if isinstance(raw, list):
        # raw 是权威全量：没被任何分组认领的条目捞出来单列（宁可按 raw 兜底，不丢条）
        leftover = _unclaimed_refs(raw, grouped, group_keys)
        if leftover:
            grouped[_UNGROUPED_GROUP] = leftover
            group_keys = group_keys + (_UNGROUPED_GROUP,)
    shown = sum(len(grouped[p]) for p in group_keys)
    # 计数自洽：服务端 raw 是权威口径；raw 缺失（或与分组自相矛盾）时退回「实际要打印的条数」，
    # 使表头计数与下文实际打印的条数**恒等**（两者不等正是静默丢条的症状）。
    total_refs = max(len(raw) if isinstance(raw, list) else 0, shown)
    if not total_refs:
        print("evidence: 无（本卡未挂引用）")
        return
    print(f"evidence: {total_refs} 条")
    for prefix in group_keys:
        refs = grouped[prefix]
        if not refs:
            continue
        if prefix == _UNGROUPED_GROUP:
            suffix = _UNGROUPED_SUFFIX
        elif prefix in _EVIDENCE_KNOWN_PREFIXES:
            suffix = ""
        else:
            # other 与本 CLI 尚未同步的新前缀：同款降级（原样展示，不丢不猜）
            suffix = _UNKNOWN_PREFIX_SUFFIX
        print(f"  {prefix} ({len(refs)}){suffix}")
        for ref in refs:
            line = f"      {ref}"
            if prefix == "doc":
                line += f"  exists={docs.get(str(ref))}"
            print(line)
    if grouped.get("doc"):
        print("  (doc 存在性由 CLI 在仓根判定；HTTP 端点该字段恒为 null)")


def cmd_task_handoff(args, client: Client) -> None:
    """接手包：只读，一条命令拿全上下文（D1-D4 的对外入口）。"""
    args.task_id = _resolve_task_id(client, args.task_id)  # 前缀 → 完整 uuid（同 cmd_task）
    resp = _raise_for_status(
        client.request(
            "GET",
            f"/api/tasks/{args.task_id}/handoff",
            # ★ **#7（挂账卡 892e2361）：不传该键 ⇒ 由服务端决定默认值**（单一来源）。
            #    修前 CLI 自己也写死 `default=20`，与服务端 `HANDOFF_ACTIVITY_DEFAULT=20`
            #    **值恰好一致但各自硬编码** ⇒ 改一边不会同步（静默分叉）。
            #    ⚠️ **不能传 `None`** —— 服务端签名是 `int = Query(default=..., ge=1)`，
            #      传 None 会 422（"不是 int"）。必须**整个键不出现**。
            params=({} if args.activity_size is None else {"activity_size": args.activity_size}),
        )
    )
    if args.json:
        payload = dict(resp)
        payload["docs"] = _handoff_docs(payload)  # 端点给 null，CLI 补齐存在性
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_handoff_human(resp, _handoff_docs(resp))


# ---------------------------------------------------------------------------
# task steps 命令组（T-51：AI-first 结构化进度）
# ---------------------------------------------------------------------------

def cmd_task_review(args, client: Client) -> None:
    """`task review`：同一子命令上的**两条路径**（卡 ca1e750a ② 工单生成器 + WS-E `--record`）。

    ## 路径 1：brief（不带 `--record`）—— 只读、零写入

    只发 `GET /api/tasks/{id}/handoff`（已有端点），把卡面 / 步骤 / 近期 activity / 证据 /
    复跑入口整理成**可直接粘给复核者**的工单，含：
      · 三态契约（PASS / CHANGES_REQUIRED / INCONCLUSIVE）；
      · **协议 v3 的归属要求**（每条反例必须获得归属）；
      · 该卡的证据与复跑入口。
    `--out` 把工单写到本地文件；`--json` 原样透传 handoff payload。不发任何写请求。

    ## 路径 2：record（带 `--record`）—— 落库

    先做与路径 1 相同的 handoff 读取，再 `POST /api/tasks/{id}/review`：写 checked_by /
    check_method（+ check_evidence）并落 activity；复核者独立性由服务端判
    （命中实现者/开卡人/归属人/结算者 ⇒ 422 ⇒ 本命令非零退出）。
      · 不带 `--json`：先打印 brief，再打印一行回执；
      · 带 `--json`：stdout **只**输出该 POST 返回的 TaskResponse（单个可解析 JSON，
        与其他写命令的 `--json` 同口径），不再先打印 handoff。
    卡 ad3bf3f7：修前 `--json` 分支在 POST 之前就 return ⇒ `--record --json` exit 0 却零写入。

    ## 为什么做成同一子命令的开关

    复核者跑完工单，自然在同一位置交结论；拆成两个命令要记两个名字。
    本命令**降低复核的成本，不降低复核门槛**（独立性判据全在服务端）。

    ## 背景（2026-10-05，卡 ca1e750a）

    P-01 想解的是「单 agent 场景下独立复核要求让工作卡死」；第 2 轮复核实测推翻了它的诊断
    （生产有 31 actor / 69 张真换人复核）。当时留下的真结论是「派复核只能靠调用方自己
    spawn + 手打上下文」⇒ 先做了路径 1；「当时没复核、事后真复核了」的落库口子由 WS-E
    （`POST /review` + 本命令 `--record`）补上。
    ⚠️ 2026-10-08（卡 4811e12f）：`task_steps` 0 行只是还没人用，它有完整读写路径，是活功能；
    `merges` 才是已删的死表 —— 别再把两者并列当「建了表却没人用」的教训
    （曾误导独立分析把 `task_steps` 判成"下车"）。
    """
    args.task_id = _resolve_task_id(client, args.task_id)
    resp = _raise_for_status(
        client.request(
            "GET",
            f"/api/tasks/{args.task_id}/handoff",
            # ★ **#7（挂账卡 892e2361）：不传该键 ⇒ 由服务端决定默认值**（单一来源）。
            #    修前 CLI 自己也写死 `default=20`，与服务端 `HANDOFF_ACTIVITY_DEFAULT=20`
            #    **值恰好一致但各自硬编码** ⇒ 改一边不会同步（静默分叉）。
            #    ⚠️ **不能传 `None`** —— 服务端签名是 `int = Query(default=..., ge=1)`，
            #      传 None 会 422（"不是 int"）。必须**整个键不出现**。
            params=({} if args.activity_size is None else {"activity_size": args.activity_size}),
        )
    )
    card = resp.get("card") or {}
    ev = resp.get("evidence") or {}
    acts = (resp.get("activity") or {}).get("items") or []
    if args.json:
        if not getattr(args, "record", False):
            # 路径 1 的 --json：handoff 原样透传（只读）。
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        # 卡 ad3bf3f7：`--record --json` 修前在这里就 return（exit 0、零写入）。
        # 现在走落库；stdout 只留 POST 回执 JSON —— 先印 handoff 会让 stdout 变成两段 JSON、不可解析。
        _record_task_review(args, client)
        return
    L: list[str] = []
    L.append(f"# 复核工单：{card.get('title', '')}")
    L.append("")
    L.append(f"· 卡 id：`{card.get('id', '')}`（`{args.task_id[:8]}`）")
    L.append(f"· 状态：{card.get('status')} ｜ 归属：{card.get('owner_hint') or '（无）'}")
    L.append(f"· 实现者（账本锚点）：见 `task log`；结算者：{card.get('done_by') or '（未结算）'}")
    if card.get("detail"):
        L.append("")
        L.append("## 目标（卡面 detail）")
        L.append("")
        L.append(str(card["detail"]))
    # 证据：复核者要能**自己复跑**
    #
    # ⚠️ **卡 ca1e750a 复核 CR-1（2026-10-05）**：修前这里写的是
    #     `evs = (ev.get("items") if isinstance(ev, dict) else None) or ev or []`
    # 而 handoff 返回的 `evidence` 是**分组 dict**：
    #     `{"note": [], "doc": ["doc:..."], "commit": ["commit:..."], "file": [], "other": [], "raw": [...]}`
    # ⇒ `ev.get("items")` 是 None ⇒ 回落到 `or ev` ⇒ **迭代 dict 得到的是 6 个键名**。
    # 后果（复核者实测）：工单的「证据（复核者应逐条复跑）」段输出的是
    #     `note` / `doc` / `commit` / `file` / `other` / `raw`
    # —— **复核者照这段无法复跑任何一条**，与段标题**直接矛盾**。
    #
    # 这正是"判据在真数据上假绿"的又一例：测试桩喂的是 `{"items": [...]}`（**与真实形态不符**）。
    # 修法：**展开分组 dict 的所有列表**，并把每组标注出来（分组本身是有用的信息）。
    # ⚠️ 去重：`raw` 组是**其余各组的并集**（实测：`raw` 里逐条重复 doc/commit 的值）
    # ⇒ 直接展开会把每条证据打印两遍。按**值**去重，保留首次出现的组名。
    evs: list[tuple[str, str]] = []
    _seen: set[str] = set()
    if isinstance(ev, dict):
        # 先遍历"有语义的"组，最后遍历 raw（raw 是兜底并集，重复项会被去重掉）
        _groups = [g for g in ev if g != "raw"] + (["raw"] if "raw" in ev else [])
        for group in _groups:
            vals = ev.get(group)
            if isinstance(vals, list):
                for v in vals:
                    sv = str(v)
                    if sv in _seen:
                        continue
                    _seen.add(sv)
                    evs.append((str(group), sv))
    elif isinstance(ev, list):
        evs = [("", str(v)) for v in ev]
    if evs:
        L.append("")
        L.append("## 证据（复核者应逐条复跑）")
        L.append("")
        for group, v in evs:
            L.append(f"· `{v}`" + (f"  （{group}）" if group else ""))
    if acts:
        L.append("")
        L.append("## 近期 activity（谁做了什么）")
        L.append("")
        for a in acts[-8:]:
            L.append(f"· [{a.get('created_at', '')[:19]}] {a.get('actor')} {a.get('action')}"
                     + (f" → {a.get('to_status')}" if a.get("to_status") else ""))
    L.append("")
    L.append("## 你要交什么（协议 v3：复核的产出是**方案**，不是判决）")
    L.append("")
    L.append("三态：`PASS` / `CHANGES_REQUIRED`（必须指明具体不符之处）/ `INCONCLUSIVE`（说明缺什么证据）。")
    L.append("")
    L.append("**每条反例必须获得归属**，且只有三种合法形态：")
    L.append("① **修掉**（附修复后的复跑证据）② **显式接受**（写明接受之后的代价）")
    L.append("③ **明确标为不可判定**（写明为什么物理上判不了）。")
    L.append("**「大家觉得不重要」不是合法归属。** 通过率只作诊断信息，不参与裁决。")
    L.append("")
    L.append("## 纪律")
    L.append("")
    L.append("· **禁止任何改动工作树的 git 命令**（checkout/stash/restore/reset）；变异只在隔离副本/内存做；")
    L.append("· 结论附**可复跑命令 + 原样输出**；拿不出证据的结论不算数；")
    L.append("· **不许拿提示文字/warning 当判据** —— 回读库/响应里的真实值。")
    L.append("")
    L.append(f"复跑入口：`tridea task handoff {args.task_id[:8]}` ｜ `tridea task log {args.task_id[:8]}`")
    text = "\n".join(L)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"review brief written to {args.out}")
    else:
        print(text)
    # WS-E：`--record` 才落库。⚠️ 硬约束（任务书 ④）：**不加 `--record` 时，本函数走到这里
    # 就结束**，输出与改动前逐字节相同（brief 打印 / --out 写文件；--json 已在上面原样透传
    # handoff 并 return）。为什么是同一子命令的开关而不是新子命令：见本函数 docstring。
    if not getattr(args, "record", False):
        return
    _record_task_review(args, client)


def _record_task_review(args, client: Client) -> None:
    """`task review --record` 的落库段：本地预检 → `POST /api/tasks/{id}/review` → 回执。

    带不带 `--json` 都从这里落库（卡 ad3bf3f7：修前 `--json` 分支在调用前就 return）。
    回执走 `_emit_task`：`--json` ⇒ 原样透传 TaskResponse；否则一行人读回执。
    非 2xx 经 `_raise_for_status` 变成非零退出（不吞）。
    """
    # 复核结论落库：复用 done 的同一套本地预检（用法错不消耗往返 —— 与 `task done` 同纪律）。
    # 三项必填（服务端也会拒，这里先给更友好的 code=2 与文案）。
    if not (args.record_note or "").strip():
        raise CliError("--record requires --record-note（复核意见必填，非空）", code=2)
    if not (args.checked_by or "").strip():
        raise CliError(
            "--record requires --checked-by（复核人必填：human | agent:<name>；"
            "不得是实现者/开卡人/归属人/结算者）",
            code=2,
        )
    if not (args.check_method or "").strip():
        raise CliError(
            f"--record requires --check-method（复核方法必填：{'|'.join(CHECK_METHODS)}）",
            code=2,
        )
    checked_by = args.checked_by.strip()
    if not is_valid_actor(checked_by):
        raise CliError("--checked-by must be 'human' or 'agent:<name>'", code=2)
    check_method = args.check_method.strip()
    if check_method not in CHECK_METHODS:
        raise CliError(
            f"--check-method must be one of {'|'.join(CHECK_METHODS)}, got {check_method!r}",
            code=2,
        )
    body: dict[str, Any] = {
        "note": args.record_note,
        "checked_by": checked_by,
        "check_method": check_method,
    }
    _put_identity(body, args.by)          # F8：不给 --by ⇒ 不发 by 键
    if args.check_evidence:
        body["check_evidence"] = [_parse_check_evidence(raw) for raw in args.check_evidence]
    resp = _raise_for_status(
        client.request("POST", f"/api/tasks/{args.task_id}/review", json_body=body)
    )
    _emit_task(resp, prefix="review", json_mode=args.json)

def cmd_task_steps(args, client: Client) -> None:
    if args.steps_sub != "set":
        # steps set 用的是 --step-id（不是卡 id），只有 ls/add 需要解析卡 id。
        args.task_id = _resolve_task_id(client, args.task_id)
    if args.steps_sub == "ls":
        resp = _raise_for_status(client.request("GET", f"/api/tasks/{args.task_id}/steps"))
        items = resp.get("items", [])
        summary = resp.get("summary", {})
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            d = summary.get("done", 0)
            t = summary.get("total", len(items))
            print(f"total={t} done={d}/{t}")
            for s in items:
                print(f"[{s['id'][:8]}] {s['status']:>8} #{s['seq']:>2} {s['title']}")
        return

    if args.steps_sub == "add":
        body = _put_identity({"title": args.title}, args.by)
        resp = _raise_for_status(
            client.request("POST", f"/api/tasks/{args.task_id}/steps", json_body=body)
        )
        items = resp.get("items", [])
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            for s in items:
                print(f"step [{s['id'][:8]}] #{s['seq']} {s['status']} {s['title']}")
            created = resp.get("created", 0)
            reused_n = resp.get("reused", 0)
            if created:
                print(f"created={created}", end="")
            if reused_n:
                print(f"{' ' if created else ''}reused={reused_n}", end="")
            if created or reused_n:
                print()
        return

    if args.steps_sub == "set":
        body = _put_identity({"status": args.status}, args.by)
        resp = _raise_for_status(
            client.request("PATCH", f"/api/tasks/steps/{args.step_id}", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"step [{resp['id'][:8]}] #{resp['seq']} -> {resp['status']}")
        return

    raise CliError(f"unknown task steps subcommand {args.steps_sub!r}", code=2)

def _parse_tech_stack(items: list[str]) -> list[dict]:
    """--stack "name:registry" 形式解析；无冒号时整串作 name（registry 由服务端猜）。"""
    stack = []
    for raw in items:
        raw = raw.strip()
        if not raw:
            continue
        if ":" in raw:
            name, reg = raw.rsplit(":", 1)
            stack.append({"name": name.strip(), "registry": reg.strip()})
        else:
            stack.append({"name": raw, "registry": None})
    # 服务端 _normalize_tech_stack 接受 registry 为 None？不接受——去掉 None 键
    return [{k: v for k, v in item.items() if v is not None} for item in stack]


def _read_markdown(path: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise CliError(f"markdown file not found: {path}", code=2)
    content = p.read_text(encoding="utf-8")
    if not content.strip():
        raise CliError(f"markdown file is empty: {path}", code=2)
    return content


def cmd_combo(args, client: Client) -> None:
    """卡 ee2f0427（入口面 D4）：`combo` 此前**没有命令组** —— 能力只在 UI/裸 HTTP 上。

    与 D1/D2 同型：端点一直在（`GET /api/combos`），缺的是 CLI 入口。
    本批只补**只读**面（list / show）—— 写面（reclassify/rescore）已有独立脚本，
    且那两个脚本刚在卡 a00df542 里收口过（`--by` 必填 + 留痕），不在本批范围。
    """
    if args.sub == "ls":
        params: dict[str, Any] = {"page": args.page, "size": args.size}
        if args.min_score:
            params["min_score"] = args.min_score
        if args.combo_type:
            params["combo_type"] = args.combo_type
        if args.category:
            params["category"] = args.category
        resp = _raise_for_status(client.request("GET", "/api/combos", params=params))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        items = resp.get("items", [])
        print(f"total={resp.get('total', 0)} page={args.page} shown={len(items)}")
        for c in items:
            score = c.get("score")
            score_s = f"{score:.3f}" if isinstance(score, (int, float)) else "-"
            print(f"[{c['id'][:8]}] score={score_s:>7} {c.get('combo_type') or '-':<14} "
                  f"{_clip_text(c.get('title') or c.get('content'), 56)}")
        return

    if args.sub == "show":
        resp = _raise_for_status(client.request("GET", f"/api/combos/{args.combo_id}"))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        print(f"[{resp['id'][:8]}] score={resp.get('score')} type={resp.get('combo_type')}")
        print(f"  title: {resp.get('title')}")
        print(f"  content: {_clip_text(resp.get('content'), 200)}")
        return

    raise CliError(f"unknown combo subcommand {args.sub!r}", code=2)


def cmd_job(args, client: Client) -> None:
    """卡 ee2f0427（入口面 D4）：`job` 此前**没有命令组**。

    为什么值得补：`job` 是**异步任务的可观测面**（embedding / upstream_check / spec 生成…）。
    没有它，agent 只能靠猜"那个后台任务到底成没成"—— 与"功能随容器启停"的设计原则配套的
    可观测性缺口。端点一直在（`GET /api/jobs`），本批只补只读面。
    """
    if args.sub == "ls":
        params: dict[str, Any] = {"page": args.page, "size": args.size}
        if args.status:
            params["status"] = args.status
        if args.job_type:
            params["job_type"] = args.job_type
        resp = _raise_for_status(client.request("GET", "/api/jobs", params=params))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        items = resp.get("items", [])
        print(f"total={resp.get('total', 0)} page={args.page} shown={len(items)}")
        for j in items:
            print(f"[{j['id'][:8]}] {j.get('status'):<10} {j.get('job_type'):<20} "
                  f"att={j.get('attempts')} {_clip_text(j.get('error'), 40)}")
        return

    if args.sub == "show":
        resp = _raise_for_status(client.request("GET", f"/api/jobs/{args.job_id}"))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        print(f"[{resp['id'][:8]}] {resp.get('status')} {resp.get('job_type')}")
        print(f"  attempts={resp.get('attempts')} created={resp.get('created_at')}")
        if resp.get("error"):
            print(f"  error: {resp['error']}")
        return

    raise CliError(f"unknown job subcommand {args.sub!r}", code=2)

def cmd_spec(args, client: Client) -> None:
    if args.sub == "reqpack":
        params: dict[str, Any] = {"prompt": args.prompt or ""}
        if args.combo:
            params["combo_id"] = args.combo
        if args.project:
            # 卡 7dd1ccb3 家族：reqpack 的 --project 也是读路径，同样统一解析。
            # ⚠️ 口径更正（批A 复核 G-1/#4）：本命令**只有长旗标 `--project`，没有 `-p`**
            #    （`spec reqpack -p tridea` ⇒ argparse unrecognized arguments / exit 2 / 零请求）。
            #    批A 的提交信息把三处读路径笼统写成「`-p`」是不准确的 —— 另两处
            #    （lineage show / lineage rejected）才同时有 `-p` 与 `--project`。
            params["project_id"] = _resolve_project_ref(client, args.project)
        pack = _raise_for_status(
            client.request("GET", "/api/ai/specs/reqpack", params=params)
        )
        if args.out:
            Path(args.out).write_text(
                json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"reqpack written to {args.out}")
        elif args.json:
            print(json.dumps(pack, ensure_ascii=False, indent=2))
        else:
            print(f"prompt: {pack.get('prompt', '')}")
            acc = pack.get("acceptance", {})
            print("required sections: " + "、".join(acc.get("required_sections", [])))
            print("writeback: " + pack.get("writeback", {}).get("new", ""))
        return

    if args.sub == "create":
        if not args.by or not args.by.startswith("agent:"):
            raise CliError("--by must be agent:<name> for spec create (main path discipline)", code=2)
        md = _read_markdown(args.markdown)
        body: dict[str, Any] = {
            "name": args.name,
            "spec_markdown": md,
            "by": args.by,
            "tech_stack": _parse_tech_stack(args.stack or []),
        }
        if args.feasibility is not None:
            body["feasibility"] = args.feasibility
        if args.from_combo:
            body["from_combo"] = args.from_combo
        if args.prompt:
            body["prompt"] = args.prompt
        if args.project:
            body["project_id"] = _resolve_project_ref(client, args.project)
        resp = _raise_for_status(
            client.request("POST", "/api/ai/specs/ingest", json_body=body)
        )
        _emit_spec_result(resp, "created")
        return

    if args.sub == "write":
        if not args.by or not args.by.startswith("agent:"):
            raise CliError("--by must be agent:<name> for spec write", code=2)
        md = _read_markdown(args.markdown)
        body = {
            "name": args.name,
            "spec_markdown": md,
            "by": args.by,
            "tech_stack": _parse_tech_stack(args.stack or []),
        }
        if args.feasibility is not None:
            body["feasibility"] = args.feasibility
        if args.project:
            body["project_id"] = _resolve_project_ref(client, args.project)
        resp = _raise_for_status(
            client.request("PUT", f"/api/ai/specs/{args.spec_id}/ingest", json_body=body)
        )
        _emit_spec_result(resp, "updated")
        return

    if args.sub == "delete":
        # 卡 ee2f0427（入口面 D1–D13）：**`spec delete` 此前缺失** ——
        # 端点 `DELETE /api/ai/specs/{id}` **早就存在**（且带租约闸门），
        # 但 CLI 侧**零入口** ⇒ 删方案只能走 UI 或裸 HTTP，而 AI 靠 CLI 干活。
        #
        # ⚠️ 这是**高风险写**（删数据，不可逆）：服务端按老板 2026-10-04 裁决
        # 「只拦高风险写」要求**持租约**（非持有人 ⇒ 409）。CLI 只透传，不预先拦 ——
        # 让服务端的 409 原文到达用户（它自带解释与修法）。
        resp = _raise_for_status(
            client.request("DELETE", f"/api/ai/specs/{args.spec_id}",
                          params=({"by": args.by} if getattr(args, "by", None) else None))
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"deleted spec [{args.spec_id[:8]}]")
        return

    raise CliError(f"unknown spec subcommand {args.sub!r}", code=2)


# ---------------------------------------------------------------------------
# lineage 命令组（决策谱系查询，只读）
# ---------------------------------------------------------------------------

def cmd_lineage(args, client: Client) -> None:
    if args.sub == "show":
        params: dict[str, Any] = {"limit": args.limit}
        if args.project:
            # 卡 7dd1ccb3：**读路径也必须解析** —— 修前这里是裸透传，传 slug/前缀时服务端按
            # uuid 精确匹配 ⇒ 一条都不命中却**报 0 且 exit 0**（静默归零）。
            # 与写路径（task add / insight add）统一走 _resolve_project_ref；
            # 解析不到 ⇒ 非 0 退出并说明原因（绝不把"没解析到"说成"没有"）。
            params["project_id"] = _resolve_project_ref(client, args.project)
        if args.ref:
            params["source_ref"] = args.ref
        resp = _raise_for_status(client.request("GET", "/api/lineage", params=params))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"total={resp.get('total', 0)}")
            for n in resp.get("items", []):
                ref = f" ref={n['source_ref']}" if n.get("source_ref") else ""
                # T-49b M3：status 进人读输出 —— agent 契约要按 status=rejected 找历史否决，
                # 看不见就等于没有（与 `lineage show --json` 同源）。
                st = f" status={n['status']}" if n.get("status") else ""
                print(f"{n['created_at'][:19]} [{n['actor']}] {n['node_type']}{st}{ref}")
                print(f"    {n['note']}")
        return

    if args.sub == "rejected":
        # 决策谱系：只看被否决/搁置的分支（docs/plans:890 的纪律：agent 提方案前先跑这个，
        # 命中历史否决项时必须先说明「为什么这次不一样」才能写入）。
        #
        # ⚠️ 为什么是**客户端过滤**而不是 `params["status"]`：
        #   `GET /api/lineage` 今天只支持 project_id / source_ref / limit（**无 status、无 offset**），
        #   加 status 是后端改动，不在本命令范围。
        #
        # ⚠️ 由此带来一个**必须说清**的限制（实测，不是推测）：
        #   服务端把 limit 夹到 PAGE_SIZE_MAX=200，且**没有 offset** ⇒
        #   它永远只返回「按 created_at 倒序的前 200 个」。全库现有 208 个节点，
        #   所以**不带 -p 的全库扫描必然漏掉最早的 8 个**，且**翻页也救不了**
        #   （再请求一次拿到的还是同一批 200）。
        #   ⇒ 本实现**不假装能翻页**（那会是个假守卫）：
        #     一次拉取，然后**显式报告扫了多少 / 共多少 / 是否取全**。
        #   ⇒ **要拿全，请用 `-p <项目>`**：project_id 是**服务端**过滤，
        #     大多数项目的节点数远小于 200，此时扫描是完整的。
        limit = min(args.limit, 200)  # 服务端夹取上限；显式夹一次让 --limit 语义不骗人
        params: dict[str, Any] = {"limit": limit}
        if args.project:
            # 卡 7dd1ccb3（本卡现场）：-p tridea / -p d6e990ec 曾**静默返回 rejected=0
            # 扫描 0/0 且 exit 0** —— 而该项目（tridea）真值是 3 个否决。
            # ⚠️ **事实更正**（批A 复核 2026-10-01，报告 docs/taskboard/batchA-review.md）：
            #    `d6e990ec` **就是 `tridea` 的项目 id 前缀**（同一条记录，不是两个项目），
            #    所以两种写法输出逐字相同（均 rejected=3）。此前注释写成"两个项目、真值 3 / 8"
            #    **不成立** —— 那个 8 属于另一个项目 `dc93dc06`（workbuddy2api-panel），
            #    与 tridea 无关（实测 `lineage rejected -p dc93dc06` ⇒ rejected=8）。
            #    代码行为一直正确，错的只是注释。这是最坏的一类：
            # 命令不报错、退出码 0、输出"0 个"，执行者会确信"该项目没有历史否决"，
            # 于是跳过"为什么这次不一样"的说明直接提方案 —— 正是这条纪律要防的事。
            # 现在与写路径同源解析（slug / name / id 前缀 / 完整 uuid），解析不到 ⇒ exit 2。
            params["project_id"] = _resolve_project_ref(client, args.project)
        if args.ref:
            params["source_ref"] = args.ref
        resp = _raise_for_status(client.request("GET", "/api/lineage", params=params))

        nodes = resp.get("items", [])
        total = resp.get("total", 0)
        rejected = [n for n in nodes if n.get("status") == "rejected"]
        scanned = len(nodes)
        complete = scanned >= (total or 0)

        if args.json:
            print(json.dumps({
                "total": total,
                "scanned": scanned,
                "scan_complete": complete,
                "rejected_count": len(rejected),
                "project_id": params.get("project_id"),
                "items": rejected,
            }, ensure_ascii=False, indent=2))
        else:
            # 卡 7dd1ccb3 第 2 条：把**扫的是哪个项目**印出来 ——
            # 「0 个否决」与「扫了 0 个节点」是两件事，而修前它们长得一模一样。
            # project_id 为 None 时明确写「全库」，不省略。
            scope = params.get("project_id")
            scope_txt = f"项目 {scope[:8]}" if scope else "全库"
            head = f"rejected={len(rejected)}  扫描 {scanned}/{total}  [{scope_txt}]"
            if not complete:
                # 绝不把「没拉到」说成「没有」—— 这是本仓一贯口径
                head += "（未取全 —— 结果是下界；用 `-p <项目>` 可完整扫描该项目）"
            print(head)
            for n in rejected:
                ref = f" ref={n['source_ref']}" if n.get("source_ref") else ""
                print(f"{n['created_at'][:19]} [{n['actor']}] {n['node_type']}{ref}")
                print(f"    {n['note']}")
        return

    if args.sub == "patch":
        # 卡 ee2f0427（入口面 D2）：谱系四个**写端点**此前 CLI 纯只读（`lineage = {show, rejected}`）⇒
        # revive/fork/merge/patch 只有 UI 与裸 HTTP。这与 note add 同型：**端点已在，缺入口**。
        body: dict[str, Any] = {}
        if args.status:
            body["status"] = args.status
        if args.branch_label is not None:
            body["branch_label"] = args.branch_label
        if args.title is not None:
            body["title"] = args.title
        if not body:
            raise CliError("lineage patch 至少给一个字段（--status / --branch-label / --title）", code=2)
        # ⚠️ 走 **body**（不是 query）：端点 E1 起 body 优先，且 body 里未知字段 422。
        resp = _raise_for_status(
            client.request("PATCH", f"/api/lineage/{args.node_id}", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"patched [{resp['id'][:8]}] status={resp.get('status')} "
                  f"branch_label={resp.get('branch_label')!r} title={resp.get('title')!r}")
        return

    if args.sub in ("revive", "merge", "fork"):
        # 三个动作端点**契约同型**：都要 note + actor，都可选 title / branch_label（fork 才有）。
        # 合成一个分支处理，避免三份几乎相同的代码各自漂移（这是本仓反复踩的"同一语义两处定义"）。
        body = {"note": args.note, "actor": args.by}
        if getattr(args, "title", None):
            body["title"] = args.title
        if getattr(args, "branch_label", None):
            body["branch_label"] = args.branch_label
        resp = _raise_for_status(
            client.request("POST", f"/api/lineage/{args.node_id}/{args.sub}", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"{args.sub}: [{resp['id'][:8]}] {resp.get('node_type')} "
                  f"status={resp.get('status')} parent={str(resp.get('parent_id'))[:8]}")
            print(f"    {resp.get('note')}")
        return

    raise CliError(f"unknown lineage subcommand {args.sub!r}", code=2)


# ---------------------------------------------------------------------------
# insight 命令组（P3 自优化建议卡）
# ---------------------------------------------------------------------------

def _parse_evidence(raw: str) -> list[str]:
    """--evidence 接受 JSON 数组或逗号分隔字符串，解析为引用 id 列表。"""
    raw = (raw or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        import json as _json
        try:
            data = _json.loads(raw)
            return [str(x) for x in data]
        except (ValueError, TypeError):
            raise CliError(f"invalid --evidence JSON: {raw!r}", code=2)
    return [x.strip() for x in raw.split(",") if x.strip()]


def _parse_related(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _resolve_project_ref(client: Client, ref: str) -> str:
    """把 --project 的值解析为真实项目 uuid。

    接受 uuid / name / slug 三种写法。此前直接透传名称字符串，
    落库看似成功，但 adopt 时引用完整性校验失败（400 target project not found），
    属于「写入成功、下游爆炸」的陷阱（2026-09-10 外置 agent 实测确认）。
    """
    ref_stripped = (ref or "").strip()
    if not ref_stripped:
        return ref
    # 已是 uuid 形态则原样返回（避免多打一次查询）
    if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", ref_stripped, re.I):
        return ref_stripped
    # P1 立项闭环（卡 p1-onboard）：**8–32 位纯 16 进制按 id 前缀解析**。
    # 为什么加：`project ls` / `project which` 打印的就是 `[id[:8]]` ——
    # 人照着屏幕复制的就是前缀，而 `-p` 此前只认 name/slug/完整 uuid ⇒ **复制粘贴必失败**，
    # 于是"可执行"在最后一步断掉。判据与任务侧 `_resolve_task_ref` 同口径：歧义列候选、绝不猜。
    if re.fullmatch(r"[0-9a-f]{4,32}", ref_stripped, re.I):
        allp = _raise_for_status(client.request("GET", "/api/projects", params={"size": 200}))
        pref = [
            p for p in allp.get("items", [])
            if str(p.get("id", "")).lower().startswith(ref_stripped.lower())
        ]
        if len(pref) == 1:
            return pref[0]["id"]
        if len(pref) > 1:
            listed = "\n".join(f"  - [{p['id'][:8]}] {p.get('slug','')}  {p.get('name','')}" for p in pref)
            raise CliError(
                f"项目 id 前缀 '{ref_stripped}' 匹配到 {len(pref)} 个 —— 绝不替你猜：\n{listed}"
                f"\n请多打几位，或直接用完整 uuid。",
                code=2,
            )
        # 0 个 ⇒ 继续走下面的 name/slug 精确匹配（存在"名字恰好是十六进制"的项目）
    resp = _raise_for_status(client.request("GET", "/api/projects", params={"q": ref_stripped, "size": 50}))
    items = resp.get("items", [])
    exact = [p for p in items if p.get("name") == ref_stripped or p.get("slug") == ref_stripped]
    if not exact:
        raise CliError(
            f"--project '{ref_stripped}' 不存在（接受 slug / name / id 前缀 / 完整 uuid）。"
            f"可先跑 `tridea project ls` 看清单，或用 `tridea project which <路径>`。", code=2,
        )
    return exact[0]["id"]


#: 卡 id 前缀解析的**页数上限**（每页 200，即最多覆盖 10000 张卡）。
#  存在的理由不是"今天够用"，而是给翻页循环一个**确定的终点** ——
#  否则一个 total 永远大于实际条数的服务端 bug 会把 CLI 挂成死循环。
#  达到上限仍未拉全 ⇒ 报错说清（绝不猜）。
_TASK_PREFIX_MAX_PAGES = 50

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
# 只对「纯 16 进制短 id」做前缀解析（板面显示的就是它）；其它形态原样透传，不猜。
_HEX_PREFIX_RE = re.compile(r"[0-9a-f]{4,32}", re.I)


def _resolve_task_id(client: Client, ref: str) -> str:
    """Resolve a complete UUID or an unambiguous 4–32 digit hexadecimal prefix. Full UUIDs and other reference shapes pass through; missing, ambiguous or truncated prefix searches fail loudly. Pagination is bounded and never guesses a target."""
    ref_stripped = (ref or "").strip()
    if not ref_stripped:
        return ref
    if _UUID_RE.fullmatch(ref_stripped):
        return ref_stripped
    if not _HEX_PREFIX_RE.fullmatch(ref_stripped):
        return ref_stripped
    size = 200  # = constants.PAGE_SIZE_MAX（CLI 不依赖后端包常量，保持薄客户端）
    # 卡 edac0cc8（2026-10-01，本批挂 note 时当场踩到）：修前这里**只拉一页**
    #   `GET /api/tasks?size=200`，而板面已 254 张 ⇒ 任何不在最新 200 张里的卡，
    #   用板面/UI 显示的 8 位前缀去操作一律报「无匹配；列表被截断」——
    #   而人从屏幕上抄下来的**就是**那个前缀（复制粘贴必失败）。
    # 修法：**翻页拉全**（服务端的翻页参数是 `page`，1 起；`size` 上限 200）。
    #   · 停止条件三条，任一命中即停：① 累计 >= total；② 本页空；③ 达到页数上限。
    #   · 达到页数上限仍未拉全 ⇒ **仍然 fail-loud**（绝不"猜一个"）——
    #     这条兜底是给"未来板面超过上限"留的，不是给今天用的。
    items: list[dict] = []
    total = 0
    page = 1
    truncated = False
    while True:
        resp = _raise_for_status(
            client.request("GET", "/api/tasks", params={"size": size, "page": page})
        )
        batch = [x for x in (resp.get("items") or []) if isinstance(x, dict)]
        if page == 1:
            total = resp.get("total", len(batch))
        items.extend(batch)
        if not batch:
            break
        if isinstance(total, int) and len(items) >= total:
            break
        page += 1
        if page > _TASK_PREFIX_MAX_PAGES:
            truncated = True
            break
    prefix = ref_stripped.lower()
    matches = [x["id"] for x in items if str(x.get("id", "")).lower().startswith(prefix)]
    if len(matches) == 1:
        return matches[0]
    # 「没拉到」与「没有」必须可分（本仓一贯口径）：两种情形都算**未拉全** ——
    #   ① 达到页数上限（truncated）；② 服务端说 total=N 但翻到空页只给了 M<N 条。
    #   修前只认 ①（单页时代的 total > 取回条数）。② 是新实现下真会出现的一种服务端不一致，
    #   不认它就会把「只看到 1/500」说成「不存在」。
    fetched_all = isinstance(total, int) and len(items) >= total
    if not matches:
        if truncated:
            extra = (
                f"；**列表未拉全**（共 {total} 张，只取回 {len(items)} 张，"
                f"已达页数上限 {_TASK_PREFIX_MAX_PAGES}）"
            )
        elif not fetched_all:
            extra = f"；**列表未拉全**（服务端报共 {total} 张，实际只取回 {len(items)} 张）"
        else:
            extra = ""
        raise CliError(
            f"卡 id 前缀 '{ref_stripped}' 无匹配{extra} —— 请确认 id 或改用完整 uuid",
            code=2,
        )
    raise CliError(
        f"卡 id 前缀 '{ref_stripped}' 命中 {len(matches)} 张卡："
        + ", ".join(m[:8] for m in matches)
        + " —— 请加长前缀或改用完整 uuid（勿猜）",
        code=2,
    )


def _revision_items(resp: Any) -> list[dict]:
    """`GET /api/insights/{id}/revisions` 的条目列表。

    契约（T-53 §2）写「返回倒序列表」，未明确外层是裸数组还是 `{items:[...]}`
    （本仓其余列表端点都是 `{items,total}`）。这里两种形状都接 —— 形状差异不是用法错，
    不该把已有数据直接丢掉；`--json` 恒透传原始响应，agent 侧不受影响。
    顺序**不做本地重排**：倒序是端点的契约，CLI 重排只会把服务端的排序 bug 掩盖掉。
    """
    if isinstance(resp, list):
        return [x for x in resp if isinstance(x, dict)]
    if isinstance(resp, dict):
        items = resp.get("items")
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)]
    return []


    raise CliError(f"unknown lineage subcommand {args.sub!r}", code=2)

def cmd_insight(args, client: Client) -> None:
    if args.sub == "ls":
        params: dict[str, Any] = {}
        if getattr(args, "new", False):
            params["state"] = "new"
        if args.state:
            params["state"] = args.state
        resp = _raise_for_status(client.request("GET", "/api/insights", params=params))
        items = resp.get("items", [])
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"total={resp.get('total', len(items))}")
            for i in items:
                print(f"[{i['id'][:8]}] {i['state']:>8} {i['kind']:<8} {i['title']}  by={i.get('writer')}")
        return

    if args.sub == "add":
        evidence = _parse_evidence(args.evidence)
        related = _parse_related(args.related)
        if not all([args.title, args.writer, args.model]):
            raise CliError("insight add requires --title --writer --model", code=2)
        try:
            confidence = float(args.confidence)
        except (TypeError, ValueError):
            raise CliError("--confidence must be a number 0-1", code=2)
        if not evidence:
            raise CliError("insight add requires --evidence (at least one reference id)", code=2)
        body: dict[str, Any] = {
            "title": args.title,
            "writer": args.writer,
            "model": args.model,
            "confidence": confidence,
            "evidence": evidence,
        }
        if args.kind:
            body["kind"] = args.kind
        if args.project:
            body["target_project_id"] = _resolve_project_ref(client, args.project)
        if related:
            body["related_project_ids"] = [_resolve_project_ref(client, r) for r in related]
        if args.rationale:
            body["rationale"] = args.rationale
        if args.risk:
            body["risk"] = args.risk
        if args.risk_level:
            body["risk_level"] = args.risk_level
        resp = _raise_for_status(client.request("POST", "/api/insights", json_body=body))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"insight [{resp['id'][:8]}] ({resp['state']}) {resp['title']}  by={resp.get('writer')}")
        return

    if args.sub == "adopt":
        # T-49：可带理由（--note，可空白）与调用方身份（--by，白名单 human|agent:<name>）
        body: dict[str, Any] = {}
        if getattr(args, "note", None):
            body["note"] = args.note
        if getattr(args, "by", None):
            if not is_valid_actor(args.by):
                raise CliError("--by must be 'human' or 'agent:<name>'", code=2)
            body["by"] = args.by
        resp = _raise_for_status(
            client.request("POST", f"/api/insights/{args.insight_id}/adopt", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"adopted [{resp['id'][:8]}] state={resp['state']} {resp['title']}")
            print("（采纳只记决策，**不建卡**；要建卡：tridea insight to-task <id>）")
        return

    if args.sub == "to-task":
        # 老板 2026-10-06：把**已采纳**的建议显式转为任务卡（计划阶段的起点）。
        # 未采纳 ⇒ 后端 409（不能跳过「判断」直接「计划」）。
        body: dict[str, Any] = {}
        if getattr(args, "by", None):
            if not is_valid_actor(args.by):
                raise CliError("--by must be 'human' or 'agent:<name>'", code=2)
            body["by"] = args.by
        resp = _raise_for_status(
            client.request("POST", f"/api/insights/{args.insight_id}/to_task", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"to_task -> [{resp['id'][:8]}] {resp['status']} {resp['title']}")
        return

    if args.sub == "dismiss":
        body: dict[str, Any] = {}
        if args.state:
            body["state"] = args.state
        if getattr(args, "note", None):
            body["note"] = args.note
        if getattr(args, "by", None):
            if not is_valid_actor(args.by):
                raise CliError("--by must be 'human' or 'agent:<name>'", code=2)
            body["by"] = args.by
        resp = _raise_for_status(
            client.request("POST", f"/api/insights/{args.insight_id}/dismiss", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"dismissed insight [{resp['id'][:8]}] -> {resp['state']}")
        return

    if args.sub == "revise":
        # T-53：建议原地迭代（版本递增 + 修订理由 + 谱系 revise 节点）。
        # note/by 本地先行校验：用法错不消耗一次往返（与 note judge 同纪律）。
        note = (args.note or "").strip()
        if not note:
            raise CliError("insight revise 需要 --note（修订理由，非空）", code=2)
        by = (args.by or "").strip()
        if not by:
            raise CliError("insight revise 需要 --by（human | agent:<name>）", code=2)
        if not is_valid_actor(by):
            raise CliError("--by 必须是 'human' 或 'agent:<name>'", code=2)
        # resurface = 把已 snoozed 的建议重置回待决策队列：agent 不得自行复活别人的建议
        # （与 note judge --force-reassign 同类纪律；服务端同样 422，这里提前拒绝不往返）
        if args.resurface and by != "human":
            raise CliError("--resurface 仅限 --by human（agent 不得重置建议状态）", code=2)
        body: dict[str, Any] = {"note": note, "by": by}
        for flag in ("title", "rationale", "risk", "model"):
            value = getattr(args, flag)
            if value is not None:
                body[flag] = value
        if args.confidence is not None:
            body["confidence"] = _parse_confidence(args.confidence)
        if args.evidence is not None:
            body["evidence"] = _parse_evidence(args.evidence)
        if args.resurface:
            body["resurface"] = True
        resp = _raise_for_status(
            client.request("POST", f"/api/insights/{args.insight_id}/revise", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            # 响应形状 = `{changed, insight}`（后端 InsightReviseResult；2026-09-21 真机冒烟确认）。
            # 契约只写了「响应含 changed」，故对「裸 InsightResponse + changed」也兼容 ——
            # 拿错那层会把成功当崩溃（真机冒烟实测：KeyError 'id'，写已落库却报失败）。
            card = resp.get("insight") or resp
            # changed=false = 同内容重复提交：不增版本、不写谱系 —— 必须让人/agent 看得见
            mark = "changed" if resp.get("changed") else "unchanged"
            print(f"revised insight [{card['id'][:8]}] rev {card['revision']} ({mark}) {card['title']}")
        return

    if args.sub == "revisions":
        resp = _raise_for_status(
            client.request("GET", f"/api/insights/{args.insight_id}/revisions")
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        items = _revision_items(resp)
        print(f"total={len(items)}")
        for r in items:
            when = (r.get("created_at") or "")[:19]
            print(f"rev {r.get('revision')} {when} [{r.get('writer') or '-'}] "
                  f"{_clip_text(r.get('title'), 60)}")
            if r.get("note"):
                print(f"    修订理由：{r['note']}")
            for key, label in (("rationale", "理由"), ("risk", "风险")):
                if r.get(key):
                    print(f"    {label}：{_clip_text(r[key], 60)}")
        return

    raise CliError(f"unknown insight subcommand {args.sub!r}", code=2)


# ---------------------------------------------------------------------------
# note 命令组（T-52 纸条归属：列表 + 批量判定落库）
# ---------------------------------------------------------------------------

def _clip_text(text: str | None, limit: int = 40) -> str:
    """单行化 + 截断：纸条 content 是多行自由文本，不压平会打散「一行一条」的输出。"""
    return " ".join((text or "").split())[:limit]


def _note_project_names(client: Client, items: list[dict]) -> dict[str, str]:
    """project_id → 项目名（人读输出用）。

    纸条行里只有 project_id 没有名字。未归属列表是常态（判定前全是 null）——
    只在确有已归属纸条时才多打一次 /api/projects，不给每次 ls 加固定往返。
    """
    ids = {i["project_id"] for i in items if i.get("project_id")}
    if not ids:
        return {}
    resp = _raise_for_status(
        client.request("GET", "/api/projects", params={"size": 200})
    )
    return {p["id"]: p.get("name") for p in resp.get("items", [])}


def _parse_confidence(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise CliError(f"--confidence 必须是 0-1 之间的数字，got {raw!r}", code=2)
    if not 0.0 <= value <= 1.0:
        raise CliError(f"--confidence 必须在 0-1 之间，got {raw!r}", code=2)
    return value


def _load_note_judge_items(path: str) -> list[dict]:
    """--file：接受 {"items":[...]} 或裸数组。

    缺 note_id / 类型不对的条目 fail-loud —— 批量判定不该静默吞掉错条目
    （后端只按 note_id 处理，错条目会变成一堆 not_found 反而掩盖调用方笔误）。
    """
    p = Path(path)
    if not p.is_file():
        raise CliError(f"批量文件不存在：{path}", code=2)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise CliError(f"--file JSON 解析失败（{path}）：{exc}", code=2)
    raw_items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(raw_items, list) or not raw_items:
        raise CliError(f"--file 需要非空的 items 数组：{path}", code=2)
    items: list[dict] = []
    for raw in raw_items:
        if not isinstance(raw, dict) or not raw.get("note_id"):
            raise CliError(f"--file 条目必须是含 note_id 的对象，got {raw!r}", code=2)
        items.append({k: v for k, v in raw.items() if v is not None})
    return items


# ── P1 立项闭环（卡 p1-onboard）：路径归一化 + 最长前缀匹配 ──────────────────────
# 为什么是**纯函数**：project which 的判据（归一化 / 前缀 / 歧义）必须能被直测，
# 不能藏在命令体里靠整条 CLI 跑一遍才知道对不对。
#
# ⚠️ 归一化的**实现不在这里**（P2-F3 裁决）：单一来源 = `app/services/repo_paths.py`，
#    服务端 `POST /api/projects` 的查重 import 的是**同一个函数** —— 两套口径必然出现
#    "CLI 说重复、API 说没事"（P2-F1/F3 的实测现场）。下面两个 `_xxx` 只是**转出别名**。

#: 容器视角的宿主挂载前缀（本仓 compose.yml 的 TRIDEA_HOST_MOUNTS=X:\Workspace=/host-ai）。
#: ⚠️ 这是**输入守卫**：用户/agent 传了 `/host-ai/...` 这种容器路径时要响亮拒绝并指路。
#:    它不参与路径映射本身（映射走 config.to_host_path），因此原生模式下保留是对的 ——
#:    原生模式下传 /host-ai 进来同样是错的，也该拒。
#: project which **只接宿主侧路径** —— 传容器路径要**响亮拒绝并指路**，不许猜。
_CONTAINER_HOST_PREFIX = "/host-ai"

#: Git Bash（MSYS2）**改写**后的形态：`/host-ai/x` 会被拼成
#: `C:/Program Files/Git/host-ai/x`（MSYS 把绝对路径当"相对 Git 安装根"处理）。
#: 为什么必须认它：实测这道守卫在 gitbash 里**根本没触发**（参数已经不是 /host-ai 了），
#: 结果是"用户以为在测守卫、其实在走正常匹配"。不认这个形态 ⇒ 守卫在 gitbash 下形同虚设。
_MSYS_REWRITTEN_PREFIXES = (
    "c:/program files/git/",
    "c:/program files (x86)/git/",
)


def _msys_rewrite_hint(norm_path: str) -> str | None:
    """路径像是被 MSYS 改写的 ⇒ 返回提示（含原路径还原与正确写法），否则 None。"""
    for prefix in _MSYS_REWRITTEN_PREFIXES:
        if norm_path.startswith(prefix):
            tail = norm_path[len(prefix):]
            return (
                f"这像是被 Git Bash（MSYS）**改写**过的路径（MSYS 会把 /host-ai/… 拼成 "
                f"C:/Program Files/Git/host-ai/…）。原始输入应当是 /{tail}。"
                f"修法：① 若那本是**宿主**路径，直接用 Windows 形态（如 X:/Workspace/x）；"
                f"② 若确实要传 / 开头的路径，跑命令前加 MSYS_NO_PATHCONV=1（"
                f"MSYS_NO_PATHCONV=1 tridea project which /host-ai/AI/x）。"
            )
    return None


# 转出别名（**判据在 app/services/repo_paths.py**，这里不重复实现 —— P2-F3 裁决）
_normalize_repo_path = normalize_repo_path
_repo_path_for_storage = repo_path_for_storage
_same_repo_path = same_repo_path


def _which_candidates(path: str, projects: list[dict]) -> tuple[list[dict], list[dict]]:
    """纯函数：`(最长前缀命中, 归一化后等长的并列)`。

    规则（**只在路径边界上算前缀**）：
      · 命中 = 规范化后**相等**，或 `目标.startswith(仓库 + "/")` ⇒ **子目录也命中**；
      · `X:/Workspace/tridea2` **不**命中 `X:/Workspace/tridea`（防止同名兄弟目录误判 —— 拿字符串
        前缀去比而不看边界，正是这类判据最常见的错法）；
      · 多条命中时**取最长**（嵌套登记时也有确定答案）；**归一化后等长的并列 ⇒ 歧义**（返回第二项），
        由调用方列候选 + 非零退出 —— **绝不猜**；
      · `repo_path` 为空/NULL 的项目**不参与匹配**（无从匹配），由调用方在"无命中"时提示数量。
    """
    target = _normalize_repo_path(path)
    hits: list[tuple[int, dict]] = []
    for p in projects:
        repo = _normalize_repo_path(p.get("repo_path") or "")
        if not repo:
            continue
        if target == repo or target.startswith(repo + "/"):
            hits.append((len(repo), p))
    if not hits:
        return [], []
    best = max(n for n, _ in hits)
    top = [p for n, p in hits if n == best]
    if len(top) > 1:
        return top, top          # 歧义：并列最长 ⇒ 候选给调用方，绝不替用户选
    return top, []


def _repos_without_path(projects: list[dict]) -> list[dict]:
    """没有 `repo_path` 的项目（无法参与路径匹配）—— 无命中时要把它**说清楚**，别让用户以为路径写错了。"""
    return [p for p in projects if not (p.get("repo_path") or "").strip()]


def cmd_project(args, client: Client) -> None:
    """卡 cli-delete：project 组（修前 CLI 完全没有 project 命令）。

    归档走既有 PATCH /api/projects/{id} 的 status 字段 —— **不新增删除语义**，
    与 tasks 的 dropped / insights 的 dismissed 同口径：保留审计、不删行。
    """
    if args.sub == "ls":
        # F2（P2 裁决）：**默认只列 active** —— 归档项目（如 MSYS 误建的那个）不再排在默认列表第一行。
        #   · 默认（不带 --status）⇒ status=active；
        #   · --status all ⇒ 不过滤（显式查全部）；
        #   · --status <值> ⇒ 原样透传（既有语义不变）。
        # 默认过滤时**另取一次总数**，把"被隐藏了几个"如实印出来 —— 既不列出来，也不假装不存在
        # （静默省略正是本仓反复踩的形态）。
        explicit = args.status
        params: dict[str, Any] = {"size": args.size}
        hidden = None
        if explicit is None or explicit == "":
            params["status"] = "active"
        elif explicit == "all":
            pass
        else:
            params["status"] = explicit
        resp = _raise_for_status(client.request("GET", "/api/projects", params=params))
        items = resp.get("items", [])
        if params.get("status") == "active":
            all_resp = _raise_for_status(client.request("GET", "/api/projects", params={"size": 1}))
            hidden = int(all_resp.get("total", 0)) - int(resp.get("total", 0))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        print(f"total={resp.get('total', len(items))}")
        # P1 立项闭环（第 1 步）：**增列 repo_path** —— 纪律要求"开工前先立项"，
        # 而判断"这个目录属于哪个项目"靠的正是 repo_path；此前 CLI 不显示它
        # （`grep repo_path cli.py` = 0），于是人只能去页面翻。
        for p in items:
            repo = (p.get("repo_path") or "").strip() or "-"
            print(f"[{p['id'][:8]}] {p.get('status',''):<10} {p.get('slug','') or '-':<20} {repo}  {p.get('name','')}")
        if hidden:
            print(f"# 另有 {hidden} 个非 active 项目（已归档等）未列出 —— --status all 查看（归档不动数据，只改状态）")
        return

    if args.sub == "which":
        # 第 2 步：**这个目录归哪个项目**（纯读）。为"建卡挂到哪个项目"提供可判依据。
        raw_path = args.path
        norm = _normalize_repo_path(raw_path)
        if not norm:
            raise CliError("project which 需要一个路径参数（如 X:/Workspace/tridea）", code=2)
        if norm == _CONTAINER_HOST_PREFIX or norm.startswith(_CONTAINER_HOST_PREFIX + "/"):
            raise CliError(
                f"project which 只接**宿主侧**路径，收到容器视角路径 {raw_path!r}。"
                f"容器里 /host-ai 映射的是宿主 X:/Workspace ⇒ 请改用宿主路径（如 X:/Workspace/tridea）。"
                f"（本守卫只在 MSYS_NO_PATHCONV=1 下可测 —— 否则 gitbash 会先把参数改写掉）",
                code=2,
            )
        _hint = _msys_rewrite_hint(norm)
        if _hint:
            raise CliError(f"project which 收到疑似被 MSYS 改写的路径 {raw_path!r}：{_hint}", code=2)
        # ⚠️ **不用 query 过滤**：本仓有"未知 query 参数被静默忽略"的坑（F4，卡 d50be7be）——
        #    `?repo_path=…` 实测返回全部 19 条。所以**取回后用纯函数在客户端匹配**。
        resp = _raise_for_status(client.request("GET", "/api/projects", params={"size": 200}))
        items = resp.get("items", [])
        matches, ambiguous = _which_candidates(raw_path, items)
        if ambiguous:
            listed = "\n".join(
                f"  - [{p['id'][:8]}] {p.get('slug','')} {p.get('repo_path','')}  {p.get('name','')}"
                for p in matches
            )
            raise CliError(
                f"路径 {raw_path!r} 命中 {len(matches)} 个项目且**无法分出最长**（归一化后等长）"
                f"—— 绝不替你猜：\n{listed}\n改用 `--project <uuid|slug>` 显式指定。",
                code=2,
            )
        if not matches:
            rest = _repos_without_path(items)
            extra = ""
            if rest:
                shown = ", ".join(f"{p.get('slug','')}（{p.get('name','')}）" for p in rest[:5])
                extra = (
                    f"\n注意：另有 {len(rest)} 个项目**没有填 repo_path**，无法参与匹配：{shown}"
                    + ("…" if len(rest) > 5 else "")
                    + f"\n（要给它们补路径：PATCH /api/projects/{{id}} 的 repo_path）"
                )
            raise CliError(
                f"路径 {raw_path!r} 没有匹配到任何已登记项目（归一化后 {_normalize_repo_path(raw_path)!r}）。"
                f"若不打算接进已有项目，下一步是：tridea project create --path {raw_path!r} --name <名字>{extra}",
                code=1,
            )
        hit = matches[0]
        if args.json:
            print(json.dumps(hit, ensure_ascii=False, indent=2))
            return
        # F2 顺带：归档项目**仍能命中**（路径事实不因归档消失），但必须**看得出来** ——
        # 否则会有人往一个已归档项目上接着挂卡（那才是"归档"变成语义漂移的样子）。
        archived = (hit.get("status") or "") not in ("", "active")
        mark = f"  ⚠️（{hit.get('status')} —— 归档项目，确认这是你要挂卡的对象）" if archived else ""
        print(f"[{hit['id'][:8]}] {hit.get('slug','')}  {hit.get('repo_path','')}  {hit.get('name','')}{mark}")
        print(f"# 下一步：tridea task add -p {hit.get('slug','')} --title '<本次工作>' --detail '目标/现状/验收标准'")
        return

    if args.sub == "create":
        # 第 3 步：登记新项目。**调用前先 which，命中即拒绝** —— 幂等**不能**建立在 create 上：
        # `POST /api/projects` 撞名**不 409**，而是静默加后缀（api/projects.py::_unique_slug）⇒
        # 同一条命令跑两遍会造出两个项目（幽灵项目，且污染"零卡项目"统计）。
        raw_path = args.path
        norm = _normalize_repo_path(raw_path)
        if not norm:
            raise CliError("project create 需要 --path（如 --path X:/Workspace/foo）", code=2)
        if norm == _CONTAINER_HOST_PREFIX or norm.startswith(_CONTAINER_HOST_PREFIX + "/"):
            raise CliError(
                f"--path 只接**宿主侧**路径，收到容器视角路径 {raw_path!r}（容器里 /host-ai = 宿主 X:/Workspace）。"
                f"（本守卫只在 MSYS_NO_PATHCONV=1 下可测）",
                code=2,
            )
        _hint = _msys_rewrite_hint(norm)
        if _hint:
            # ⚠️ 实测教训（Lead 2026-10-01）：他就是这样**误建出一个垃圾项目**的 ——
            #    改写后的路径没被认出，一路走到 POST /api/projects。
            raise CliError(f"project create 收到疑似被 MSYS 改写的 --path {raw_path!r}：{_hint}", code=2)
        resp = _raise_for_status(client.request("GET", "/api/projects", params={"size": 200}))
        items = resp.get("items", [])
        # F1（P2 裁决，来自 P1 复核）：**只拒「归一化后相等」**。
        #   修前用的是 which 的"前缀命中"⇒ 连**子目录**也拒（实测 create --path …/alpha/sub ⇒ exit 1），
        #   而裸 POST 却 201 ⇒ **CLI 比 API 严**，嵌套项目在 CLI 上根本建不出来。
        #   判据：嵌套是**合法**的（which 用最长前缀本来就能把父/子分开），重复才是要拦的。
        equal = [p for p in items if _same_repo_path(raw_path, p.get("repo_path"))]
        if len(equal) > 1:
            listed = "\n".join(f"  - [{p['id'][:8]}] {p.get('slug','')} {p.get('repo_path','')}" for p in equal)
            raise CliError(
                f"路径 {raw_path!r} 被 {len(equal)} 个项目**登记为同一个路径**（归一化后相等），"
                f"无法判定该拒绝谁：\n{listed}\n（这属存量脏数据，先人工收敛再建）",
                code=2,
            )
        if equal:
            hit = equal[0]
            raise CliError(
                f"该路径已登记：[{hit['id'][:8]}] {hit.get('slug','')}（{hit.get('name','')}）"
                f"—— **不重复建项目**（撞名不会 409，只会静默加后缀，那是幽灵项目的来源）。"
                f"\n要挂卡：tridea task add -p {hit.get('slug','')} …"
                f"\n（子目录是合法的嵌套项目，本检查**只拦归一化后完全相等**的路径）",
                code=1,
            )
        name = (args.name or "").strip() or _repo_path_for_storage(raw_path).rstrip("/").split("/")[-1]
        body: dict[str, Any] = {"name": name, "repo_path": _repo_path_for_storage(raw_path)}
        if args.slug:
            body["slug"] = args.slug
        if args.status:
            body["status"] = args.status
        hdrs = {"X-Actor": args.by} if args.by else {}   # 项目端点的身份通道是头，不是 body（见 archive）
        created = _raise_for_status(client.request("POST", "/api/projects", json_body=body, headers=hdrs))
        if args.json:
            print(json.dumps(created, ensure_ascii=False, indent=2))
            return
        # ⚠️ 首行形态与 `project which` 的命中行**逐字同形**（`[id[:8]] slug  repo_path  name`）——
        # 为的是"立项闭环"能写成一条 shell 单行：`awk 'NR==1{print $2}'` 对两条命令都取到 slug
        # （本机 **没有 jq**，实测；有 jq 时用 --json 也行）。改输出形态前先想这条单行还在不在。
        print(f"[{created.get('id','')[:8]}] {created.get('slug','')}  {created.get('repo_path','')}  {created.get('name','')}")
        print(f"# 下一步：tridea task add -p {created.get('slug','')} --title '<本次工作>' --detail '目标/现状/验收标准'")
        return

    if args.sub == "archive":
        pid = _resolve_project_ref(client, args.project)
        # ⚠️ **actor 走 X-Actor 头，不走 body**（2026-09-27 被本卡验收测试当场抓到）：
        #   `ProjectUpdate` 是 `extra="forbid"` ⇒ 传 `{"by": ...}` 会 **422**。
        #   项目端点的审计口径与任务端点**不同**（任务走 body 的 `by`，项目走 `X-Actor` 头），
        #   见 `app/api/projects.py::_audit_actor`。这正是"照抄邻居写法"会踩的坑。
        # F8：身份头也走"没给就不发"——若传 None，httpx 会把它变成字符串 "None"，
        # 那是比不省更糟的静默脏值。不给 ⇒ 服务端用写鉴权依赖的 actor（今天恒 human）。
        hdrs = {"X-Actor": args.by} if args.by else {}
        resp = _raise_for_status(
            client.request("PATCH", f"/api/projects/{pid}", json_body={"status": "archived"},
                           headers=hdrs)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"archived [{pid[:8]}] {resp.get('name','')} status={resp.get('status')}")
            if args.reason:
                print(f"  理由：{args.reason}（若要留档请用 task note 记一条）")
        return

    raise CliError(f"unknown project subcommand: {args.sub}", code=2)


_UUID_FULL = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)


def _resolve_note_id_or_die(client: Client, raw: str) -> str:
    """把 note 子命令的 id 入参解析成**完整 note id**。

    2026-10-22：此前 `note status` 只认 36 位 UUID —— `note status cc554856 fixed` 直接 404，
    而同一天的 `task update/done` 早就能收 8 位前缀。这里对齐。

    三条出口都写明原因，不留裸 404：
      · 命中 0 ⇒ exit 2，回显前缀 + 说明搜索口径（id 前缀、含已软删）
      · 命中 >1 ⇒ exit 2 + 候选清单（**禁止替调用方挑一条**）
      · 命中 1 ⇒ 用完整 id
    """
    s = (raw or "").strip()
    if _UUID_FULL.match(s):
        return s
    resp = _raise_for_status(
        client.request(
            "GET", "/api/notes",
            # active_only=false：软删的纸条也要能按前缀解析（否则 delete 后想恢复会"找不到"）
            params={"id_prefix": s, "size": 50, "active_only": "false"},
        )
    )
    items = resp.get("items") or []
    if not items:
        raise CliError(
            f"没找到匹配的 note：前缀 {s!r}"
            f"（按 id 前缀搜索、含已软删；单次最多看 {50} 条 —— 若库很大可给更长前缀）",
            code=2,
        )
    if len(items) > 1:
        lines = [f"前缀 {s!r} 命中 {len(items)} 条，无法确定是哪一条 —— 请给更长前缀或完整 id："]
        for it in items[:10]:
            lines.append(f"  [{str(it.get('id', ''))[:8]}] {(it.get('content') or '')[:40]}")
        if len(items) > 10:
            lines.append(f"  … 另有 {len(items) - 10} 条未列出")
        raise CliError("\n".join(lines), code=2)
    return items[0]["id"]


def cmd_note(args, client: Client) -> None:
    if args.sub == "add":
        # 卡 ee2f0427（入口面 D1）：**纸条是进料口，却在 CLI 上够不着** ——
        # `note = {ls, delete, judge}`，`note add` ⇒ exit 2；于是 agent 只能走 UI/挂件/裸 HTTP。
        # 端点 `POST /api/notes` 一直存在（UI 与挂件都在用）⇒ 这是**纯入口缺口**，补 CLI 即可。
        #
        # ⚠️ 身份：纸条端点的身份通道是 **body 的 `author`**（不是 `by`）——
        # 与 `tasks` 的 `source` 同族（"创建类写操作"的身份在创建字段上）。
        # 缺省给 `human`？**不**：那正是 P0 批（卡 bed2eb02 / 8fe3b83b）消灭过的"冒充 human"。
        # 所以这里**缺省不发 author**（交给服务端按它自己的口径落），显式给了才发。
        body: dict[str, Any] = {"content": args.content}
        if args.author:
            body["author"] = args.author
        if args.tags:
            body["tags"] = [x.strip() for x in args.tags.split(",") if x.strip()]
        # WS-T1（候选 G 修订 · 老板 2026-10-21「issues 由 tridea 自己管」）：
        # 一次 `note add` 就挂上 issue —— 项目 + 类型 + 状态**同一个请求**发完，
        # 不需要第二次系统调用（低摩擦是这条需求的成败点）。
        # ⚠️ 本地先校验再发请求：`kind`/`status` 在白名单外、或 `--kind issue` 不带 `-p`
        #    都在本地 code=2（不发请求、不在服务端留半条脏 note）。
        #    与 `_parse_check_evidence` / `--checked-by` 同纪律：用法错不消耗往返。
        if args.project:
            body["project_id"] = _resolve_project_ref(client, args.project)
        kind = getattr(args, "kind", None) or "note"
        if kind not in NOTE_KINDS:
            raise CliError(f"--kind 必须是 {'|'.join(NOTE_KINDS)}，got {kind!r}", code=2)
        body["kind"] = kind
        if getattr(args, "status", None):
            status = args.status
            if status not in NOTE_STATUSES:
                raise CliError(f"--status 必须是 {'|'.join(NOTE_STATUSES)}，got {status!r}", code=2)
            body["status"] = status
        if kind == "issue" and "project_id" not in body:
            # 服务端也会 422；这里先给一句「怎么改」而不是让人去读 422 报错文本。
            raise CliError("--kind issue 必须同时给 -p <project>：issue 要能按项目累计回看", code=2)
        if "status" in body and kind != "issue":
            raise CliError("--status 只对 --kind issue 有意义（普通纸条没有生命周期）", code=2)
        resp = _raise_for_status(client.request("POST", "/api/notes", json_body=body))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"added note [{resp['id'][:8]}] author={resp.get('author')} "
                  f"kind={resp.get('kind')} status={resp.get('status')} "
                  f"tags={resp.get('tags') or []}")
            print(f"    {_clip_text(resp.get('content'))}")
        return

    if args.sub == "ls":
        params: dict[str, Any] = {"active_only": "true", "size": args.size}
        if args.unjudged:
            params["unjudged"] = "true"
        if args.project:
            params["project"] = _resolve_project_ref(client, args.project)
        # WS-T1：kind / status 等值筛（与 project 同给 = AND，服务端口径）。
        # 本地先过白名单 ⇒ 拼错值 code=2 不发请求，与 API 的 422 同判据。
        if getattr(args, "kind", None):
            if args.kind not in NOTE_KINDS:
                raise CliError(f"--kind 必须是 {'|'.join(NOTE_KINDS)}，got {args.kind!r}", code=2)
            params["kind"] = args.kind
        if getattr(args, "status", None):
            if args.status not in NOTE_STATUSES:
                raise CliError(f"--status 必须是 {'|'.join(NOTE_STATUSES)}，got {args.status!r}", code=2)
            params["status"] = args.status
        resp = _raise_for_status(client.request("GET", "/api/notes", params=params))
        items = resp.get("items", [])
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        names = _note_project_names(client, items)
        print(f"total={resp.get('total', len(items))}")
        for n in items:
            pr = f"P{n['priority']}" if n.get("priority") is not None else "P-"
            pid = n.get("project_id")
            where = names.get(pid) or (pid[:8] if pid else "未归属")
            # issue 行把生命周期显出来（这是候选 G 反例的修复点：状态从正文搬进列）
            life = ""
            if n.get("kind") == "issue":
                life = f" [{n.get('status') or 'open'}]"
            print(f"[{n['id'][:8]}] {pr} {where}{life} {_clip_text(n.get('content'))}")
        return

    if args.sub == "status":
        # 2026-10-21：issue 生命周期改状态。服务端在端点层做跨字段校验
        # （status 只在 kind=issue 下有效；kind=issue 必须归属项目）⇒ CLI 只透传，
        # 让 422 原文带着修法到达调用方，不在这里造第二份判据。
        body: dict[str, Any] = {"status": args.status}
        if getattr(args, "kind", None):
            body["kind"] = args.kind
        if getattr(args, "by", None):
            body["by"] = args.by
        # 2026-10-22：支持 8 位前缀（与 task 侧一致）；解析失败/歧义都在客户端拦下，不发 PATCH
        note_id = _resolve_note_id_or_die(client, args.note_id)
        resp = _raise_for_status(
            client.request("PATCH", f"/api/notes/{note_id}", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"note {note_id[:8]} → status={resp.get('status')} kind={resp.get('kind')}")
        return

    if args.sub == "delete":
        # 端点返回 204（无 body）⇒ 不能走 _raise_for_status 的 json 解析路径之外的东西
        # ⚠️ 前缀是 **/api/notes（复数）** —— 2026-09-27 生产验收当场撞 405：
        #   我按「文件名叫 note.py」想当然写成单数，而 MockTransport 测试不校验路径 ⇒ 放过了。
        #   已给测试补真实路径断言（`test_note_delete_path_is_the_real_one`）。
        r = client.request("DELETE", f"/api/notes/{args.note_id}")
        _raise_for_status(r)
        if args.json:
            print(json.dumps({"deleted": args.note_id, "soft": True}, ensure_ascii=False))
        else:
            print(f"deleted [{args.note_id[:8]}] (soft: is_active=false，combo 已级联作废)")
        return

    if args.sub == "restore":
        # 卡 cf0dbd86（入口面 F-09）：**软删此前不可恢复** —— 实测全库 25 条软删里
        # 23 条从未被消费；它们能读回（`?active_only=false`）但**不能复活**，
        # 而默认读路径让它们等于消失。纸条是"进料口" ⇒ 误删只能重投，而重投丢原 id 与判定痕迹。
        #
        # ⚠️ 与 delete **严格对称**：`restore_note` 也进 `HIGH_RISK_ACTIONS`
        # （把已消失的数据放回可见面，与删数据同量级）⇒ 服务端要求持租约。
        # CLI 只透传，不预先拦 —— 让服务端 409 的原文（自带修法）到达用户。
        params: dict[str, Any] = {}
        if getattr(args, "by", None):
            params["by"] = args.by
        r = client.request(
            "POST", f"/api/notes/{args.note_id}/restore",
            params=(params or None),
        )
        _raise_for_status(r)
        if args.json:
            print(json.dumps(r.json(), ensure_ascii=False, indent=2))
        else:
            print(f"restored [{args.note_id[:8]}] (is_active=true，已回到默认读路径)")
        return

    if args.sub == "judge":
        by = (args.by or "").strip()
        if not by:
            raise CliError("note judge 需要 --by（human | agent:<name>）", code=2)
        if not is_valid_actor(by):
            raise CliError("--by 必须是 'human' 或 'agent:<name>'", code=2)
        # only_unassigned=false 是「改写既有归属」：人工保留权限，agent 不许覆盖（T-52 语义）
        if args.force_reassign and by != "human":
            raise CliError("--force-reassign 仅限 --by human（agent 不得改写既有归属）", code=2)
        if not args.note_id and not args.project:
            raise CliError("note judge 需要 --id <note_id> 或 --project <id|slug>", code=2)

        # 本地校验全部走完再发请求：用法错不消耗一次往返（含别名解析）
        priority = _parse_priority(args.priority) if args.priority is not None else None
        confidence = _parse_confidence(args.confidence)
        if args.file:
            items = _load_note_judge_items(args.file)
        else:
            if not args.note_id:
                raise CliError("note judge 需要 --id <note_id> 或 --file <batch.json>", code=2)
            items = [{"note_id": args.note_id}]

        # --project/--priority/--confidence 对条目只补缺项，不覆盖显式值
        # （--file 里逐条判定过的值优先于命令行统一下发的默认值）
        project_id = _resolve_project_ref(client, args.project) if args.project else None
        for it in items:
            if project_id and not it.get("project_id"):
                it["project_id"] = project_id
            if priority is not None and it.get("priority") is None:
                it["priority"] = priority
            if confidence is not None and it.get("confidence") is None:
                it["confidence"] = confidence

        body = {"items": items, "by": by, "only_unassigned": not args.force_reassign}
        resp = _raise_for_status(
            client.request("POST", "/api/notes/judge", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        updated = resp.get("updated") or []
        skipped = resp.get("skipped") or []
        print(f"updated={len(updated)} skipped={len(skipped)}")
        for s in skipped:
            print(f"[{str(s.get('note_id') or '')[:8]}] {s.get('reason')}")
        return

    raise CliError(f"unknown note subcommand {args.sub!r}", code=2)


# ---------------------------------------------------------------------------
# work 命令组（P3 整理工作队列：领取制）
# ---------------------------------------------------------------------------

def cmd_work(args, client: Client) -> None:
    if args.sub == "list":
        params: dict[str, Any] = {}
        if args.type:
            params["type"] = args.type
        if args.status:
            params["status"] = args.status
        resp = _raise_for_status(client.request("GET", "/api/work", params=params))
        items = resp.get("items", [])
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"total={len(items)}")
            for w in items:
                tok = f" tok={w['tokens_used']}" if w.get("tokens_used") is not None else ""
                print(f"[{w['id'][:8]}] {w['status']:>11} {w['work_type']:<10} "
                      f"{w['target_type']}:{w['target_id']} att={w['attempts']}{tok}")
        return

    if args.sub == "enqueue":
        body = {
            "target_type": args.target_type,
            "target_id": args.target_id,
            "work_type": args.work_type,
        }
        if args.payload:
            import json as _json
            try:
                body["payload"] = _json.loads(args.payload)
            except (ValueError, TypeError):
                raise CliError(f"invalid --payload JSON: {args.payload!r}", code=2)
        resp = _raise_for_status(client.request("POST", "/api/work/enqueue", json_body=body))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"enqueued work [{resp['id'][:8]}] {resp['status']} {resp['work_type']}")
        return

    if args.sub == "claim":
        params: dict[str, Any] = {"status": "pending"}
        if args.type:
            params["type"] = args.type
        listing = _raise_for_status(client.request("GET", "/api/work", params=params))
        items = listing.get("items", [])
        if not items:
            print(f"no pending work" + (f" of type {args.type}" if args.type else ""))
            return
        wid = items[0]["id"]
        resp = _raise_for_status(
            client.request("POST", f"/api/work/{wid}/claim", json_body={"by": args.by})
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"claimed work [{resp['id'][:8]}] {resp['status']} by={args.by}")
        return

    if args.sub == "complete":
        body: dict[str, Any] = {"by": args.by, "result": args.result}
        if args.tokens is not None:
            body["tokens_used"] = args.tokens
        resp = _raise_for_status(
            client.request("POST", f"/api/work/{args.work_id}/complete", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"completed work [{resp['id'][:8]}] {resp['status']}")
        return

    if args.sub == "fail":
        resp = _raise_for_status(
            client.request("POST", f"/api/work/{args.work_id}/fail",
                           json_body={"error": args.error or ""})
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"failed work [{resp['id'][:8]}] -> {resp['status']} (attempts={resp['attempts']})")
        return

    raise CliError(f"unknown work subcommand {args.sub!r}", code=2)


# ---------------------------------------------------------------------------
# agent 命令组（P3 写者全局租约）
# ---------------------------------------------------------------------------

def cmd_agent(args, client: Client) -> None:
    if args.sub == "acquire":
        body = {"name": args.name, "ttl": args.ttl}
        # 卡 9e5905e5：接管未到期租约必须带理由（服务端据此落 activity 留痕）
        if getattr(args, "takeover_reason", None):
            body["takeover_reason"] = args.takeover_reason
        # F-L8：续租时带当前 epoch ⇒ 服务端校验「你还是那个持有者」
        if getattr(args, "epoch", None):
            body["epoch"] = args.epoch
        resp = _raise_for_status(client.request("POST", "/api/agent/acquire", json_body=body))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        elif resp.get("took_over_from"):
            print(f"took over writer lease: {resp['took_over_from']} -> {args.name} "
                  f"epoch={resp.get('epoch')}（理由：{resp.get('takeover_reason', '')}）")
        elif resp.get("renewed"):
            print(f"renewed writer lease: epoch={resp.get('epoch')} holder={args.name} ttl={args.ttl}s")
        else:
            print(f"acquired writer lease: epoch={resp.get('epoch')} holder={args.name}")
        return

    if args.sub == "release":
        resp = _raise_for_status(
            client.request("POST", "/api/agent/release", json_body={"name": args.name})
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"released: {resp.get('released')}")
        return

    if args.sub == "status":
        params = {"raw": "true"} if getattr(args, "raw", False) else None
        resp = _raise_for_status(client.request("GET", "/api/agent/status", params=params))
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        elif resp.get("holder"):
            extra = ""
            if resp.get("is_expired"):
                # F-L5：raw 视图才看得到僵死行 —— 明说「已过期」，别让人以为有人在值
                extra = f"  ⚠️ 已过期 {resp.get('stale_seconds')}s（僵死持有者，可接管或等它自然让位）"
            # ★ 方案 B' 第 2 件：status 不再回显 epoch（否则这里会打出字面 None）。
            print(f"holder={resp['holder']} "
                  f"remaining={resp.get('remaining_seconds')}s{extra}")
        else:
            print("no active writer lease" + ("（raw 视图：确实没有任何持有者）" if params else ""))
        return

    raise CliError(f"unknown agent subcommand {args.sub!r}", code=2)


# ---------------------------------------------------------------------------
# skill 命令组（离线导出公开 CLI 契约 docs/public/cli.md）
# ---------------------------------------------------------------------------

def cmd_skill(args, client: Client) -> None:
    # 公开文档是唯一来源；缺失时明确报错，不保留内嵌回退副本。
    skill_path = Path(__file__).resolve().parents[2] / "docs" / "public" / "cli.md"
    if not skill_path.is_file():
        raise CliError(f"docs/public/cli.md 不存在：{skill_path}", code=2)
    text = skill_path.read_text(encoding="utf-8")
    print(text, end="" if text.endswith("\n") else "\n")


# ---------------------------------------------------------------------------
# policy（T-54：机读操作契约 —— 任何 agent 接入自带操作规程）
# ---------------------------------------------------------------------------

def _inline(value: Any) -> str:
    """一行化标量/短列表（人读输出用）。"""
    if isinstance(value, (list, tuple)):
        return "、".join(_inline(v) for v in value) if value else "（空）"
    if isinstance(value, dict):
        return "；".join(f"{k}={_inline(v)}" for k, v in value.items()) if value else "（空）"
    return str(value)


def _is_block(value: Any) -> bool:
    """值该不该另起一块（嵌套 dict / 含对象的数组 / 长句数组），而不是压成一行。

    policy 的 states 段是 `{tasks: {statuses, transitions{...}, rules[]}}` 这种三层结构；
    压成一行会变成 200 字符的糊 —— 人读段落的意义是能扫，所以按层展开。
    短枚举（statuses / transitions 的目标态）仍走行内「、」拼接：一行一个状态表更好扫，
    而 `rules` 那种整句数组必须逐条换行，否则「有哪几条规矩」根本数不清。
    """
    if isinstance(value, dict):
        return True
    if isinstance(value, (list, tuple)):
        if any(isinstance(x, dict) for x in value):
            return True
        return any(len(str(x)) > 24 for x in value)
    return False


def _emit(value: Any, indent: int) -> None:
    pad = " " * indent
    if isinstance(value, dict):
        if not value:
            print(f"{pad}（空）")
            return
        for k, v in value.items():
            if _is_block(v):
                print(f"{pad}{k}:")
                _emit(v, indent + 4)
            else:
                print(f"{pad}{k}: {_inline(v)}")
        return
    if isinstance(value, (list, tuple)):
        if not value:
            print(f"{pad}（空）")
            return
        for item in value:
            if isinstance(item, dict):
                ident = item.get("id") or item.get("key") or item.get("name") or ""
                label = item.get("label") or item.get("title") or ""
                why = item.get("why") or item.get("detail") or item.get("note") or ""
                known = ("id", "key", "name", "label", "title", "why", "detail", "note")
                head = f"{pad}• " + " ".join(str(x) for x in (ident, label) if x)
                if why:
                    head += f"：{why}"
                print(head)
                for k, v in item.items():
                    if k in known:
                        continue
                    if _is_block(v):
                        print(f"{pad}    {k}:")
                        _emit(v, indent + 8)
                    else:
                        print(f"{pad}    {k}: {_inline(v)}")
            else:
                print(f"{pad}• {_inline(item)}")
        return
    print(f"{pad}{_inline(value)}")


def _print_section(title: str, value: Any) -> None:
    """打印 policy 的一个段落。

    形状宽容是刻意的：契约冻结了**键名**与 authorized_actions / settlement /
    counters / error_codes / entrypoints 的条目形状，actors / states 由后端按语义组装
    （实际是嵌套 dict，见 app/policy.py）。按结构递归渲染、不按猜测的键路径取值 ——
    取错一层会把「有内容」显示成空白，比少打印一段更误导（agent 会当成「没这条规矩」）。
    """
    print(f"【{title}】")
    if value is None:
        print("  （端点未提供该段）")
        return
    _emit(value, 2)


def cmd_policy(args, client: Client) -> None:
    """`tridea policy`：机读操作契约（只读）。

    单一来源 = `GET /api/agent/policy`。CLI **只渲染不兜底**：不内嵌任何本地副本
    （本地硬编码一份 = 后端改了 CLI 不知道，是最坏的一种契约漂移）。端点不可用时
    宁可 fail-loud（_raise_for_status 抛 CliError），也不拿一份可能过期的常量糊弄 agent。
    """
    resp = _raise_for_status(client.request("GET", "/api/agent/policy"))
    if args.json:
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return
    print(f"tridea 操作契约 v{resp.get('version') or '?'}")
    _print_section("合法 actor", resp.get("actors"))
    _print_section("状态与合法转移", resp.get("states"))
    _print_section("需授权动作", resp.get("authorized_actions"))
    _print_section("结算纪律", resp.get("settlement"))
    _print_section("计数口径", resp.get("counters"))
    _print_section("错误码与处置", resp.get("error_codes"))
    _print_section("入口指针", resp.get("entrypoints"))


def cmd_search(args, client: Client) -> None:
    """T-45：AI 搜索旧沉淀。只读；返回 snippet + state（含任务结果/纸条消费状态）+ links。"""
    params: dict[str, Any] = {"q": args.q, "type": args.type, "limit": args.limit}
    resp = _raise_for_status(client.request("GET", "/api/search", params=params))
    if args.json:
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return
    items = resp.get("items", [])
    print(f"total={resp.get('total', len(items))}  q={resp.get('q')!r}")
    for i in items:
        st = i.get("state") or {}
        state_desc = ""
        if i["type"] == "task":
            state_desc = f"status={st.get('status')}" + (f" result={st.get('result')[:40]}" if st.get("result") else "")
        elif i["type"] == "note":
            state_desc = "consumed" if st.get("consumed_at") else "active"
        elif i["type"] == "insight":
            state_desc = f"state={st.get('state')}"
        elif i["type"] == "spec":
            state_desc = f"status={st.get('status')}"
        elif i["type"] == "combo":
            state_desc = f"score={st.get('value_score')}"
        print(f"[{i['id'][:8]}] {i['type']:<7} {state_desc}")
        print(f"         {i.get('snippet', '')[:100]}")


def cmd_req(args, client: Client) -> None:
    """req-ledger 需求真源台账（卡 40175b4c）：add / ls / search / status 四个子命令。

    - add：**原话逐字**来自 stdin（管道）或 --file（或 --verbatim 直给）；服务端 INSERT-only。
      身份通道是 body 的 by —— 与纸条 add 的教训一致（卡 ee2f0427）：
      **缺省不冒充 human 不成立**（台账写必须显式身份）⇒ 缺省 human（本仓 CLI 写命令同口径），
      但显式 --by agent:<name> 才是 agent 该用的姿势。
    - ls：缺省打「当前有效需求」视图（active，budget 整条装箱 + 游标）；--status 传
      superseded/sunk/all 时走普通查询。
    - search：FTS5 全文检索（verbatim + context）。
    - status：变更条目 status（服务端唯一可变端点；每次变更落 req_status_log）。
    """
    if args.sub == "add":
        verbatim = ""
        if getattr(args, "verbatim", None):
            verbatim = args.verbatim
        elif args.file:
            verbatim = Path(args.file).read_text(encoding="utf-8")
        else:
            if sys.stdin.isatty():
                raise CliError(
                    "req add 的原话来源：echo '用户原话' | tridea req add -p <proj> ... "
                    "或 --file <path> 或 --verbatim '<原话>'（逐字必填，拒绝交互输入防转义损伤）",
                    code=2,
                )
            verbatim = sys.stdin.read()
        if not verbatim.strip():
            raise CliError("verbatim 为空 —— 用户原话逐字必填", code=2)
        by = (args.by or "human").strip()
        if not is_valid_actor(by):
            raise CliError("--by 必须是 'human' 或 'agent:<name>'", code=2)
        body: dict[str, Any] = {"verbatim": verbatim, "source": args.source, "by": by}
        if args.context:
            body["context"] = args.context
        if args.r_id:
            body["r_id"] = args.r_id
        if args.supersedes:
            body["supersedes_r_id"] = args.supersedes
        if args.occurred_at:
            body["occurred_at"] = args.occurred_at
        pid = _resolve_project_ref(client, args.project)
        resp = _raise_for_status(
            client.request("POST", f"/api/projects/{pid}/requirements", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            sup = f" supersedes=entry:{resp['supersedes_id']}" if resp.get("supersedes_id") else ""
            print(f"added entry [{resp['id']}] project={pid[:8]} source={resp['source']}{sup}")
            print(f"    {_clip_text(resp.get('verbatim'))}")
        return

    if args.sub == "ls":
        pid = _resolve_project_ref(client, args.project)
        if args.status and args.status != "active":
            # 非 active 状态走普通查询（视图语义只对 active 有意义）
            params: dict[str, Any] = {"status": args.status, "limit": args.limit}
            if args.cursor:
                params["after_id"] = args.cursor
            resp = _raise_for_status(
                client.request("GET", f"/api/projects/{pid}/requirements", params=params)
            )
            if args.json:
                print(json.dumps(resp, ensure_ascii=False, indent=2))
                return
            items = resp.get("items", [])
            print(f"total={resp.get('total', len(items))} status={args.status}")
            for it in items:
                print(f"[{it['id']}] {_clip_text(it.get('verbatim'))}")
            if resp.get("next_after_id"):
                print(f"next: --cursor {resp['next_after_id']}")
            return
        params = {"budget_chars": args.budget_chars}
        if args.cursor:
            params["cursor"] = args.cursor
        resp = _raise_for_status(
            client.request("GET", f"/api/projects/{pid}/requirements/view", params=params)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        print(f"active={resp.get('total_active')} shown={resp.get('count')} "
              f"used={resp.get('used_chars')}/{resp.get('budget_chars')} chars")
        for it in resp.get("items", []):
            rid = f" r_id={it['r_id']}" if it.get("r_id") else ""
            occ = f" occurred_at={it['occurred_at']}" if it.get("occurred_at") else ""
            print(f"[{it['id']}] {it['source']}{rid}{occ}")
            print(f"    {_clip_text(it.get('verbatim'))}")
        if resp.get("next_cursor"):
            print(f"next: --cursor {resp['next_cursor']}")
        return

    if args.sub == "search":
        pid = _resolve_project_ref(client, args.project)
        params: dict[str, Any] = {"q": args.q, "limit": args.limit}
        resp = _raise_for_status(
            client.request("GET", f"/api/projects/{pid}/requirements", params=params)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        items = resp.get("items", [])
        print(f"total={resp.get('total', len(items))} q={args.q!r}")
        for it in items:
            st = it.get("status") or "?"
            print(f"[{it['id']}] {st} {it.get('source')} {_clip_text(it.get('verbatim'))}")
        if resp.get("next_after_id"):
            print(f"next: --cursor {resp['next_after_id']}（续用 req search 需重跑并加 after_id）")
        return

    if args.sub == "status":
        by = (args.by or "human").strip()
        if not is_valid_actor(by):
            raise CliError("--by 必须是 'human' 或 'agent:<name>'", code=2)
        if args.status not in _REQ_STATUSES:
            raise CliError(
                f"--status 必须是 {' | '.join(_REQ_STATUSES)} 之一，got {args.status!r}", code=2
            )
        if args.status == "superseded" and not args.supersedes_id:
            raise CliError(
                "status=superseded 需要 --supersedes-id <entry_id>（取代者条目 id）", code=2
            )
        body: dict[str, Any] = {"status": args.status, "by": by}
        if args.note:
            body["status_note"] = args.note
        if args.supersedes_id:
            body["supersedes_id"] = args.supersedes_id
        resp = _raise_for_status(
            client.request("PATCH", f"/api/requirements/{args.entry_id}/status", json_body=body)
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        else:
            print(f"entry [{resp['id']}] status={resp['status']}"
                  + (f" note={resp['status_note']}" if resp.get("status_note") else ""))
        return

    if args.sub == "derive":
        # B-mini：派生视图只读口（组 + flags + 成员 id）。claim 只是索引，详情回 member ids。
        pid = _resolve_project_ref(client, args.project)
        resp = _raise_for_status(
            client.request("GET", f"/api/projects/{pid}/requirements/derived")
        )
        if args.json:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
            return
        run = resp.get("run") or {}
        t = resp.get("totals") or {}
        print(f"project={resp['project']['name']} groups={t.get('groups', 0)} "
              f"entries={t.get('entries', 0)} flagged={t.get('flagged_groups', 0)}"
              + (f" run={run.get('run_id')} ({run.get('mode')})" if run.get("run_id") else ""))
        for g in resp.get("groups", []):
            flags = ",".join(g.get("flags") or [])
            mark = f" !{flags}" if flags else ""
            ids = ",".join(str(i) for i in g.get("member_ids") or [])
            print(f"[{ids}]{mark} {g.get('state')}/{g.get('relation')} {_clip_text(g.get('claim'))}")
        return

    raise CliError(f"unknown req subcommand {args.sub!r}", code=2)  # pragma: no cover


def _emit_spec_result(resp: dict, verb: str) -> None:
    print(f"{verb} spec [{resp['id'][:8]}] {resp['name']} ({resp['status']})")
    for w in resp.get("warnings", []):
        print(f"warning: {w}")
    tr = resp.get("tech_report") or {}
    if tr.get("ratio") is not None:
        print(f"tech verified: {tr.get('verified')}/{tr.get('checkable')} ({tr['ratio']:.2f})")


# ---------------------------------------------------------------------------
# 构建解析器
# ---------------------------------------------------------------------------

class CliArgumentParser(argparse.ArgumentParser):
    """`parser.error()` 也跟随 `--json`（E85/卡 66061904）。

    argparse 的用法错（未知子命令 / 缺必填位置参数 / 非法 choice）**不走 CliError** ——
    它自己 `print(usage)` 再 `sys.exit(2)`。这里覆盖一处即可让**全部**子命令的用法错同口径。

    JSON 模式下**只印单行 JSON、不印 usage**：usage 是给人看的排版文本，混进同一条流会让
    agent 的 `json.loads` 直接失败（那就退化回"正则啃 stderr"了）。要人读的场合
    （不带 `--json`）逐字保持原样。
    """

    def error(self, message: str):  # pragma: no cover - 子进程用例覆盖（tests/test_cli_json_output.py 的用法错用例）
        if _JSON_ERRORS:
            print(
                json.dumps(
                    {"ok": False, "error": {"message": message, "exit_code": 2}},
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            raise SystemExit(2)
        return super().error(message)


def build_parser() -> argparse.ArgumentParser:
    parser = CliArgumentParser(
        prog="tridea",
        description="tridea CLI — thin HTTP client over the tridea backend API (§7.2).",
    )
    # ⚠️ `dest="json_global"` 不是随意取名（E6-补 / 卡 ebef5119 第二处）：
    # 顶层 `--json` 与约 40 个 subparser 各自声明的同名 `--json` 撞车时，**subparser 的
    # 默认值 False 会覆盖顶层已解析出的 True**（argparse 经典坑），于是
    # `tridea --json task ls`（flag 放命令组**之前**）形同不存在 —— 实测修前输出人读文本。
    # 用独立 dest 收回顶层值，再在 main() 里合并（见那里的注释）。
    parser.add_argument("--json", action="store_true", dest="json_global",
                        help="machine-readable JSON output（放在命令组之前或之后都生效）")
    sub = parser.add_subparsers(dest="group", required=True)

    task_p = sub.add_parser("task", help="task operations")
    task_sub = task_p.add_subparsers(dest="sub", required=True)

    add_p = task_sub.add_parser("add", help="create a task (write)")
    add_p.add_argument("title")
    # B（P2 裁决）：建卡前会**先 GET 一次目标项目**做归档预检 —— 归档项目 ⇒ 建卡前就拒（exit 2）。
    # ⚠️ **fail-closed**：那次 GET 失败（网络/权限）⇒ **建卡也失败**（宁可拒，不往一个"可能已归档"的项目里塞活）。
    add_p.add_argument("-p", "--project", default=None,
                       help="project id/slug/前缀（建卡前预检目标项目：归档项目会被拒；预检失败 = 建卡失败）")
    add_p.add_argument("--priority", default=None, help="P0-P3")
    add_p.add_argument("--due", default=None, help="ISO datetime")
    add_p.add_argument("--detail", default=None)
    # 卡 2a942477 / A5+A6（老板授权「零流量对象可开工」）：这两个字段此前**没有写入口**。
    add_p.add_argument("--depends-on", default=None, dest="depends_on",
                       help="comma-separated task ids this card depends on")
    add_p.add_argument("--write-scope", default=None, dest="write_scope",
                       help="comma-separated path prefixes you will write (advisory; 用于多写者冲突检测)")
    # F8：缺省 None（= 请求体里不发身份键）—— 见 _put_identity 的说明。
    add_p.add_argument("--by", default=None,
                       help="human | agent:<name>（不给 ⇒ 不发身份键：服务端回落 human "
                            "并打一次「身份没到达」warning）")
    # 卡 bec2588e：库里列名是 owner_hint，而直觉写法是 --owner / --owner-hint。
    # **两个都收**（别名，不是改名）—— 改名会破坏既有脚本；收别名则「猜哪个都对」。
    # help 里显式写「= DB 列 owner_hint」，让「字段名 vs 选项名不一致」一眼可见。
    add_p.add_argument("--owner", "--owner-hint", default=None, dest="owner", metavar="OWNER",
                       help="归属（= DB 列 owner_hint）: human | agent:<name> | env:<machine>")
    # M1（卡 00993176）：**建卡即挂「进行中」** —— 一次请求写完 status=doing + owner_hint。
    # 为什么需要：修前 add 只能建在 inbox（--help 里没有任何状态开关）⇒「开工即挂进行中」在**创建那一刻
    # 无法一次完成**，必须再敲一次；而"以后记得补"这类纪律，实测结果是 86% 的 done 卡从未进过 doing。
    add_p.add_argument("--start", action="store_true",
                       help="建卡即挂「进行中」（doing + 归属=--owner 或 --by）——一次请求写完")
    # M2 配套（2026-10-20）：建卡需要能带上 **provenance**（`issue:ISS-…` / `note:…` / `insight:…`），
    # 而 `source` 同时是建卡端点的**唯一身份通道** —— 两者会互相占用同一个字段。
    # ⚠️ 因此本参数与 `--by` **显式互斥**（同给 ⇒ exit 2），而不是让 `--by` 被静默吞掉
    #    变成 actor=human（那正是「不许冒充 human」要挡的形态）。
    add_p.add_argument("--source", default=None,
                       help="来源类型/provenance（如 issue:ISS-20261020-slug、note:<id>）；"
                            "与 --by 互斥 —— 建卡只有一个 source 字段，同给会被拒（exit 2）")
    # MAW task-2：等待标记。human = 等人拍板、condition = 等外部条件；不给 = 无等待。
    # 带等待标记的卡**不进 task ready 消费面**（等拍板 ≠ 可执行）；非法值本地 exit 2、零 POST。
    add_p.add_argument("--wait", default=None, dest="wait", metavar="WAIT",
                       help="等待标记：human | condition（不给 = 无等待）。"
                            "带标记的卡不进 `task ready` 消费面；清空走 `task update --wait none`")
    add_p.add_argument("--json", action="store_true")

    stats_p = task_sub.add_parser(
        "stats",
        help="aggregate counts of the WHOLE board in one call (read-only; GET /api/tasks/stats)",
        description=(
            "聚合计数（全库 SQL COUNT，**不拉行、不受 size 上限截断**）：各状态计数 + open_total + "
            "未复核完成卡计数（total/recent/old）。\n"
            "与 `task ls --json` 的区别是量级：真实板面 ls 约 200 KB（还会被 size 上限截断），本命令约 0.6 KB。\n"
            "每个数字的判据由响应的 `criterion` 字段自述——CLI **原样透传、不重述**（重述就是第二份真相源）。"
        ),
    )
    # -p/--project 与 task ls **逐字同义**（同名参数、同一样本是 project_id、同样原样透传）：
    # 邻居怎么传这里就怎么传，不发明第二套解析口径。
    stats_p.add_argument("-p", "--project", default=None, help="project id filter")
    stats_p.add_argument("--recent-days", type=int, default=None, dest="recent_days",
                         help="unchecked_done.recent 的滚动窗口天数（服务端默认 7，取值 0~365）")
    stats_p.add_argument("--json", action="store_true")

    ls_p = task_sub.add_parser("ls", help="list tasks")
    ls_p.add_argument("-p", "--project", default=None)
    ls_p.add_argument("--status", default=None)
    # M2：来源**前缀**筛选（与等值的 source 区别开：source 是精确匹配，这里一段前缀）。
    # 透传给 service 端同实参数名 `source_prefix` ⇒ 服务端允许集与这里逐字一致
    # （拼错参数今天会 422 并列出合法值，不会静默返回全量 —— query_guard 守的就是这个）。
    ls_p.add_argument("--source-prefix", default=None, dest="source_prefix",
                      help="source 前缀筛选，如 issue: / note: / agent:（与 --project/--status 为 AND）")
    ls_p.add_argument("--page", type=int, default=1)
    ls_p.add_argument("--size", type=int, default=50)
    ls_p.add_argument("--json", action="store_true")

    # MAW task-2：「现在能开工」消费入口。口径真源 = `GET /api/tasks?ready=1`
    # （app/api/tasks.py::list_tasks 的 docstring），CLI 只翻译不重述。
    ready_p = task_sub.add_parser(
        "ready",
        help="现在能开工的卡（消费入口；MAW task-2）：GET /api/tasks?ready=1",
        description=(
            "「现在能开工」消费面：只列 status∈{inbox,planned} ∧ 无等待标记（waiting_on 空）\n"
            "∧ 依赖全满足(done/dropped) 的卡，服务端排序 P0 → 创建时间老在前 → id。\n"
            "人读每行 `<id8>  P<priority>  <age>  <title>`（age<1d 显示「今天」），\n"
            "尾行固定给 claim 指路；空集打 `# ready 空：没有当前可执行的卡`。\n"
            "分拣消费口径：每轮开工先 `tridea task ready` 领 ≤3 张，不要扫全量 inbox。\n"
            "等拍板/等条件的卡不在列：task add --wait human|condition 挂标记，"
            "task update --wait none 清掉回列。"
        ),
    )
    ready_p.add_argument("-n", type=int, default=10, metavar="N",
                         help="最多列 N 张（默认 10；>200 服务端夹 PAGE_SIZE_MAX=200；<1 本地 exit 2）")
    ready_p.add_argument("--json", action="store_true",
                         help="原样透传响应 {items, total}（不打人读行与提示）")

    show_p = task_sub.add_parser("show", help="task detail")
    show_p.add_argument("task_id")
    show_p.add_argument("--json", action="store_true")

    done_p = task_sub.add_parser("done", help="mark done (write; --note required)")
    done_p.add_argument("task_id")
    done_p.add_argument("--note", required=False, help="completion evidence (required, non-empty)")
    # F8：缺省**不再是 "human"**，而是「不发这个键」—— 写死 human 会把服务端那条
    # 「写操作未携带操作者身份」的可见信号（每进程一次 warning）抵消掉：
    # body 里恒有 by ⇒ 服务端判不出「没给身份」（done 这条路径实测 0 条 warning）。
    # 不给 ⇒ 服务端仍按既有口径回落 human（actor 落库逐字不变）。
    done_p.add_argument("--by", default=None,
                        help="human | agent:<name>（不给 ⇒ 请求体不带 by：服务端回落 human "
                             "并打一次「身份没到达」warning）")
    done_p.add_argument("--expect-status", default=None, help="CAS optimistic lock (§5.3.6)")
    # T-54：结算复核（三个都可选；缺省 = 服务端按「软」处理，卡面标「未复核」）
    done_p.add_argument("--checked-by", default=None, dest="checked_by",
                        help="复核人 human | agent:<name>（非法形态本地 code=2，不发请求）")
    done_p.add_argument("--check-method", default=None, dest="check_method",
                        help="复核方法 " + "|".join(CHECK_METHODS) + "（不在枚举 → code=2，不发请求）")
    done_p.add_argument("--check-evidence", action="append", default=None, dest="check_evidence",
                        help="复核证据引用 \"note:|doc:|commit:|file:\" 前缀（可重复；前缀非法 → code=2）")
    done_p.add_argument("--json", action="store_true")

    # 卡 cli-delete：新增顶层 project 组 —— 修前 CLI **完全没有** project 命令，
    # 于是"归档一个项目"只能手打 HTTP（2026-09-27 我归档 CLIRepo 时实测）。
    proj_p = sub.add_parser("project", help="project registry operations")
    proj_sub = proj_p.add_subparsers(dest="sub", required=True)

    pls_p = proj_sub.add_parser("ls", help="list projects (read-only)")
    pls_p.add_argument("--status", default=None, help="filter by status (active/archived/...)")
    pls_p.add_argument("--size", type=int, default=100)
    pls_p.add_argument("--json", action="store_true")

    # P1 立项闭环（卡 p1-onboard）三步：which（查）→ create --path（登记）→ task add -p（挂卡）。
    # which 是**纯读**：给"这个目录归哪个项目"一个可判答案；create 靠它做前置检查（防幽灵项目）。
    pwh_p = proj_sub.add_parser(
        "which",
        help="which project owns a path? (read-only; longest-prefix match, subdirs hit)",
    )
    pwh_p.add_argument("path", help="宿主侧仓库路径（如 X:/Workspace/tridea；子目录也可以）")
    pwh_p.add_argument("--json", action="store_true")

    pcr_p = proj_sub.add_parser(
        "create",
        help="register a project for a path (write): refuses when the path is already registered",
    )
    pcr_p.add_argument("--path", required=True, help="宿主侧仓库路径（落库为该值）")
    pcr_p.add_argument("--name", default=None, help="项目名（缺省 = 路径末段）")
    pcr_p.add_argument("--slug", default=None, help="显式 slug（缺省由服务端按 name 生成）")
    pcr_p.add_argument("--status", default=None, help="初始状态（缺省由服务端决定）")
    pcr_p.add_argument("--by", default=None,
                       help="human | agent:<name>（不给 ⇒ 不发 X-Actor 头）")
    pcr_p.add_argument("--json", action="store_true")

    par_p = proj_sub.add_parser("archive", help="archive a project (write): status->archived, keeps audit trail")
    par_p.add_argument("project")
    # F8：缺省 None ⇒ 不发 X-Actor 头（项目端点的身份通道是头，不是 body）。
    par_p.add_argument("--by", default=None,
                       help="human | agent:<name>（不给 ⇒ 不发 X-Actor 头）")
    par_p.add_argument("--reason", default=None, help="归档理由（写进日志，便于日后追溯）")
    par_p.add_argument("--json", action="store_true")

    note_p = task_sub.add_parser("note", help="leave a note (write; no status change)")
    note_p.add_argument("task_id")
    note_p.add_argument("--note", required=False)
    # F8：同 done —— 缺省不发 by，服务端 warning 才看得见（不改变显式 --by 的行为）。
    note_p.add_argument("--by", default=None,
                        help="human | agent:<name>（不给 ⇒ 请求体不带 by：服务端回落 human "
                             "并打一次「身份没到达」warning）")
    note_p.add_argument("--json", action="store_true")

    # E72：原子领取一张**任务卡**（status→doing + owner_hint→领取者 + by→领取者，一次写完）。
    # ⚠️ 与 `work claim` 不是一个东西：`work claim` 领的是**工作项队列**（work_items）里的工作项。
    claim_p = task_sub.add_parser(
        "claim",
        help="atomically claim a TASK card (write): status→doing + owner_hint→claimer + by→claimer "
             "in ONE request. ⚠️ NOT `work claim` — that claims a work-queue item (work_items), "
             "a different object with its own states.",
        description=(
            "原子领取**任务卡**：一次请求同时写 status=doing、owner_hint=领取者、by=领取者。\n"
            "等价于 `task update <id> --status doing --owner <who> --by <who>`，但那要两处手写、极易漏半步。\n"
            "护栏与 `task update` 同源：非归属的 agent 领取 ⇒ 422，须带 --override-reason（越权只留痕、不改归属）；\n"
            "已在 doing 的卡重复 claim：**不再校验归属、不再写归属**，但仍会在 activity 里记一条状态更新\n"
            "（`update doing→doing`，因为请求里带了 status）—— 别把它当成「零留痕」。\n\n"
            "⚠️ 与 `work claim` 的区别：`work claim` 领的是**工作项队列**里的工作项（work_items），\n"
            "本命令领的是**任务卡**（tasks）。两套对象、两套状态，互不影响。"
        ),
    )
    claim_p.add_argument("task_id")
    claim_p.add_argument("--by", default=None,
                         help="领取者身份 human | agent:<name> | env:<machine>（**必填**；缺 ⇒ 本地 code=2，不发请求）")
    claim_p.add_argument("--override-reason", default=None, dest="override_reason",
                         help="越权领取理由（非归属领取 doing 必填，否则服务端 422）")
    claim_p.add_argument("--json", action="store_true")

    # 卡 cli-delete：显式「废弃」入口。老板 2026-09-27：「不能只有创建没有删除功能吧」。
    # 为什么做成独立子命令而不是只让人用 update --status dropped：
    #   「废弃」是最常用的收尾动作之一，却要记「状态值是 dropped」这个内部细节；
    #   本仓 CLI 的定位是 agent 主路径，**动作名要能被猜到**（参卡 bec2588e 的教训）。
    # ⚠️ 语义上**不是删行**：任务卡走 status=dropped，保留审计（本仓一贯口径）。
    drop_p = task_sub.add_parser("drop", help="drop a task card (write): status->dropped, keeps audit trail")
    drop_p.add_argument("task_id")
    # F8：缺省 None（不发身份键）—— 见 _put_identity 的说明。
    drop_p.add_argument("--by", default=None,
                        help="human | agent:<name>（不给 ⇒ 不发身份键：服务端回落 human "
                             "并打一次「身份没到达」warning）")
    drop_p.add_argument("--reason", default=None,
                        help="废弃理由（写进 detail）—— 本仓对「可追溯」的既有要求，建议填")
    drop_p.add_argument("--json", action="store_true")

    upd_p = task_sub.add_parser("update", help="update fields (write)")

    upd_p.add_argument("task_id")
    upd_p.add_argument("--priority", default=None)
    upd_p.add_argument("--status", default=None)
    upd_p.add_argument("--estimate", type=float, default=None)
    upd_p.add_argument("--detail", default=None)
    # 卡 2a942477 / A5+A6：改入口（与 add 同源）。
    upd_p.add_argument("--depends-on", default=None, dest="depends_on",
                       help="comma-separated task ids")
    upd_p.add_argument("--write-scope", default=None, dest="write_scope",
                       help="comma-separated path prefixes (advisory)")
    # F8：缺省改为 None（不发 by）—— 见 done 处的说明；显式 --by 的行为一字不变。
    upd_p.add_argument("--by", default=None,
                       help="human | agent:<name>（不给 ⇒ 请求体不带 by：服务端回落 human "
                            "并打一次「身份没到达」warning）")
    # 卡 bec2588e：--owner 是真名，但**直觉写法常是 --owner-hint**（因为库里列名就叫 owner_hint）。
    # 收下这个别名 ⇒ 猜哪个都对，不再报 unrecognized arguments。help 显式点明列名。
    upd_p.add_argument("--owner", "--owner-hint", default=None, dest="owner", metavar="OWNER",
                       help="归属（= DB 列 owner_hint）: human | agent:<name> | env:<machine>（3090cc04）")
    # MAW task-2：none = 清空等待标记（body 显式带 "waiting_on": null —— exclude_unset 语义）。
    upd_p.add_argument("--wait", default=None, dest="wait", metavar="WAIT",
                       help="等待标记：human | condition | none（none = 清空，卡回 ready 面）")
    upd_p.add_argument("--override-reason", default=None, dest="override_reason", help="越权领取理由（非归属领取 doing 必填，3090cc04）")
    upd_p.add_argument("--json", action="store_true")

    log_p = task_sub.add_parser("log", help="activity log of a task")
    log_p.add_argument("task_id")
    log_p.add_argument("--size", type=int, default=50)
    log_p.add_argument("--json", action="store_true")

    hf_p = task_sub.add_parser("handoff", help="handoff pack: card + steps + recent activity + evidence (read-only)")
    hf_p.add_argument("task_id")
    hf_p.add_argument("--activity-size", type=int, default=None, dest="activity_size",
                      help="recent activity entries (default 20; server clamps to PAGE_SIZE_MAX)")
    hf_p.add_argument("--json", action="store_true")

    # 卡 ca1e750a ②（老板 2026-10-05 授权）：**复核工单生成器** —— 把「请人复核」变成一条命令。
    # 两条路径（见 cmd_task_review docstring）：不带 --record = 只读 brief（复用 handoff 端点）；
    # --record = POST /api/tasks/{id}/review 落库（WS-E）。
    rv_p = task_sub.add_parser("review", help="print a ready-to-paste REVIEW BRIEF for a card (read-only); "
                                              "with --record also POST the review result")
    rv_p.add_argument("task_id")
    rv_p.add_argument("--activity-size", type=int, default=None, dest="activity_size",
                      help="recent activity entries (default 20)")
    rv_p.add_argument("--out", default=None, help="write the brief to this file instead of stdout")
    rv_p.add_argument("--json", action="store_true",
                      help="brief: print the raw handoff payload instead; "
                           "with --record: print only the review response (TaskResponse)")
    # WS-E：把复核结论**落库**（不给这些旗标 ⇒ 只打印 brief，行为与加 --record 之前逐字相同；
    # 加 --record 不带 --json ⇒ 先 brief 后回执；带 --json ⇒ 只输出回执 JSON）。服务端再校验一遍，这里只拦用法错。
    rv_p.add_argument("--record", action="store_true",
                      help="把复核结论落库（POST /api/tasks/{id}/review）：写 checked_by/check_method"
                           " + activity action=review。**不带本旗标时只打印 brief，零写入。**")
    rv_p.add_argument("--record-note", default=None, dest="record_note",
                      help="复核意见（--record 时必填，非空）")
    rv_p.add_argument("--checked-by", default=None, dest="checked_by",
                      help="复核人 human | agent:<name>（--record 时必填；"
                           "不得是实现者/开卡人/归属人/结算者 ⇒ 服务端 422）")
    rv_p.add_argument("--check-method", default=None, dest="check_method",
                      help="复核方法 " + "|".join(CHECK_METHODS) + "（--record 时必填）")
    rv_p.add_argument("--check-evidence", action="append", default=None, dest="check_evidence",
                      help="复核证据引用 \"note:|doc:|commit:|file:\" 前缀（可重复；前缀非法 → code=2）")
    rv_p.add_argument("--by", default=None,
                      help="human | agent:<name>（不给 ⇒ 请求体不带 by：服务端回落 human "
                           "并打一次「身份没到达」warning）")

    steps_p = task_sub.add_parser("steps", help="task steps (structured progress)")
    steps_sub = steps_p.add_subparsers(dest="steps_sub", required=True)

    sls_p = steps_sub.add_parser("ls", help="list steps")
    sls_p.add_argument("task_id")
    sls_p.add_argument("--json", action="store_true")

    sadd_p = steps_sub.add_parser("add", help="add a step (idempotent, same title reused)")
    sadd_p.add_argument("task_id")
    sadd_p.add_argument("title")
    sadd_p.add_argument("--by", default=None)      # F8：缺省不发身份键
    sadd_p.add_argument("--json", action="store_true")

    sset_p = steps_sub.add_parser("set", help="set step status")
    sset_p.add_argument("step_id")
    sset_p.add_argument("status", choices=["pending", "in_progress", "done", "failed"])
    sset_p.add_argument("--by", default=None)      # F8：缺省不发身份键
    sset_p.add_argument("--json", action="store_true")

    spec_p = sub.add_parser("spec", help="spec reqpack / create / write (agent main path)")
    spec_sub = spec_p.add_subparsers(dest="sub", required=True)

    rp_p = spec_sub.add_parser("reqpack", help="issue a requirement pack")
    rp_p.add_argument("--combo", default=None, help="combo id (material)")
    rp_p.add_argument("--project", default=None, help="project id (context)")
    rp_p.add_argument("--prompt", default="", help="human one-line requirement")
    rp_p.add_argument("--out", default=None, help="write pack to file as JSON")
    rp_p.add_argument("--json", action="store_true")

    cr_p = spec_sub.add_parser("create", help="agent writes back a NEW spec (validated)")
    cr_p.add_argument("--markdown", required=True, help="path to spec markdown file")
    cr_p.add_argument("--name", required=True)
    cr_p.add_argument("--by", required=True, help="agent:<name>")
    cr_p.add_argument("--from-combo", default=None, help="link lineage to combo")
    # -p 与 task ls / lineage show / insight add 对齐（P4-1 归属主路径入口）
    cr_p.add_argument("-p", "--project", default=None, help="owned project id/name/slug (409 if locked)")
    cr_p.add_argument("--stack", action="append", help='tech item "name:registry", repeatable')
    cr_p.add_argument("--feasibility", type=float, default=None)
    cr_p.add_argument("--prompt", default="", help="original human requirement")
    cr_p.add_argument("--json", action="store_true")

    wr_p = spec_sub.add_parser("write", help="agent overwrites an EXISTING spec (validated)")
    wr_p.add_argument("spec_id")
    wr_p.add_argument("--markdown", "--content-file", dest="markdown", required=True,

                      help="path to spec markdown file (--content-file kept as legacy alias)")
    wr_p.add_argument("--name", required=True)
    wr_p.add_argument("--by", required=True, help="agent:<name>")
    wr_p.add_argument("-p", "--project", default=None, help="owned project id/name/slug (409 if locked)")
    wr_p.add_argument("--stack", action="append", help='tech item "name:registry", repeatable')
    wr_p.add_argument("--feasibility", type=float, default=None)
    wr_p.add_argument("--json", action="store_true")

    # 卡 ee2f0427：`spec delete` 此前缺失（端点存在、CLI 零入口）。
    # 高风险写：服务端要求持租约（非持有人 ⇒ 409），CLI 只透传。
    dl_p = spec_sub.add_parser("delete", help="delete a spec (write; HIGH-RISK: needs the writer lease)")
    dl_p.add_argument("spec_id")
    # `--by` 走 **query**（`lease_gate._actor_from` 读 `?by=`）—— 高风险写要能证明"我是当值者"。
    dl_p.add_argument("--by", default=None, help="actor for the lease check (human | agent:<name>)")
    dl_p.add_argument("--json", action="store_true")

    # 卡 ee2f0427（入口面 D4）：`combo` / `job` 补 CLI（此前**没有命令组**）。
    combo_p = sub.add_parser("combo", help="combo cards (read-only): GET /api/combos")
    combo_sub = combo_p.add_subparsers(dest="sub", required=True)
    cls_p = combo_sub.add_parser("ls", help="list combos")
    cls_p.add_argument("--page", type=int, default=1)
    cls_p.add_argument("--size", type=int, default=50, help="server clamps to 200")
    cls_p.add_argument("--min-score", type=float, default=0.0, dest="min_score")
    cls_p.add_argument("--type", default=None, dest="combo_type", help="combo_type filter")
    cls_p.add_argument("--category", default=None)
    cls_p.add_argument("--json", action="store_true")
    csh_p = combo_sub.add_parser("show", help="combo detail")
    csh_p.add_argument("combo_id")
    csh_p.add_argument("--json", action="store_true")

    job_p = sub.add_parser("job", help="async jobs (read-only): GET /api/jobs")
    job_sub = job_p.add_subparsers(dest="sub", required=True)
    jls_p = job_sub.add_parser("ls", help="list jobs")
    jls_p.add_argument("--page", type=int, default=1)
    jls_p.add_argument("--size", type=int, default=20)
    jls_p.add_argument("--status", default=None, help="e.g. pending/running/done/failed")
    jls_p.add_argument("--type", default=None, dest="job_type", help="job_type filter")
    jls_p.add_argument("--json", action="store_true")
    jsh_p = job_sub.add_parser("show", help="job detail")
    jsh_p.add_argument("job_id")
    jsh_p.add_argument("--json", action="store_true")
    lineage_p = sub.add_parser("lineage", help="decision lineage (read-only)")
    lineage_sub = lineage_p.add_subparsers(dest="sub", required=True)
    show_p = lineage_sub.add_parser("show", help="list lineage nodes (decision history)")
    # -p 与 task ls 对齐（Hermes 实测反馈：两命令参数不一致易踩）
    show_p.add_argument("-p", "--project", default=None, help="project id filter")
    show_p.add_argument("--ref", default=None, help="source_ref filter (task/note/insight id)")
    show_p.add_argument("--limit", type=int, default=100)
    show_p.add_argument("--json", action="store_true")

    # 卡 R-20260929-A：`lineage rejected` —— docs/plans:890 的纪律（提方案前先查历史否决）
    # 此前**执行不了**：文档写了 `tridea lineage rejected -p <项目>`，而 CLI 只有 `show`。
    # 实测全库 208 节点中 42 个 status=rejected ⇒ 数据有，入口没有。
    rej_p = lineage_sub.add_parser("rejected", help="only rejected/shelved decisions (check before proposing)")
    rej_p.add_argument("-p", "--project", default=None, help="project id filter")
    rej_p.add_argument("--ref", default=None, help="source_ref filter (task/note/insight id)")
    rej_p.add_argument("--limit", type=int, default=200,
                       help="max nodes to SCAN (server clamps each page to 200; default 200)")
    rej_p.add_argument("--json", action="store_true")

    # 卡 ee2f0427（入口面 D2）：**四个写端点**补 CLI —— 此前只有 UI 与裸 HTTP 够得着。
    # 端点契约（E1 起）：**body 优先**、未知字段 422、note/actor 必填。
    lp_p = lineage_sub.add_parser("patch", help="update node metadata (write): PATCH /api/lineage/{id}")
    lp_p.add_argument("node_id")
    lp_p.add_argument("--status", default=None, help="one of the lineage status whitelist")
    lp_p.add_argument("--branch-label", default=None, dest="branch_label",
                      help="branch label (truncated to 20 + tree-unique)")
    lp_p.add_argument("--title", default=None, help="node title (truncated to 200)")
    lp_p.add_argument("--json", action="store_true")

    lr_p = lineage_sub.add_parser("revive", help="revive a rejected/shelved branch (write)")
    lr_p.add_argument("node_id")
    lr_p.add_argument("--note", required=True, help="why now (必填：决策理由)")
    lr_p.add_argument("--by", required=True, help="human | agent:<name> (必填：actor)")
    lr_p.add_argument("--title", default=None)
    lr_p.add_argument("--json", action="store_true")

    lm_p = lineage_sub.add_parser("merge", help="merge a branch back to mainline (write)")
    lm_p.add_argument("node_id")
    lm_p.add_argument("--note", required=True)
    lm_p.add_argument("--by", required=True)
    lm_p.add_argument("--title", default=None)
    lm_p.add_argument("--json", action="store_true")

    lf_p = lineage_sub.add_parser("fork", help="fork a new candidate branch (write)")
    lf_p.add_argument("node_id")
    lf_p.add_argument("--note", required=True)
    lf_p.add_argument("--by", required=True)
    lf_p.add_argument("--title", default=None)
    lf_p.add_argument("--branch-label", default=None, dest="branch_label")
    lf_p.add_argument("--json", action="store_true")

    # ---- P3: insight 命令组（自优化建议卡） ----
    insight_p = sub.add_parser("insight", help="self-optimization insight cards")
    insight_sub = insight_p.add_subparsers(dest="sub", required=True)

    ils_p = insight_sub.add_parser("ls", help="list insights")
    ils_p.add_argument("--new", action="store_true", help="filter state=new")
    ils_p.add_argument("--state", default=None, help="filter by state")
    ils_p.add_argument("--json", action="store_true")

    iadd_p = insight_sub.add_parser("add", help="add an insight (agent write-back)")
    iadd_p.add_argument("--title", required=True)
    iadd_p.add_argument("--writer", required=True, help="human | agent:<name>")
    iadd_p.add_argument("--model", required=True, help="model name (traceability)")
    iadd_p.add_argument("--confidence", required=True, help="0-1 confidence")
    iadd_p.add_argument("--evidence", required=True, help="comma-sep or JSON array of reference ids")
    iadd_p.add_argument("--kind", default="optimize", help="optimize|overlap|merge|redirect|risk")
    iadd_p.add_argument("--project", default=None, help="target project id")
    iadd_p.add_argument("--related", default=None, help="comma-sep related project ids")
    iadd_p.add_argument("--rationale", default=None)
    iadd_p.add_argument("--risk", default=None)
    iadd_p.add_argument("--risk-level", default=None, dest="risk_level")
    iadd_p.add_argument("--json", action="store_true")

    iad_p = insight_sub.add_parser("adopt", help="adopt insight -> record decision ONLY (no task; use to-task to create one)")
    iad_p.add_argument("insight_id")
    iad_p.add_argument("--note", default=None, help="采纳理由（可空白；并入任务 detail 的【采纳引导】）")
    iad_p.add_argument("--by", default=None, help="调用方身份 human | agent:<name>（默认 human）")
    iad_p.add_argument("--json", action="store_true")

    itt_p = insight_sub.add_parser("to-task", help="turn an ADOPTED insight into a task card (plan stage; 409 if not adopted)")
    itt_p.add_argument("insight_id")
    itt_p.add_argument("--by", default=None, help="human | agent:<name>")
    itt_p.add_argument("--json", action="store_true")
    idis_p = insight_sub.add_parser("dismiss", help="dismiss/snooze insight")
    idis_p.add_argument("insight_id")
    idis_p.add_argument("--state", default=None, help="snoozed|dismissed")
    idis_p.add_argument("--note", default=None, help="忽略理由（可空白；写入谱系 reject 节点）")
    idis_p.add_argument("--by", default=None, help="调用方身份 human | agent:<name>（默认 human）")
    idis_p.add_argument("--json", action="store_true")

    # ---- T-53: insight revise / revisions（建议原地迭代） ----
    irv_p = insight_sub.add_parser("revise", help="revise an insight in place (write; --note + --by required)")
    irv_p.add_argument("insight_id")
    irv_p.add_argument("--note", default=None, help="修订理由（必填，非空）")
    irv_p.add_argument("--by", default=None, help="调用方身份 human | agent:<name>（必填）")
    irv_p.add_argument("--title", default=None, help="改标题（不传则保留）")
    irv_p.add_argument("--rationale", default=None, help="改理由正文（不传则保留）")
    irv_p.add_argument("--risk", default=None, help="改风险说明（不传则保留）")
    irv_p.add_argument("--confidence", default=None, help="0-1 confidence")
    irv_p.add_argument("--evidence", default=None, help="comma-sep or JSON array of reference ids")
    irv_p.add_argument("--model", default=None, help="model name (traceability)")
    irv_p.add_argument("--resurface", action="store_true",
                       help="重置回待决策队列（仅 human；agent 传会被拒）")
    irv_p.add_argument("--json", action="store_true")

    irev_p = insight_sub.add_parser("revisions", help="revision history of an insight (read-only, newest first)")
    irev_p.add_argument("insight_id")
    irev_p.add_argument("--json", action="store_true")

    # ---- T-52: note 命令组（纸条：列表 + 归属判定落库） ----
    note_p = sub.add_parser("note", help="sticky notes: list + attribution judge")
    note_sub = note_p.add_subparsers(dest="sub", required=True)

    # 卡 ee2f0427（入口面 D1）：**纸条创建**补 CLI —— 它是进料口，此前只有 UI/挂件/裸 HTTP 能投。
    # 端点 `POST /api/notes` 一直存在（UI/挂件在用），本命令只是把它接到 CLI 上。
    na_p = note_sub.add_parser("add", help="create a note (write): POST /api/notes")
    na_p.add_argument("content", help="note body (一句话/一段都行)")
    na_p.add_argument("--author", default=None,
                      help="human | agent:<name>（缺省不发：**不冒充 human**，由服务端按自己口径落）")
    na_p.add_argument("--tags", default=None, help="comma-separated tags")
    # WS-T1（候选 G 修订）：`note add "…" -p tridea --kind issue --status open` = 一条 issue 挂账。
    # 低摩擦是这条需求的成败点 ⇒ **不需要第二次系统调用**。
    na_p.add_argument("-p", "--project", default=None,
                      help="project id/name/slug（--kind issue 时必填：issue 要能按项目累计回看）")
    na_p.add_argument("--kind", default=None, choices=list(NOTE_KINDS),
                      help="纸条类型（缺省 note；issue = issue 台账条目）")
    na_p.add_argument("--status", default=None, choices=list(NOTE_STATUSES),
                      help="issue 生命周期（仅 --kind issue 有意义；普通纸条没有生命周期）")
    na_p.add_argument("--json", action="store_true")

    nls_p = note_sub.add_parser("ls", help="list notes (read-only)")
    # -p 与 task ls / lineage show / insight add 对齐（P4-1 归属主路径入口）
    nls_p.add_argument("-p", "--project", default=None, help="project id/name/slug filter")
    nls_p.add_argument("--unjudged", action="store_true", help="only notes without project_id")
    # WS-T1：kind / status 等值筛（候选 G 的读面；与 -p 同给 = AND）
    nls_p.add_argument("--kind", default=None, choices=list(NOTE_KINDS),
                       help="note|issue（issue = 只看 issue 台账条目）")
    nls_p.add_argument("--status", default=None, choices=list(NOTE_STATUSES),
                       help="open|working|fixed|wontfix（只看某一生命周期的 issue）")
    nls_p.add_argument("--size", type=int, default=200, help="page size (server clamps to 200)")
    nls_p.add_argument("--json", action="store_true")

    # 卡 cli-delete：纸条是**唯一**有真 DELETE 端点的实体（其余走状态）。
    # 修前它 REST 有、CLI 够不着 ⇒ agent 主路径上删不掉纸条。端点本身是软删
    # （is_active=False + 级联作废 combo），保留审计，与全仓口径一致。
    nd_p = note_sub.add_parser("delete", help="deactivate a note (write, soft): DELETE /api/notes/{id}")
    nd_p.add_argument("note_id")
    nd_p.add_argument("--json", action="store_true")

    # 卡 cf0dbd86：与 delete 对称的恢复入口（`POST /api/notes/{id}/restore`）。
    # 高风险写 ⇒ 服务端要求持租约；`--by` 走 query（`lease_gate._actor_from` 读 `?by=`）。
    nr_p = note_sub.add_parser("restore", help="restore a soft-deleted note (write; HIGH-RISK: needs the writer lease)")
    nr_p.add_argument("note_id")
    nr_p.add_argument("--by", default=None, help="actor for the lease check (human | agent:<name>)")
    nr_p.add_argument("--json", action="store_true")

    nj_p = note_sub.add_parser("judge", help="write note attribution (POST /api/notes/judge)")
    nj_p.add_argument("--by", default=None, help="human | agent:<name> (required)")
    nj_p.add_argument("--id", default=None, dest="note_id", help="single note id")
    nj_p.add_argument("--file", default=None, help='batch JSON file: {"items":[...]} or bare array')
    nj_p.add_argument("-p", "--project", default=None, help="project id/name/slug (resolved to uuid)")
    nj_p.add_argument("--priority", default=None, help="P0-P3 (or 0-3)")
    nj_p.add_argument("--confidence", default=None, help="0-1 confidence")
    nj_p.add_argument("--force-reassign", action="store_true", dest="force_reassign",
                      help="set only_unassigned=false (human only; rewrites existing attribution)")
    nj_p.add_argument("--json", action="store_true")

    # 2026-10-21：issue 生命周期的**改状态出口**。
    # 为什么必须有：建了 issue 却改不成 fixed ⇒「哪些问题还没修」永远停在建的那一刻，
    # 这条需求（老板：回看累计、挑出来建卡）就只剩一次性快照。
    nst_p = note_sub.add_parser(
        "status", help="change an issue note's status (write): PATCH /api/notes/{id}")
    nst_p.add_argument("note_id")
    nst_p.add_argument("status", choices=list(NOTE_STATUSES))
    nst_p.add_argument("--kind", default=None, choices=list(NOTE_KINDS),
                       help="顺带改 kind（一般不用；普通纸条没有生命周期）")
    nst_p.add_argument("--by", default=None, help="human | agent:<name>（写 activity 用）")
    nst_p.add_argument("--json", action="store_true")

    # ---- P3: work 命令组（整理工作队列：领取制） ----
    work_p = sub.add_parser("work", help="triage/work queue (claim-based)")
    work_sub = work_p.add_subparsers(dest="sub", required=True)

    wl_p = work_sub.add_parser("list", help="list work items")
    wl_p.add_argument("--type", default=None)
    wl_p.add_argument("--status", default=None)
    wl_p.add_argument("--json", action="store_true")

    we_p = work_sub.add_parser("enqueue", help="enqueue a work item (no LLM execution)")
    we_p.add_argument("--target-type", required=True, dest="target_type")
    we_p.add_argument("--target-id", required=True, dest="target_id")
    we_p.add_argument("--work-type", required=True, dest="work_type")
    we_p.add_argument("--payload", default=None, help="JSON object for extra context")
    we_p.add_argument("--json", action="store_true")

    wc_p = work_sub.add_parser(
        "claim",
        help="claim a pending WORK ITEM from the work queue (work_items) — "
             "⚠️ NOT `task claim` (that claims a TASK card: status→doing + owner_hint→claimer)",
        description=(
            "领取**工作项队列**里的一个待办工作项（`work_items`）。\n\n"
            "⚠️ 与 `task claim` 的区别：本命令领的是**工作项**（工作队列里的原子活，有自己的状态机）；\n"
            "`task claim` 领的是**任务卡**（`tasks`，一次写完 status=doing + owner_hint=领取者 + by=领取者）。\n"
            "两套对象、两套状态，互不影响。"
        ),
    )
    wc_p.add_argument("--type", default=None, help="work_type filter")
    wc_p.add_argument("--by", required=True, help="agent:<name> | human")
    wc_p.add_argument("--json", action="store_true")

    wcom_p = work_sub.add_parser("complete", help="complete a work item (CAS)")
    wcom_p.add_argument("work_id")
    wcom_p.add_argument("--result", default="", help="completion result text")
    wcom_p.add_argument("--tokens", type=int, default=None, help="self-reported token usage")
    wcom_p.add_argument("--by", required=True, help="must match claim holder (CAS)")
    wcom_p.add_argument("--json", action="store_true")

    wf_p = work_sub.add_parser("fail", help="mark work failed (retry/dead_letter)")
    wf_p.add_argument("work_id")
    wf_p.add_argument("--error", default="", help="failure detail")
    wf_p.add_argument("--json", action="store_true")

    # ---- P3: agent 命令组（写者全局租约） ----
    agent_p = sub.add_parser("agent", help="writer lease (external agent mutual exclusion)")
    agent_sub = agent_p.add_subparsers(dest="sub", required=True)

    aa_p = agent_sub.add_parser("acquire", help="acquire / renew / take over writer lease")
    aa_p.add_argument("--name", required=True, help="agent:<name> | human")
    aa_p.add_argument("--ttl", type=int, default=300,
                      help="lease TTL seconds（1..7200；越界 422）")
    # 卡 9e5905e5：接管未到期租约**必须**给理由（服务端据此落 activity 留痕）；
    # 不给理由而租约被别人占着 ⇒ 409 退避（CLI 非 0 退出）。
    aa_p.add_argument("--takeover-reason", default=None, dest="takeover_reason",
                      help="接管别人未到期租约的理由（**必填才能接管**；落 activity 留痕）")
    # F-L8：续租/接管时带上当前 epoch ⇒ 服务端校验「你还是那个持有者」。
    aa_p.add_argument("--epoch", default=None,
                      help="当前 epoch（续租时带上；失效 ⇒ 409 epoch_stale）")
    aa_p.add_argument("--json", action="store_true")

    ar_p = agent_sub.add_parser("release", help="release writer lease (holder only)")
    ar_p.add_argument("--name", required=True)
    ar_p.add_argument("--json", action="store_true")

    ast_p = agent_sub.add_parser("status", help="show current writer lease")
    # 卡 9e5905e5 / F-L5：默认视图**过期即视为无租约**（修前会把僵死持有者报成"有人在值"）；
    # --raw 保留"看得见僵死行"的能力（is_expired / stale_seconds）。
    ast_p.add_argument("--raw", action="store_true",
                       help="不过滤过期：显示僵死持有者（is_expired / stale_seconds）")
    ast_p.add_argument("--json", action="store_true")

    # ---- skill（离线导出公开 CLI 契约） ----
    sub.add_parser("skill", help="print docs/public/cli.md (offline CLI contract)")

    # ---- T-54: policy（机读操作契约；只读） ----
    policy_p = sub.add_parser(
        "policy",
        help="print the machine-readable agent policy (GET /api/agent/policy; read-only)",
    )
    policy_p.add_argument("--json", action="store_true", help="raw JSON passthrough")

    # ---- T-45: search（AI 搜索旧沉淀：note/task/combo/spec/insight 跨表） ----
    search_p = sub.add_parser("search", help="search notes/tasks/combos/specs/insights (read-only tool for agents)")
    search_p.add_argument("--q", required=True, help="keyword (case-insensitive contains)")
    search_p.add_argument("--type", default="all", help="note|task|combo|spec|insight|all (default all)")
    search_p.add_argument("--limit", type=int, default=20)
    search_p.add_argument("--json", action="store_true")

    # req-ledger 需求真源台账（卡 40175b4c）：add / ls / search / status
    req_p = sub.add_parser(
        "req", help="requirement ledger (append-only): add / ls / search / status"
    )
    req_sub = req_p.add_subparsers(dest="sub", required=True)
    req_add_p = req_sub.add_parser("add", help="append one verbatim entry (write; stdin or --file)")
    req_add_p.add_argument("-p", "--project", required=True, help="project id | name | slug")
    req_add_p.add_argument("--verbatim", default=None, help="原话逐字（也可走 stdin 或 --file）")
    req_add_p.add_argument("--file", default=None, help="read verbatim from a UTF-8 file")
    req_add_p.add_argument("--source", default="user-original",
                           help=f"{' | '.join(_REQ_SOURCES)}（default user-original）")
    req_add_p.add_argument("--context", default=None, help="一句话上下文（可选）")
    req_add_p.add_argument("--r-id", dest="r_id", default=None, help="R-YYYYMMDD-NN 兼容键（可选）")
    req_add_p.add_argument("--supersedes", default=None,
                           help="被取代条目的 r_id（可选；旧条目将自动置 superseded）")
    req_add_p.add_argument("--occurred-at", dest="occurred_at", default=None,
                           help="用户说话时间 ISO 原样字符串（可选，导入期回填用）")
    req_add_p.add_argument("--by", default="human", help="human | agent:<name>（写操作建议显式 agent 身份）")
    req_add_p.add_argument("--json", action="store_true")
    req_ls_p = req_sub.add_parser("ls", help="active 视图（budget 整条装箱+游标）；--status 传其他值走列表")
    req_ls_p.add_argument("-p", "--project", required=True, help="project id | name | slug")
    req_ls_p.add_argument("--status", default="active", help="active(默认,走 view) | superseded | sunk | all")
    req_ls_p.add_argument("--budget-chars", dest="budget_chars", type=int, default=5000)
    req_ls_p.add_argument("--cursor", type=int, default=None, help="上次响应的 next_cursor / next_after_id")
    req_ls_p.add_argument("--limit", type=int, default=50)
    req_ls_p.add_argument("--json", action="store_true")
    req_search_p = req_sub.add_parser("search", help="FTS5 全文检索（verbatim + context）")
    req_search_p.add_argument("-p", "--project", required=True, help="project id | name | slug")
    req_search_p.add_argument("q", help="FTS5 查询串")
    req_search_p.add_argument("--limit", type=int, default=50)
    req_search_p.add_argument("--json", action="store_true")
    req_status_p = req_sub.add_parser("status", help="变更条目 status（唯一可变端点；落 req_status_log）")
    req_status_p.add_argument("entry_id", type=int)
    req_status_p.add_argument("status", help="active | superseded | sunk")
    req_status_p.add_argument("--note", default=None, help="status_note（变更理由，可选）")
    req_status_p.add_argument("--supersedes-id", dest="supersedes_id", type=int, default=None,
                              help="status=superseded 时必填：取代者条目 id")
    req_status_p.add_argument("--by", default="human", help="human | agent:<name>")
    req_status_p.add_argument("--json", action="store_true")
    req_derive_p = req_sub.add_parser(
        "derive", help="派生视图（只读）：当前分组 + flags + 成员 id")
    req_derive_p.add_argument("-p", "--project", required=True, help="project id | name | slug")
    req_derive_p.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None, transport=None) -> int:
    """CLI 入口（薄壳）：与解析有关的活只有一件 —— 让**解析失败**也知道 `--json`。

    E85/卡 66061904：`CliArgumentParser.error()` 在 `parse_args` **内部**触发，那一刻
    `args.json` 根本还不存在；而 `--json` 在 argv 里的位置是自由的（`task ls --json` 与
    `--json task ls` 都合法）。所以这里先对**原始 argv** 预扫一次置位；
    `_cli_main()` 解析成功后再**按合并后的 `args.json` 覆盖一次**（顶层形态走到那里才知道）。
    `finally` 里复位 ⇒ 同进程内多次调用（测试）互不串味。
    """
    global _JSON_ERRORS
    _JSON_ERRORS = "--json" in (argv if argv is not None else sys.argv[1:])
    try:
        return _cli_main(argv, transport)
    finally:
        _JSON_ERRORS = False


def _cli_main(argv: list[str] | None = None, transport=None) -> int:
    # P0-A：**在构造 httpx client 之前**把 env 里 httpx 解析不了的 no_proxy 项滤掉。
    # 位置是本函数第一行、且在 build_parser() 之前 —— 见 sanitize_no_proxy_env 的注释：
    # 唯一的硬要求就是「早于 httpx.Client()」。返回值**刻意丢弃**：它含环境原值，
    # 不打印、不记录（行为可测即可，不需要噪声）。
    sanitize_no_proxy_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    # E6-补：把顶层 `--json`（命令组**之前**的位置）合并进 `args.json`。
    # 为什么需要这一步：subparser 的 `--json` 默认值 False 会把顶层的 True 覆盖掉
    # （argparse 的 namespace 共享 + subparser 默认值回填），若不合并，`tridea --json
    # task ls` 就是一个"声明了但没人消费"的 flag（正是本会话反复消灭的那一类缺陷）。
    # 组内 `--json` 的既有路径完全不动：它本来就写进 `args.json`。
    if getattr(args, "json_global", False):
        args.json = True
    # E85/卡 66061904：解析成功后按**合并后**的 args.json 覆盖预扫结果
    # （预扫只认 argv 里出现过 `--json`；这里才是权威口径，且 `skill` 这类
    #  没有组内 `--json` 的子命令也能被顶层形态覆盖到）。
    global _JSON_ERRORS
    _JSON_ERRORS = bool(getattr(args, "json", False))
    client = Client(transport=transport)
    try:
        if args.group == "task":
            cmd_task(args, client)
        elif args.group == "combo":
            cmd_combo(args, client)
        elif args.group == "job":
            cmd_job(args, client)
        elif args.group == "spec":
            cmd_spec(args, client)
        elif args.group == "lineage":
            cmd_lineage(args, client)
        elif args.group == "insight":
            cmd_insight(args, client)
        elif args.group == "project":
            cmd_project(args, client)
        elif args.group == "note":
            cmd_note(args, client)
        elif args.group == "work":
            cmd_work(args, client)
        elif args.group == "agent":
            cmd_agent(args, client)
        elif args.group == "skill":
            cmd_skill(args, client)
        elif args.group == "policy":
            cmd_policy(args, client)
        elif args.group == "search":
            cmd_search(args, client)
        elif args.group == "req":
            cmd_req(args, client)
        else:  # pragma: no cover
            parser.error(f"unknown group {args.group}")
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
