"""决策谱系查询 API —— v4.0 P2 基础（§2.4 / §7.1 GET /api/lineage）。

只读免 token（§7.2：读免 token）；查询过滤 project_id / source_ref。
树结构（root_id/parent_id/merge 连线）等交互留 P3。
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import (
    BRANCH_LABEL_MAX,
    LINEAGE_STATUSES,
    LINEAGE_TITLE_MAX,
    LINEAGE_WRITE_PARAM_NAMES,
    PAGE_SIZE_MAX,
    TASK_STATUS_TERMINAL,
)
from app.api.query_guard import reject_unknown_query as _reject_unknown_query
from app.api.tasks_ext import require_write_token
from app.database import get_db
# 敏感隔离阶段 2（总卡 267e64a4）：谱系读路径过滤（节点有 project_id 列）。
from app.sensitivity import (
    WRITE_FORBIDDEN_DETAIL,
    hidden_from_request,
    is_privileged_request,
    visible_child_clause,
)
from app.models.lineage import LineageNode
from app.models.task import Task
from app.schemas.insight import actor_name_error
from app.schemas.lineage import LineageActionBody, LineageForkBody, LineageNodePatchBody
from app.services.lineage import record_lineage, unique_branch_label
from app.services.upstream_jobs import UPSTREAM_INSIGHT_WRITER

router = APIRouter(prefix="/api/lineage", tags=["lineage"])


# ── E1：写端点的参数形态（堵"200 但静默无写入"）───────────────────────────
# 见 `app/schemas/lineage.py` 的模块注释（修前实测：JSON body → 200 + 零写入）。
# 下面两个 helper 是 body/query 双通道与"列宽 + 树内唯一"两个不变量的唯一实现处。


def _body_or_query(body: BaseModel | None, field: str, query_value: str | None) -> str | None:
    """body 显式给了就用 body（含显式 null），否则回退 query。

    用 `model_fields_set` 而不是 `is not None` 判"给了没有"：`{"title": null}` 是
    **显式清空意图**，与 query 的 `None` 语义一致（本端点把 None 解释为"不改该字段"）。
    """
    if body is not None and field in body.model_fields_set:
        return getattr(body, field)
    return query_value


def _clamp_title(title: str | None) -> str | None:
    """`lineage_nodes.title` 列宽是 VARCHAR(200)，而 SQLite **不强制也不报错** ——
    写入侧截断是唯一防线（同 `constants.LINEAGE_TITLE_MAX` 的实测结论）。"""
    if title is None:
        return None
    return title[:LINEAGE_TITLE_MAX]


async def _unique_label_within_limit(db: AsyncSession, *, root_id: str, base: str) -> str:
    """树内唯一化 **且** 保证结果 ≤ `BRANCH_LABEL_MAX`（列宽硬约束）。

    `unique_branch_label` 用追加序号（base2 / base3 …）解决重名，但**不做长度回缩**：
    base 恰好 20 字符且重名时它会返回 21 字符 —— 那正是 E1 要堵的"绕过列宽"。
    这里的做法是"**保留序号、回缩 base**"：先照常唯一化，若结果超限就说明尾部多了序号，
    按序号长度让出空间后重试（例如 20 个 A 撞名 → `AAAAAAAAAAAAAAAAAA2`（19A+序号），
    而不是把最后一位悄悄吃掉 —— 序号是可辨识性，长度不是）。
    """
    base = base[:BRANCH_LABEL_MAX]
    for _ in range(BRANCH_LABEL_MAX):
        candidate = await unique_branch_label(db, root_id=root_id, base=base)
        if len(candidate) <= BRANCH_LABEL_MAX:
            return candidate
        suffix = candidate[len(base):]          # 被追加的序号串（如 "2" / "12"）
        room = BRANCH_LABEL_MAX - len(suffix)
        if room < 1:
            return candidate[:BRANCH_LABEL_MAX]  # 兜底：连序号都放不下（理论不可达）
        composed = base[:room] + suffix
        candidate = await unique_branch_label(db, root_id=root_id, base=composed)
        if len(candidate) <= BRANCH_LABEL_MAX:
            return candidate
        base = base[:room]                       # 仍撞名 → 继续回缩重试
    return base[:BRANCH_LABEL_MAX]              # 兜底：理论不可达


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
#  ⚠️ 本端点**没有 offset**（服务端把 limit 夹到 PAGE_SIZE_MAX=200）⇒ 传 offset 以前是
#  「静默返回同一批 200 条」，调用方会以为翻页成功。现在会 422 并指出参数名。
_LINEAGE_LIST_PARAMS = frozenset({"project_id", "source_ref", "limit"})


@router.get("")
async def list_lineage(
    request: Request,
    project_id: str | None = Query(default=None),
    source_ref: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1),
    db: AsyncSession = Depends(get_db),
):
    _reject_unknown_query(request, _LINEAGE_LIST_PARAMS)
    conditions = []
    # 敏感隔离阶段 2：普通身份看不到敏感项目的谱系节点（未归属节点仍可见）。
    if not is_privileged_request(request):
        conditions.append(visible_child_clause(LineageNode))
    if project_id:
        conditions.append(LineageNode.project_id == project_id)
    if source_ref:
        conditions.append(LineageNode.source_ref == source_ref)

    total_q = select(func.count()).select_from(LineageNode)
    for cond in conditions:
        total_q = total_q.where(cond)
    total = await db.scalar(total_q)

    eff_limit = min(limit, PAGE_SIZE_MAX)
    query = select(LineageNode)
    for cond in conditions:
        query = query.where(cond)
    # 决策历史倒序：最近的在最前
    query = query.order_by(LineageNode.created_at.desc()).limit(eff_limit)
    rows = (await db.execute(query)).scalars().all()
    return {
        "total": total or 0,
        "items": [
            {
                "id": n.id,
                "node_type": n.node_type,
                "source_ref": n.source_ref,
                "project_id": n.project_id,
                "note": n.note,
                "actor": n.actor,
                # T-49b M3：agent 契约要求「提建议前按 status=rejected 查历史否决」
                # （`docs/agent/SKILL.md` §6），而 /tree 以外的这个列表曾是唯一能通过
                # `lineage show` 拉到的接口 —— 缺 status 会让该契约不可执行。
                # 只加字段，不改既有语义（与 /tree 的 _node_dict 对齐）。
                "status": n.status,
                "created_at": n.created_at.isoformat() if n.created_at else None,
            }
            for n in rows
        ],
    }


# ── P4 树结构（T-34）：树查询 + 分叉/复活/合并 ──────────────────────────

# E85/卡 a3c10062：值域常量已搬进 `constants.py`（那里是唯一家）。
# 本模块**只引用、不复制** —— 复制一份就会造出"policy 一份、api 一份"的双真相，
# 而那正是当初值域进不了机读契约的原因。
# 保留本名字是为了让既有 import（含 `test_card_trace_and_lineage_lookup.py`）与
# 调用点继续有效；它是**同一对象**的别名，不是第二份实现。
LINEAGE_STATUSES = set(LINEAGE_STATUSES)


# ── E86/卡 5f1bbb62：query 参数名拼错不再静默 ────────────────────────────
#
# 修前实测：`PATCH /api/lineage/{id}?branch_lable=X`（**拼错**）→ **200 且什么都没改**。
# 这与本批已修掉的"body 拼错字段名静默成功"是同一个坑的另一半 —— 调用方拿到 200，
# 以为改成功了。policy 当时只承诺了 `unknown_body_field=422`，所以逻辑上不算违约，
# 但"没人知道 query 侧会怎样"本身就是缺口。
#
# 口径（与 body 的 `extra="forbid"` 对齐）：**声明过的参数名之外，一律 422**。
# FastAPI/Starlette 默认会忽略未知 query 参数，所以要自己把关。
# ⚠️ 代价（评估过）：调用方若习惯带追踪参数（`?ts=…` / `?_=…`）会被打断 ——
# 这是**有意的**：本仓的四个谱系写端点没有、也不会需要这类参数，而"拼错名 200 "
# 是实打实让 agent 以为改成功了。要加新参数就得走 constants 的名单（见下）。
# ── E86 复核发现 (c)：谱系写端点的 actor 也要过**同一套判据** ──────────────────
#
# 复核实测：`POST /api/lineage/{id}/fork` body `{"actor":"agent:x;DROP--"}` → **200 并落库**。
# `api/lineage.py` 对 `is_valid_actor` 零引用 —— 而 fork / revive / merge **三个端点都要求传 actor**，
# 也就是说这是"写 actor 的主路径之一"，却完全没过字符集判据。
# （`record_lineage` 自己只校验 note 与 node_type。）
#
# 口径与 tasks/insight 侧**完全一致**（同一个 `actor_name_error`）：形态 human | agent:<name>，
# <name> 限 [A-Za-z0-9._:-]{1,64}。这里**不放宽**（不为存量裸名开口子 —— 见 insight.py 的注释：
# 存量裸名是 E76 之前的老数据，靠放宽判据去迁就它等于契约倒退）。
def _validate_lineage_actor(actor: str | None, *, endpoint: str) -> str:
    """谱系写端点 actor 校验（fork / revive / merge 三个端点共用）。"""
    v = (actor or "").strip()
    err = actor_name_error(v)
    if err:
        raise HTTPException(
            status_code=422,
            detail=f"actor 不合规（{endpoint}）：{err}",
        )
    return v


# 四个写端点各自接受的 query 参数名（**单一来源** = constants.LINEAGE_WRITE_PARAM_NAMES，
# 同时被 policy 契约与测试引用，避免"端点改了、契约没改"）。
_WRITE_PARAM_NAMES = {k: set(v) for k, v in LINEAGE_WRITE_PARAM_NAMES.items()}


def _node_dict(n: LineageNode) -> dict:
    return {
        "id": n.id,
        "node_type": n.node_type,
        "source_ref": n.source_ref,
        "project_id": n.project_id,
        "note": n.note,
        "actor": n.actor,
        # P4 树字段
        "root_id": n.root_id,
        "parent_id": n.parent_id,
        "title": n.title,
        "branch_label": n.branch_label,
        "depth": n.depth,
        "is_mainline": n.is_mainline,
        "status": n.status,
        "merged_from": n.merged_from or [],
        "created_at": n.created_at.isoformat() if n.created_at else None,
    }


#: /tree 接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_LINEAGE_TREE_PARAMS = frozenset({"root_id", "project_id", "source_ref"})


@router.get("/tree")
async def get_lineage_tree(
    request: Request,
    root_id: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    source_ref: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    """拉整棵树（或按项目 / 按来源对象拉多棵树）。

    - 指定 root_id：单棵树（root_id 让一次查询就能拉整棵树，方案 §2.1）
    - 指定 project_id：该项目全部节点按 root 分组
    - 指定 source_ref：某来源对象（task / note / insight id）**所在树**的全部节点 ——
      与 GET /api/lineage?source_ref= 的区别：那个只回该对象的节点，这个回它所在的整棵谱系
      （供「从卡跳到画布并定位」用；卡面轨迹要的是前者）。
    - 都不指定：全库节点按 root 分组
    返回 {roots: [...], nodes: [...]}——nodes 平铺（前端画布自行布局），roots 是主线锚点。

    卡 d50be7be：**本端点**未声明的 query 参数一律 **422**（不是全局口径）。修前 `?limit=200` 被静默忽略，
    调用方以为自己在限制规模）。
    """
    _reject_unknown_query(request, _LINEAGE_TREE_PARAMS)
    conditions = []
    # 敏感隔离阶段 2：普通身份看不到敏感项目的谱系节点。`roots` 也由**过滤后的行**
    # 派生 ⇒ 隐藏树不会以空树/根 id 的形式露出。
    if not is_privileged_request(request):
        conditions.append(visible_child_clause(LineageNode))
    if source_ref:
        # 两段查询：先定位该对象节点的 root_id 集合，再拉这些根的整棵树。
        # 不能直接 root_id == source_ref（那是节点自身 id，不是来源对象 id）。
        roots_q = select(LineageNode.root_id).where(LineageNode.source_ref == source_ref)
        root_ids = {r for r in (await db.execute(roots_q)).scalars().all() if r}
        if not root_ids:
            return {"roots": [], "nodes": []}
        conditions.append(LineageNode.root_id.in_(root_ids))
    if root_id:
        conditions.append(LineageNode.root_id == root_id)
    if project_id:
        conditions.append(LineageNode.project_id == project_id)

    query = select(LineageNode)
    for cond in conditions:
        query = query.where(cond)
    query = query.order_by(LineageNode.depth, LineageNode.created_at)
    rows = (await db.execute(query)).scalars().all()

    items = [_node_dict(n) for n in rows]
    # 主线锚点：root_id==id 的节点（每棵树的根）
    root_ids = sorted({(n.root_id or n.id) for n in rows})
    return {"roots": root_ids, "nodes": items}


# ── D2：分支聚合（读时派生，不建表）────────────────────────────────────
# 契约：docs/plans/lineage-branch-contract.md §1.1（分支定义）/ §3.3（终态派生）/
#       §4.2（响应形状 + 枚举）。
#
# **分支 = 分支根及其"非主线连通块"。**
# 分支根：`is_mainline == False` 且（`parent_id` 为空 或 `parent.is_mainline == True`）。
# 为什么要写"非主线连通块"而不是文档 §1.1 的字面措辞"整棵后代子树"：
# §6.1 A9 / §6.2 R3 要求**修掉 N2 泄漏后** af3c44b9 的 `node_count` 从 22 变 3 ——
# 而泄漏修复只改 `is_mainline`（19 个 complete 由 False 变 True），**不改 parent_id**
# 树结构。所以只有"DFS 到主线节点即止、且主线节点不计入"这条规则能同时满足
# 22（泄漏期）与 3（修好后）；按字面"整棵子树"口径，修好后仍是 22，与 A9 直接冲突。

# 决策轴终态（与 api/lineage.py 顶部 LINEAGE_STATUSES 同源的三个终结值）
TERMINAL_STATUSES = {"adopted", "rejected", "merged"}
# 明确不推进 = settled（不是 terminal，也不是 open；§3.3 表第 3 行）
SETTLED_STATUS = "parked"
# 分支 kind 派生（§4.2）：写入侧只有 fork / promote(revive) / reject 会显式置
# is_mainline=False（api/lineage.py 的 fork / revive、services/lineage.py:148）。
BRANCH_KIND_BY_NODE_TYPE = {"fork": "fork", "promote": "revive", "reject": "rejected"}


def _branch_kind(root: dict) -> str:
    """分支根 → kind（§4.2 四值）。"""
    kind = BRANCH_KIND_BY_NODE_TYPE.get(root["node_type"])
    if kind == "rejected" and root["actor"] == UPSTREAM_INSIGHT_WRITER:
        # §0.2 N5：9 个分支根里 3 个来自 upstream_jobs 自动取代 → 与"人主动否掉"必须可分
        return "upstream_superseded"
    if kind:
        return kind
    # 防御分支：complete / adopt / revise 成为分支根只可能来自 PATCH 或直写库
    # （服务层里它们的 is_mainline 只继承父）。**如实回原 node_type，不编造枚举值** ——
    # 今日全库 9 个根全为 reject，走不到这里。
    return root["node_type"]


def _branch_is_terminal(n: dict, task_status: dict[str, str]) -> bool:
    """节点是否终结（§3.3）。`complete` 走**执行轴**派生，不看 status。"""
    if n["status"] in TERMINAL_STATUSES:
        return True
    if n["node_type"] == "complete":
        # 实测 63/63 个 complete 的源任务 status = done → 全部 terminal。
        # 源任务 id 缺失或查不到 = 未落定 → 落进 open（触发 open_task 原因）。
        return task_status.get(n["source_ref"] or "") in set(TASK_STATUS_TERMINAL)
    return False


def _collect_branch(node_id: str, children: dict[str, list[str]], by_id: dict[str, dict]) -> list[str]:
    """从分支根 DFS 收集**非主线连通块**（遇主线节点即止，且不计入）。"""
    out: list[str] = []
    stack = [node_id]
    while stack:
        cur = stack.pop()
        node = by_id[cur]
        if node["is_mainline"]:
            continue  # 主线节点既不属于分支，也不再往下穿透
        out.append(cur)
        stack.extend(children.get(cur, []))
    out.sort(key=lambda i: (by_id[i]["depth"], by_id[i]["created_at"] or "", i))
    return out


def compute_branches(nodes: list[dict], task_status: dict[str, str]) -> dict:
    """纯函数：节点列表 + (task_id → status) → §4.2 的分支聚合。

    `nodes` 用 `_node_dict()` 的形态；无 IO、无副作用 → 可对生产 `/tree` 的只读快照
    直接复算（零写入复核用）。
    """
    by_id = {n["id"]: n for n in nodes}
    children: dict[str, list[str]] = {}
    for n in nodes:
        if n["parent_id"]:
            children.setdefault(n["parent_id"], []).append(n["id"])

    branches: list[dict] = []
    assigned: set[str] = set()
    ordered = sorted(nodes, key=lambda n: (n["depth"], n["created_at"] or "", n["id"]))
    for n in ordered:
        if n["is_mainline"]:
            continue
        pid = n["parent_id"]
        parent = by_id.get(pid) if pid else None
        if parent is not None and not parent["is_mainline"]:
            continue  # 属于祖先分支的成员，由祖先根收集
        if pid and parent is None:
            # parent_id 有值但父**不在本次视图内**（project 过滤把父切在视图外 / 悬空
            # parent_id）→ 该节点是不是分支根**无法判定**：不立根（否则会造出一个
            # "根判据其实不成立"的假分支，A2 形同虚设），改由 unassigned 哨兵显式暴露。
            continue
        member_ids = _collect_branch(n["id"], children, by_id)
        assigned.update(member_ids)

        members = [by_id[i] for i in member_ids]
        terminal_ids = [m["id"] for m in members if _branch_is_terminal(m, task_status)]
        settled_ids = [m["id"] for m in members if m["status"] == SETTLED_STATUS]
        open_ids = [
            m["id"] for m in members
            if m["id"] not in terminal_ids and m["status"] != SETTLED_STATUS
        ]
        # E86 复核修正：这里原先是**硬编码的六值字面量**（第二份副本）——
        # 与 `constants.LINEAGE_STATUSES` 漂移时不会有人发现（复核者实测：把 policy 侧的
        # 值域改成 5 值，三个测试文件全绿）。改为引用常量，单一来源名副其实。
        status_counts = {s: 0 for s in LINEAGE_STATUSES}
        for m in members:
            status_counts[m["status"]] = status_counts.get(m["status"], 0) + 1

        # N2 泄漏哨兵（§1.4 / §4.2）：`complete` 是**主线落账方**（§2 表格 #1），
        # 一个 `complete` 节点出现在分支里 = 它的 is_mainline 被 reject 父传染成 False。
        leak = any(m["node_type"] == "complete" for m in members)

        has_return = any(m["status"] == "merged" or (m["merged_from"] or []) for m in members)
        merged_into = None
        if has_return:
            # 反推回归目标：分支外的节点里，谁的 merged_from 指向本分支成员
            # （api/lineage.py 的 merge 端点把 [branch.id] 写在 adopt 结果节点上；
            #  分支节点自身也带 merged_from=[自己]，被 `in memberset` 排除）
            memberset = set(member_ids)
            for other in ordered:
                if other["id"] in memberset:
                    continue
                if set(other["merged_from"] or []) & memberset:
                    merged_into = other["id"]
                    break

        reasons: list[str] = []
        if open_ids:
            if not terminal_ids:
                # 主力诊断：一个终结节点都没有（刚 fork / revive 出来还没走完）；
                # 此时不再叠加下游症状，避免一条分支报出一串同源原因。
                reasons.append("no_terminal_node")
            else:
                if any(by_id[i]["status"] == "active" and by_id[i]["node_type"] != "complete" for i in open_ids):
                    reasons.append("active_decision")
                if any(by_id[i]["status"] == "suggested" for i in open_ids):
                    reasons.append("suggested_unforked")
                if any(by_id[i]["node_type"] == "complete" for i in open_ids):
                    reasons.append("open_task")
                # 保留值（§4.2 自述"当前口径下 rejected 本身即 terminal"）：
                # 只有 reject 节点被 PATCH 改成非终态 status、且分支未回主线时才命中。
                if any(
                    by_id[i]["node_type"] == "reject" and by_id[i]["status"] not in TERMINAL_STATUSES
                    for i in open_ids
                ) and not has_return:
                    reasons.append("rejected_unmerged")
        if leak:
            # 正交哨兵：泄漏会让节点归属与泳道配色都失真 → 不能静默算成"收敛"
            reasons.append("mainline_leak_suspect")

        label = n["branch_label"] or ""
        branches.append(
            {
                "key": n["id"],
                "root_id": n["root_id"] or n["id"],
                "project_id": n["project_id"],
                "label": label,
                "display_label": label or f"分支@d{n['depth']}-{n['id'][:8]}",
                "label_source": "explicit" if label else "derived",
                "kind": _branch_kind(n),
                "node_count": len(member_ids),
                "depth_min": min(m["depth"] for m in members),
                "depth_max": max(m["depth"] for m in members),
                "status_counts": status_counts,
                "open_count": len(open_ids),
                "settled_count": len(settled_ids),
                "terminal_count": len(terminal_ids),
                "converged": not reasons,
                "unconverged_reason": reasons,
                "has_mainline_return": has_return,
                "merged_into": merged_into,
                "last_activity_at": max((m["created_at"] or "") for m in members) or None,
                "node_ids": member_ids,
            }
        )

    # 派生显示名唯一化（§6.1 A8 / §6.2 R1：label 全空时**不许**退化成 1 条匿名巨分支，
    # 也不许两条分支同名 —— 前端按泳道名分组，同名会合并成一条）。
    seen: set[str] = set()
    for b in branches:
        if b["label"]:
            seen.add(b["display_label"])  # 显式名是人的数据，不改写
            continue
        base = b["display_label"]
        i = 2
        while b["display_label"] in seen:
            b["display_label"] = f"{base}-{i}"
            i += 1
        seen.add(b["display_label"])

    total_nodes = len(nodes)
    counted = sum(b["node_count"] for b in branches)
    mainline_count = sum(1 for n in nodes if n["is_mainline"])
    unassigned = [
        n["id"] for n in nodes
        if not n["is_mainline"] and n["id"] not in assigned
    ]
    return {
        "totals": {
            "nodes": total_nodes,
            # 主线节点数（今日生产快照 49）。与下面的 unassigned_mainline_count 一起
            # 构成覆盖守恒（§6.1 A1）：
            #   Σ branch.node_count + mainline_count + unassigned_mainline_count == nodes
            "mainline_count": mainline_count,
            # ⚠️ **名称易误读：这不是"主线节点数"**（主线数看 mainline_count），而是
            # 「**非主线却归不进任何分支**」的节点数（§4.2 注释的原意 / 泄漏哨兵）。
            # **>0 即说明分类有漏洞**：要么 parent 链断了/悬空，要么视图过滤把某个节点的
            # 父切在了视图外 —— 出现即代表本次聚合不完整，必须显式消化，不许静默吞。
            # 今日生产快照实测 = 0；D1 泄漏期那 19 个被误置 false 的 complete 因仍能沿
            # parent 链到达其 reject 根，故落在分支里（node_count 22）而**不是**这里 ——
            # 它们由 `mainline_leak_suspect` 那个正交哨兵负责指认（§6.1 A9）。
            "unassigned_mainline_count": len(unassigned),
            "branches": len(branches),
            "converged": sum(1 for b in branches if b["converged"]),
            # §3.3：unsettled = 有 open 且无 settled（这就是老板要的「没完成的分支」）
            "unsettled": sum(
                1 for b in branches if b["open_count"] > 0 and b["settled_count"] == 0
            ),
            "parked_only": sum(
                1 for b in branches if b["settled_count"] > 0 and b["open_count"] == 0
            ),
        },
        "branches": branches,
    }


#: /branches 接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_LINEAGE_BRANCHES_PARAMS = frozenset({"root_id", "project_id"})


@router.get("/branches")
async def list_lineage_branches(
    request: Request,
    root_id: str | None = Query(default=None, min_length=1),
    project_id: str | None = Query(default=None, min_length=1),
    db: AsyncSession = Depends(get_db),
):
    """**只读**分支聚合（D2 契约 §4.2）—— 不建表、不写库、不回填（§5.1 读时派生）。

    - 不传参数：全库聚合；传 `root_id`：单棵决策树；传 `project_id`：按项目过滤。
    - `root_id` 指向不存在的树 → 404（与同文件其它端点"未知 id → 404"同款）；
      `project_id` 是过滤器，无节点时返回空聚合（200）。
    - `complete` 节点的终态看**源任务 status**（done/dropped），故需一次
      `tasks.id → status` 批量映射（只查出现的 source_ref，不做全表扫）。
    卡 d50be7be：**本端点**未声明的 query 参数一律 **422**（不是全局口径）。
    """
    _reject_unknown_query(request, _LINEAGE_BRANCHES_PARAMS)
    conditions = []
    # 敏感隔离阶段 2：分支聚合只在可见节点上计算（隐藏节点的分支不进结果，
    # 也不参与分支根/终态判定 —— 否则节点计数差会反推敏感树规模）。
    if not is_privileged_request(request):
        conditions.append(visible_child_clause(LineageNode))
    if root_id:
        conditions.append(LineageNode.root_id == root_id)
    if project_id:
        conditions.append(LineageNode.project_id == project_id)

    query = select(LineageNode)
    for cond in conditions:
        query = query.where(cond)
    query = query.order_by(LineageNode.depth, LineageNode.created_at)
    rows = (await db.execute(query)).scalars().all()
    if root_id and not rows:
        raise HTTPException(status_code=404, detail="lineage tree not found")

    nodes = [_node_dict(n) for n in rows]
    refs = {n["source_ref"] for n in nodes if n["node_type"] == "complete" and n["source_ref"]}
    task_status: dict[str, str] = {}
    if refs:
        tq = select(Task.id, Task.status).where(Task.id.in_(refs))
        task_status = {tid: st for tid, st in (await db.execute(tq)).all()}

    result = compute_branches(nodes, task_status)
    result["generated_at"] = datetime.now(UTC).isoformat()
    return result


@router.patch("/{node_id}", dependencies=[Depends(require_write_token)])
async def update_lineage_node(
    node_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    body: LineageNodePatchBody | None = Body(default=None),
    status: str | None = Query(default=None),
    branch_label: str | None = Query(default=None),
    title: str | None = Query(default=None),
):
    """更新节点元数据（status / branch_label / title）。

    **参数形态（E1）**：JSON body 与 query 参数**都支持，body 优先**（同名字段以 body 为准）。
    body 里的未知字段 → **422**（不再静默忽略）。修前只有 query 生效：`PATCH ... -d '{"branch_label":"X"}'`
    会返回 **200 而库里什么都没变**（实测），调用方看到 200 会以为成功。

    **列宽（E1）**：`branch_label` 截到 `BRANCH_LABEL_MAX`(=20) 并过**树内唯一化**
    （重名会让前端两条分支挤进同一泳道 = 契约文档 L3 雷1「泳道坍缩」）；`title` 截到
    `LINEAGE_TITLE_MAX`(=200)。SQLite 的 VARCHAR 既不截断也不报错，写入侧是唯一防线。
    选择"截断 + 唯一化"而不是"超长 422"：前者与 D2 两条写入路径（dismiss / upstream
    supersede）的既有口径一致（同一缺陷类同一药方），且不新造"昨天能存今天 422"的隐性破坏；
    截断本身会**制造重名**，所以必须配唯一化才闭合。响应回的就是**真正落库的值**。

    status 变更走白名单；不写新节点（状态本身就是决策结果的一部分，
    决策理由在创建节点时已落 note —— 避免"改状态产生两条账"的噪声）。
    """
    _reject_unknown_query(request, _WRITE_PARAM_NAMES["patch"])  # E86/卡 5f1bbb62
    status = _body_or_query(body, "status", status)
    branch_label = _body_or_query(body, "branch_label", branch_label)
    title = _body_or_query(body, "title", title)

    if status is not None and status not in LINEAGE_STATUSES:
        raise HTTPException(status_code=422, detail=f"status must be one of {sorted(LINEAGE_STATUSES)}")
    node = await db.get(LineageNode, node_id)
    if node is None:
        raise HTTPException(status_code=404, detail="lineage node not found")
    # 敏感隔离阶段 3 写闸：隐藏项目的谱系节点 ⇒ 403（读侧 404）。
    if await hidden_from_request(db, node.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    if status is not None:
        node.status = status
    if branch_label is not None:
        new_label = branch_label[:BRANCH_LABEL_MAX]
        # 值没变 = 无操作（不能走唯一化：自己的旧值在"已占用"集合里，会把自己顶成 A2）
        if new_label != (node.branch_label or ""):
            node.branch_label = (
                await _unique_label_within_limit(db, root_id=node.root_id or node.id, base=new_label)
                if new_label else ""
            )
    title = _clamp_title(title)
    if title is not None:
        node.title = title
    await db.commit()
    await db.refresh(node)
    return _node_dict(node)


@router.post("/{node_id}/revive", dependencies=[Depends(require_write_token)])
async def revive_lineage_node(
    node_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    body: LineageActionBody | None = Body(default=None),
    note: str | None = Query(default=None),
    actor: str | None = Query(default=None),
):
    """复活（方案 §2.1 最值钱的场景）：被否决/搁置的分支条件已满足，
    从该节点长出新分支。新节点 node_type=complete 视为里程碑推进，
    status=active，父指向被复活节点；同 root（同一决策树内长枝）。

    **参数形态（E1）**：`note` / `actor` 走 JSON body 或 query 都行（body 优先）；
    两边都没给 → 422（与修前"缺必填 query"同码，不是新破坏）。body 未知字段 → 422。
    """
    _reject_unknown_query(request, _WRITE_PARAM_NAMES["revive"])  # E86/卡 5f1bbb62
    note = _body_or_query(body, "note", note)
    actor = _body_or_query(body, "actor", actor)
    if note is None:
        raise HTTPException(status_code=422, detail="note is required (JSON body or query ?note=)")
    if actor is None:
        raise HTTPException(status_code=422, detail="actor is required (JSON body or query ?actor=)")
    actor = _validate_lineage_actor(actor, endpoint="POST /{id}/revive")  # E86 复核 (c)
    parent = await db.get(LineageNode, node_id)
    if parent is None:
        raise HTTPException(status_code=404, detail="lineage node not found")
    # 敏感隔离阶段 3 写闸：复活隐藏项目的节点 ⇒ 403（会新写一条继承其 project_id 的节点）。
    if await hidden_from_request(db, parent.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    node = await record_lineage(
        db,
        node_type="promote",
        project_id=parent.project_id,
        note=note,
        actor=actor,
        parent_id=parent.id,
        title=f"复活自 {parent.title or parent.node_type}",
    )
    # E1：base 取父的 label（存量可能是手工 PATCH 的 20 字符值），故唯一化必须同时保证 ≤20
    node.branch_label = await _unique_label_within_limit(
        db,
        root_id=parent.root_id or parent.id,
        base=parent.branch_label or "R",
    )
    node.is_mainline = False  # 复活长出的是分支，不是主线
    await db.commit()
    await db.refresh(node)
    return _node_dict(node)


@router.post("/{node_id}/merge", dependencies=[Depends(require_write_token)])
async def merge_lineage_node(
    node_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    body: LineageActionBody | None = Body(default=None),
    note: str | None = Query(default=None),
    actor: str | None = Query(default=None),
):
    """合并回主线（绿色虚线场景）：分支结论回归主线。
    分支节点 status→merged，merged_from 记录来源；并在主线锚点落一条合并节点。

    **参数形态（E1）**：`note` / `actor` 走 JSON body 或 query 都行（body 优先）；
    两边都没给 → 422；body 未知字段 → 422（见 `app/schemas/lineage.py`）。
    **query 未知字段 → 422**（E86/卡 5f1bbb62，与 body 同口径）。
    """
    _reject_unknown_query(request, _WRITE_PARAM_NAMES["merge"])  # E86/卡 5f1bbb62
    note = _body_or_query(body, "note", note)
    actor = _body_or_query(body, "actor", actor)
    if note is None:
        raise HTTPException(status_code=422, detail="note is required (JSON body or query ?note=)")
    if actor is None:
        raise HTTPException(status_code=422, detail="actor is required (JSON body or query ?actor=)")
    actor = _validate_lineage_actor(actor, endpoint="POST /{id}/merge")  # E86 复核 (c)
    branch = await db.get(LineageNode, node_id)
    if branch is None:
        raise HTTPException(status_code=404, detail="lineage node not found")
    # 敏感隔离阶段 3 写闸：合并隐藏项目的分支 ⇒ 403（会改该分支 status 并写合并节点）。
    if await hidden_from_request(db, branch.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    if branch.is_mainline:
        raise HTTPException(status_code=422, detail="mainline node cannot merge into itself")

    branch.status = "merged"
    branch.merged_from = [branch.id]

    # 在主线（root 最近的 mainline 节点）下挂合并结果节点
    anchor = (
        await db.execute(
            select(LineageNode)
            .where(LineageNode.root_id == (branch.root_id or branch.id), LineageNode.is_mainline.is_(True))
            .order_by(LineageNode.depth.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    node = await record_lineage(
        db,
        node_type="adopt",
        project_id=branch.project_id,
        note=note,
        actor=actor,
        parent_id=anchor.id if anchor else branch.parent_id,
        title=f"合并自分支 {branch.branch_label or branch.id[:8]}",
    )
    node.merged_from = [branch.id]
    await db.commit()
    await db.refresh(node)
    return _node_dict(node)


@router.post("/{node_id}/fork", dependencies=[Depends(require_write_token)])
async def fork_lineage_node(
    node_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    body: LineageForkBody | None = Body(default=None),
    note: str | None = Query(default=None),
    actor: str | None = Query(default=None),
    title: str | None = Query(default=None),
    branch_label: str | None = Query(default=None),
):
    """从此节点分叉出新候选方案（原型 linAct('fork')，lineage.js:172-177）。

    新节点：node_type='fork'、status='suggested'、is_mainline=False、
    parent 指向本节点（继承 root/depth）。注意节点位置始终挂在本节点下，
    不随父节点是否主线而改变其「候选分支」身份（is_mainline 强制 False）。
    找不到 node → 404（与同文件其它端点一致）。

    **参数形态（E1）**：四个字段都走 JSON body 或 query（body 优先）。修前这里也是
    query-only，且**可选字段的静默丢弃**比 PATCH 更隐蔽：`?note=..&actor=..` + body
    `{"title":"X"}` → **200，但 title 退化成自动派生值**（实测）。

    **列宽（E1）**：`branch_label` 截到 20 并保证唯一化后仍 ≤20；`title` 截到 200。
    **query 未知字段 → 422**（E86/卡 5f1bbb62，与 body 同口径）。
    """
    _reject_unknown_query(request, _WRITE_PARAM_NAMES["fork"])  # E86/卡 5f1bbb62
    note = _body_or_query(body, "note", note)
    actor = _body_or_query(body, "actor", actor)
    title = _clamp_title(_body_or_query(body, "title", title))
    branch_label = _body_or_query(body, "branch_label", branch_label)
    if note is None:
        raise HTTPException(status_code=422, detail="note is required (JSON body or query ?note=)")
    if actor is None:
        raise HTTPException(status_code=422, detail="actor is required (JSON body or query ?actor=)")
    actor = _validate_lineage_actor(actor, endpoint="POST /{id}/fork")  # E86 复核 (c)
    parent = await db.get(LineageNode, node_id)
    if parent is None:
        raise HTTPException(status_code=404, detail="lineage node not found")
    # 敏感隔离阶段 3 写闸：分叉隐藏项目的节点 ⇒ 403（会新写一条继承其 project_id 的节点）。
    if await hidden_from_request(db, parent.project_id, request):
        raise HTTPException(status_code=403, detail=WRITE_FORBIDDEN_DETAIL)
    node = await record_lineage(
        db,
        node_type="fork",
        project_id=parent.project_id,
        note=note,
        actor=actor,
        parent_id=parent.id,
        title=title or f"候选：{parent.title or parent.node_type}",
    )
    # status 不再在此处单点赋值：fork→suggested 由 `services/lineage.py` 的
    # NODE_TYPE_STATUS 映射表统一给出（D2 §3.1）。单点赋值只覆盖本端点 ——
    # 脚本直调 `record_lineage(node_type='fork')` 会静默落成 active（"同一语义两处定义"）。
    node.is_mainline = False  # 分叉产出的是候选分支，不是主线（即便父是主线）
    # 同一父节点 fork 多次时全部继承 parent label → 前端泳道坍缩（L3 雷1），
    # 树内唯一化：第二个起变「新2」「新3」…（E1：用户传入的 label 也要截到 20，
    # 且唯一化后的结果同样不许超限 —— base 恰好 20 字符又重名时 old 路径会产出 21 字符）
    node.branch_label = await _unique_label_within_limit(
        db,
        root_id=parent.root_id or parent.id,
        base=branch_label or (parent.branch_label or "新"),
    )
    await db.commit()
    await db.refresh(node)
    return _node_dict(node)
