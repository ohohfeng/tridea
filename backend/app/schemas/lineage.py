"""谱系写端点的 JSON body 契约（E1：堵住"200 但静默无写入"）。

背景（卡 6978de3d，2026-09-23 复核者实测，本文件作者已复现）：`PATCH /api/lineage/{id}`
此前**只声明 query 参数**，于是 `PATCH ... -d '{"branch_label":"X"}'` 得到 **HTTP 200 而
库里什么也没变**（body 被完全忽略），调用方看到 200 会以为成功。同款形态在 `fork`
的**可选字段**（`title` / `branch_label`）上也成立：query 传 `note/actor` + body 传
`title`，返回 200 但 title 退化成自动派生值。

修法（本仓惯例优先）：**与本仓其它 PATCH/POST 一致，接受 JSON body**——
`tasks` / `projects` / `notes` / `combos` / `ai/specs` / `tasks/steps` 六个端点的
PATCH 全都是 body 形态，`PATCH /api/lineage/{id}` 是唯一的例外。故这里补齐 body，
并保留 query（前端 `api.patch(url, null, {params})` 与既有测试都走 query，不能删）。

`extra="forbid"`：把"字段名拼错"这一类**同样会静默无写入**的形态转成 **422 明确拒绝**
（实测修前 `{"branch_lable": "TYPO"}` → 200 无写入）。两种坑一起堵，缺一不可：
只加 body 不 forbid → 拼错字段仍静默；只 forbid 不接 body → 正确字段反而被拒。
"""

from pydantic import BaseModel, ConfigDict


class LineageNodePatchBody(BaseModel):
    """`PATCH /api/lineage/{node_id}` 的 JSON body（与 query 参数等价，**body 优先**）。

    - 三个字段都是可选：没传的字段**不动**（不是清空）；
    - 显式 `null` 与 query 的 `None` 同义（= 不改该字段）；
    - 未知字段 → 422（`extra="forbid"`），不再静默忽略。
    """

    model_config = ConfigDict(extra="forbid")

    status: str | None = None
    branch_label: str | None = None
    title: str | None = None


class LineageActionBody(BaseModel):
    """`revive` / `merge` 的 JSON body（与 query 参数等价，**body 优先**）。

    这两个端点原本把 `note` / `actor` 声明为**必填 query**，body 里的同名字段被忽略 →
    最坏情况 422（缺必填），最好情况是 fork 的可选字段被静默丢弃。统一成 body+query
    双通道后，"参数形态"不再有第二种可能。

    **只声明 `note` / `actor`**：这两个端点不接受 `title` / `branch_label`
    （revive 的 title/label 由父节点派生、merge 的 title 由分支名派生）。传了 → 422，
    而不是"收了但不用"—— 后者正是本卡要消灭的"看着 200 其实没生效"。
    """

    model_config = ConfigDict(extra="forbid")

    note: str | None = None
    actor: str | None = None


class LineageForkBody(LineageActionBody):
    """`fork` 的 JSON body：比 revive/merge 多两个**真的会写入**的可选字段。"""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    branch_label: str | None = None
