import uuid
from datetime import datetime, timezone

from sqlalchemy import String, Text, DateTime, Float, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.constants import (
    INSIGHT_KIND_DEFAULT,
    INSIGHT_STATE_DEFAULT,
    RISK_LEVEL_DEFAULT,
)
from app.database import Base
from app.models.types import JsonValue


class Insight(Base):
    """自优化建议卡 insights —— v4.0 P3（方案 §2.1）。

    外部 agent（Hermes 等）经 /api/insights 写入观点卡；tridea 自身不生成建议。
    强制约束（§5.3.9）：writer + evidence + confidence + model 四缺一拒绝落库。

    新表；由 Base.metadata.create_all 建表，不进 run_migrations
    （schema_migrations 测试断言精确版本列表，与 P1/P2 同例）。
    """

    __tablename__ = "insights"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    kind: Mapped[str] = mapped_column(String(20), default=INSIGHT_KIND_DEFAULT, index=True)
    target_project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    related_project_ids: Mapped[list] = mapped_column(JsonValue, default=list)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    rationale: Mapped[str] = mapped_column(Text, default="")
    # 强制 evidence：引用 note/combo/spec/task id，不可无依据生成（§5.3.9 约束 2）
    evidence: Mapped[list] = mapped_column(JsonValue, default=list)
    risk: Mapped[str] = mapped_column(Text, default="")
    risk_level: Mapped[str] = mapped_column(String(20), default=RISK_LEVEL_DEFAULT)
    # 成本/工作量估计（自由文本或枚举，由 agent 自报，不做强约束）
    effort: Mapped[str] = mapped_column(String(20), default="")
    state: Mapped[str] = mapped_column(String(20), default=INSIGHT_STATE_DEFAULT, index=True)

    # 写回方标识（§5.3.9 约束 5）：human | agent:<name>
    writer: Mapped[str] = mapped_column(String(100), default="human", index=True)
    # 生成所用的模型名（§5.3.9 约束 5：缺 model 拒绝落库，事后可归因）
    model: Mapped[str] = mapped_column(String(100), default="")
    # 置信度 0-1（§5.3.9：观点永远带置信度）
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)

    # ── T-49：决策理由同事务只读快照 ─────────────────────────────
    # 谱系节点（lineage_nodes）才是决策账的单一事实源；这三列仅为
    # 「列表回显 / 幂等补写判断 / 直接审计」而存在，**不得有独立写入口**
    # （禁止单独 PATCH insights.decision_note）。可空、无默认、无外键
    # （与 app_specs.project_id 同风格）；迁移 332 对老库补齐。
    #
    # ⚠️ 长度口径（T-49b M8）：本列 VARCHAR(1000)，而同一条理由写入谱系时走
    # sanitize_note 截到 2000（app/services/activity.py ACTIVITY_NOTE_MAX_CHARS）。
    # 两者必须是同一个字符串，否则「以谱系为准」（见 lineage-model-notes.md D-5）
    # 会退化成两个都不可信。写入前统一走 `api/insights.py::_fit_decision_note`：
    # 先脱敏、再截到 **两者中较小的上限**（即本列的 1000），谱系侧不再二次截断。
    # 改本列长度时**必须同步改那里**，反之亦然 —— 两处分叉正是本条要防的事。
    decision_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)  # human | agent:<name>
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    computed_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))

    # ── T-53：原地迭代（版本号 + 最近修订者/时间）──────────────────
    # 老板口径：未审批时如果有新方向，要能「原地迭代更新同一条建议」，
    # 而不是新建一条（新建必然碎成一堆重复建议）。
    # 这三列是**当前版指针**，全文历史在 insight_revisions（每版含当时的依据
    # 与修订理由）；三列不得有独立写入口（禁止单独 PATCH insights.revision），
    # 唯一写入方是 POST /api/insights/{id}/revise。可空/有默认、**不加索引**
    # （迁移 336 对老库补齐；与 332 决策快照同风格）。
    revision: Mapped[int] = mapped_column(Integer, default=1)
    revised_by: Mapped[str | None] = mapped_column(String(100), nullable=True)  # human | agent:<name>
    revised_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
