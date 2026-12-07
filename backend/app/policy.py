from app.services.lease_gate import HIGH_RISK_ACTIONS, LEASE_GATE_ENV
"""T-54：机读操作契约（policy）—— 契约的**唯一出网口**。

为什么存在：操作规程原本只是一份人读文档，agent 接进来得先「读文档 + 猜」。
本模块把契约变成一次 GET 拿全的结构化数据（`GET /api/agent/policy`），
handoff 响应里也带一份（`policy` 段）—— 任何 agent 接入 tridea 就自带这套智能。

铁律：
- **单一来源**：内容全部来自 `app.constants`，本模块只**组装**，绝不复制一份文案。
  constants 改了、这里没改 = bug，由 tests/test_t54_policy.py 的 parity 断言守住。
- **只读无副作用**：build_policy() 是纯函数（不碰 DB、不写 activity），端点因此免 token。

七段 + version + check_methods：
  actors              谁可以操作（human | agent:<name>），判据复用 schemas.insight.is_valid_actor
  states              任务 / 建议 / 纸条状态机与合法转移 + **谱系写入口径**（lineage 段，
                      原样引用 constants.LINEAGE_WRITE_CONTRACT；从 constants 现有枚举推导，
                      不新造状态）
  authorized_actions  需老板授权的动作（settlement.exceptions 引用其 id）
  settlement          结算纪律：非实现者二次检测 → 通过即自动结算
  counters            巡逻信号各维度口径（与 watchdog 探针同口径）+ **聚合计数端点登记**
                      （`TASK_STATS` → `GET /api/tasks/stats`：agent 由此发现"有全库计数可用"，
                      而不是只能拉列表本地数；口径不在此重述，条目里给的是指向响应 `criterion` 的指针）
  error_codes         非 2xx 是什么、该怎么办
  entrypoints         入口怎么用（manual / handoff / policy）+ **wake_up：AI 是怎么被叫醒的**
"""

from app.constants import (
    ACTOR_ALLOWLIST_ENV,
    ACTOR_BINDING_MODE_ENV,
    AUTHORIZED_ACTIONS,
    MAX_LEASE_TTL,
    MISSING_ACTOR_POLICY,
    MISSING_ACTOR_POLICY_ENV_NAMES,
    MISSING_ACTOR_POLICY_SOURCE,
    MISSING_ACTOR_POLICY_VALUES,
    UNATTRIBUTED_ACTOR,
    CHECK_METHODS,
    COUNTER_SEMANTICS,
    ERROR_CODES,
    INSIGHT_STATES,
    LINEAGE_STATUSES,
    LINEAGE_WRITE_CONTRACT,
    POLICY_VERSION,
    REQ_SOURCES,
    REQ_STATUSES,
    SETTLEMENT_POLICY,
    TASK_REOPEN_REASON_FIELDS,
    TASK_STATUSES,
    TASK_STATUS_TERMINAL,
    TASK_TRANSITIONS,
    SPEC_STATUSES,
    SPEC_STATUS_DEFAULT,
)

__all__ = ["build_policy"]


def _binding() -> dict:
    """actor 绑定令牌（方案 B 第一段 / task-11）—— **回报生效值，不是默认值**。

    与 `MISSING_ACTOR_POLICY`（T-8）同一条纪律：读者必须能读回"闸门此刻到底是开是关"，
    否则只能翻 env（而 env 在容器/进程里，宿主侧看不见）。

    ⚠️ **只报 `allowlist_size`，不报名单内容**：白名单是运维配置，不是契约的一部分 ——
    把它整份吐到公开契约会让"谁被允许写"变成可枚举的资产清单（且改它要同步改契约，必然漂移）。
    需要名单的人去看 env（他本来就有权改它）。

    ⚠️ 本段是**现测值**（随 env 变），不是 constants 里的常量段 ⇒ 不能进 parity 逐字比对。
    """
    from app.api.tasks_ext import current_actor_binding

    cfg = current_actor_binding()
    return {
        "mode": cfg.mode,
        "allowlist_size": len(cfg.allowlist),
        # 只报**布尔**（令牌/身份值一律不出网，与 /api/health 的 github_token_configured 同口径）
        "token_actor_configured": cfg.token_actor is not None,
        # ⚠️ **不是 `mode == "enforce"`**（复核反例 4）：开放模式（未配 TRIDEA_TOKEN）下
        # 一致性检查根本不会执行 ⇒ 不能报 true。见 `ActorBindingConfig.enforced` 的注释。
        "enforced": cfg.enforced,
        # 空串 = 正常生效；非空 = "闸门开了但没通电"的原因（机读，不让人猜）
        "ineffective_reason": cfg.ineffective_reason,
        # 与 `enforce_actor_binding` 的 docstring 同步说明校验范围与身份兜底。
        "known_gap": (
            "自动请求体检查只读取 JSON body 的 `by`；项目创建和有变更的更新另行校验 `X-Actor`。"
            "其它身份字段（如 `actor`、`writer`、`name`、任务创建的 `source`）不受自动绑定检查。"
            "文件处置和 approval-batches 缺少 `by` 时使用令牌绑定身份（`TRIDEA_TOKEN_ACTOR`）；"
            "令牌未配置、绑定关闭或未绑定身份时保留原有本地兼容行为。共享令牌不是逐 actor 凭证，"
            "`warn` 仅告警而放行，不能据此宣称身份已由令牌独立认证。"
        ),
    }


def _actors() -> dict:
    """actor 规则文案（判据本身在 schemas.insight.is_valid_actor，两处共用）。"""
    return {
        "field": "by",
        "valid_forms": ["human", "agent:<name>"],
        "examples": ["human", "agent:hermes-cron", "agent:dsh-b"],
        "rule": "「谁用就谁记」—— actor 由调用方传入，服务端不硬编码",
        # E86/卡 9663d508：判据从"只校验 agent: 前缀"收紧为**字符集白名单 + 长度**。
        # 契约文案必须跟着改 —— 否则接入方按旧文案（"任何 <name> 都行"）写出来的值会被 422。
        "reject": (
            "非 human / 非 agent:<name> → 422；**<name> 限 [A-Za-z0-9._:-]{1,64}**"
            "（引号、分号、空格、控制符一律拒绝）；建议命名 agent:<客户端>-<角色或用途>"
        ),
        # D（卡 bed2eb02）：actor 维度**不再被静默污染** —— 缺身份记 unattributed，绝不冒充 human。
        "missing_identity": {
            # T-8：**回报"生效值 + 来源"**，不是默认值 —— 读者据此确认闸门到底开没开。
            "policy": MISSING_ACTOR_POLICY,
            "source": MISSING_ACTOR_POLICY_SOURCE,
            "switch_kind": "env_first",
            "env_names": list(MISSING_ACTOR_POLICY_ENV_NAMES),
            "allowed_values": list(MISSING_ACTOR_POLICY_VALUES),
            "invalid_env": "非法值 ⇒ **启动即 RuntimeError**（不静默回落；回落会让你以为闸门开了）",
            "recorded_actor": UNATTRIBUTED_ACTOR,
            # 卡 8fe3b83b（批B）：**建卡也收进同一口径** —— 原先这里写的是"建卡的身份通道是
            # source，未动"，那句话在批B 之后不再成立。建卡缺 source 时：UI ⇒ "manual"
            # （卡面既有取值），非 UI ⇒ unattributed（或 reject ⇒ 422）。
            "scope": (
                "tasks 的写端点（PATCH / done / note / steps）+ **建卡（POST /api/tasks）**；"
                "建卡的身份通道是 body 的 source（agent:<name> 是身份；manual/note:/spec:/insight: "
                "是**来源类型**，原样保留不降级）；缺 source 时：UI ⇒ manual，非 UI ⇒ "
                + UNATTRIBUTED_ACTOR + "（策略为 reject 时该建卡请求直接 422，不是记 unattributed）"
            ),
            "rule": (
                "写操作 body 没有 by 且写鉴权未携带真实身份（agent:<name>）⇒ activity.actor 记 "
                + UNATTRIBUTED_ACTOR + "（**不再冒充 human**）；"
                + "策略为 reject 时该写请求直接 422。逐条可回读：grep '"
                + UNATTRIBUTED_ACTOR + "' 即可捞出全部漏身份的写"
            ),
        },
        "warning": "漏传 by 不再静默记成 human（见 missing_identity）—— 仍建议显式传，否则审计只能看到 unattributed",
        "validator": "app.schemas.insight.is_valid_actor",
    }


def _states() -> dict:
    """三张表的状态机 + 合法转移 + 谱系写入口径。

    **不新造状态**：tasks 用 TASK_STATUSES、insights 用 INSIGHT_STATES（constants 单一来源）；
    纸条没有状态枚举，用三个既有布尔/时间列（is_active / judged_by / consumed_at）表达，
    这里只把它写成机读形状，不改列语义。
    `lineage` 段是**唯一**一个不含 transitions 的成员：谱系节点没有"合法转移表"，
    故只承载写入口径（E1），内容**原样引用** `constants.LINEAGE_WRITE_CONTRACT`。
    """
    return {
        "tasks": {
            "field": "tasks.status",
            "statuses": list(TASK_STATUSES),
            "terminal": list(TASK_STATUS_TERMINAL),
            # **单一来源**：constants.TASK_TRANSITIONS（端点按它 422，这里按它出网）
            "transitions": {k: list(v) for k, v in TASK_TRANSITIONS.items()},
            "to_done_only_via": "POST /api/tasks/{id}/done",
            "rules": [
                "→ done 的唯一入口是 POST /api/tasks/{id}/done（note 必填、写 activity + 谱系节点）；"
                "PATCH status=done 在 schema 层 422（隔离实例实测）",
                # v8（P0 卡 4eed2265 / F-02）：迁移表从"文案"升为**端点强校验** + 重开必须带理由。
                "状态迁移按 transitions 表**强校验**：不在表里的组合 ⇒ 422 并列出该状态的合法去向"
                "（同值自转放行，claim 已在 doing 的卡仍记 update doing→doing）",
                "**离开终态（done/dropped → 非终态）= 重开**：白名单允许（UI「恢复为未完成」是合法用法），"
                "但**必须带理由**（body 传 " + " / ".join(TASK_REOPEN_REASON_FIELDS) + "），否则 422；"
                "理由与 from/to 一并落 activity detail（reopen_*）—— done 计数因此可解释、不再凭空增减",
                "→ done 仍只走 POST /api/tasks/{id}/done；PATCH status=done 在 schema 层 422",
                "恢复不写完成凭据、也不抹掉历史 completion 记录",
                "done/dropped 退出排期计算；重复 done 不报错，记 activity action=duplicate_complete",
                "完成凭据三列（checked_by / check_method / checked_at）只允许经 done 落库，PATCH 传它们 → 422",
                "owner_hint 是软限制：非归属 agent 领取（→doing）必须带 override_reason，不阻断但必留痕",
                # v10（P2 复核裁决）：归档项目的闸门 —— 只拦"新卡"，不拦读、不拦已有卡的收尾。
                "**归档项目（status=archived）不接受新卡**：POST /api/tasks 带该 project_id ⇒ **409**"
                "（CLI `task add -p <归档项目>` 在发请求前就拒，exit 2）。"
                "归档**不影响读**（project ls/show/which 照常；which 命中归档项目时带 ⚠️ 标记），"
                "也**不影响已有卡**（改状态/领取/结算照常）—— 「归档」不是「冻结」。",
                "归档状态本身经 PATCH /api/projects/{id} 改（无理由要求），取消归档后即可继续挂卡。",
                # D3（task-8）归属写入口径 —— 与 api/tasks.py 的 claim 实现逐条对齐（机读契约，禁止漂移）：
                # 合法 actor 形态 / 越权不改写 / 无变化不写 / 显式优先 / 回退不回退 / 非法 422。
                "归属由领取动作写入（谁领谁的）：PATCH status=doing 成功即 owner_hint=by；未传 by 记 human",
                "领取者合法形态 human | agent:<name> | env:<machine>；非法形态 → 422，状态与归属都不动",
                "归属者本人领取（值无变化）不重写列；请求显式传 owner_hint 时显式值优先于领取写入",
                "带 override_reason 的越权领取**不改写**归属：越权者不因领取变成归属者，"
                "done 的 owner_mismatch 告警与二次检测实现者判据继续按原归属判定",
                "释放 / 状态回退（→inbox/planned）不回退归属；清空归属只能显式 PATCH owner_hint=null",
                # v19（老板 2026-10-08 裁决 A）：**任务板只承载「我打算做」的事**。
                # 起因：老板指出「我没有打算要做的任务，就不应该建卡。留着会 混淆吧。」
                # 实测：板面混着三类**非任务**，与真待办长得一模一样 ⇒ 分不清「待办」与「备忘」：
                #   · 技术债（知道有这回事，但现在不做）；
                #   · 上游缺陷留档（是上游的，本仓修不了）；
                #   · 建议（**已由 v15 的 adopt/to_task 分离解决**：采纳不建卡，落卡须显式 to_task）。
                # ⇒ 处置：`task drop` 移出看板（**保留审计链**）+ 内容全文迁 doc（一条不丢）。
                # ⚠️ **常驻载体不算「非任务」**：L6 运行日志 / 挂账清单这类卡面明文写「不结算」，
                #    且 `MANAGEMENT.md §七` 与 `task handoff` **依赖它们** ⇒ **不得 drop**
                #    （drop 会破坏交接/收尾机制 —— 那不是清理，是砸设备）。
                "**任务板只承载「我打算做」的事**（老板 2026-10-08 裁决）：技术债 / 上游留档 / 纯备忘"
                "**不该占任务位**（它们让看板分不清「待办」与「备忘」）。处置：`task drop`（保留审计链）"
                "+ 内容全文迁 doc。",
                # ★ **CR-1/CR-2（自审角度 C，2026-10-08）**：下面这条曾是**纯文案** ——
                #    复核者实测它**零代码落点**（`drop` 路径不检查卡面 ⇒ 一次 `PATCH status=dropped`
                #    即可删掉常驻卡），且例外判据写「不结算」而**契约自己点名的 L6 卡用的是「勿结算」**
                #    ⇒ 按字面筛选会**漏掉最关键的那张**。
                #    ⇒ 改：① 判据不依赖单一句式（不结算 / 勿结算 / 恒 planned 三选一）；
                #          ② 沿用本仓现成的「未生效」标记约定（`enforced: false` + `status`）。
                #    ⚠️ **status 用 `discipline_only` 而不是 `not_implemented`**：
                #       self_audit 那条是「设计了没实现」；本条是「**靠纪律，不打算做成代码**」
                #       （drop 一张常驻卡属会长级决策，不该被字符串匹配挡住）。
                {
                    "rule": (
                        "**例外：常驻载体不得 drop**（卡面明文声明**不结算 / 勿结算 / 恒 planned** 之一，"
                        "且被 handoff / MANAGEMENT §七 依赖，如 L6 运行日志 `0ad57557`）。"
                    ),
                    "enforced": False,
                    "status": "discipline_only",
                    "status_note": (
                        "**本规则无代码守卫，靠纪律**（复核 2026-10-08 实测：`drop` 路径不检查卡面，"
                        "一次 `PATCH status=dropped` 即可删掉常驻卡）。**这是刻意的** —— "
                        "drop 一张常驻卡属会长级决策，不该被字符串匹配挡住。"
                        "⇒ 读者不得据本条认为「常驻载体受系统保护」。"
                    ),
                },
            ],
        },
        "insights": {
            "field": "insights.state",
            "statuses": list(INSIGHT_STATES),
            "terminal": ["adopted", "dismissed"],
            "transitions": {
                "new": ["adopted", "snoozed", "dismissed"],
                # snoozed → new 只有人显式 resurface=true 才允许（误报比漏报严重）
                "snoozed": ["adopted", "dismissed", "new"],
                "adopted": [],
                "dismissed": [],
            },
            "rules": [
                "终态互斥：已 adopted 不可再 dismiss、已 dismissed 不可再 adopt（409）",
                "终态不可再原地迭代 revise（409）；revise 本身不改状态",
                "adopt 幂等：已 adopted 再 adopt 返回现有结果，不重复建卡",
                "resurface=true 且 by=human 才允许 snoozed → new；agent 传 resurface → 422",
                # task-48 治本口径（老板 2026-09-23 拍板 (c)）：把"系统自己会改状态"写进契约 ——
                # 否则 agent 看到自己盯着的卡静默变成 dismissed，只能当异常处理（这与 T-54
                # 「接入方不用猜」的初衷相悖）。逐条对齐 services/upstream_jobs.py 的实现。
                "系统自动取代（老板 2026-09-23 治本 (c)）：同一项目「上游升级到当前最新」只保留一张活卡"
                "—— 活卡 = state ∈ {new, snoozed}；上游出新版本时，同项目旧版未处置卡由系统 "
                "(agent:upstream-check) 自动置 dismissed（终态）并在 decision_note 指明接管它的新卡；"
                "**adopted 不碰**（已采纳 = 已建待办卡，关它等于暗示那张待办卡被撤销），dismissed 不动；"
                "上游没变化时零动作（同版本不新开也不关闭）；每次自动关闭留一条 "
                "activity(action=insight_supersede，带 from_status→to_status、被关卡 id、接管卡 id)",
            ],
        },
        "notes": {
            "field": "notes（无状态枚举，用三个既有列表达）",
            "flags": ["is_active（活跃 / 软删）", "judged_by（未判 / 已判）", "consumed_at（未消费 / 已消费）"],
            "transitions": {
                "active": ["inactive"],
                "inactive": [],
                "unjudged": ["judged"],
                # 已判的归属是结论，只能 force=true + judged_by=human 改写（否则 409/422）
                "judged": ["judged（force=true + human 才可改写）"],
                "unconsumed": ["consumed"],
                "consumed": [],
            },
            "rules": [
                "软删（DELETE /api/notes/{id} → is_active=0）后不可再判断、不可再引用",
                "已消费纸条不可再被提升为任务 / 被建议引用（422）—— 消费 = 已沉淀",
                "消费触发点：task done/dropped 或 insight dismissed 引用了 note:<id>",
            ],
        },
        # E1（task-10/task-14）：谱系**写端点**的机读契约。
        # ⚠️ 本段**不是**状态机：谱系节点没有"合法转移表"（status 经 PATCH 直接改、
        # 走 6 值白名单），故这里只承载**写入口径**（参数形态 / 两个上限 / 唯一化），
        # 内容**原样引用** `constants.LINEAGE_WRITE_CONTRACT`（本模块不复制文案，
        # parity 用例逐字判等）。字段名与状态的**值域**也都是单一来源：
        # `lineage_nodes` 的 node_type 白名单 = `constants.LINEAGE_NODE_TYPES`，
        # status 白名单 = `constants.LINEAGE_STATUSES`（**E85/卡 a3c10062 搬进来的**；
        # 此前它住在 `api/lineage.py`，所以这个段位只能写"走 6 值白名单"而给不出具体值 ——
        # 接入方读不到值域，只能靠 422 文案猜）。
        "lineage": {
            "field": "lineage_nodes.status",
            # 可写入的 status 值域（与 `api/lineage.py` 的 PATCH 白名单**同一对象**）
            "status_values": list(LINEAGE_STATUSES),
            "write_contract": LINEAGE_WRITE_CONTRACT,
        },
        # v21（2026-10-15，卡 40175b4c）：req-ledger 需求真源台账的机读契约。
        # append-only 是本段的灵魂：verbatim/r_id/source/project_id 由**数据库触发器**
        # 保护（迁移 340）、无任何 DELETE 通道；status 是唯一可变列且每次变更落
        # req_status_log。接入方不得假设"需求条目可以编辑" —— 那不是本系统的能力。
        "requirements": {
            "field": "requirement_entries.status",
            "statuses": list(REQ_STATUSES),
            "sources": list(REQ_SOURCES),
            "transitions": {
                "active": ["superseded", "sunk"],
                "superseded": ["active", "sunk"],
                "sunk": ["active", "superseded"],
            },
            "rules": [
                "**append-only**：verbatim / r_id / source / project_id 的任何 UPDATE 由数据库"
                "触发器拒绝（迁移 340，直连库同样拒绝）；没有 DELETE 端点，直连 DELETE 同样被拒",
                "写通道只有两个：POST /api/projects/{pid}/requirements（追加）与 "
                "PATCH /api/requirements/{id}/status（**唯一**可变端点，只改 status+status_note）",
                "status=superseded 必须带 supersedes_id（取代者须存在、非自己、同项目、"
                "且未指向其他条目 ⇒ 422）；取代关系落库可查询：取代者持有 supersedes_id → "
                "被取代条目（与 POST supersedes_r_id 同语义），被取代条目的变更留痕 note 带 "
                "superseded by entry:N；status_note 未传=保留原值、显式 null=清空；"
                "POST 带 supersedes_r_id 时旧条目自动置 superseded 并落一行 req_status_log",
                "每次 status 变更恰好落一行 req_status_log（actor/note 可溯）；同值不变更 ⇒ 422",
                "by 必传（缺/空白/形态非法 ⇒ 422）；schema 层 extra=forbid（未知字段 422）",
                "GET 查询支持 FTS5（q=，命中 verbatim+context）、after_id 游标、since 下界；"
                "/view 是「当前有效需求」视图（仅 active，时间倒序，budget_chars 整条装箱 + 游标）",
            ],
            "cli": {
                "add": "tridea req add -p <proj> [--source ...] [--supersedes <r_id>] [--file <path>]（原话可走 stdin）",
                "ls": "tridea req ls -p <proj> [--status active] [--budget-chars 5000]",
                "search": "tridea req search -p <proj> <q>",
                "status": "tridea req status <entry_id> <active|superseded|sunk> --note ... --by ...",
            },
        },
    }


def _chair() -> dict:
    """会长制（老板 2026-09-29 拍板）—— **机读形态**。

    为什么必须进机读面：会长制是「**谁都能当**」的规则，但此前只写在人读的
    `docs/agent/MANAGEMENT.md` 里 ⇒ 一个刚接进来的 agent 读 `policy` 时**完全不知道**
    自己是会长候选、不知道「同一时间只有一名由租约保证」、更不知道两条红线。
    「人人可当」的规则不能只让人读得到。

    与 MANAGEMENT.md 的关系：**那段文字是解释，本函数是口径**。
    改规则时两边一起改（本函数是机读真源，`POLICY_VERSION` 需 +1）。
    """
    return {
        "role": "当值（不是职位）：会长 = 写者租约的持有人",
        "holder_source": "POST /api/agent/acquire 的租约 holder",
        "anyone_eligible": True,
        "anyone_eligible_note": "任何合法 actor（human 或 agent:<名>）都可当，不设固定人选、不需任命",
        "concurrent_limit": 1,
        # ★ **方案 B' 第 3 件（卡 d0a2513d）：改写** —— 原文「由租约**唯一性保证**」是**承诺式措辞**，
        #    而 `lease_gate.py` docstring 逐字写「租约只保证**谁有资格当值**，不保证只有他能写」⇒
        #    **文档自相矛盾**，接入方会据前者以为「有人当值 ⇒ 别人写不了」。
        #    ⇒ 改为如实描述（**去掉"保证"**），并把边界收进下面的 `lease_scope_boundaries`。
        "concurrent_limit_note": (
            "**并发上限 = 1 名当值**（第二个人 acquire 拿到 409 + 现任 holder + 剩余 TTL ⇒ 退避，不硬抢）。"
            "⚠️ **这只约束「当值」这个动作，不保证「只有当值者能写」** —— "
            "高风险写的 actor 是**自报字段**，详见 `lease_scope_boundaries`。"
        ),
        "handover": "无交接仪式：租约 TTL 到点自动让位；正常收尾应主动 POST /api/agent/release",
        "duties": [
            {"id": "audit", "text": "审计：逐条考古卡/纸条/建议，核实卡面与现实是否一致"},
            {"id": "decide", "text": "决策：状态校准/优先级/插队/合并/结算，每个决策能指到卡上留痕"},
            {"id": "schedule", "text": "排班：能自己做的自己做，属别人文件边界的派出去，并注明为什么先来"},
            {"id": "close", "text": "收尾：写 L6 轮次记录 + 释放租约；遗留项点名归谁"},
        ],
        "member_when_not_holder": "挂卡/领牌/干活/结算照旧；可反对会长结论（卡 note + 你的 actor），但不做全局决策",
        "red_lines": [
            "§5 授权动作仍需老板点头（会长只能查清 + 写卡 + 提请裁决，不能自己执行）",
            "§4.1 独立复核不得自证（会长自己实现的东西不能自己出具独立复核凭据；只剩同源时必须标明同源）",
        ],
        # 卡 9e5905e5 / 3cf7c4ac（2026-10-02）：**异常路径**此前一条都没写进契约 ——
        # 而「当值者崩溃」是必然会发生的事。以下是本轮落地后的真实口径（机读，照它做）。
        "lease_anomaly_paths": {
            "ttl_bounds": f"1 <= ttl <= {MAX_LEASE_TTL} 秒；越界 ⇒ 422（不静默夹取）",
            "renew": "**同一 holder 再 acquire = 续租**（刷新 TTL 与 epoch，返回 renewed=true）",
            "takeover": "被**别人**占着且未过期时，带 takeover_reason 才能接管 ⇒ 200 + took_over_from；不带理由 ⇒ 409 退避",
            "takeover_audit": "接管**必落** activity(action=lease_takeover, from/to/reason) —— 谁抢了谁的可查",
            "expired_is_free": "租约过期 ⇒ **任何人可直接拿到**（不算接管，不记 took_over_from）",
            "status_semantics": "GET /api/agent/status **过期即视为无租约**（全 null）；?raw=true 保留僵死行视图（is_expired / stale_seconds）",
            "release_failure": "**非持有人** ⇒ 409（不再 200 released=false；与 acquire 同口径）；**持有人即使已过期 ⇒ 200**（自己清理僵死行是合法且期望的动作）",
            "epoch_fencing": "acquire 可带 epoch ⇒ 失效则 409 epoch_stale（防僵尸写入）",
            "no_db_edit": "**未到期的僵死租约：只能接管或等 TTL，不得改库**（改库属契约禁止动作）",
            # 卡 67ba210c（老板 2026-10-04 裁决「只拦高风险写」）
            "high_risk_write_gate": (
                # ⚠️ **文案与数组必须同步**（独立复核 cf0dbd86 的 CR-2，2026-10-07）：
                #    修前文案只列三项，而 high_risk_actions 数组已有四项（restore_note）
                #    ⇒ 接入方按**文案**读会以为"恢复纸条不在闸门内"。
                #    这条正是本仓那条纪律的又一例：**同一事实两处表述，必须一起改**。
                "**只拦高风险写**：删纸条 / 删方案 / **恢复纸条** / 重开终态 ⇒ 需持租约（非持有人 409）。"
                "**挂卡 / 领卡 / 留言 / 结算 / 普通状态流转一律不拦** —— "
                "多 AI 并行不受租约影响（老板问过这个，实测确认）。"
                "⚠️ **无活跃租约时一律放行**（否则没人当值就全员停摆）。"
                f"开关：{LEASE_GATE_ENV}（默认开；设 0/false/no 关）"
            ),
            "high_risk_actions": sorted(HIGH_RISK_ACTIONS),
        },
        # ★ **方案 B' 第 3 件（卡 d0a2513d）：租约的「适用范围」边界**。
        # ⚠️ **不能塞进 `lease_anomaly_paths`** —— 那个段的语义是"异常路径"，
        #    且 `test_spec_status_contract.py` 有一条**专门防错插**的用例
        #    （它的 docstring 记载了历史事故：键集一度 9→13 而无人守护）。
        #    ⇒ 单开一段，并给它自己的键集守卫。
        "lease_scope_boundaries": {
            "purpose": (
                "**租约防的是「并发 AI 的协作事故」**（谁当值 → 谁做高风险写），"
                "**不是「恶意伪造」**。这决定了下述三条边界。"
            ),
            "actor_is_self_reported": (
                "高风险写的 actor（`?by=` / `X-Actor`）是**自报字段**，与 `tasks.source` /"
                "`owner_hint` / `done_by` / `checked_by` **同一性质**。"
                "⚠️ **一个能调 API 的 agent 谎报 `by` 为当前 holder 名，即可做那 4 类高风险写**"
                "（实测复现：`B 谎报 by=A 删纸条 ⇒ 204`）。"
                "**但**：它本来就能做（填任意 `by`；**无租约时闸门完全放行**），"
                "且也能接管租约后正当地做 ⇒ **该绕过没有给出闸门之外的新能力**，"
                "只让**协作语义**失效（**不是权限提升**）。"
                "⇒ 修它需要**认证层**（本系统没有；`TRIDEA_TOKEN` 是可选写保护，默认不配）——"
                "**本契约不假装能做到**。"
            ),
            "auditability_is_the_answer": (
                "本方案提供的保证是**可审计性**，不是身份验证："
                "`delete_note` / `restore_note` / `delete_spec` / `reopen` 都**留 activity 留痕**"
                "（卡 81438d85，commit b6a5e27）⇒ 「**谁在什么时候做了什么**」事后可查。"
                "⚠️ **但留痕的 actor 同样是自报值** ⇒ 账本证明「**发生过**」，不保证「**是谁**」。"
                "⚠️ 且 `record_activity` 现在是**静默降级**（失败只 warning）⇒ 极端情况下可能"
                "「写成功但零留痕」—— 方案 B' 的第 9 条验收要求高风险写改 `required=True`（失败即 500 + 回滚）。"
            ),
            "scope_is_four_endpoints": (
                "本契约只覆盖 **4 个具名高风险端点**（见 `high_risk_actions`）。"
                "⚠️ 其它写路径（如 `PATCH /api/notes/{id}`）**不在射程内**。"
            ),
        },
    }


def _principles() -> dict:
    """设计原则（老板 2026-09-29 拍板）—— **机读形态**。

    两条同源原则，一条判「活该谁干」，一条判「代码该放哪」：
      · **软件优先**：能让软件干的活不外包给 AI/客户端脚本（判据：可复现、有唯一正确答案 = 能力）；
      · **功能随容器启停**：周期功能一律在容器内 lifespan 起，无 crond 无外部调度。
    """
    return {
        "software_first": {
            "rule": "tridea 是独立软件；能让软件自己干的活，不要让 AI 或客户端脚本代劳",
            "test": "这件事是「软件的一次能力」还是「AI 的一次判断」？",
            "software_owns": "可复现、有唯一正确答案：抓取/统计/摘要/去重/定时巡检/状态机约束/落卡降噪/字段校验",
            "ai_owns": "依上下文、随轮次发生：考古/决策/排班/审计/写记录/请老板裁决",
            "corollary": "任何「AI 每轮都要重复做同一件机械事」的现象，都是软件该长出来的能力 —— 记成卡排给实现方",
        },
        "container_lifecycle": {
            "rule": "功能随容器启动一起开、随容器关闭一起关",
            "periodic_jobs_in": "app/main.py 的 lifespan（scheduler_loop + job_worker_loop）",
            "forbidden": ["新挂 cron", "写客户端脚本", "依赖宿主机计划任务"],
            "only_exception": "把信号送给 AI（容器无法主动叫醒 agent）—— 必须是薄适配器（纯 HTTP 读 + 打一行信号），不承载业务判断",
            "test": "容器停掉还在跑 ⇒ 放错位置；容器起来还要等别人触发 ⇒ 没接上 lifespan",
        },
    }


def _entrypoints() -> dict:
    """三个入口：人怎么读规程、agent 怎么拿上下文、agent 怎么拿契约。"""
    return {
        "manual": "tridea skill（打印 docs/agent/SKILL.md）",
        "handoff": "GET /api/tasks/{id}/handoff",
        "policy": "GET /api/agent/policy",
        # 卡 2808f276（老板 2026-10-07 裁决）：**主动触达通道**的状态 —— 接入方必须能读到。
        # 修前这里只列三个**被动**入口；而「AI 会不会自己来看板面」在契约里完全不可见
        # （实测：唯一的主动机制 tridea-patrol 静默 paused 了 7 天，policy 一字未提）。
        "wake_up": {
            "mode": "manual",
            "meaning": "**人工驱动**：板面变化不会自动到达 AI —— 由老板/会长主动发起（发消息 / 巡逻轮）。",
            "not_a_fault": (
                "这是**老板 2026-10-07 的有意裁决**，不是故障："
                "「不重启 cron，因为我现在已经在人工催进度了，没必要让 cron 来接手。」"
            ),
            "background": (
                "唯一曾把板面变化**主动**送给 AI 的机制是 Hermes cron `tridea-patrol`"
                "（every 120m / no_agent）；它自 2026-09-29 起 paused，**本裁决下不重启**。"
            ),
            "if_you_need_auto": (
                "若要恢复自动触达，**需老板授权**（改老板的自动化 = 授权动作）；"
                "且 DSH 侧补探针属架构规则里**唯一允许的容器外例外**（只做叫醒，不承载业务判断）。"
            ),
        },
        # 卡 ee2f0427（入口面 D1–D13）：**"哪一端缺"必须显式声明，不许沉默**。
        # 验收标准第 2 条：「不补的：契约里**显式写「仅 UI/仅 API」**」。
        "ui_gaps": {
            "note": (
                # ⚠️ **口径精确化**（独立复核 ee2f0427 的建议，2026-10-07）：
                #    原写「实测 `grep *.tsx` = 0」—— 不限扩展名地 grep 每个函数各得 **1** 命中
                #    （就是 `frontend/src/services/api.ts` 里的**定义行**本身）。
                #    所以精确说法是「**除定义处外零引用**」，而不是「零命中」。
                #    结论不变（挂件 `widget/**` 独立核实也是 0 调用），但**证据写法不能窄于事实**。
                "以下能力**有端点、有 CLI，但前端界面除 `api.ts` 的定义处外零引用**"
                "（实测：`frontend/src/**/*.tsx` 与 `widget/**` 各 0 调用点）。"
                "⇒ **不是「闭环断点」**（AI 侧路径是通的），但人用 UI 时做不到。"
            ),
            "items": [
                "note judge —— judgeNotes（批量写纸条归属）；CLI: tridea note judge",
                "insight revise —— reviseInsight（建议原地迭代）；CLI: tridea insight revise",
                "task steps add —— createTaskSteps；CLI: tridea task steps add",
                "note attribution —— updateNoteAttribution（单条改归属）；无 CLI（设计排除，见该函数 docstring）",
            ],
            "why_not_deleted": (
                "按卡 ee2f0427 验收标准第 3 条「接上或删掉」，本批**选择显式登记而非删除**："
                "它们各自的服务端端点与 CLI 都在正常服务（AI/脚本在用），删掉前端函数**不影响任何人**，"
                "但也**不修复任何问题** —— 登记让「UI 缺什么」变成可读事实，接 UI 是后续独立决定。"
            ),
        },
    }


def _settlement() -> dict:
    """结算纪律段：**原样返回常量**，只在 `enforcement` 里补两个"现测"字段。

    · `effective`：`TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK` 的**当前生效值**（env > Settings）；
    · `effective_source`：该值的来源（`env:` / `settings` / `default`）。

    为什么必须补（老板裁决 ② 的判据侧）：修前这一段只写 `"switch": "..."` 与 `"default": False`，
    读者**无法判断闸门此刻是开是关** —— 开完闸要能读回来，否则"开了没开"只能靠翻 env（而 env
    在容器里，宿主侧看不到）。与 T-8 对 `MISSING_ACTOR_POLICY` 的处置**同一条纪律**：
    **回报生效值 + 来源，不是默认值**。
    """
    import os

    from app.config import settings as _settings

    raw = os.environ.get("TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK")
    if raw is not None:
        effective = raw.strip().lower() in ("1", "true", "yes", "on")
        source = "env:TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK"
    else:
        effective = bool(getattr(_settings, "settlement_require_second_check", False))
        source = "settings" if effective else "default"
    out = dict(SETTLEMENT_POLICY)
    enforcement = dict(out.get("enforcement") or {})
    enforcement["effective"] = effective
    enforcement["effective_source"] = source
    out["enforcement"] = enforcement
    return out

def build_policy() -> dict:
    """组装完整契约（纯函数，无副作用）。

    常量段（authorized_actions / settlement / counters / error_codes / version）
    **原样返回常量对象**，供 parity 断言逐字比对；派生段（actors / states / entrypoints）
    由既有枚举推导，不引入新状态、不复制常量内容。
    """
    return {
        "version": POLICY_VERSION,
        # 复核方法白名单也进契约：否则接入方只能从 422 文案里猜合法值
        "check_methods": list(CHECK_METHODS),
        "actors": _actors(),
        # v23（task-11 / 方案 B 第一段）：actor 绑定令牌的**生效值**
        # （off / warn / enforce + 白名单大小 + 是否配了 token actor）。
        # 与 `settlement.enforcement` 同款：这不是常量段，改动随 env，故不进 constants。
        "binding": _binding(),
        "states": _states(),
        "authorized_actions": AUTHORIZED_ACTIONS,
        # 卡 e0753745 / 老板裁决 R-20261001-14 ②：硬闸此前只报"开关叫什么、默认关"，
        # **不报当前生效值** ⇒ 接入方读 policy 也判断不出闸门到底开没开（与 T-8 对
        # MISSING_ACTOR_POLICY 的处置同源：**回报生效值 + 来源，不是默认值**）。
        "settlement": _settlement(),
        "counters": COUNTER_SEMANTICS,
        "error_codes": ERROR_CODES,
        "entrypoints": _entrypoints(),
        # 会长制 / 设计原则此前只在人读文档里 ⇒ 刚接入的 agent 读 policy 时看不到。
        # 「人人可当」的规则必须人也能读、机器也能读。
        "chair": _chair(),
        # 卡 2a942477 / A7（老板 2026-10-04 授权）：app_specs.status 的**词表单一来源**。
        # 修前**没有白名单**（任何字符串都能落库），且两条写入路径用**两套互不重叠的词表**
        # （`api/spec_ingest.py` 硬编码 `"done"`；`services/spec_generation.py` 给
        #  `needs_revision/draft/verified`）⇒ 前端 `statusLabel()` 认不出 `done`，会**原样显示英文**。
        # 已统一：`done` 归到 `verified`；白名单 = SPEC_STATUSES；存量 `superseded` 5 条**不动**
        # （回填＝倒填今天时间去描述过去，与 E48 同一条纪律）。
        "spec_statuses": {
            "allowed": list(SPEC_STATUSES),
            "default_for_ingest": SPEC_STATUS_DEFAULT,
            "note": "落库前过白名单（fail-loud ValueError）；存量不回填",
        },
        # ── v15（2026-10-06，老板定调）：建议页停在「建议阶段」；落卡 = 开始「计划」 ──────
        #
        # 老板逐字：「建议页面他就应该停留在**建议阶段**，落卡的话，那就是开始**计划**了。」
        # 「**建议页面 不应该直接生成任务卡片的，只有通过授权的才能写成任务卡片。**
        #  不然任务卡片上面会挂很多没有授权的任务，导致混淆。」
        #
        # 修前 `POST /insights/{id}/adopt` **直接建 Task(status=inbox)** ——
        # 点一下「采纳」就把「开始计划」这个决定替人做了。
        # 实测佐证：62 张升级信号**只被采纳过 2 次**（且那 2 张不是升级类）——
        # 因为没人会去「采纳」一条「要不要升级」，那不是待办。
        "insight_lifecycle": {
            "rule": (
                "**建议页停在「建议阶段」；落卡 = 开始「计划」**（老板 2026-10-06）。"
                "采纳（adopt）= 判断「这条值得做」⇒ 只记决策 + 谱系节点，**不建任务卡**；"
                "转为任务（to_task）= 决定「现在开始做它」⇒ 建 `Task(status=inbox)`，是**独立动作**。"
            ),
            "why": (
                "修前两者压在同一个按钮里 ⇒ 点一下「采纳」就把「开始计划」这个决定替人做了；"
                "结果任务板上挂了一堆**还没被决定要做**的卡，造成混淆。"
            ),
            "to_task_precondition": (
                "`state` 必须是 `adopted` —— **未采纳就转任务 ⇒ 409**"
                "（不能跳过「判断」直接「计划」）。"
            ),
            "idempotent": (
                "两者都幂等：重复 adopt 不重复写；重复 to_task 不建第二张卡"
                "（按 `source=insight:<id>` 去重）。"
            ),
            "endpoints": {
                "adopt": "POST /api/insights/{id}/adopt —— 只记决策（返回 Insight，**不是 Task**）",
                "to_task": "POST /api/insights/{id}/to_task —— 显式转任务（返回 Task）",
            },
        },
        "principles": _principles(),
    }
