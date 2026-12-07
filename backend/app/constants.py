"""P1 taskboard 共享常量（策划栏复审要求：单一来源）。

models / schemas / api 一律从这里 import，禁止各处字面量重复。
前端暂无法直接消费 Python 常量，TasksPage/ProjectsPage 中的同名列表
为受控副本——修改本文件时必须同步前端，P2 起 API 可考虑下发枚举。
"""

# tasks.status 白名单（v4.0 方案 §2.1）
TASK_STATUSES = ["inbox", "planned", "doing", "done", "dropped"]
TASK_STATUS_DEFAULT = "inbox"

# projects.status 白名单（v4.0 方案 §2.1）
PROJECT_STATUSES = ["active", "developing", "stable", "idle", "blocked", "archived"]
PROJECT_STATUS_DEFAULT = "active"

# insights.risk_level 白名单（P3 启用，先随 task.risk_level 落地）
RISK_LEVELS = ["low", "medium", "high"]
RISK_LEVEL_DEFAULT = "low"

# priority：int 直接映射 P0-P3（0=P0 最高，3=P3 最低）。
# 默认 3 = 最低优先级，避免"新建任务默认最高优先级"的语义 bug（§11 #2）。
PRIORITY_MIN = 0
PRIORITY_MAX = 3
PRIORITY_DEFAULT = 3

# 列表分页单页上限（api 层 min(size, ...) 强制）
PAGE_SIZE_MAX = 200

# 排期铁律（v4.0 §11 #8③）：done/dropped 为终态，退出排期计算
TASK_STATUS_TERMINAL = ["done", "dropped"]

# 方案状态统一使用展示层可识别的词表；ingest 成品归 verified，保留 superseded 历史。
SPEC_STATUSES: list[str] = ["draft", "needs_revision", "verified", "superseded"]

#: ingest 路径的落库状态（**取代原硬编码 `"done"`**）。
#: 语义：ingest 进来的方案是"用户/agent 已确认并写入"的成品 ⇒ 与 `_status_for_score` 高分档同义。
SPEC_STATUS_DEFAULT = "verified"

# 合法迁移表由端点和 policy 共用。同值自转放行；离开终态需要理由与留痕；非法组合返回422。
TASK_TRANSITIONS: dict[str, list[str]] = {
    "inbox": ["planned", "doing", "dropped"],
    "planned": ["inbox", "doing", "dropped"],
    "doing": ["inbox", "planned", "dropped"],
    "done": ["inbox", "planned", "doing", "dropped"],
    "dropped": ["inbox", "planned", "doing"],
}

# 缺失 actor 不冒充 human：默认记 unattributed，也可配置为 reject。
# 环境变量优先，空值使用默认；非法配置启动失败。policy 同时报告生效值与来源。
MISSING_ACTOR_POLICY_ENV_NAMES = ("TRIDEA_MISSING_ACTOR_POLICY", "MISSING_ACTOR_POLICY")
MISSING_ACTOR_POLICY_VALUES = ("unattributed", "reject")
_MISSING_ACTOR_POLICY_DEFAULT = "unattributed"


def _resolve_missing_actor_policy() -> tuple[str, str]:
    """返回 `(生效值, 来源)`。**非法 env ⇒ 抛错（响亮失败）**。

    为什么非法值必须炸而不是回落默认：读者设了 `reject` 却拼成 `Rejec` 时，
    静默回落会让调用方以为开了闸、实际没开，因此非法配置必须明确失败。
    """
    import os

    for name in MISSING_ACTOR_POLICY_ENV_NAMES:
        raw_value = os.environ.get(name)
        if raw_value is None or raw_value.strip() == "":
            continue
        v = raw_value.strip()
        if v not in MISSING_ACTOR_POLICY_VALUES:
            raise RuntimeError(
                f"环境变量 {name}={raw_value!r} 非法：只接受 {list(MISSING_ACTOR_POLICY_VALUES)}"
                f"（大小写敏感）。**拒绝启动** —— 静默回落会让你以为闸门开了、其实没开。"
            )
        return v, f"env:{name}"
    return _MISSING_ACTOR_POLICY_DEFAULT, "default"


MISSING_ACTOR_POLICY, MISSING_ACTOR_POLICY_SOURCE = _resolve_missing_actor_policy()
#: 缺身份时记的 actor。**不是 human**（那是"冒充"）；用它是为了让"漏身份"在库里**一眼可查**。
UNATTRIBUTED_ACTOR = "unattributed"

# ── actor 绑定令牌：三模式 + 白名单 ──────────────────────────────────────────
#
# Actor binding can be introduced incrementally: off, warn, then enforce.
# Configuration is read at startup; use synthetic names in examples.
# TRIDEA_ACTOR_ALLOWLIST example: "agent:demo-owner,agent:demo-reviewer,human"
#
# ⚠️ **非法值一律启动即失败**（与 MISSING_ACTOR_POLICY 同一配置边界）：
#   读者把 enforce 拼成 `Enforce` / 白名单里多打一个逗号 / mode 开了却忘配白名单 ——
#   静默回落 = **他以为闸门开了、其实没开**（或反之，把生产写全废掉）。
#   所以：mode 三值外 ⇒ ValueError；空白名单 + mode≠off ⇒ ValueError；非法条目 ⇒ ValueError。
ACTOR_BINDING_MODE_ENV = "TRIDEA_ACTOR_BINDING_MODE"
ACTOR_ALLOWLIST_ENV = "TRIDEA_ACTOR_ALLOWLIST"
TOKEN_ACTOR_ENV = "TRIDEA_TOKEN_ACTOR"

#: 三模式的值域。**off 是默认**：绝大多数部署（含未配 TRIDEA_TOKEN 的开放模式）不受影响。
ACTOR_BINDING_MODES = ("off", "warn", "enforce")
ACTOR_BINDING_MODE_DEFAULT = "off"

#: 白名单为空 + mode≠off 时的报错理由（**不是**"允许拒绝所有写"——那几乎必然是配置错误）。
ACTOR_ALLOWLIST_EMPTY_REASON = (
    "白名单为空等于拒绝所有写，几乎必然是配置错误"
    "（你要么忘配 " + ACTOR_ALLOWLIST_ENV + "，要么多打了一个逗号）"
)

#: 离开终态（重开）必须带的理由字段（body 里的键名，按顺序取第一个非空的）。
#: 同时接受既有通用理由通道 `override_reason` —— 这样 **CLI 今天就能重开**
#: （`task update <id> --status inbox --override-reason '误结算纠正'`），不必改 CLI。
TASK_REOPEN_REASON_FIELDS = ["reopen_reason", "override_reason"]

# lineage_nodes.node_type 白名单（v4.0 P2 谱系基础：写节点只发生在四种时刻，
# 见 §2.4「写入时机」。P2 仅 promote/complete 有写入方；adopt/reject 待 P3 insights 落地）。
# "revise"：建议的原地迭代也是决策（改方向必须留理由），
# 唯一写入方是 POST /api/insights/{id}/revise。
# ⚠️ 受控副本：前端另有一份同名清单，改这里必须同步前端。
LINEAGE_NODE_TYPES = ["promote", "complete", "adopt", "reject", "fork", "revise"]

# 谱系节点 status 的**可写入值域**（PATCH /api/lineage/{id} 的白名单）。
#
# 本常量由 `constants` 提供，使 policy 只需组装引用而不复制值域。
# `api/lineage.py` 引用本文件（**不保留第二份**），
# `policy.states.lineage.status_values` 直接引用同一对象。
#
# ⚠️ **别把它和 `NODE_TYPE_STATUS` 合并**：
#   · `LINEAGE_STATUSES`（本节）= **值域**：调用方能 PATCH 进去的合法 status 集合；
#   · `NODE_TYPE_STATUS`（见 `services/lineage.py`）= **推导**：node_type → 默认 status 的映射。
#   两者值面不同（前者 6 值含 suggested/merged/parked，后者是 6 个 node_type 各自的落点），
#   合并会让"能写什么"与"自动落成什么"绑死，改一边必崩另一边。
LINEAGE_STATUSES = ("active", "adopted", "rejected", "parked", "suggested", "merged")

# 四个谱系**写端点**各自接受的 query 参数名。
#
# 为什么要一张名单：修前 `PATCH /api/lineage/{id}?branch_lable=X`（拼错）返回 **200 而什么都没改**
# —— 与"body 拼错字段名静默成功"是同一个坑的另一半。现在未列名的 query 参数一律 **422**，
# 所以这张名单就是**契约的一部分**：它同时被
#   ① `api/lineage.py` 的判据  ② `policy.states.lineage.write_contract.param_forms`
#   ③ 测试（四端点覆盖 + 负向用例）  引用，避免"端点能收什么"与"契约说能收什么"漂移。
#
# body 侧的未知字段仍由 pydantic `extra="forbid"` 把关（不在这张表里）。
# ⚠️ 值用 **list 不用 tuple**：本对象会被 `policy` 原样引用并**经 HTTP JSON 序列化**出去，
# 而 JSON 没有 tuple（会变 list）⇒ 用 tuple 会让"进程内常量"与"端点返回值"不相等，
# 把本仓既有的两条逐字 parity 用例判红（实测：test_t54_policy / test_t54_cli_settlement）。
# 契约要能在**线上那一侧**逐字复现，所以选 JSON 唯一的形态。
LINEAGE_WRITE_PARAM_NAMES: dict[str, list[str]] = {
    # PATCH /api/lineage/{id}：三个元数据字段（body/query 双形态，body 优先）
    "patch": ["status", "branch_label", "title"],
    # POST /{id}/fork：note + actor 必填（二选一形态），title / branch_label 可选
    "fork": ["note", "actor", "title", "branch_label"],
    # POST /{id}/revive：note + actor 必填（新节点的 label 由父节点派生，不接受入参）
    "revive": ["note", "actor"],
    # POST /{id}/merge：同上
    "merge": ["note", "actor"],
}

# 分支为分支根及非主线连通块，读时派生；API 以此共享契约组装响应。

# `lineage_nodes.branch_label` 列宽（`models/lineage.py:41` VARCHAR(20)）。
# ⚠️ **实测结论（本仓库类型下必须显式截断）**：SQLite（3.53.1，本仓只用
# `sqlite+aiosqlite`，见 `database.py:26`）**既不截断也不报错** —— 向 VARCHAR(20)
# 写入 30 字符后原样读回 30 字符（无 CHECK 约束，列宽纯属声明）。
# 也就是说"列宽"在本库上不构成防线，唯一防线是写入侧显式截断。
# （对照：Postgres 会抛 22001 string_data_right_truncation —— 本仓不适用。）
BRANCH_LABEL_MAX = 20
# `lineage_nodes.title` 列宽（`models/lineage.py:40` VARCHAR(200)），同条款同结论。
LINEAGE_TITLE_MAX = 200

# 分支 kind（§4.2）：由分支根的 node_type + actor 派生，**不是新列**。
# - rejected            ：人（或其它 actor）主动否掉
# - upstream_superseded ：上游检查自动取代（actor == upstream_jobs.UPSTREAM_INSIGHT_WRITER）
# - fork                ：fork 端点分叉出的候选
# - revive              ：revive 端点复活出的新枝（写入侧 node_type='promote'）
LINEAGE_BRANCH_KINDS = ["rejected", "fork", "revive", "upstream_superseded"]

# 分支"未收敛原因"枚举（§4.2，6 枚）。**只在分支存在 open 节点时按原因归类**，
# 例外是 mainline_leak_suspect（正交哨兵，见 §1.4 / §6.1 A9）。
LINEAGE_UNCONVERGED_REASONS = [
    "no_terminal_node",     # 分支里一个终结节点都没有
    "active_decision",      # 存在 status=active 的非 complete 节点（决策还没落）
    "suggested_unforked",   # 存在 status=suggested 的候选未被处置
    "open_task",            # 存在 complete 节点，但其源任务不在 done/dropped
    "rejected_unmerged",    # 被否但既未合并回主线也未标记放弃（保留值，见 api/lineage.py）
    "mainline_leak_suspect",# 分支里混进了主线语义的 complete 节点（N2 泄漏哨兵）
]

# 谱系写契约由 policy 原样引用，端点与逐字 parity 测试共用。
LINEAGE_WRITE_CONTRACT: dict[str, object] = {
    # ① 参数形态：JSON body 与 query **双通道**，body 优先
    "endpoints": {
        "patch": "PATCH /api/lineage/{node_id}",
        "fork": "POST /api/lineage/{node_id}/fork",
        "revive": "POST /api/lineage/{node_id}/revive",
        "merge": "POST /api/lineage/{node_id}/merge",
    },
    "param_forms": {
        "accepted": ["json_body", "query"],
        "precedence": "json_body",
        "fallback": "query",
        "rule": "同名字段 JSON body 优先，未给则回退 query；"
                "**query 不是唯一形态**（E1 前是 —— 发 body 会 200 且静默无写入）",
        "unknown_body_field": "422",
        "unknown_body_field_rule": "body 里的未知字段一律 422 明确拒绝（不静默忽略）；"
                                   "拼错字段名因此不再“看起来成功”",
        "body_optional": True,
        "null_body_ok": "空 body / null body 视为未提供（前端 axios 形态：api.patch(url, null, {params})）",
        # query 侧与 body 侧同样明确拒绝未知参数。
        # 修前实测：`PATCH /api/lineage/{id}?branch_lable=X`（拼错）→ **200 且什么都没改**，
        # 与 body 拼错是同一个坑的另一半。现在未声明的 query 键一律 422。
        "unknown_query_param": "422",
        "unknown_query_param_rule": "query 里出现未声明的参数名一律 422（不静默忽略）；"
                                    "拼错参数名因此与拼错 body 字段同样会响亮失败、不再看起来成功",
        # 每个端点**接受哪些 query 名字**（单一来源 = 本文件的 LINEAGE_WRITE_PARAM_NAMES，
        # 端点判据与测试都引用它 ⇒ "端点能收什么"与"契约说能收什么"不可能漂移）
        "query_param_names": LINEAGE_WRITE_PARAM_NAMES,
    },
    # ② 两个上限 + 超长处理：**静默截断，不 422**
    "limits": {
        "branch_label": BRANCH_LABEL_MAX,
        "title": LINEAGE_TITLE_MAX,
    },
    "on_over_limit": {
        "behavior": "truncate",
        "status_code": 200,
        "rule": "超长**静默截断**到上限（不报错）：与 dismiss / upstream supersede 两条"
                "写入路径同口径；列宽在本仓库类型（SQLite）下既不截断也不报错，"
                "写入侧截断是唯一防线（见 BRANCH_LABEL_MAX 注释的实测）",
        "response": "响应回**真正落库的值**（调用方可据此自检，不必再猜）",
    },
    # ③ 唯一化：同 root 内 branch_label 唯一，且唯一化结果仍 ≤ 上限
    "uniqueness": {
        "field": "branch_label",
        "scope": "root_id",
        "rule": "同 root 内 label 冲突时追加序号（A → A2 → A3…），避免前端按 label 分泳道时"
                "两条分支挤进同一条泳道（契约文档 L3 雷1「泳道坍缩」）",
        "result_within_limit": True,
        "result_within_limit_rule": "唯一化结果仍保证 ≤ limits.branch_label："
                                    "序号会撑破上限时**保留序号、回缩 base**"
                                    "（20 个 A 撞名 → 19A + '2'），而不是放任超限",
        "replay_is_idempotent": "重复写同一个值不触发唯一化（不会把自己顶成 A2）；"
                                "空串 = 清空 label",
    },
    "derived_fields_rejected": {
        "endpoints": ["POST /api/lineage/{node_id}/revive", "POST /api/lineage/{node_id}/merge"],
        "fields": ["title", "branch_label"],
        "status_code": 422,
        "rule": "这两个端点的 title/branch_label 由父节点/分支名派生，不接受传入 —— "
                "显式 422 而不是“收了不用”（后者同样属于“200 但其实没生效”）",
    },
}

# insights.kind 白名单（v4.0 P3 自优化建议卡，§2.1）
#
# suggestion 用于融合产物产生的优化建议，复用 evidence 引用与既有决策/转任务路径。
# 对外 kind 值在前端有受控副本，新增合法值需要同步展示词表。
INSIGHT_KINDS = ["optimize", "overlap", "merge", "redirect", "risk", "suggestion"]
INSIGHT_KIND_DEFAULT = "optimize"

# insights.state 白名单（v4.0 P3，§2.1）
INSIGHT_STATES = ["new", "adopted", "snoozed", "dismissed"]
INSIGHT_STATE_DEFAULT = "new"

# work_items.status 白名单（v4.0 P3 工作队列，§5.3.5）。
# 注意：conflict/dead_letter 是 work 队列项状态，不是 tasks 表状态（§5.3.12 前置澄清）
WORK_STATUSES = ["pending", "running", "done", "failed", "dead_letter", "conflict"]
WORK_STATUS_DEFAULT = "pending"

# 租约 TTL（秒）。work claim 领取制租约、writer lease 写者租约均默认 300s（§5.3.4/§5.3.5/§5.3.11）
WORK_LEASE_TTL = 300
WRITER_LEASE_TTL = 300
# 租约 TTL 有显式上界；越界应拒绝，避免过长租约阻碍接管。
MAX_LEASE_TTL = 7200

# work 连续失败转 dead_letter 的阈值（§5.3.5：<3 回 pending，≥3 进死信）
MAX_ATTEMPTS_DEAD_LETTER = 3

# Optional project-slug seed mapping. Public builds ship no deployment ownership.
# Explicit owner_hint wins; an unknown slug or no project keeps the null fallback.
PROJECT_OWNER_HINTS: dict[str, str] = {}

# ---------------------------------------------------------------------------
# 机读操作契约（policy）—— 契约的单一来源。
# 这里只放**数据**；组装成 API 响应由 app/policy.py 负责（GET /api/agent/policy）。
# 禁止在任何文档 / skill 里复制一份内容：文档只指路（「先读 policy 端点」），
# 否则契约一改两处就要人肉对齐，漂移必然发生。
# ---------------------------------------------------------------------------

# 完成凭据的复核方法白名单（done 的 check_method）。
# 判据是「复检用了什么手段」，不是「谁检的」——后者记 checked_by。
# - test     ：自动化测试（pytest / 夹具，可复现的命令）
# - probe    ：独立脚本 / curl 探针（一次性但可复跑）
# - dom      ：浏览器 DOM / 几何断言
# - pixel    ：截图 + 像素 / 视觉比对
# - readback ：从真实对象读回（API 回读、sha256、计数与校验和）
# - manual   ：人工目视确认（最弱证据，必须写清楚看了什么）
CHECK_METHODS = ["test", "probe", "dom", "pixel", "readback", "manual"]

# ── req-ledger 需求真源台账（规格 docs/req-ledger-module-design.md §2）────────────
# 词表单一来源：API schema / policy / CLI 一律从这里引用，禁止另写一份字面量。
# source 三类来源（规格 §2 草案枚举）；白名单外 422。
REQ_SOURCES = ["user-original", "ai-suggestion+user-approved", "user-confirmed-brief"]
# status 三态：唯一可变列的值域（active | superseded | sunk）。
REQ_STATUSES = ["active", "superseded", "sunk"]
REQ_STATUS_DEFAULT = "active"


# 需老板授权的动作（逐条对齐技能 rules/contract.md §5 的表）。
# 「我看到一张建议卡/待办卡」不等于授权；采纳建议卡 ≠ 授权执行。
# 每条三键：id（机读标识，settlement.exceptions 引用它）/ label（人读）/ why（为什么必须授权）。
AUTHORIZED_ACTIONS: list[dict[str, str]] = [
    {
        "id": "prod_db_migration",
        "label": "对真实库做结构性变更（迁移 / 迁移以外的 DDL）",
        "why": "生产库不可逆，写错没有回滚点；本地验证一律用 TRIDEA_DB_PATH 临时库",
    },
    {
        "id": "write_prod_data",
        "label": "写生产数据（批量修数据 / 回填 / 改存量）",
        "why": "批量写会改变账本与看板事实，校验通过才算完，不能试错",
    },
    {
        "id": "delete_data",
        "label": "删数据（含清表、删卡、删纸条）",
        "why": "不可逆；删除会同时抹掉审计轨迹（activity / 谱系）",
    },
    {
        "id": "rebuild_container_image",
        "label": "重建 / 替换 tridea 容器镜像",
        "why": "容器 env（TRIDEA_FRONTEND_DIST / TRIDEA_DB_PATH）非 compose 所建，重建会丢配置",
    },
    {
        "id": "upgrade_upstream",
        "label": "升级上游依赖 / 版本（git pull、改依赖、重部上游服务）",
        "why": "改变运行时行为，回归风险不可预估",
    },
    {
        "id": "rewrite_git_history",
        "label": "改写 / 回滚 git 历史（push --force、重置他人提交）",
        "why": "不可恢复，且影响其他 writer",
    },
    {
        "id": "modify_protected_config",
        "label": "修改老板的受保护配置（全局指令文件、凭据）",
        "why": "越权面最大；发现自己需要改，说明该停下来问，而不是绕",
    },
]

# 结算须有非实现者的独立复检与证据；失败先定位，不带着分歧结算。
SETTLEMENT_POLICY: dict[str, object] = {
    # 二次检测不能由实现者本人自证。
    "name": "二次检测 → 自动结算",
    "outcome": "二次检测通过 ⇒ 直接结算（把卡置 done），不需要老板确认、不上浮；报告里附证据即可",
    "who": "非实现者：能派子代理就派子代理，否则主代理用独立方法复检（作者自证不算）",
    # 怎么检：独立方法 + 可复现证据 + 负向与边界路径 + 零写入复核。
    "method": [
        "按契约独立编写夹具 / 脚本（不看实现细节），独立复跑",
        "对真实对象做读回实测；生产对象只走零写入路径",
        "独立测量而非目视：DOM 断言 / 像素比对 / sha256 / 计数与校验和",
        "必须覆盖负向路径（404 / 409 / 422）与边界（空值、终态、超限夹取）",
        "必须做零写入复核：探测完再查一次库，确认没留痕",
        "判据：证据能答出「哪条断言、什么输出、哪次运行」；答不出就是没验",
    ],
    # 不通过时怎么办：先查清再结算，必要时才升级（不默认上浮给老板）。
    "on_fail": "不结算：先查清是「实现错」还是「检测写错」（改完重测）；查不清再升级给老板",
    # 二次检测不能替代的授权动作（= AUTHORIZED_ACTIONS 的 id）。
    "exceptions": [a["id"] for a in AUTHORIZED_ACTIONS],

    # 自审与独立复核分层属于公开契约；下述 self_audit 例外当前未实现、不生效。
    # 实际结算判定由 tasks_ext 执行；登记设计意图不会启用例外或改变默认开关。
    "self_audit": {
        "name": "自审（Tier 1）",
        "enforced": False,
        "status": "not_implemented",
        "status_note": (
            '**本段描述的规则当前不生效**：硬档实现无条件拒绝 checked_by == 实现者，不区分方法、证据或路径。when / rule / never_allowed 仅为设计意图；Tier 1 例外保持未实现。creator 不得担任复核人的独立硬闸仍然有效。'
        ),
        "when": "[设计意图·未生效] 非授权动作 且 write_scopes 全在非运行时路径 且 check_method ∈ {test,probe,readback,dom,pixel} 且 check_evidence 非空",
        "rule": "[设计意图·未生效] 满足 ⇒ 允许 checked_by == 实现者；必须在 done detail 留 self_audit=true + check_evidence",
        "never_allowed": "[设计意图·未生效] 实现者 == 开卡人 的卡一律不得走自审（防自己开卡自己秒过）",
        # ⚠️ **但这一条其实是被实现的**（只是不属于 Tier1 例外）—— 如实区分，
        #    别让读者以为整段都是空的。
        "partially_enforced": (
            "**其中「开卡人不得做复核人」已由硬闸实现**（`_validate_second_check` 里"
            "`checked_by == 开卡人 ⇒ 422` 那条，与 Tier 1 例外**互相独立**）。"
            "⇒ 本段**不是整段为空**：例外机制没做，但那条禁止做了。"
        ),
    },
    "independent_required": {
        "name": "独立复核（Tier 2）",
        "triggers": [
            "risk_level == high",
            "write_scopes 触达契约面（app/policy.py|app/constants.py|app/api/**|alembic/**|Dockerfile|compose.yml）",
            "同一变更触达 CLI/HTTP/UI 中 >=2 个入口",
            "check_method == manual 且无证据引用",
        ],
        "rule": "checked_by 必须 != 实现者 且 != 开卡人（开卡人 = activity 里 action=create 的首条 actor，**不是** tasks.source，后者可被 PATCH 改写）",
        # 实现者需要确定的锚点，结算者不能无条件加入；各消费位置单独登记其集合。
        "actor_anchors": {
            "creator": ("开卡人 = activity 里 action=create 的**首条** actor；**不是** tasks.source"
                        "（后者可被 PATCH 改写）"),
            "implementer": ("实现者 = 三者取并：① activity 里最早一条 to_status='doing' 的 actor（账本锚点）；"
                            "② tasks.owner_hint（归属列）；③ 开卡人。"),
            # gate 用账本、owner_hint、prior_done_by，另有独立 creator 检查。
            # card 用账本、owner_hint、creator。gate 空集合时用 by fail-closed 兜底。
            # 两处集合没有统一，此说明不改变现有校验或状态。
            "anchor_sets_by_site": {
                "gate": ("闸门 = {账本锚点, owner_hint, prior_done_by}；另有**独立的**开卡人检查；"
                         "集合为空时 fail-closed 用 `by` 兜底"),
                "card_face": "卡面 = {账本锚点, owner_hint, 开卡人}",
                "difference": "闸门无「开卡人」（它另有一条独立检查）、卡面无 `prior_done_by`",
            },
            "anchor_sets_differ_impact": ('checked_by 命中 prior_done_by 而未命中其它锚点时，闸门仍返回 422，拒绝写入并保留 doing。两处集合未统一；此差集使闸门更严格，不会让一张已完成结算的卡在两处得到相反结论。'),
            "implementer_excludes": ('**结算者 by 不是实现者**：本次请求调用者 by **不得无条件**并入实现者集合，否则 by == checked_by 的正常结算会被误拒。'),
            "why_excludes": ('把结算者视为实现者，会让复核者自己调用 done 的标准形态 by == checked_by 在闸门恒被拒，或在卡面恒判同源。结算身份与实现者锚点应分别解释。'),
            "known_limit": ('旧卡缺少 doing 账本锚点时会回落到 owner_hint；该列可被 PATCH 改写，因此此路径仍可被绕过。这里记录既有局限，不构成身份独立或已修复的保证。'),
        },
    },
    # 登记实际已生效的结算硬闸与默认开关。
    "enforcement": {
        "switch": "TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK",
        "default": False,
        "behavior_when_on": "不带 checked_by/check_method 的 done → 200（unchecked，进「待复核」）；带凭据时：缺一 → 422；checked_by == 实现者 → 422；checked_by == 开卡人 → 422",
        "note": ("默认关是刻意设计（见 app/api/tasks_ext.py 的 _second_check_required 注释）；"
                 "开关只约束「带凭据直接结算」；无论开关，缺凭据的 done 都落 unchecked"
                 "（完工待复核，由 POST /review 独立复核）。"),
        # 硬档不支持 Tier 1 例外，同源复核仍被拒绝；保持未实现状态。
        "tier1_self_audit_when_on": "not_implemented  # 开闸时 Tier-1 自审不可达（实现只认独立复核）；保持未实现",
    },
    # 自动演化记录流程与不可改写的作者锚点，不替代授权或独立复核。
    "self_evolution": {
        "loop": [
            "发现（任意 agent）",
            "自动开卡（source=发现者）",
            "认领/修复",
            "自审（Tier 1）或独立复核（Tier 2）",
            "自动结算",
        ],
        "anchors": {
            # 反自证的锚点：必须用**不可改写**的那一个。
            "author_of_record": "activity_log 里该卡 action=create 的首条 actor（不可改写）",
            "not_author_of_record": "tasks.source（可被 PATCH 改写 —— 实测过，不得作为判据）",
        },
        "forbid_self_approve": "开卡人 == 实现者 的卡必须独立复核",
    },
}

# 巡逻计数的含义与来源；客户端应先读取契约再解释数字。
COUNTER_SEMANTICS: dict[str, dict[str, object]] = {
    "WORK": {
        "meaning": "整理工作队列里 status == 'pending' 的条数（待领取）",
        "unit": "count",
        "source": "GET /api/work?limit=200",
    },
    "INBOX": {
        "meaning": "任务卡里 status == 'inbox' 的条数（新卡未分流）",
        "unit": "count",
        "source": "GET /api/tasks?size=200",
    },
    "INSIGHTS": {
        "meaning": "建议卡里 state == 'new' 的条数（待裁决）",
        "unit": "count",
        "source": "GET /api/insights?size=200",
    },
    "NOTES": {
        "meaning": "活跃纸条里没有任何任务以 source=note:<id> 引用的条数（未处理的输入）",
        "unit": "count",
        "source": "GET /api/notes?size=200 + GET /api/tasks?size=200（本地求差）",
    },
    "NOTES_UNJUDGED": {
        "meaning": "活跃纸条里 judged_by 为空的条数（还没被判断过；后端未部署该列时视同全部未判，属预期降级）",
        "unit": "count",
        "source": "GET /api/notes?size=200（本地计数，不依赖后端 unjudged=true 参数）",
    },
    "NOTE_AGE": {
        "meaning": "NOTES 那批里最老一条的天数（无条数则 0）",
        "unit": "days",
        "cap": 7,
        "source": "GET /api/notes?size=200 的 created_at",
    },
    "NOTE_UNJUDGED_AGE": {
        "meaning": "NOTES_UNJUDGED 那批里最老一条的天数（无条数则 0）",
        "unit": "days",
        "cap": 7,
        "source": "GET /api/notes?size=200 的 created_at",
    },
    # 聚合端点给出全库 SQL 计数，不受列表分页截断；放在 counters 作为数字来源。
    "TASK_STATS": {
        "meaning": "一次调用同时给出三组数：① by_status 各状态计数（全库）② open_total = 非终态合计"
                   "（TASK_STATUSES − TASK_STATUS_TERMINAL）③ unchecked_done = **未复核完成卡的计数**"
                   "（total / recent / old）—— 三者都是全库 SQL 计数，不拉行、不受 size 上限截断",
        "unit": "count（多值：by_status 为按状态分桶的字典，其余为单个整数）",
        "source": "GET /api/tasks/stats",
        "params": "project_id（可选，按项目过滤）；recent_days（可选，默认 7，取值 0~365）",
        # 数字判据以响应 criterion 为唯一来源；此处只保留指针，不复制正文。
        "criterion_authority": "GET /api/tasks/stats 响应里的 `criterion` 字段（唯一自述，实现源 "
                               "app/api/tasks.py 的 `_CRITERION`）；覆盖键：by_status / open_total / "
                               "unchecked_done / unchecked_done_recent。本契约不重述其内容。",
    },
}

# 契约版本记录；保留现有版本号，本次仅中性化说明。
# v2：谱系写端点支持 body/query、截断与唯一化。
# v3：上游旧活卡可被系统取代，保留终态历史与状态留痕。
# v4：登记全库任务统计端点，判据以响应自述为准。
# v5：公开谱系状态值域与 actor 字符集约束。
# v6：登记自审、独立复核、执行开关与自演化；不因此开启硬闸。
# v7：登记写者租约与软件执行原则；周期能力由应用生命周期管理。
# v8：任务迁移表成为共享常量，离开终态需带理由与留痕。
# v9：缺 actor 的写操作记 unattributed 或按配置拒绝。
# v10：登记归档项目建卡约束的契约演进；具体现态以当前端点为准。
# v11：登记 TTL、过期、续租、接管、释放与 epoch fencing 的异常边界。
# v12：公开方案状态词表与 ingest 默认状态。
# v13：实现者使用账本锚点，卡面要求肯定证据；自报 actor 不保证真实身份独立。
# v14：逐处登记 gate/card 的不同锚点，结算者 by 不得无条件视作实现者。
# v15：adopt 只记决策；显式 to_task 才建任务，未采纳拒绝、已转任务幂等。
# v16：登记主动唤醒机制及人工驱动边界，不承诺自动唤醒或重启外部调度。
# v17：登记 CLI、HTTP 与 UI 的入口差异。
# v18：Tier 1 标为未实现、不生效；creator 独立硬闸仍生效。
# v19：任务板承载明确待办；文档备忘与任务区分，常驻工作载体保留。
# v20：登记租约的身份与审计边界，不以可读 epoch 充当认证凭据。
# v21：需求台账 append-only，status 单独留痕，superseded 需要来源且 by 必传。
# v22：无复核凭据的 done 可进入待复核；带凭据的 done/review 保留独立性硬闸。
# v23：actor/token 绑定支持 off、warn、enforce，按配置检查声明一致性。
POLICY_VERSION = "23"
# 错误码含义与**处置建议**（agent 读到非 2xx 时照此行动，别把契约失败的当故障处理）。
ERROR_CODES: dict[str, dict[str, str]] = {
    "409": {
        "meaning": "状态冲突：乐观锁 CAS 不符 / 写者租约被占 / 步骤流转非法",
        "action": "重读当前状态再决定；不要原地重试同一请求，不要强改",
    },
    "422": {
        "meaning": "入参不合契约：未知字段、白名单外取值、缺必填、幂等前置不成立",
        "action": "按 detail 修正入参后重发；这是 fail-loud 设计，不是服务故障",
    },
    "404": {
        "meaning": "目标对象不存在：id 写错或已被删",
        "action": "先 GET 列表确认 id；重试解决不了",
    },
    "405": {
        "meaning": "线上跑的是旧代码、该端点不存在（部署未生效）",
        "action": "属部署未生效 —— 别当故障重启容器；先确认版本，再谈部署",
    },
}
