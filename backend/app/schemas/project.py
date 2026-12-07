import logging
from datetime import datetime
from typing import Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app.constants import PROJECT_STATUS_DEFAULT, PROJECT_STATUSES

logger = logging.getLogger("tridea.projects")

# upstream_url 的长度上限（task-45）：正常 forge 链接远低于此，超过基本是脏数据/注入尝试
_UPSTREAM_URL_MAX = 500


def _validate_upstream_url(v: Optional[str]) -> Optional[str]:
    """`upstream_url` 必须是**绝对 http(s) URL**（老板 2026-09-23 拍板三项之一，task-45）。

    为什么要管：E42 实测 `'not a url at all'` 能被照单存下 ⇒ 采集侧静默取不到、UI 可能把它
    当链接渲染（`javascript:` 之类更是纯风险）。

    规则（刻意的边界）：
    - `None` ⇒ **合法**（清空用 null；前端实测发的就是 null，见 `ProjectsPage.tsx:467` `v || null`）；
    - 纯空白 / 空串 ⇒ 422，并在信息里提示"要清空请传 null"；
    - scheme 必须 ∈ {http, https}、必须有主机名、不得含空白字符、长度 ≤ 500；
    - **不限制成只能 github**：其它 forge / 自建 Gitea 都应能填（搜索回填与既有数据可能有别的
      主机）。非 github 主机**只记一条 info 提示、不报错**。
    - 首尾空白会被 strip 后存（`' https://x/y '` ⇒ 存 `'https://x/y'`）。

    ⚠️ 已知既有行为（**本卡不扩大范围**）：`services/upstream_jobs.py:579` 只解析
    `https?://github\\.com/...` ⇒ **非 github 主机能存进来、但采集侧静默取不到版本**。
    """
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError("upstream_url 必须是字符串或 null")
    url = v.strip()
    if not url:
        raise ValueError("upstream_url 不能是空串/纯空白；要清空请传 null")
    if len(url) > _UPSTREAM_URL_MAX:
        raise ValueError(f"upstream_url 过长（{len(url)} 字符 > {_UPSTREAM_URL_MAX}）")
    if any(ch.isspace() for ch in url):
        raise ValueError("upstream_url 不能含空白字符")
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError as exc:  # 例如非法 IPv6 字面量
        raise ValueError(f"upstream_url 不是合法 URL：{exc}") from exc
    if parts.scheme not in ("http", "https"):
        raise ValueError(
            "upstream_url 必须是绝对 http(s) URL（例如 https://github.com/owner/repo）"
        )
    if not parts.netloc or not host:
        raise ValueError("upstream_url 缺少合法主机名（要清空请传 null）")
    if host != "github.com":
        # 可读提示，**不报错**：采集侧当前只解析 github 主机
        logger.info("upstream_url 非 github 主机（采集侧当前只解析 github）：%s", host)
    return url


class ProjectCreate(BaseModel):
    name: str
    slug: Optional[str] = None
    repo_path: Optional[str] = None
    status: str = PROJECT_STATUS_DEFAULT
    completion: float = 0.0
    tech_stack: list[str] = []
    direction: Optional[str] = None
    pain_points: Optional[str] = None
    last_incident_at: Optional[datetime] = None
    stability_days: Optional[int] = None
    tags: list[str] = []
    # 敏感隔离阶段 1（总卡 267e64a4）：显式声明"这是敏感项目"必须由**特权身份**发起。
    # 普通身份传 True ⇒ 端点 403（`app/sensitivity.py`）。默认 False = 普通项目 ⇒
    # 既有调用方（CLI / 前端只发 name/repo_path/status）不传该键，行为逐字不变。
    sensitive: bool = False

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("project name must not be blank")
        return v

    @field_validator("status")
    @classmethod
    def _status_whitelist(cls, v: str) -> str:
        if v not in PROJECT_STATUSES:
            raise ValueError(f"status must be one of {PROJECT_STATUSES}")
        return v

    @field_validator("completion")
    @classmethod
    def _completion_range(cls, v: float) -> float:
        if v < 0 or v > 1:
            raise ValueError("completion must be between 0 and 1")
        return v

    # task-50（E45 建议 + 老板 R-10「未知字段禁写」同原则补到创建端点）：
    # 此前 `POST {'name':'x','upstream_known_verion':'v9'}` ⇒ **201 且字段被静默忽略**，
    # 即**建出一条残缺记录** —— 比 PATCH 的 no-op 更糟（PATCH 什么都没改）。
    # 前端只发 `{name, repo_path, status}`，全仓 `ProjectCreate(` 构造点只用合法字段 ⇒ 不打破调用方。
    model_config = ConfigDict(extra="forbid")


class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    slug: Optional[str] = None
    repo_path: Optional[str] = None
    status: Optional[str] = None
    completion: Optional[float] = None
    tech_stack: Optional[list[str]] = None
    direction: Optional[str] = None
    pain_points: Optional[str] = None
    last_incident_at: Optional[datetime] = None
    stability_days: Optional[int] = None
    tags: Optional[list[str]] = None
    # T-33：锁 + 上游跟踪（可写字段）
    is_locked: Optional[bool] = None
    upstream_url: Optional[str] = None
    upstream_known_version: Optional[str] = None
    # 敏感隔离阶段 1（总卡 267e64a4）：置 True（新建敏感项目）与置 False（解除敏感）
    # **都需要特权身份**；普通身份任一种 ⇒ 403。不传 = 不改；显式 null 也按"不改"处理
    # （`nullable_fields` 不含它 ⇒ PATCH {"sensitive": null} 是 no-op，不会把敏感项目
    # 误降级成普通项目）。⚠️ 本字段刻意**不进 ProjectResponse**：阶段 1 的回归契约要求
    # 未配令牌 + 无敏感行时响应逐字不变（特权视图暴露留给阶段 2 统一设计）。
    sensitive: Optional[bool] = None

    # task-45（老板拍板）：**未知字段禁写** —— 与 done/note 体同口径（daf58aa6 先例）。
    # 此前拼错一个字母（如 upstream_known_verion）会 200 且什么都不改 = 静默 no-op，
    # 「我传了却没生效」这类无声失败正是本仓反复处理的缺陷族。
    model_config = ConfigDict(extra="forbid")

    @field_validator("upstream_url")
    @classmethod
    def _upstream_url_absolute(cls, v: Optional[str]) -> Optional[str]:
        return _validate_upstream_url(v)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("project name must not be blank")
        return v

    @field_validator("status")
    @classmethod
    def _status_whitelist(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in PROJECT_STATUSES:
            raise ValueError(f"status must be one of {PROJECT_STATUSES}")
        return v

    @field_validator("completion")
    @classmethod
    def _completion_range(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and (v < 0 or v > 1):
            raise ValueError("completion must be between 0 and 1")
        return v


class ProjectResponse(BaseModel):
    id: str
    name: str
    slug: str
    repo_path: Optional[str] = None
    status: str
    completion: float
    tech_stack: list = []
    direction: Optional[str] = None
    pain_points: Optional[str] = None
    last_activity_at: Optional[datetime] = None
    last_review_at: Optional[datetime] = None
    last_incident_at: Optional[datetime] = None
    stability_days: Optional[int] = None
    tags: list = []
    # T-33：锁 + 上游跟踪
    is_locked: bool = False
    upstream_url: Optional[str] = None
    upstream_latest_version: Optional[str] = None
    upstream_known_version: Optional[str] = None
    upstream_checked_at: Optional[datetime] = None
    # 派生：latest 有值 且 != known → 有新版本。不物化列，读取时现算。
    upstream_has_update: bool = False
    # T-33b：任务统计（非 DB 列，list 接口聚合填充）。
    # 完成度环改自动推导：completion_derived = task_done / task_total（无任务 → None）。
    # 手工 completion 列保留在 DB 但 UI 不再使用（可后续迁移废弃）。
    task_total: int = 0
    task_done: int = 0
    completion_derived: Optional[float] = None
    # 卡 2a942477 / B2（老板 2026-10-04 授权）：把"可以算出来的"改成**派生**，不再靠人填。
    # 实测（生产 23 个项目）：`last_activity_at` / `last_review_at` / `last_incident_at` /
    # `stability_days` **全是 0/23 非空** —— 因为**没有任何写入方**，也没人在界面上填。
    # 而 `models/project.py:31` 的注释自己就写着「stability_days 由 last_incident_at 推算」，
    # 却把它做成了一个**存起来、永不计算**的列 —— 这就是"渲染了但永远为空"的典型形状。
    #
    # 处置（与 T-33 对 `upstream_has_update` 同一条纪律：「只存事实、读取时现算」）：
    #   · `stability_days_derived`：距上次事故的天数（**有 `last_incident_at` 才算**，否则 None）；
    #   · `last_activity_at_derived`：该项目的**最近一次 activity**（activity 表里就有，不必人填）；
    # 原存储列**保留**（不删数据），但 UI 改用派生值 —— 与 `completion` / `completion_derived`
    # 完全同款的处理方式（本仓已有先例，不新造模式）。
    stability_days_derived: Optional[int] = None
    last_activity_at_derived: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def _derive_has_update(self):
        # 加锁项目一律无提示（卡片零提示语义），派生结果也强制为 False，
        # 避免前端漏判 is_locked 时把旧提示显示出来。
        if self.is_locked:
            self.upstream_has_update = False
        else:
            self.upstream_has_update = bool(
                self.upstream_url
                and self.upstream_latest_version
                and self.upstream_latest_version != self.upstream_known_version
            )
        return self


class ProjectList(BaseModel):
    items: list[ProjectResponse]
    total: int
