"""敏感信息隔离：身份骨架 + 全读路径过滤条件 + 特权依赖。

隔离在**同一实例内按调用者身份**完成。普通身份只能接触普通信息（连敏感项目
是否存在都不可见），敏感信息只有**特权身份**能读、能写、能创建。本模块是这套隔离的
唯一身份真源。

## 阶段进度

- **阶段 1**：身份判定 + `projects.sensitive`（迁移 344）+
  projects 列表/详情过滤 + 项目写闸。
- **阶段 2（本模块下方「阶段 2 的其余读过滤条件」段）**：全部 `GET /api/**` 读端点
  按身份过滤 —— 路由分类门禁见 `tests/test_route_sensitivity_boundary.py`，
  泄漏/负向/特权对照/变异自检见 `tests/test_sensitivity_endpoints.py`。
- **阶段 3（本模块下方「写闸」段）**：写路径（含读式 POST、写响应回显）用**同一套**
  可见性判据收紧；身份无关生成器（方案生成 / 自动组合）一律排除隐藏 combo。
  路由分类门禁见 `tests/test_sensitivity_write_gate.py`。
- **阶段 3 补（后台外发收口）**：**身份无关的后台/派生作业**（自动融合 /
  embedding 回填 / 图注 / spec job）在**取数阶段**就排除隐藏内容并留结构化日志
  （`SENSITIVE_SKIP <key>=<value>`），**不给后台发特权令牌**；间接写（done / dismiss 的
  消费结算）用 `visible_note_ids()` 剔除隐藏纸条 id。见
  `tests/test_background_sensitive_egress.py`。
- **阶段 3 收尾（数量泄漏）**：`JobResponse.result` / `error_message` 是作业的
  **自由文本/聚合面**，不受 `visible_job_clause()` 约束。普通身份对**没有可判定归属**
  的作业（`req_derivation_sync` / `file_scan` / `embedding_backfill` 等：payload/result
  里没有任何归属键）隐藏这两个字段（`result` 显式 `{"redacted": true}`、`error_message`
  置 `None`）；有可判定归属的作业沿用原可见性（隐藏整行不可见、可见正常）。装配集中
  在 `JobResponse.from_job()` 一处。见 `tests/test_jobs_sensitive_redaction.py`。
- 阶段 4（数据迁回）不在本模块的这一轮里。

## 写闸口径（阶段 3）

**读 404 / 写 403 的不对称是阶段 1 明文接受的既定选择**：读端点隐藏存在性（404 与
"不存在"逐字相同）；写端点一律回 403，且**不对目标做存在性混淆** —— 因此写侧存在
「已知 id 可区分"目标存在（且需要特权）"与"目标根本不存在"」的**存在性 oracle**
（403 vs 404）。这是为让调用方明确知道"你需要特权令牌"而付的代价，不是漏做：detail
仍是**与具体数据无关的定值** `WRITE_FORBIDDEN_DETAIL`（不含项目名/正文/是否敏感），
所以 oracle 只到"该目标存在且需要特权"这一级。同一个 `require_write_visible()` 收敛
所有目标形态（项目 / 子行 / 建议 / 组合 / 作业 / 工作项 / 文件路径），**不在各端点
另造一套判据**。

**读式 POST 按读规则处理**：`POST /api/files/path-rules`（dry-run 回显命中）、
`POST /api/combos/demand`（纯检索）、`POST /api/ai/specs/{id}/regenerate`（回 404 而不是
403）—— 它们用"用写方法做读"，泄漏面与 GET 相同，所以隐藏规则也相同（404 / 过滤聚合）。

**后台无身份直写不得借特权令牌绕过**：`services/upstream_jobs.py` 与
`scripts/fill_upstream_baseline.py` 直接改项目列，调用者没有请求身份 —— 它们的规则是
**无条件跳过敏感项目 + 日志留痕**（见各文件注释与 `tests/test_sensitivity_write_gate.py`
的 `test_background_*`）。给后台进程发特权令牌会造出"看不见的第二身份"，本模块不开这个口子。

**同一条规则适用于身份无关的后台/派生作业**（自动融合 / embedding 回填 / 图注 / spec
job）：**在取数阶段就排除隐藏内容**，再走外部模型；跳过时打结构化日志
（`SENSITIVE_SKIP <key>=<value>`），而不是在外发前临时过滤（后者仍会让后台读隐藏内容、
也挡不住"先读后写"的派生行）。

## 身份契约（全部可机械断言）

| 情形 | 行为 |
|---|---|
| `TRIDEA_SENSITIVE_TOKEN` 未配置 / 空串 | **没有人是特权**（`is_privileged_*` 恒 False）—— fail-closed |
| 已配置 + 请求头 `X-Tridea-Sensitive-Token` 缺失 / 空 / 不匹配 | 非特权 |
| 已配置 + 头值逐字匹配 | 特权 |

**为什么"没配令牌 ⇒ 没人特权"而不是"没配就放行"**：敏感数据一旦存在，普通身份绝不能
因为运维漏配一个环境变量就整批可读。没配令牌的语义是"这个实例还没有人获得敏感授权"，
此时既没人能创建敏感数据、也没人能读它；要启用特权必须显式配一个只有特殊 agent 持有的
令牌（与 `app/read_auth.py` 的 fail-closed 503 同一条纪律）。缺省部署（未配该 env）
因此**只可能**看到"无敏感数据"的普通视图 —— 与改动前逐字相同。

**为什么复用/比较方式与写路径不同**：写路径的 `TRIDEA_TOKEN` / `require_write_token`
回答的是"能不能写"，本模块回答的是"能不能碰敏感信息"，是**叠加的第二层**，
两者可以只发给不同的 agent。**本模块完全不改 `require_write_token` 的语义。**

## 阶段 2 的过滤口径（三个必须同时成立的性质）

1. **隐藏集形态**：条件一律写成 `row NOT IN (隐藏集)` / `NOT EXISTS(… ∈ 隐藏集)`，
   不写"可见集"。理由：没有敏感项目时隐藏集为空 ⇒ 条件恒真 ⇒ **默认部署响应逐字不变**
   （阶段 1 回归契约 `tests/fixtures/sensitivity_p1_baseline.json`），连悬空
   `project_id` 的存量行都不受影响。
2. **确定性归属**：没有 `project_id` 列的表（activity / jobs / work / combos）按
   **代码里实际写入的常量键**解析归属（`detail.project_id`、`result.note_id`、
   `parent_ids → notes.project_id` …），并用**真实存量数据普查**（只读备份、只统计 key
   不读值）校准 —— 不做关键词/内容匹配（卡面明令禁止）。
3. **不可见 = 不存在**：单行读端点对不可见行返回与"行不存在"**逐字相同**的 404；
   聚合端点则让 total / counts 与 items 同口径（数量差本身也是信息）。

## 本模块不做什么

- 不自动判定/迁移任何现有数据的敏感性（存量全部留在 `sensitive=0`，行为逐字不变）；
- 不把 `sensitive` 暴露进 API 响应（阶段 1 的回归契约；特权视图的字段暴露随阶段 4
  的数据规划一起设计，避免两套响应契约漂移）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Optional

from fastapi import HTTPException, Request
from sqlalchemy import and_, exists, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.models.project import Project
from app.services.repo_paths import normalize_repo_path

#: 特权身份的唯一环境变量真源（**每次调用重读**：测试可同进程反复切换，运维语义是改配置重启）。
SENSITIVE_TOKEN_ENV = "TRIDEA_SENSITIVE_TOKEN"
#: 特权身份请求头（CORS 已放行任意头 ⇒ 前端/CLI 无需额外配置）。
SENSITIVE_TOKEN_HEADER = "X-Tridea-Sensitive-Token"
#: 非特权访问敏感路径的 403 detail。
#:
#: ⚠️ **必须是与具体数据无关的定值**：不能出现「该项目是敏感项目」「存在敏感数据」这类
#: 可探测信息。这条文案只说"需要特权令牌"，对任何被拦的请求都同一句话。
PRIVILEGE_REQUIRED_DETAIL = "Sensitive access requires a privileged token"

#: 非特权写隐藏资源时的 403 detail（阶段 3）。
#:
#: ⚠️ 与 `PRIVILEGE_REQUIRED_DETAIL` 同一条纪律：**与具体数据无关的定值** —— 不能出现
#: 「该项目是敏感项目」「该任务存在」这类可探测信息。写侧用 403（读侧用 404）是阶段 1
#: 的既定不对称；本文案只说"这个目标需要特权令牌"，对任何被拦的写请求都同一句话。
WRITE_FORBIDDEN_DETAIL = "Write access requires a privileged token for this resource"


def _configured_token() -> Optional[str]:
    """当前生效的特权令牌（未配置 / 空串 / **纯空白** ⇒ None ⇒ 没人特权）。

    纯空白也算"没配"是刻意的 fail-closed：否则 `TRIDEA_SENSITIVE_TOKEN=" "` 会变成一个
    可被猜到的令牌（头发一个空格就过）。令牌里不应有首尾空白；非空但带空白的值仍按
    **逐字**比较（不 strip，避免悄悄把两个不同令牌当成同一个）。
    """
    raw = os.environ.get(SENSITIVE_TOKEN_ENV)
    if raw is None or raw.strip() == "":
        return None
    return raw


def _digest(value: str) -> bytes:
    """先定长哈希再比较：`hmac.compare_digest` 对**不同长度**的入参会提前返回，
    直接比原文会泄漏令牌长度。哈希后两侧恒 32 字节 ⇒ 比较本身真正与内容/长度无关。"""
    return hashlib.sha256(value.encode("utf-8")).digest()


def is_privileged_value(token: Optional[str]) -> bool:
    """给定头值是否命中特权令牌。**未配置 env ⇒ 恒 False（fail-closed）**。"""
    expected = _configured_token()
    if expected is None:
        return False
    if not isinstance(token, str) or token == "":
        return False
    return hmac.compare_digest(_digest(token), _digest(expected))


def is_privileged_request(request: Request = None) -> bool:
    """读 `X-Tridea-Sensitive-Token` 判定本次请求是否为特权身份。

    `request` 允许为 None / 无 `headers` 的桩对象（本仓测试会**直调端点函数**，
    此时 FastAPI 的 `Request` 形参是未解析的默认对象）⇒ 按**非特权**处理（fail-closed）。
    ⚠️ 与 `require_write_token(request: Request = None, ...)` 同写法：注解是 Request、
    默认 None，FastAPI 路由时注入真实请求，直调时容忍 None。**不能**写成 `Optional[Request]`
    —— FastAPI 认不出 Union 里的 Request，会把它当 query 参数（422）。
    """
    headers = getattr(request, "headers", None)
    if headers is None:
        return False
    try:
        token = headers.get(SENSITIVE_TOKEN_HEADER)
    except Exception:  # noqa: BLE001 - 非法桩对象/非法头字节：一律按非特权
        return False
    return is_privileged_value(token)


def require_privileged(request: Request = None) -> bool:
    """FastAPI 依赖：非特权 ⇒ **403**（detail 不含任何数据存在性信息）。

    阶段 2 的逐端点过滤/敏感专用端点用 `dependencies=[Depends(require_privileged)]`
    直接挂载；阶段 1 只有本模块测试与项目写闸（写闸要布尔值，不能直接 403）使用。
    直调时 `request=None` ⇒ 403（fail-closed，不因"忘了给请求对象"放行）。
    """
    if not is_privileged_request(request):
        raise HTTPException(status_code=403, detail=PRIVILEGE_REQUIRED_DETAIL)
    return True


# ---------------------------------------------------------------------------
# 查询条件助手（阶段 2：全部读路径接入；见下方"隐藏集"口径）
# ---------------------------------------------------------------------------


def visible_projects_clause() -> ColumnElement[bool]:
    """普通身份可见的项目条件：`Project.sensitive == False`。

    前提是列 `NOT NULL DEFAULT 0`（迁移 344 的 DDL 保证；NULL 行不存在）。
    用法：`select(Project).where(visible_projects_clause())`。
    """
    return Project.sensitive.is_(False)


def hidden_project_ids():
    """普通身份**不可见**的项目 id 子查询（`sensitive = True`）。

    阶段 2 给子表用 `notin_` 形态；与 `visible_project_ids()` 互为补集（有测试钉住）。
    """
    return select(Project.id).where(Project.sensitive.is_(True))


def visible_project_ids():
    """普通身份可见的项目 id 子查询。

    子表过滤的直写形态（阶段 2）：
        or_(Child.project_id.is_(None), Child.project_id.in_(visible_project_ids()))
    """
    return select(Project.id).where(visible_projects_clause())


def visible_child_clause(target, *, privileged: bool = False):
    """子表可见条件：`project_id IS NULL`（未归属行属于**普通面**，阶段 2 不按内容判定
    敏感）**或** `project_id` 不在隐藏项目里。普通身份看到的子表查询按此收窄；
    特权身份传 `privileged=True` ⇒ 恒真（不筛）。

    `target` 两种写法都支持：
      · **模型类**（自动取它的 `project_id` 列）—— 适用于 tasks / notes / lineage_nodes /
        requirement_entries / app_specs 这几个有 `project_id` 的同形子表；
      · **直接传列** —— 用于列名不是 `project_id` 的表。

    为什么实现是 `NOT IN (隐藏集)` 而不是阶段 1 docstring 里写的 `IN (可见集)`：
    两者对「引用现存项目」的行**完全等价**（阶段 1 的等价性测试仍钉住），但前者在
    **没有敏感项目时恒真** ⇒ 默认部署响应逐字不变（见本段开头的「隐藏集」论证）。

    用法：`select(Task).where(visible_child_clause(Task, privileged=p))`。
    """
    if privileged:
        return true()
    project_col = target.project_id if hasattr(target, "__table__") else target
    return or_(
        project_col.is_(None),
        project_col.notin_(hidden_project_ids()),
    )


# ---------------------------------------------------------------------------
# 阶段 2 的其余读过滤条件（统一口径见上方「查询条件助手」注释）
#
# 所有条件都是**「隐藏集」形态**（`row NOT IN (隐藏集)` / `NOT EXISTS(… ∈ 隐藏集)`），
# 而不是「可见集」：
#   ① 没有 sensitive=1 行时隐藏集为空 ⇒ 条件恒真 ⇒ **默认部署响应逐字不变**，连悬空
#      （`project_id` 指向不存在项目）的存量行都不受影响 —— 阶段 1 的回归契约
#      （`tests/fixtures/sensitivity_p1_baseline.json`）钉死这一条；
#   ② 只隐藏"能证明属于敏感项目"的行；证明不了就保持原可见性（内容级判定不属阶段 2，
#      不靠猜 —— 卡面明令禁止关键词匹配）。
# 每个条件都接 `privileged` 关键字：True ⇒ `true()`（不筛）。默认 False = 安全侧。
# ---------------------------------------------------------------------------


def visible_insight_clause(*, privileged: bool = False):
    """建议可见条件：`target_project_id` **且** `related_project_ids`（JSON 数组）都不指向
    隐藏项目。

    `related_project_ids` 是 `JsonValue`（TEXT 存 JSON 数组）⇒ 用 `json_each(...)` 展开。
    SQLite 的 JSON1 函数自 3.38 起内建；SQLite 3.53.1 与运行镜像 python:3.13-slim 支持它。

    为什么在 SQL 里做而不是"先应用层过滤"（卡面允许的方案）：应用层过滤会与
    `total` / 分页打架（先分页再过滤 ⇒ 每页条数不定、`total` 说谎；先全取再过滤 ⇒
    放弃分页上限）。SQL 条件让 total 与 items 同口径；空数组 / NULL 都自然落到
    "无关联 ⇒ 可见"。
    """
    if privileged:
        return true()
    from app.models.insight import Insight  # 局部 import：模型只在条件求值时才需要

    related = func.json_each(Insight.related_project_ids).table_valued("value")
    return and_(
        or_(
            Insight.target_project_id.is_(None),
            Insight.target_project_id.notin_(hidden_project_ids()),
        ),
        ~exists(
            select(1).select_from(related).where(related.c.value.in_(hidden_project_ids()))
        ),
    )


def _hidden_insight_ids():
    """普通身份不可见的建议 id 子查询（= `visible_insight_clause()` 的补集形态）。

    给"只记得 `insight_id` 的事件/作业"做归属解析用（activity / jobs 的若干 action）。
    """
    from app.models.insight import Insight

    return select(Insight.id).where(~visible_insight_clause())


def hidden_combo_ids():
    """普通身份**不可见**的组合 id 子查询：从隐藏纸条出发沿 `parent_ids` 向下求传递闭包。

    为什么要传递：`combos.parent_ids` **混着纸条 id 与 combo id**
    （人工融合 `services/combo_suggestions.py`、自动融合 `engine/auto_combiner._make_combo`、
    `[combo, combo]` 升级三条写路径都是如此）。只比对"直接父里的纸条"时，一条派生自
    敏感纸条的 combo（L1）再被融合/升级成 L2、L3 之后，**直接父里一个隐藏纸条都不命中**
    ⇒ 普通身份可见 —— 而它的内容正是 LLM 基于敏感内容融合出来的（内容泄漏）。
    多层派生必须沿父引用继续传播隐藏状态，不能只检查直接关联的纸条。

    实现：**向下闭包**的递归 CTE（不是逐 combo 向上展开）——
      · 锚点 = 隐藏项目的纸条 id；
      · 递归项 = 直接引用任意已隐藏节点的 combo；
      · `UNION`（**不是 `UNION ALL`**）自带去重 ⇒ 脏数据里的环 / 自引用自然终止，
        与 `engine/semantic_dedup.combo_note_ids()` 的 seen 集合同一纪律（那边注释解释了
        为什么防环不能靠深度上限：静默截断会把展开集合悄悄变小）。
    方向选"从隐藏叶子往下"还有一个默认部署性质：**没有敏感项目时锚点为空 ⇒
    递归项一遍扫空即停**，普通部署不付按层级展开的成本（语义也不变：NOT IN 空集恒真）。

    **为什么不直接调 `combo_note_ids()`**：它是纯函数，需要调用方预装"全部 combo + 
    `NoteSimilarity`"；而 `NoteSimilarity` 只收录**有 embedding 的纸条**（`from_notes`
    跳过没有向量的行）—— 拿它当安全判据会让"未向量化的敏感纸条"从展开集合里消失
    （fail-open）。且本函数是同步 clause、拿不到 db 会话。故用 SQL 递归 CTE 复刻同一
    展开纪律，叶子集合以 `notes` 表为权威（不依赖 embedding）。

    复杂度：`O(D · (V + E))`（V = combo 数、E = parent 边数、D = 最大层级；SQLite 每轮
    递归扫描 combos + `json_each(parent_ids)`，闭包结果集本身 ≤ V 行）。
    实际查询成本取决于图规模和层级，应在目标环境分别测量 count 与分页查询。

    ⚠️ 语义边界：直接父 combo **整行被物理删除**时链会断（断点以下重新变可见）。
      本仓只有软删（`is_active=False`，升级也不删行）⇒ 当前不触发；若将来引入物理删除，
      必须同时把可见性落成写入时的显式绑定。
    ⚠️ 同一个 SELECT 里**只能调用一次**：CTE 名固定，重复调用会撞名。
    """
    from app.models.combo import Combo
    from app.models.note import Note

    nodes = (
        select(Note.id.label("node_id"))
        .where(Note.project_id.in_(hidden_project_ids()))
        .cte("hidden_combo_nodes", recursive=True)
    )
    parents = func.json_each(Combo.parent_ids).table_valued("value")
    children = (
        select(Combo.id.label("node_id"))
        .select_from(Combo)
        .join(parents, true())
        .join(nodes, nodes.c.node_id == parents.c.value)
    )
    nodes = nodes.union(children)
    return select(nodes.c.node_id).select_from(nodes)


def visible_combo_clause(*, privileged: bool = False):
    """组合可见条件：**传递闭包**——任一祖先纸条属于隐藏项目 ⇒ 隐藏。

    `parent_ids` 混着纸条 id 与 combo id（见 `hidden_combo_ids()` 的卡面依据），
    所以判据不能只看直接父：必须沿 composer 的 parent 链递归展开到叶子纸条。
    只要有一条**祖先**纸条属于敏感项目，组合内容就是敏感内容的派生 ⇒ 隐藏
    （混合父集也隐藏，fail-safe 方向）。`parent_ids` 为空 / 展开不出任何纸条
    ⇒ 无可判定关联 ⇒ 保持可见（与本模块"证明不了就不隐藏"的同一口径）。
    """
    if privileged:
        return true()
    from app.models.combo import Combo

    return Combo.id.notin_(hidden_combo_ids())


def visible_activity_clause(*, privileged: bool = False):
    """审计流可见条件。ActivityLog 没有 project_id 列，按确定的归属键解析：

    task_id 指向任务项目；detail.project_id / project_slug 指向项目；
    detail.note_id、entry_id、spec_id 分别指向纸条、需求和方案；
    detail.insight_id / closed_insight_id 指向建议。各键独立解析，不按关键词猜测。
    任一归属指向隐藏项目就隐藏；全部归属缺失则保持可见，以兼容全局事件。
    detail 是存放 JSON 的 TEXT，SQLite 查询使用 json_extract 的常量键路径。

    边界：关联对象已删除时，只有该对象 ID 的旧事件可能无法恢复项目归属；
    detail 被脱敏为简化对象时也可能丢失归属。需要完整归属保证时，写入端应记录
    足够的显式归属键。本函数只执行现有确定性归属规则。
    """
    if privileged:
        return true()
    from app.models.activity import ActivityLog
    from app.models.app_spec import AppSpec
    from app.models.note import Note
    from app.models.requirement import RequirementEntry
    from app.models.task import Task

    hidden_tasks = select(Task.id).where(Task.project_id.in_(hidden_project_ids()))
    hidden_notes = select(Note.id).where(Note.project_id.in_(hidden_project_ids()))
    hidden_entries = select(RequirementEntry.id).where(
        RequirementEntry.project_id.in_(hidden_project_ids())
    )
    hidden_specs = select(AppSpec.id).where(AppSpec.project_id.in_(hidden_project_ids()))
    hidden_insights = _hidden_insight_ids()

    detail = ActivityLog.detail

    def _detail(key: str):
        # 键名是常量（不是用户输入），$."key" 形态避免键名含特殊字符。
        return func.json_extract(detail, '$."%s"' % key)

    return and_(
        or_(ActivityLog.task_id.is_(None), ActivityLog.task_id.notin_(hidden_tasks)),
        or_(_detail("project_id").is_(None),
            _detail("project_id").notin_(hidden_project_ids())),
        # slug 两侧都小写：项目 slug 生成时已小写，但 PATCH 允许带大写（历史数据）
        or_(_detail("project_slug").is_(None),
            func.lower(_detail("project_slug")).notin_(
                select(func.lower(Project.slug)).where(Project.sensitive.is_(True))
            )),
        or_(_detail("note_id").is_(None), _detail("note_id").notin_(hidden_notes)),
        or_(_detail("entry_id").is_(None), _detail("entry_id").notin_(hidden_entries)),
        or_(_detail("spec_id").is_(None), _detail("spec_id").notin_(hidden_specs)),
        or_(_detail("insight_id").is_(None), _detail("insight_id").notin_(hidden_insights)),
        or_(_detail("closed_insight_id").is_(None),
            _detail("closed_insight_id").notin_(hidden_insights)),
    )


def visible_work_clause(*, privileged: bool = False,
                        file_prefixes: Optional[list[str]] = None):
    """工作队列可见条件。target_type / target_id 可指向任务、纸条或项目；
    payload 的 project_id / note_id / task_id / insight_id 补充确定性归属。
    文件域使用调用方传入的隐藏路径前缀判断 payload.host_path。
    任一确定归属指向隐藏项目就隐藏；全部归属缺失则保持可见。
    """
    if privileged:
        return true()
    from app.models.note import Note
    from app.models.task import Task
    from app.models.work import WorkItem

    hidden_tasks = select(Task.id).where(Task.project_id.in_(hidden_project_ids()))
    hidden_notes = select(Note.id).where(Note.project_id.in_(hidden_project_ids()))
    hidden_insights = _hidden_insight_ids()

    def _payload(key: str):
        return func.json_extract(WorkItem.payload, '$."%s"' % key)

    conds = [
        or_(WorkItem.target_type != "task", WorkItem.target_id.notin_(hidden_tasks)),
        or_(WorkItem.target_type != "note", WorkItem.target_id.notin_(hidden_notes)),
        or_(WorkItem.target_type != "project",
            WorkItem.target_id.notin_(hidden_project_ids())),
        or_(_payload("project_id").is_(None),
            _payload("project_id").notin_(hidden_project_ids())),
        or_(_payload("note_id").is_(None), _payload("note_id").notin_(hidden_notes)),
        or_(_payload("task_id").is_(None), _payload("task_id").notin_(hidden_tasks)),
        or_(_payload("insight_id").is_(None), _payload("insight_id").notin_(hidden_insights)),
    ]
    if file_prefixes is not None:
        from app.models.file_scan import FileLocation

        # ⚠️ 阶段 3 补的一条：`target_type="file_location"` 的行，归属就在 `target_id`
        # 指向的文件行上（payload 里未必有 host_path —— 例如手工 enqueue 的行）。
        # 只判 payload.host_path 会让"目标=隐藏文件、payload 为空"的工作项对普通身份可见，
        # 并且能被写路径（enqueue）成功创建 —— 它们都是对隐藏资源的操作。
        hidden_locations = select(FileLocation.id).where(
            ~file_path_visible_clause(FileLocation.host_path, file_prefixes)
        )
        conds.append(
            or_(_payload("host_path").is_(None),
                file_path_visible_clause(_payload("host_path"), file_prefixes))
        )
        conds.append(
            or_(WorkItem.target_type != "file_location",
                WorkItem.target_id.notin_(hidden_locations))
        )
    return and_(*conds)


#: 作业归属键（payload 的**顶层常量键**）：`visible_job_clause()` 与
#: `job_has_determinable_attribution()` **共用这一份清单**（不双写、不漂移）。
#: 按固定归属键解析作业关联，不做自由文本或关键词匹配。
JOB_ATTRIBUTION_PAYLOAD_KEYS = (
    "project_id", "note_id", "task_id", "spec_id", "insight_id",
)
#: 作业归属键（result 的**顶层常量键**）：result 里只有这三个 id 被
#: `visible_job_clause()` 判；`result_type="app_spec"` 的 `result_id` 与
#: `result.combo_ids` 是另两条归属形态（在函数/predicate 里单独判）。
JOB_ATTRIBUTION_RESULT_KEYS = ("project_id", "note_id", "insight_id")


def visible_job_clause(*, privileged: bool = False):
    """后台作业可见条件：同时检查 payload 与 result 的确定性归属键。

    作业表没有项目列；方案生成可通过 result_type=app_spec 的 result_id 归属方案，
    纸条相关作业可通过 result.note_id 归属纸条，上游检查可通过 result 中的
    project_id / insight_id 归属项目或建议。payload 缺键时不能省略 result 侧检查。
    没有业务归属的配置作业保持可见。JobResponse 包含 result / result_id，
    因此响应侧同样必须执行归属过滤。
    """
    if privileged:
        return true()
    from app.models.app_spec import AppSpec
    from app.models.job import Job
    from app.models.note import Note
    from app.models.task import Task

    hidden_notes = select(Note.id).where(Note.project_id.in_(hidden_project_ids()))
    hidden_tasks = select(Task.id).where(Task.project_id.in_(hidden_project_ids()))
    hidden_specs = select(AppSpec.id).where(AppSpec.project_id.in_(hidden_project_ids()))
    # 传递闭包（含 combo 父链）—— 与 `/api/combos` 同源，见 `hidden_combo_ids()`。
    # ⚠️ 同一个 SELECT 里只能调用一次（CTE 名固定，重复调用会撞名）。
    hidden_combos = hidden_combo_ids()
    hidden_insights = _hidden_insight_ids()

    def _payload(key: str):
        return func.json_extract(Job.payload, '$."%s"' % key)

    def _result(key: str):
        return func.json_extract(Job.result, '$."%s"' % key)

    # 键 → 隐藏集：与 `job_has_determinable_attribution()` 共用同一份键清单
    # （`JOB_ATTRIBUTION_*_KEYS`），避免"过滤判据"与"能否证明归属"两份清单漂移。
    hidden_by_key = {
        "project_id": hidden_project_ids(),
        "note_id": hidden_notes,
        "task_id": hidden_tasks,
        "spec_id": hidden_specs,
        "insight_id": hidden_insights,
    }
    conds = [
        or_(_payload(key).is_(None), _payload(key).notin_(hidden_by_key[key]))
        for key in JOB_ATTRIBUTION_PAYLOAD_KEYS
    ]
    conds.extend(
        or_(_result(key).is_(None), _result(key).notin_(hidden_by_key[key]))
        for key in JOB_ATTRIBUTION_RESULT_KEYS
    )
    combo_ids = func.json_each(Job.result, "$.combo_ids").table_valued("value")
    conds.extend([
        or_(Job.result_type.is_(None), Job.result_type != "app_spec",
            Job.result_id.is_(None), Job.result_id.notin_(hidden_specs)),
        ~exists(select(1).select_from(combo_ids).where(combo_ids.c.value.in_(hidden_combos))),
    ])
    return and_(*conds)


def _attribution_id_present(value) -> bool:
    """归属键的值是否**足以判定归属**：None / 空串（含纯空白）⇒ 不能，其余 ⇒ 能。"""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def job_has_determinable_attribution(job) -> bool:
    """该作业能否**证明**自己的归属（决定普通身份能否看到 `result` / `error_message`）。

    内容边界：`JobResponse.result` 是作业
    自由输出的 JSON、`error_message` 是异常原文截断，两者**都不在**
    `visible_job_clause()` 的约束里。对**没有任何归属键**的作业（`req_derivation_sync`
    / `file_scan` / `embedding_backfill` 等：payload 为空或只有 provider 配置，result
    是 applied/groups/members 这类**跨项目合计**），普通身份读到的是"含敏感项目数量
    的聚合值" —— 数量本身也是信息。

    判据 = 与 `visible_job_clause()` **同一组**顶层常量键：
      · payload 的 `JOB_ATTRIBUTION_PAYLOAD_KEYS`；
      · result 的 `JOB_ATTRIBUTION_RESULT_KEYS`；
      · `result_type == "app_spec"` 时的 `result_id`（方案作业的归属形态）；
      · 非空 `result.combo_ids`（组合作业；列表元素 id 本身即归属）。
    任意一个键有**非空值** ⇒ 归属可判定（该归属是否可见由 `visible_job_clause()` 判，
    不可见整行已隐藏）；一个都没有 ⇒ 无法证明归属 ⇒ 调用方必须隐藏内容面。

    只认**代码里实际写入的常量键**，不做关键词/正文匹配（卡面明令禁止）。
    `payload` / `result` 不是 dict（存量脏数据 / NULL）按"无归属"处理（fail-closed）。
    """
    payload = getattr(job, "payload", None)
    result = getattr(job, "result", None)
    payload = payload if isinstance(payload, dict) else {}
    result = result if isinstance(result, dict) else {}

    for key in JOB_ATTRIBUTION_PAYLOAD_KEYS:
        if _attribution_id_present(payload.get(key)):
            return True
    for key in JOB_ATTRIBUTION_RESULT_KEYS:
        if _attribution_id_present(result.get(key)):
            return True
    if result.get("result_type") == "app_spec" and _attribution_id_present(
        result.get("result_id")
    ):
        return True
    # 列上的 result_type / result_id 是 `_finish_job` 从 result 反填的同一份值：
    # 兼容 result 已被清空/降级但列仍在的存量行（与 visible_job_clause 同口径）。
    if getattr(job, "result_type", None) == "app_spec" and _attribution_id_present(
        getattr(job, "result_id", None)
    ):
        return True
    combo_ids = result.get("combo_ids")
    if isinstance(combo_ids, (list, tuple)) and any(
        _attribution_id_present(cid) for cid in combo_ids
    ):
        return True
    return False


# ---------------------------------------------------------------------------
# 单行可见性判定（读端点里"按 id 取一条"的场景；不可见 ⇒ 与"不存在"逐字相同）
# ---------------------------------------------------------------------------


async def hidden_project_ref(db: AsyncSession, project_id: Optional[str]) -> bool:
    """`project_id` 是否指向一个隐藏（sensitive=1）项目。空值 ⇒ False（未归属是普通面）。"""
    if not project_id:
        return False
    return bool(await db.scalar(
        select(Project.id).where(Project.id == project_id, Project.sensitive.is_(True))
    ))


async def hidden_from_request(db: AsyncSession, project_id: Optional[str], request=None) -> bool:
    """本次身份是否看不到 `project_id` 指向的行（特权 ⇒ 恒 False）。"""
    if is_privileged_request(request):
        return False
    return await hidden_project_ref(db, project_id)


async def visible_note_ids(
    db: AsyncSession, note_ids, *, privileged: bool = False
) -> tuple[list[str], int]:
    """从**引用集合**里剔除隐藏纸条 id（返回 `(可见 id 列表, 被剔除条数)`）。

    给「间接写」路径用（`done` 的消费结算 / `dismiss` 的消费结算）：调用方可能**已经
    知道**一个隐藏纸条 id（例如可见卡的 `source=insight:<hidden>` 回溯出的 evidence、
    或存量可见建议 evidence 里的裸 id），于是经一条**可见**行的终态事件就能改写隐藏行
    （`notes.consumed_at/consumed_reason`）。这是内容无关的元数据写，但仍是"普通身份
    碰隐藏数据" ⇒ 剔除而不是 403：终态事件本身是合法的，只把它的结算范围收窄到可见行。

    **特权身份不筛**（`privileged=True`）：它本来就看得见这些纸条，可见性判据同源。
    判据与 `visible_child_clause()` 同源（`NOT IN (隐藏项目 id)`），不做内容/关键词匹配。
    返回顺序 = 输入顺序（去重保序），调用方可直接传给 `settle_note_consumption()`。
    """
    ids = [str(nid) for nid in (note_ids or ()) if nid]
    if not ids or privileged:
        return list(dict.fromkeys(ids)), 0
    from app.models.note import Note  # 局部 import：避免模块级循环

    hidden = set(
        (
            await db.execute(
                select(Note.id).where(
                    Note.id.in_(ids),
                    Note.project_id.in_(hidden_project_ids()),
                )
            )
        ).scalars().all()
    )
    visible = [nid for nid in dict.fromkeys(ids) if nid not in hidden]
    return visible, len(hidden)


async def get_visible_project_or_404(
    db: AsyncSession, pid: str, request=None, *, detail: str = "Project not found"
) -> Project:
    """按 id 取项目；普通身份取到敏感项目 ⇒ **404**（与"不存在"同一响应，连存在性都不给）。

    与 `GET /api/projects/{id}` 阶段 1 的语义逐字一致；requirements 的四个 GET 端点共用。
    """
    project = await db.get(Project, pid)
    if project is None or (project.sensitive and not is_privileged_request(request)):
        raise HTTPException(status_code=404, detail=detail)
    return project


async def hidden_insight_ref(db: AsyncSession, insight, request=None) -> bool:
    """该建议对本次身份是否不可见（目标项目或任一关联项目是隐藏项目）。"""
    if is_privileged_request(request):
        return False
    if await hidden_project_ref(db, getattr(insight, "target_project_id", None)):
        return True
    related = [p for p in (getattr(insight, "related_project_ids", None) or []) if p]
    if not related:
        return False
    row = (await db.execute(
        select(Project.id).where(Project.id.in_(related), Project.sensitive.is_(True)).limit(1)
    )).first()
    return row is not None


async def hidden_combo_ref(db: AsyncSession, combo, request=None) -> bool:
    """该组合对本次身份是否不可见（**传递**：任一祖先纸条属于隐藏项目 ⇒ 不可见）。

    与 `visible_combo_clause()` 共用同一个 `hidden_combo_ids()` 子查询 —— 单卡直取
    与列表同源，避免"列表隐藏、详情直取"的双源漂移。
    """
    if is_privileged_request(request):
        return False
    from app.models.combo import Combo

    combo_id = getattr(combo, "id", None)
    if not combo_id:
        return False
    row = (await db.execute(
        select(Combo.id)
        .where(Combo.id == combo_id, Combo.id.in_(hidden_combo_ids()))
        .limit(1)
    )).first()
    return row is not None


# ---------------------------------------------------------------------------
# 文件域（`/api/files/**`）：按敏感项目的 `repo_path` 前缀隐藏
# ---------------------------------------------------------------------------
#
# 卡面建议：凡 `host_path` / `repo_root` 落在任一敏感项目 `repo_path` 前缀下的行/聚合，
# 对普通身份隐藏。判据是**前缀包含**（路径段边界），不是内容/关键词匹配：
#
#   · 两侧都归一化：反斜杠→正斜杠、小写、去尾斜杠（与 `services/repo_paths.py` 同一
#     口径；SQL 侧用小写 + replace + rtrim，只用于比较、不改落库值）；
#   · 边界用 `substr(col, 1, len(prefix)+1) == prefix || '/'` 或**完全相等**，
#     不用 LIKE（`_` / `%` 是通配符，前缀里出现会误匹配 —— 与 `_escape_like` 同一条坑）；
#   · 前缀集为空（默认部署）⇒ 条件恒真 ⇒ 响应逐字不变。
#
# 已知边界（报告里明写）：
#   ① 只覆盖"登记在项目 `repo_path` 里的那棵树"。同一敏感项目的落盘文件若在 `repo_path`
#      之外（导出目录、临时目录…），不在本判据内 —— 这是卡面明确的方案边界；
#   ② `repo_path` 为空的敏感项目不产生前缀（没有可判定的树），其文件域覆盖为 0。


def _norm_path_sql(path_col):
    """SQL 侧路径归一化（只用于比较）：反斜杠→正斜杠、小写、去尾斜杠。"""
    return func.rtrim(func.lower(func.replace(path_col, "\\", "/")), "/")


def _normalized_prefixes(prefixes: Optional[list[str]]) -> list[str]:
    return sorted({p for p in (normalize_repo_path(x) for x in (prefixes or [])) if p})


def file_path_visible_clause(path_col, prefixes: Optional[list[str]]):
    """单列路径的可见条件：不在任何隐藏前缀之下（前缀集为空 ⇒ 恒真）。"""
    normalized = _normalized_prefixes(prefixes)
    if not normalized:
        return true()
    col = _norm_path_sql(path_col)
    conds = []
    for prefix in normalized:
        conds.append(col != prefix)
        # 路径段边界：等价于 `col LIKE prefix || '/%'`，但不用 LIKE（避开通配符坑）
        conds.append(func.substr(col, 1, len(prefix) + 1) != prefix + "/")
    return and_(*conds)


def file_path_hidden(path: Optional[str], prefixes: Optional[list[str]]) -> bool:
    """Python 侧单行判定（详情/预览/原文件 404 用）；与 SQL 条件同一归一化函数。"""
    normalized = _normalized_prefixes(prefixes)
    if not normalized:
        return False
    p = normalize_repo_path(path)
    if not p:
        return False
    return any(p == prefix or p.startswith(prefix + "/") for prefix in normalized)


def hidden_file_path_sql(path_expr: str) -> str:
    """原生 SQL 用的 `AND NOT EXISTS(前缀命中)` 片段（files.queue 的三段裸 SQL 聚合）。

    `path_expr` 是 SQL 里的列引用（如 `l.host_path`）；绑定参数名固定为
    `hidden_prefixes`（JSON 数组字符串，由 `hidden_prefixes_param()` 生成）。
    只留一个参数（而不是每个前缀两个 bind），是为了不撞 SQLite 的变量数上限
    （默认 999；文件行数可能上万）。
    """
    norm = "rtrim(lower(replace(%s,'\\','/')),'/')" % path_expr
    return (
        " AND NOT EXISTS ("
        "SELECT 1 FROM json_each(:hidden_prefixes) hp WHERE "
        "  %s = hp.value "
        "  OR substr(%s, 1, length(hp.value) + 1) = hp.value || '/'"
        ")" % (norm, norm)
    )


def hidden_prefixes_param(prefixes: Optional[list[str]]) -> str:
    """`hidden_file_path_sql` 的绑定参数值（JSON 数组字符串）。"""
    return json.dumps(_normalized_prefixes(prefixes))


async def hidden_repo_path_prefixes(db: AsyncSession) -> list[str]:
    """当前**隐藏项目**的 `repo_path` 归一化前缀集（敏感项目、路径非空）。

    每次请求现查一次（SQLite 本地、单表小）：不在进程级缓存项目敏感标记 ——
    标记会被在线 PATCH 改，缓存会把"刚被标记敏感"的项目泄漏一段时间
    （fail-open 的静默窗口，正是本仓最忌的形态）。
    """
    rows = (await db.execute(
        select(Project.repo_path).where(Project.sensitive.is_(True))
    )).scalars().all()
    return _normalized_prefixes([r for r in rows if r])


# ---------------------------------------------------------------------------
# 写闸（阶段 3）
#
# **唯一入口** `require_write_visible()`：把"目标归属哪张表"统一翻译成阶段 2 那套
# 单行可见性判据（`hidden_from_request` / `hidden_insight_ref` / `hidden_combo_ref` /
# `hidden_work_ref` / `hidden_job_ref` / `file_path_hidden`），任一命中 ⇒ **403**。
# 为什么不各端点各写一遍：写路径的归属形态比读路径杂（有的有 project_id、有的靠
# parent_ids、有的靠 payload.host_path），分散实现必然出现"列表挡了、写没挡"的双源漂移。
# ---------------------------------------------------------------------------


async def hidden_work_ref(db: AsyncSession, work, request=None) -> bool:
    """该工作项对本次身份是否不可见（与 `visible_work_clause()` **同一个**条件）。

    单行判定的实现是"带条件的单行查询"（不是 Python 侧重写判据）：列表隐藏、单条写
    却可见是阶段 2 复核点名的双源漂移形态，故这里刻意复用 SQL 条件本身。
    """
    if is_privileged_request(request):
        return False
    from app.models.work import WorkItem

    work_id = getattr(work, "id", None)
    if not work_id:
        return False
    prefixes = await hidden_repo_path_prefixes(db)
    row = await db.scalar(
        select(WorkItem.id)
        .where(WorkItem.id == work_id, visible_work_clause(file_prefixes=prefixes))
        .limit(1)
    )
    return row is None


async def hidden_job_ref(db: AsyncSession, job, request=None) -> bool:
    """该后台作业对本次身份是否不可见（与 `visible_job_clause()` 同一个条件）。"""
    if is_privileged_request(request):
        return False
    from app.models.job import Job

    job_id = getattr(job, "id", None)
    if not job_id:
        return False
    row = await db.scalar(
        select(Job.id).where(Job.id == job_id, visible_job_clause()).limit(1)
    )
    return row is None


async def hidden_file_ref(db: AsyncSession, host_path: Optional[str], request=None) -> bool:
    """该文件路径对本次身份是否不可见（与文件域读过滤**同一个**前缀判据）。"""
    if is_privileged_request(request):
        return False
    prefixes = await hidden_repo_path_prefixes(db)
    return file_path_hidden(host_path, prefixes)


def _forbidden_write():
    raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)


async def require_write_visible(
    db: AsyncSession,
    request=None,
    *,
    project_id: Optional[str] = None,
    project_ids: Optional[list] = None,
    note=None,
    note_ids: Optional[list] = None,
    insight=None,
    combo=None,
    work=None,
    job=None,
    host_path: Optional[str] = None,
) -> None:
    """**写闸唯一入口**：任一目标/归属指向隐藏资源 ⇒ 403（detail 是定值，不泄露存在性）。

    支持的归属形态（与阶段 2 读过滤一一对应）：

    | 关键字 | 归属判据 | 对应读过滤 |
    |---|---|---|
    | `project_id` | `projects.sensitive` | `visible_projects_clause` |
    | `project_ids` | 同上（逐个，跳过 None/空） | `visible_insight_clause` 的 related 路 |
    | `note` | `notes.project_id` | `visible_child_clause` |
    | `note_ids` | 同上（按 id 批量） | 任务/建议的 evidence 引用面 |
    | `insight` | target + related 项目 | `hidden_insight_ref` |
    | `combo` | `parent_ids` 传递闭包 | `hidden_combo_ref` |
    | `work` | target/payload 归属 + payload.host_path | `visible_work_clause` |
    | `job` | payload/result 归属 | `visible_job_clause` |
    | `host_path` | 敏感项目 `repo_path` 前缀 | `file_path_visible_clause` |

    特权身份直接放行（`is_privileged_request` fail-closed：**未配令牌时没人特权**）。
    调用方在**写库之前**调用（越早越好）：403 必须发生在任何字段改写/flush 之前。
    """
    if is_privileged_request(request):
        return
    if project_id and await hidden_project_ref(db, project_id):
        _forbidden_write()
    for pid in project_ids or ():
        if pid and await hidden_project_ref(db, pid):
            _forbidden_write()
    if note is not None and await hidden_project_ref(db, getattr(note, "project_id", None)):
        _forbidden_write()
    ids = [nid for nid in (note_ids or ()) if nid]
    if ids:
        from app.models.note import Note

        row = await db.scalar(
            select(Note.id)
            .where(Note.id.in_(ids), Note.project_id.in_(hidden_project_ids()))
            .limit(1)
        )
        if row is not None:
            _forbidden_write()
    if insight is not None and await hidden_insight_ref(db, insight, request):
        _forbidden_write()
    if combo is not None and await hidden_combo_ref(db, combo, request):
        _forbidden_write()
    if work is not None and await hidden_work_ref(db, work, request):
        _forbidden_write()
    if job is not None and await hidden_job_ref(db, job, request):
        _forbidden_write()
    if host_path and await hidden_file_ref(db, host_path, request):
        _forbidden_write()
