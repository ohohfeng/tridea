import logging
import re
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
# 缺身份口径与任务侧**同源**（D / 卡 f7fd8008）：判据与开关都在 tasks_ext / constants，不另写第二份。
from app.api.query_guard import reject_unknown_query
from app.api.tasks_ext import (
    _is_real_identity,
    _missing_actor_value,
    check_declared_write_actor,
    require_write_token,
)
from app.database import get_db
from app.constants import PAGE_SIZE_MAX
from app.models.activity import ActivityLog
from app.models.project import Project
from app.models.task import Task
from app.schemas.insight import actor_name_error
from app.services.repo_paths import normalize_repo_path, same_repo_path
from app.schemas.project import ProjectCreate, ProjectList, ProjectResponse, ProjectUpdate
from app.services.activity import record_activity
# 敏感隔离阶段 1（总卡 267e64a4）：身份判定与可见性条件。**必须叠加在写鉴权之后**，
# 只作用于「项目 create/update 的敏感字段」与「敏感项目本身的读/写」，不改 require_write_token。
from app.sensitivity import (
    PRIVILEGE_REQUIRED_DETAIL,
    is_privileged_request,
    visible_projects_clause,
)

logger = logging.getLogger("tridea.projects")
router = APIRouter(prefix="/api/projects", tags=["projects"])


def _jsonable(value):
    """把要进 activity `detail` 的值归一化成 JSON 可存形态（E22/task-42）。

    为什么必须有：`activity_log.detail` 是 `JsonValue`（= `json.dumps`），**datetime 直接塞进去
    会在 flush 时抛 `TypeError`**；而 `record_activity` 是**静默降级**的（异常只 warning 不外抛）
    ⇒ 症状是"档案改了、账却没记上、且无人知晓"。本仓既有口径就是 `isoformat()`
    （见 `app/api/lineage.py:115`），这里顺手把嵌套结构一起处理。
    """
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def _audit_actor(x_actor: Optional[str], token_actor: str = "human") -> str:
    """审计 actor（E22/task-42；鉴权口径 task-45；**缺身份口径 D/卡 f7fd8008**）。

    取值三层（顺序即优先级）：
      ① **显式 `X-Actor`**（agent 自报身份，与任务侧 `by` 同性质）—— 格式和绑定检查后用于归因；
      ② 写鉴权依赖 `require_write_token` 给出的 actor —— 只采信 `agent:<name>`；
         返回 `"human"` 时沿用现有兜底规则，落到 ③；
      ③ **身份没到达** ⇒ 记 `unattributed`（或按 `MISSING_ACTOR_POLICY` 直接 422）——
         **绝不冒充 human**。

    ⚠️ 为什么 ③ 如此重要（D 的原始现象，Lead 2026-10-01 在 projects 上复现）：修前第 53 行兜底
    是 `"human"` ⇒ 不带 `--by` 的 `project create` 落 `actor=human`，
    "谁建的档案"这一层**不可信**；而 P1 刚把 `project create` 变成常用路径 ⇒ 会被高频触发。
    与任务侧同源：判据/开关都在 `app/api/tasks_ext.py` + `app/constants.py`，此处**复用**不另写。

    两个参数都可能是**未解析的 `Depends`/`Header` 对象** —— 测试会直调端点函数
    （如 `update_project(pid, data, db)`），此时它们保持默认对象 ⇒ 两种都不算身份 ⇒ 走 ③
    （测试想断言身份就显式传字符串）。**绝不把非 str 写进 DB**（`record_activity` 是静默降级的，
    写坏值只会 warning 掉，变成"改了却没账"的隐蔽失败）。

    分工：**鉴权由 `require_write_token` 负责**（配了 `TRIDEA_TOKEN` 时它先 401 掉非法调用），
    本函数在格式检查后复用绑定校验，再决定"记谁"；`X-Actor` 不是权限凭据。
    """
    explicit = x_actor.strip() if isinstance(x_actor, str) and x_actor.strip() else None
    if explicit is not None:
        _ve = actor_name_error(explicit)
        if _ve:
            # 自报的脏值 ⇒ **422 fail-loud**（与任务侧 by/source 同口径），而不是静默回落到 human
            raise HTTPException(status_code=422, detail=f"X-Actor 不合规：{_ve}")
        check_declared_write_actor(explicit, field="X-Actor")
        return explicit
    if isinstance(token_actor, str) and _is_real_identity(token_actor.strip()):
        v = token_actor.strip()
        _ve = actor_name_error(v)
        if _ve:
            raise HTTPException(status_code=422, detail=f"写鉴权 actor 不合规：{_ve}")
        return v
    # ③ 身份没到达：unattributed（或按策略 422）—— 绝不冒充 human
    return _missing_actor_value("POST/PATCH /api/projects")



def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "project"


async def _unique_slug(db: AsyncSession, base: str, exclude_id: str | None = None) -> str:
    slug = base
    n = 2
    while True:
        q = select(Project.id).where(Project.slug == slug)
        if exclude_id:
            q = q.where(Project.id != exclude_id)
        if not await db.scalar(q):
            return slug
        slug = f"{base}-{n}"
        n += 1


async def _assert_repo_path_free(db: AsyncSession, repo_path: Optional[str],
                                  exclude_id: str | None = None,
                                  *, privileged: bool = True) -> None:
    """写入侧查重（P2-F3）：**归一化后相等**的路径 ⇒ **409**。

    为什么必须在这儿拦（而不是只靠 CLI）：CLI 的 `create` 只是**前置检查**，裸 HTTP / 并发调用绕过它
    ⇒ 服务端允许两个项目登记同一路径（复核实测 201）。两条路都必须拦，且**判据只有一个** ——
    归一化用的是与 `project which` 同一个纯函数（`app/services/repo_paths.py`），
    否则就会出现"CLI 说重复、API 说没事"的两套口径（P2-F1/F3 的实测现场）。

    **子目录不算重复**（嵌套项目合法）—— `same_repo_path` 只比归一化后的**相等**。

    敏感隔离阶段 1（`privileged=False`）：409 的 detail 里原本会列出重复项目的
    `slug（repo_path）`——若命中的是**普通身份不可见的敏感项目**，这等于用"试路径"把
    敏感项目的 slug/路径枚举出来。故非特权身份命中不可见项目时只回**通用 409 文案**
    （不列 slug/路径；唯一泄漏是"该路径已被占用"这个不可避免的事实，与保留查重闸相权衡）。
    ⚠️ 这是**响应文案**层面的最小修，不是阶段 2 的逐端点过滤。
    """
    if not (repo_path or "").strip():
        return
    rows = (await db.execute(
        select(Project.id, Project.slug, Project.repo_path, Project.sensitive)
    )).all()
    same = [
        (pid, slug, rp, bool(sensitive)) for pid, slug, rp, sensitive in rows
        if pid != exclude_id and same_repo_path(rp, repo_path)
    ]
    if not same:
        return
    if not privileged and any(sensitive for _pid, _slug, _rp, sensitive in same):
        raise HTTPException(
            status_code=409,
            detail=(
                "repo_path 已被登记 —— 同一路径只允许一个项目（写操作被拒，不是静默加后缀）。"
                "该路径的登记信息对当前身份不可见；请换一个路径。"
            ),
        )
    listed = "; ".join(f"{slug}（{rp}）" for _pid, slug, rp, _sensitive in same)
    raise HTTPException(
        status_code=409,
        detail=(
            f"repo_path 已被登记：{listed} —— 同一路径只允许一个项目（写操作被拒，"
            f"不是静默加后缀）。要挂卡：tridea task add -p <上面那个 slug>；"
            f"确实要挪路径请走 PATCH 并同时改旧项目。"
        ),
    )


async def _resolve_project(db: AsyncSession, project_id: str) -> Project:
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@router.post("", response_model=ProjectResponse, status_code=201)
async def create_project(
    data: ProjectCreate,
    # ⚠️ 顺序刻意与任务侧一致：**db 在前**，鉴权/头参数在后。
    # 直调端点函数的测试（tests/test_p1_taskboard.py）按位置传 db：`create_project(data, db)`，
    # 把新参数插在 db 之前会让位置绑定错位（E42 曾因此打红那份测试，本卡修正）。
    db: AsyncSession = Depends(get_db),
    x_actor: Optional[str] = Header(default=None, alias="X-Actor"),
    token_actor: str = Depends(require_write_token),
    # 敏感隔离阶段 1：Request 放在**所有既有参数之后**（直调端点的测试按位置传 db：
    # `create_project(data, db)` —— 插队会让 db 绑到别的形参上，E42 同款坑）。
    request: Request = None,
):
    # 敏感隔离阶段 1：**普通身份不得创建敏感项目**（403）。这是叠加在写鉴权之后的
    # 第二层：未配 TRIDEA_SENSITIVE_TOKEN 时 fail-closed（没人能创建敏感项目），
    # 普通项目的创建路径（不传 sensitive / 传 False）完全不受影响。
    privileged = is_privileged_request(request)
    if data.sensitive and not privileged:
        raise HTTPException(status_code=403, detail=PRIVILEGE_REQUIRED_DETAIL)

    # P2-F3：写入侧查重（409）—— 在算 slug 之前，先把"路径复用"这条拦掉
    await _assert_repo_path_free(db, data.repo_path, privileged=privileged)
    slug = data.slug.strip() if data.slug else ""
    if not slug:
        slug = _slugify(data.name)
    slug = await _unique_slug(db, slug)
    actor = _audit_actor(x_actor, token_actor)

    project = Project(
        name=data.name,
        slug=slug,
        repo_path=data.repo_path,
        status=data.status,
        completion=data.completion,
        tech_stack=data.tech_stack or [],
        direction=data.direction,
        pain_points=data.pain_points,
        last_incident_at=data.last_incident_at,
        stability_days=data.stability_days,
        tags=data.tags or [],
        # 敏感隔离阶段 1：仅当特权身份显式要求（否则上面已 403）；默认 False = 普通项目。
        sensitive=bool(data.sensitive),
    )
    db.add(project)
    await db.flush()  # 先落地 id（uuid default 在 flush 时生成），activity 才能绑到正确的项目

    # E22/task-42：创建也留痕（同文件仅此两个写端点：POST 建 / PATCH 改，此前都零留痕）。
    # `changed_keys` 对创建 = 本次写入的字段集（与 PATCH 同形，便于机读统一）。
    created = {k: getattr(project, k, None) for k in data.model_dump()}
    created["slug"] = project.slug  # 可能被唯一化（name-2 之类），记最终值
    # 敏感隔离阶段 1：**普通项目**（sensitive=False，即默认值/无变化）不在审计里新增该键 ——
    # 这样未配令牌 + 无敏感行的部署连 `GET /api/activity` 的 detail 也与改动前逐字相同
    # （回归契约比卡面点名的两个 GET 更宽；审计只在"真的是敏感项目"时记录该事实）。
    if not data.sensitive:
        created.pop("sensitive", None)
    await record_activity(
        db,
        actor=actor,
        action="create_project",
        task_id=None,  # 项目级事件：activity_log 无 entity 列，项目身份写进 detail
        note=f"project {project.slug}",
        detail={
            "endpoint": "POST /api/projects",
            "project_id": project.id,
            "project_slug": project.slug,
            "changed_keys": sorted(created),
            "old": None,  # 创建前没有值
            "new": _jsonable(created),
        },
    )

    await db.commit()
    await db.refresh(project)
    logger.info("Project created: %s (%s)", project.name, project.slug)
    return project


async def _attach_task_stats(db: AsyncSession, projects: list[Project]) -> list[ProjectResponse]:
    """给项目挂上任务统计，供卡片自动推导完成度。

    完成度不再手工拖动（无客观标准，12 个项目曾全是 0%）。
    改为：已完成 ÷ 未废弃任务。无任务 → None（UI 显示「—」，而非假的 0%）。
    dropped 是废弃态，不计入分母——否则废弃任务越多完成度越低，不合理。
    """
    if not projects:
        return []

    rows = (
        await db.execute(
            select(
                Task.project_id,
                func.count(Task.id),
                func.sum(case((Task.status == "done", 1), else_=0)),
            )
            .where(Task.project_id.in_([p.id for p in projects]), Task.status != "dropped")
            .group_by(Task.project_id)
        )
    ).all()
    stats = {r[0]: (int(r[1] or 0), int(r[2] or 0)) for r in rows}

    # 卡 2a942477 / B2：**最近一次 activity**（按项目聚合，一次查询、无 N+1）。
    # 为什么派生而不存列：`projects.last_activity_at` 实测 **0/23 非空**（无写入方、无人填），
    # 而 activity 表里**本来就有**这个事实 ⇒ 与 T-33 对 `upstream_has_update` 同一条纪律
    # （「只存事实、读取时现算」）。
    # ⚠️ `activity_log` **没有 `project_id` 列**（实测 AttributeError）——
    # 它只挂 `task_id`（项目级事件 task_id 为 NULL）⇒ 必须 **join tasks** 才能按项目聚合。
    # 这正是"不实测就会写错"的地方：列名想当然（ActivityLog.project_id）会 500。
    act_rows = (
        await db.execute(
            select(Task.project_id, func.max(ActivityLog.created_at))
            .join(Task, Task.id == ActivityLog.task_id)
            .where(Task.project_id.in_([p.id for p in projects]))
            .group_by(Task.project_id)
        )
    ).all()
    last_activity = {r[0]: r[1] for r in act_rows if r[0]}

    now = datetime.now(timezone.utc)
    out: list[ProjectResponse] = []
    for p in projects:
        total, done = stats.get(p.id, (0, 0))
        resp = ProjectResponse.model_validate(p)
        resp.task_total = total
        resp.task_done = done
        resp.completion_derived = (done / total) if total > 0 else None
        # 稳定性天数：**由 `last_incident_at` 推算**（`models/project.py:31` 的注释早就这么写了，
        # 但那一列从来没有被计算过 ⇒ 实测 0/23）。无事故记录 ⇒ None（UI 显示「—」，不是假的 0）。
        inc = p.last_incident_at
        if inc is not None:
            if inc.tzinfo is None:
                inc = inc.replace(tzinfo=timezone.utc)
            resp.stability_days_derived = max((now - inc).days, 0)
        resp.last_activity_at_derived = last_activity.get(p.id)
        out.append(resp)
    return out


#: 本端点接受的 query 参数名（守卫见 query_guard；卡 d50be7be）。
_PROJECTS_LIST_PARAMS = frozenset({"page", "size", "status", "q"})


@router.get("", response_model=ProjectList)
async def list_projects(
    request: Request,
    page: int = 1,
    size: int = 50,
    status: str = "",
    q: str = "",
    db: AsyncSession = Depends(get_db),
):
    reject_unknown_query(request, _PROJECTS_LIST_PARAMS, endpoint="GET /api/projects")
    conditions = []
    # 敏感隔离阶段 1：**普通身份**（无特权令牌 / 未配令牌）只能看到普通项目；
    # 特权身份看到全部。未配令牌 = 没人特权（fail-closed），而本阶段库中无敏感行
    # ⇒ 普通视图与改动前逐字相同（回归基线 tests/fixtures/sensitivity_p1_baseline.json）。
    if not is_privileged_request(request):
        conditions.append(visible_projects_clause())
    if status:
        conditions.append(Project.status == status)
    if q:
        like = f"%{q}%"
        conditions.append(or_(Project.name.ilike(like), Project.slug.ilike(like)))

    total_q = select(func.count()).select_from(Project)
    for cond in conditions:
        total_q = total_q.where(cond)
    total = await db.scalar(total_q)

    eff_size = min(size, PAGE_SIZE_MAX)
    query = select(Project)
    for cond in conditions:
        query = query.where(cond)
    query = query.order_by(Project.created_at.desc()).offset((page - 1) * eff_size).limit(eff_size)
    result = await db.execute(query)
    items = result.scalars().all()
    return ProjectList(items=await _attach_task_stats(db, list(items)), total=total or 0)


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(project_id: str, db: AsyncSession = Depends(get_db), request: Request = None):
    project = await _resolve_project(db, project_id)
    # 敏感隔离阶段 1：普通身份读敏感项目 ⇒ **404**（不是 403）—— 与「项目不存在」的响应
    # 逐字相同，连"这个 id 是敏感项目"这一位信息都不暴露（用户裁决 R-20261122-06：
    # 普通身份"连是否存在都不可见"）。特权身份照常 200。
    # ⚠️ 写路径对敏感项目用 403（卡片明确要求）：403/404 的不对称是本阶段的有意选择 ——
    #    读要隐藏存在性，写要给出"禁止"的明确语义；阶段 2 如要统一成 404 需改本断言。
    if project.sensitive and not is_privileged_request(request):
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@router.patch("/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: str,
    data: ProjectUpdate,
    # ⚠️ 同 create_project：**db 必须留在第 3 位**（任务侧同序）——
    # 直调测试写的是 `update_project(pid, data, db)`，插队会让位置绑定错位。
    db: AsyncSession = Depends(get_db),
    x_actor: Optional[str] = Header(default=None, alias="X-Actor"),
    token_actor: str = Depends(require_write_token),
    # 敏感隔离阶段 1：同 create_project —— Request 放最后，保直调测试的位置参数兼容。
    request: Request = None,
):
    project = await _resolve_project(db, project_id)
    # 敏感隔离阶段 1（写闸）：
    # ① **敏感项目上的任何写**（含把它降级成普通项目）都需要特权身份 ⇒ 403；
    # ② 普通身份**显式置 sensitive=true**（把普通项目升级成敏感项目）⇒ 403；
    # ③ 显式 sensitive=null / false 按"不改"处理（见 schemas/project.py 的字段注释），
    #    不会把敏感项目误降级，也不会在普通项目上产生无意义变更。
    # 与 create 同一条纪律：未配 TRIDEA_SENSITIVE_TOKEN ⇒ fail-closed，没人能过。
    privileged = is_privileged_request(request)
    if project.sensitive and not privileged:
        raise HTTPException(status_code=403, detail=PRIVILEGE_REQUIRED_DETAIL)
    update_data = data.model_dump(exclude_unset=True)
    if update_data.get("sensitive") is True and not privileged:
        raise HTTPException(status_code=403, detail=PRIVILEGE_REQUIRED_DETAIL)

    # P2-F3：改 repo_path 也要查重（与 create 同一判据、同一纯函数）；排除自己。
    if "repo_path" in update_data and update_data["repo_path"] != project.repo_path:
        await _assert_repo_path_free(
            db, update_data["repo_path"], exclude_id=project.id, privileged=privileged)

    # E22/task-42：**逐列比对真变化**（changed[key] = (old, new)），供 activity 留痕。
    # 为什么必须逐列比：这几列是上游检查 / compare 链接 / 本机版本采集的**输入**
    # （repo_path、upstream_url、upstream_known_version），改过却无痕就无法追溯
    # "上游卡为什么突然变了"。
    changed: dict[str, tuple] = {}

    if "slug" in update_data and update_data["slug"]:
        slug = update_data["slug"].strip() or _slugify(project.name)
        new_slug = await _unique_slug(db, slug, exclude_id=project.id)
        if new_slug != project.slug:
            changed["slug"] = (project.slug, new_slug)

    # T-33：upstream_url / upstream_known_version 必须允许置空（清空上游链接、
    # 清除已知版本），否则传 None 会被下面的跳过逻辑静默吞掉，用户永远清不掉。
    nullable_fields = {
        "repo_path", "direction", "pain_points", "last_incident_at", "stability_days",
        "upstream_url", "upstream_known_version",
    }
    for key, value in update_data.items():
        if key == "slug":
            continue
        if value is None and key not in nullable_fields:
            continue
        # is_locked=False 是合法写入（False 不是 None），此处不得用 falsy 判断
        old = getattr(project, key, None)
        if old == value:
            continue  # 同值写入 ⇒ 不写库、不产生 activity（避免噪声）
        changed[key] = (old, value)

    if changed:
        # 待改字段已确定；先校验并解析审计身份，再修改 ORM 对象。
        actor = _audit_actor(x_actor, token_actor)
        for key, (_, value) in changed.items():
            setattr(project, key, value)
        keys = sorted(changed)
        await record_activity(
            db,
            actor=actor,
            action="update_project",
            task_id=None,  # 项目级事件（同 POST）：项目身份进 detail
            # note 会经 sanitize_note（脱敏 + 截断）
            note=f"project {project.slug} 档案更新：{'、'.join(keys)}",
            detail={
                "endpoint": "PATCH /api/projects/{project_id}",
                "project_id": project.id,
                "project_slug": project.slug,
                "changed_keys": keys,
                # old/new 只带**真变化**的列；显式置空表现为 new=None
                # （凭据类键名由 record_activity → redact_detail 的**词边界词表**打码）
                "old": _jsonable({k: changed[k][0] for k in keys}),
                "new": _jsonable({k: changed[k][1] for k in keys}),
            },
        )
    else:
        logger.info("Project patch 无真变化，未留痕: %s", project.slug)

    await db.commit()
    await db.refresh(project)
    return project
