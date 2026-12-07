"""敏感隔离阶段 2：**路由分类门禁**（deny-by-default）。

总卡 267e64a4 / 用户裁决 R-20261122-06/07：A/B 两个 DSH 槽共用同一个 Tridea，
隔离必须在同一实例内按调用者身份完成。阶段 2 的硬要求之一是：

> 穷举所有 `GET /api/**`，每条必须出现在 `filtered` 或 `exempt` 清单里，漏一条即红。

本文件就是那道门禁（机制同 `test_business_write_boundary.py`）。它**不启动服务、
不连库**：只反射已注册路由 + 读端点源码，因此可以在任何环境下跑，也不会变成
"连不上所以跳过"的假绿。

## 三道断言

1. **分类完备**：注册的 GET 路由集合 **恰好等于** `FILTERED ∪ EXEMPT`（双向差集都断言）
   ⇒ 新增端点不分类 ⇒ 红；清单里写了不存在的路径 ⇒ 红（防拼写错误静默失效）。
2. **过滤真的接线**：每个 `filtered` 端点的函数源码里必须出现至少一个敏感过滤
   helper 的名字。这是"分类了但没接线"（比如只加了条件到 total 却漏了 items）的
   机械代理 —— 真正的行为证据在 `test_sensitivity_endpoints.py` 的泄漏/负向/特权对照。
3. **exempt 必须写理由**：每条 exempt 的理由非空、够具体、不含 TODO/占位词
   （"先跳过""以后再说"这类等于没分类）。

## 为什么用"源码出现 helper 名"而不是白名单端点列表

helper 名字是 `app/sensitivity.py` 的稳定 API 面；端点签名/参数名会随迭代变，但
"这个读端点有没有碰敏感判据"这件事必须能从代码上看出来 —— 漏接线的端点会红，
而不是等到有人拿普通身份请求才发现。
"""

from __future__ import annotations

import inspect

#: 需要按身份过滤的读端点（路径模板，与 FastAPI 注册的 `route.path` 逐字一致）。
FILTERED = {
    # ── 项目 / 任务（P0）─────────────────────────────────────────────────
    "/api/projects",
    "/api/projects/{project_id}",
    "/api/projects/{pid}/requirements",
    "/api/projects/{pid}/requirements/view",
    "/api/projects/{pid}/requirements/derived",
    "/api/requirements/derived/needs-review",
    "/api/tasks",
    "/api/tasks/stats",
    "/api/tasks/schedule/plan",
    "/api/tasks/{task_id}",
    "/api/tasks/{task_id}/steps",
    "/api/tasks/{task_id}/handoff",
    # ── 纸条 / 建议 / 谱系（P0）────────────────────────────────────────────
    "/api/notes",
    "/api/notes/summary",
    "/api/notes/{note_id}",
    "/api/insights",
    "/api/insights/{insight_id}/revisions",
    "/api/lineage",
    "/api/lineage/tree",
    "/api/lineage/branches",
    # ── 聚合（P0，最易漏）──────────────────────────────────────────────────
    "/api/activity",
    "/api/activity/latest",
    "/api/work",
    "/api/work/stats",
    "/api/search",
    "/api/settings/usage",
    # ── 方案 / 作业（P1）───────────────────────────────────────────────────
    "/api/ai/specs",
    "/api/ai/specs/reqpack",
    "/api/ai/specs/{spec_id}",
    "/api/ai/specs/{spec_id}/thread",
    "/api/jobs",
    "/api/jobs/{job_id}",
    # ── 组合（卡面允许豁免；本实现用 parent_ids → 父纸条 project_id 确定性过滤）──
    "/api/combos",
    "/api/combos/{combo_id}",
    # ── 文件域（卡面要求显式决策：按敏感项目 repo_path 前缀隐藏）──────────────
    "/api/files",
    "/api/files/tree",
    "/api/files/search",
    "/api/files/queue",
    "/api/files/dispose-queue",
    "/api/files/repos",
    "/api/files/approval-batches",
    "/api/files/approval-batches/{batch_id}/export",
    "/api/files/{location_id}",
    "/api/files/{location_id}/preview",
    "/api/files/{location_id}/raw",
}

#: 显式豁免（**必须**写理由；理由要能说服下一个读代码的人"为什么这里没有业务数据"）。
EXEMPT = {
    "/api/health": (
        "健康探测：只回 app 名 / db 状态 / github_token_configured 布尔。"
        "无任何业务行数据，也不按项目聚合。"
    ),
    "/api/health/live": (
        "进程存活探测：不访问库、文件或后台线程，只回 alive 布尔。无业务数据。"
    ),
    "/api/health/ready": (
        "就绪探测：只回最近一次真实 SQL 读取的证据（db state/why），无业务行数据。"
    ),
    "/api/agent/policy": (
        "静态机读契约：authorized_actions / settlement / counters / 错误码 / 版本号"
        "等**常量**段 + 生效配置（binding 的开关名与白名单大小）。不含任何行数据、"
        "不含项目标识。"
    ),
    "/api/agent/status": (
        "写者租约状态：只有 holder / TTL / epoch 这些机器级协调字段，"
        "与项目/任务/纸条的行数据无关。"
    ),
    "/api/settings/schedule": (
        "机器级调度配置：provider 地址 + 掩码 hint + 布尔/间隔等开关；"
        "不按项目聚合，不含任何项目行数据（凭据只回尾 4 位 hint，不回原文）。"
    ),
    "/api/files/roots": (
        "机器级扫描根配置：host_root / include_glob / exclude_glob / enabled。"
        "敏感项目在文件域的过滤判据是 **projects.repo_path 前缀**（由 FILTERED 的"
        "文件端点各自执行）；扫描根本身是机器路径配置，不聚合任何文件行或项目行。"
        "**残留（显式记录，不静默）**：若有人把扫描根直接设在某个敏感项目目录内，"
        "本端点会露出该目录路径 —— 扫描根是管理员配置面（当前唯一根 = X:/Workspace/temp，"
        "与项目 repo_path 不重叠），把配置面也纳入判据留阶段 3。"
    ),
    "/api/files/runs": (
        "扫描运行遥测：root_id + 计数/时间/错误摘要。无 host_path、无正文、"
        "无项目关联 —— 只描述「机器扫了多少」，不描述「扫到了谁」。"
        "**残留（显式记录）**：error_message 是扫描器自由文本，理论上可能带一条失败路径；"
        "它没有项目映射，内容级判定属阶段 3。"
    ),
    "/api/files/path-rules": (
        "机器级处置规则：root_id + rel_dir_prefix + name_pattern + verdict。"
        "rel_dir_prefix 是**相对扫描根的目录模式**，不是项目标识；本表不含"
        "host_path / 正文 / 项目外键。按目录名反推项目属于内容级判定（阶段 3）。"
        "**残留（显式记录）**：规则若恰好落在敏感项目目录内，目录名会露出 —— "
        "但规则是人工配置的模式串，且当前无任何规则指向项目目录。"
    ),
    "/api/issues": (
        "外部 issue 台账快照（Hindsight 索引 JSON 文件，非 tridea 业务表）：无 projects "
        "外键，项目归属是自由文本 projects[]（人随手写的名称级、无权威映射）。"
        "按名字做应用层匹配会两向出错（漏隐藏 / 误隐藏普通项目）⇒ 内容级归属留在"
        "阶段 3 由索引生成器落项目键。返回内容为 issue 标题/理由，不是 tridea 行数据。"
    ),
}

#: "过滤真的接线"的机械代理：端点源码里必须出现至少一个 helper 名。
#: （helper 定义与语义见 `app/sensitivity.py`；这里只认名字，不认调用形态 ——
#:  条件可能是 `if not p:` 包着、也可能传 `privileged=`，都是接线。）
_WIRING_MARKERS = (
    "is_privileged_request",
    "visible_projects_clause",
    "visible_child_clause",
    "visible_activity_clause",
    "visible_insight_clause",
    "visible_combo_clause",
    "visible_work_clause",
    "visible_job_clause",
    "hidden_from_request",
    "hidden_insight_ref",
    "hidden_combo_ref",
    "get_visible_project_or_404",
    "file_path_visible_clause",
    "file_path_hidden",
    "hidden_repo_path_prefixes",
    "hidden_file_path_sql",
    "hidden_prefixes_param",
)

#: exempt 理由里的占位词：出现即视为"没有真正分类"。
_PLACEHOLDER_WORDS = ("TODO", "FIXME", "以后再说", "先跳过", "待定", "不知道")


def _api_get_routes():
    """(path, endpoint, methods) —— 与业务写边界门禁用同一个遍历方式。

    FastAPI 的 `include_router` 可能是惰性的（APIRoute 存在 `original_router`），
    两种形态都要递归进去，否则会漏掉整棵 router（那正是"假绿"的来源）。
    """
    from app.main import app

    def api_routes(router):
        for route in router.routes:
            if hasattr(route, "dependant"):
                yield route
            elif hasattr(route, "original_router"):
                yield from api_routes(route.original_router)

    return {
        route.path: route
        for route in api_routes(app)
        if route.path.startswith("/api/") and "GET" in (route.methods or set())
    }


def test_every_get_api_route_is_classified():
    """**deny-by-default**：注册的每个 `GET /api/**` 都必须在 filtered 或 exempt 里。"""
    registered = set(_api_get_routes())
    classified = FILTERED | set(EXEMPT)
    assert registered == classified, {
        "missing_classification": sorted(registered - classified),
        "stale_classification": sorted(classified - registered),
    }
    # 数量钉死 + 双集不相交（数字变化 = 有人加/删了读端点，必须重新过分类）
    assert len(registered) == 55, len(registered)
    assert len(FILTERED) == 45, len(FILTERED)
    assert len(EXEMPT) == 10, len(EXEMPT)
    assert not (FILTERED & set(EXEMPT)), sorted(FILTERED & set(EXEMPT))


def test_every_exempt_has_a_specific_reason():
    """exempt 不是"免死金牌"：每条都必须写清"为什么这里没有业务数据"。"""
    for path, reason in EXEMPT.items():
        assert isinstance(reason, str) and reason.strip(), f"{path}: 理由为空"
        assert len(reason.strip()) >= 30, f"{path}: 理由太短，等于没写（{reason!r}）"
        for word in _PLACEHOLDER_WORDS:
            assert word not in reason, f"{path}: 理由含占位词 {word!r}（等于没分类）"


def test_every_filtered_route_wires_a_sensitivity_helper():
    """分类了但没接线 ⇒ 红：端点源码里必须出现 `app/sensitivity.py` 的 helper 名。"""
    routes = _api_get_routes()
    missing = []
    for path in sorted(FILTERED):
        route = routes[path]
        try:
            source = inspect.getsource(route.endpoint)
        except (OSError, TypeError) as exc:  # 极端环境拿不到源码 ⇒ 不能当通过
            missing.append((path, f"<source unavailable: {exc}>"))
            continue
        if not any(marker in source for marker in _WIRING_MARKERS):
            missing.append((path, "no sensitivity helper in endpoint source"))
    assert not missing, missing


def test_exempt_routes_are_static_or_machine_level():
    """exempt 的**类别**约束（防止有人把业务端点塞进 exempt）：

    exempt 端点必须落在"健康/契约/机器配置/外部索引"这几类路径前缀里 —— 业务域
    （projects/tasks/notes/insights/lineage/activity/work/search/ai/jobs/combos/files 行数据）
    只能走 filtered，不能用 exempt 逃门禁。
    """
    _ALLOWED_PREFIXES = (
        "/api/health",
        "/api/agent/policy",
        "/api/agent/status",
        "/api/settings/schedule",
        "/api/files/roots",
        "/api/files/runs",
        "/api/files/path-rules",
        "/api/issues",
    )
    unexpected = [
        path for path in EXEMPT
        if not any(path == prefix or path.startswith(prefix + "/") for prefix in _ALLOWED_PREFIXES)
    ]
    assert not unexpected, f"这些路径不属于可豁免类别：{unexpected}"