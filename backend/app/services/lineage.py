"""决策谱系写入服务 —— v4.0 P2（方案 §2.4 写入时机）。

只在四种时刻写节点：promote（想法提升为任务）/ complete（任务完成）/
adopt / reject（候选方案采纳/否决，P3 insights 落地后用）。
日常编辑任务文本不写节点，避免树被噪声淹没。

纪律：
- note（决策理由）必填，为空抛 HTTPException 422（§2.3 铁律：任务 done 的 --note
  与谱系 decision_note 是同一条账本纪律）；
- node_type 走 constants.LINEAGE_NODE_TYPES 白名单（常量单一来源）；
- 双向同步：同一动作同时落 activity_log（action=f"lineage_{node_type}"，
  历史留痕）与 lineage_nodes（决策谱系），在同一事务内由调用方统一 commit。
"""

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import LINEAGE_NODE_TYPES
from app.models.lineage import LineageNode
from app.services.activity import record_activity, sanitize_note


# ── node_type → 初始 status 完整映射（六值，D2 分支契约 §3.1）──────────────
# 这是前端画布配色的语义来源（LineagePage.tsx 的 metaOf/statusLabelOf：
# rejected = 被否虚线 muted，其余 = 活跃实线 mint）。
# record_lineage 此前从不设 status → 所有节点恒为默认 active，会导致「被否的建议」
# 被画布误绘成主线活跃步骤（语义反了）。T-49 只落了 reject→rejected 一条并把完整表
# 记为挂账；**D2（docs/plans/lineage-branch-contract.md §3.1，老板 2026-09-22 接受）
# 把挂账结清**：六值全落，同一语义不再有第二处定义
# （`api/lineage.py` 的 fork 端点原有一句单点 `node.status = "suggested"`，本批删除）。
# - promote→active：唯一写入方是 revive，产出的是**新分支的起点**，分支尚未收敛；
# - complete→active：**保持不动**。status 是决策轴、complete 是执行轴，把"执行完成"
#   写成"决策采纳"会让决策账承载执行态，并与同一条链上的 adopt 节点双重计数
#   （§3.2 三条反证）。"是否收敛"由读时派生（看源任务 status），不在这里发明新值；
# - adopt→adopted：唯一的「决策已采纳」值（insights adopt + lineage merge 两处写入）；
# - reject→rejected：被否（insights dismiss + upstream supersede）；
# - fork→suggested：候选待处置。**移进映射表的意义**：绕过 fork 端点直调
#   `record_lineage(node_type='fork')` 的脚本过去会静默落成 active（单点赋值只覆盖
#   端点路径），现在任何写入路径都拿到同一个值；
# - revise→active：原地迭代 = 决策仍在演进（T-53 明确"状态不变"）。
NODE_TYPE_STATUS: dict[str, str] = {
    "promote": "active",
    "complete": "active",
    "adopt": "adopted",
    "reject": "rejected",
    "fork": "suggested",
    "revise": "active",
}


# ── is_mainline 继承规则（D1：被否不传染，分支形体才传染）───────────────────
# 病灶（实测）：旧实现无条件 `node.is_mainline = parent.is_mainline`，叠加下方
# 「reject 自身置 False」→ **「被否」这一事实沿链向下传染**：挂在 rejected 之后的
# 节点全部继承 False。真库只读快照（2026-09-23，容器 /data/tridea.db）实测：
# 最大谱系树（root 7b6eb542，49 节点）= 26 主线 + 3 reject + **20 个被画成死支的
# complete**（depth 29→48 连续一条链，depth 48 是当天刚落库的 T-55）。
# 后果：画布 `lineageLayout.ts` 的边样式以**子节点**为准（`:126-160`：先判子节点
# status（rejected/parked → muted 灰虚线），再判 `is_mainline` → accent 2.6 粗实线
# + arm 箭头），这 20 个 status=active 的「已完成」落到最后分支，被判成活跃分支的
# mint 细线（1.6 / 无箭头），并被放到分支泳道而非主线泳道。
#
# 新规则两条（缺一不可）：
# 1) **被否不传染**：父 `is_mainline=False` 且父 `node_type=='reject'` → 子回落到
#    主线 True。理由：reject 是**对某个候选的判决**，不是分支容器 —— 它没有
#    branch_label / 没有分支身份；被否的候选若要继续做，必须显式 fork / revive
#    （那一步才长出分支容器）。判决之后发生的下一件事属于主干 —— 真库正是如此：
#    连续 3 条 reject（d26-28）之后，20 条 complete 一条一条继续在主干上推进。
# 2) **分支形体才传染**：父若是 fork 分支（is_mainline 由 `api/lineage.py` 的
#    fork 端点显式置 False），子一律继承 False、**不回落**。理由：fork 之后在
#    分支里继续 done，那是**分支自己的推进**；把它拉回主线会抹掉分支推进
#    （分支的历史被并进主干，画布上这条分支整条消失）。故回落判据取「父是不是
#    reject」，**不是**「父是不是非主线」——后者会把整条分支吸回主干，是本规则
#    要避免的第二种语义反转（与旧 bug 同构，方向相反）。revive 产出的节点同理
#    （父是 promote，不是 reject → 不回落），分支内推进留在分支上。
MAINLINE_FALLBACK_EXEMPT_TYPES: frozenset[str] = frozenset({"fork"})
"""不发生「父被否 → 回落主线」的 node_type。

回落范围 = **所有非分支形体的 node_type**（complete / adopt / revise / promote /
reject 都回落），不是只回落 complete。取舍依据：
- 只回落 complete 会漏掉同源泄漏 —— reject 之后采纳一条建议（adopt）或原地迭代
  （revise）同样是「主干上的下一件事」，仍会被画成灰/绿细线死支（真库 d24/d25 的
  adopt 就在主干上，可见该位置语义上属于主干）。
- 唯一必须排除的是**分支形体**本身：fork 是「新分支的起点」，即便它的父恰好是
  reject，也不能借「父被否」把自己翻成主线 —— 否则 `reject → fork` 会画成
  「被否的判决直接续出主线」，与本次要修的 bug 同构。
- reject 自身不在排除表里也无妨：它在 `record_lineage` 末尾被无条件置 False
  （见下方 T-49b M4 注释），回落结果会被覆盖，行为与旧实现一致。
"""


def _inherited_is_mainline(parent: LineageNode, node_type: str) -> bool:
    """子节点继承到的 is_mainline（D1 规则，见上方注释；单一判据来源）。

    - 父在主干上 → 子也在主干上（原样继承，与旧实现一致）；
    - 父非主干且父是 reject → 子回落到主干 True（「被否」不传染），
      但**分支形体**（fork）除外：它是新分支的起点，不参与回落；
    - 其余（父是 fork / revive 等分支形体）→ False：分支内推进留在分支上。
    """
    if parent.is_mainline:
        return True
    if parent.node_type == "reject" and node_type not in MAINLINE_FALLBACK_EXEMPT_TYPES:
        return True
    return False


async def unique_branch_label(
    db: AsyncSession,
    *,
    root_id: str | None,
    base: str,
) -> str:
    """分支标签树内唯一化（L3 前瞻债雷1）：同 root 内已有同名 label 则追加序号。

    背景：前端按 branch_label 分泳道（lineageLayout.ts），同 label 同 depth 的
    两个节点会拿到完全相同的 (x, y) —— 卡片完全重叠不可点选。触发路径：
    - 同一父节点 fork 两次 → 两次都继承 parent.branch_label（如都叫「新」）；
    - 多次 revive → 兜底「R」全部同名。
    规则：base 未被占用 → 原样；占用 → base2 / base3 …（与原型 revive 的
    「R+」语义相近但可读性更好，且对已有数据零迁移）。
    """
    if not base:
        base = "新"
    q = select(LineageNode.branch_label).where(
        LineageNode.root_id == (root_id or ""),  # root_id 理论上必非空；防御空值
        LineageNode.branch_label.isnot(None),
    )
    taken = set((await db.execute(q)).scalars().all())
    if base not in taken:
        return base
    i = 2
    while f"{base}{i}" in taken:
        i += 1
    return f"{base}{i}"


async def record_lineage(
    db: AsyncSession,
    *,
    node_type: str,
    source_ref: str | None = None,
    project_id: str | None = None,
    note: str,
    actor: str,
    parent_id: str | None = None,
    title: str = "",
) -> LineageNode:
    """写一条决策谱系节点 + 联动 activity_log（同事务，调用方 commit）。

    决策理由为空 / node_type 不在白名单 → HTTPException 422。

    P4 树结构：parent_id 提供时自动继承父节点的 root_id 并 depth=父+1、
    is_mainline 按 D1 规则推导（父被否 → 子回落主线；父是分支形体 → 子留在分支，
    见 `_inherited_is_mainline`）；未提供时**自动串链**——找同项目最近的节点
    挂为其子（连线语义，老板 2026-09-11 拍板回填），同项目无节点才自立根。
    """
    if not note or not note.strip():
        raise HTTPException(status_code=422, detail="note is required for lineage node")
    if node_type not in LINEAGE_NODE_TYPES:
        raise HTTPException(
            status_code=422,
            detail=f"node_type must be one of {LINEAGE_NODE_TYPES}",
        )

    detail = {
        "node_type": node_type,
        "source_ref": source_ref,
        "project_id": project_id,
    }
    await record_activity(
        db,
        actor=actor,
        action=f"lineage_{node_type}",
        note=note,
        detail=detail,
    )

    node = LineageNode(
        node_type=node_type,
        source_ref=source_ref,
        project_id=project_id,
        note=sanitize_note(note),
        actor=actor,
        title=title or "",
        # T-49：按 node_type 推导初始 status（见 NODE_TYPE_STATUS 注释，前端画布配色语义来源）。
        # 本批只映射 reject→rejected，其余保持默认 active。
        status=NODE_TYPE_STATUS.get(node_type, "active"),
    )
    # 树结构继承：显式传父挂父；未传则自动串链（同项目最近节点做父，
    # 让 done/adopt 自动写点连成决策链而非一片孤根——老板拍板 2026-09-11）
    if not parent_id and project_id:
        tip = (
            await db.execute(
                select(LineageNode)
                .where(LineageNode.project_id == project_id)
                .order_by(LineageNode.created_at.desc(), LineageNode.depth.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if tip is not None:
            parent_id = tip.id
    if parent_id:
        parent = await db.get(LineageNode, parent_id)
        if parent is None:
            raise HTTPException(status_code=400, detail=f"parent lineage node {parent_id} not found")
        node.parent_id = parent.id
        node.root_id = parent.root_id or parent.id
        node.depth = (parent.depth or 0) + 1
        # D1：不再无条件继承父的 is_mainline（那是「被否沿链传染」的病灶）——
        # 走 `_inherited_is_mainline`：父被否时子回落主线，父是分支形体时子留分支。
        node.is_mainline = _inherited_is_mainline(parent, node_type)
        node.project_id = node.project_id or parent.project_id
    else:
        node.is_mainline = True

    # T-49b M4：被否（reject）= 决策的**死支**，不是主线延续 —— 必须显式置 False。
    # 放在继承父 / 自立根**之后**：无父分支必置 1，有父分支也**可能**是 1
    # （父在主干上、或父是被否节点且本节点非分支形体时回落 → 1），而前端
    # `lineageLayout.ts` 的边样式只看**子节点**自身（先判 status、再判 is_mainline），
    # 若本节点还带着 is_mainline=1，「被否的建议」就会被画成主线推进 —— 恰好是本需求
    # 要修的语义反转。
    # 与 fork/revive 的处理同构（`api/lineage.py` 的 revive/fork 都在 record 之后
    # 显式置 False）。D1 改动**不动这条**：被否节点自身永远非主线，变的只是
    # 「被否之后下一件事」的归属（见 MAINLINE_FALLBACK_EXEMPT_TYPES 注释）。
    if node_type == "reject":
        node.is_mainline = False

    db.add(node)
    await db.flush()
    # 根节点 root_id 指向自身（flush 后才有 id）
    if node.root_id is None:
        node.root_id = node.id
        await db.flush()
    return node
