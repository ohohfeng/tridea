"""WS-F（卡 task-17）：**只读** `GET /api/issues` —— 让板面看见真实的 issue 存量。

## 为什么要有这个端点

看板「问题」chip 数的是 `tasks.source` 前缀 `issue:` 的**任务卡** —— 实测唯一那张已 dropped
⇒ 前端永远显示 **0**。而真实记录在 Hindsight：**181 个 ISS**（2 open / 5 fixed / 173 待判定）。
「板面显示 0」与「库里有 181 条」之间的这道缝，就是本端点要补的。

## 数据从哪来：一个**文件**，不是 Hindsight 连接

后端**不连** Hindsight。理由：
  · 任务板进程不该持有记忆库的凭约/超时风险（那是记忆系统的活）；
  · 索引是**机械可复现**的（`scripts/issue_index.py`，同输入两次逐字节相同），
    没有「实时性」可失 —— 失的只是新鲜度，而新鲜度由 `stale_seconds` 显式暴露。

    /data/issue-index.json（容器 /data 命名卷，容器重建不丢）
      ↑ 由 app/services/issue_index.py 生成（容器内 scheduler_loop 每 6h 刷新一次）
      ↑ CLI 手动重建：python -m scripts.issue_index --write-json /data/issue-index.json

2026-10-26（卡 8896068f）：生成器与索引已从 B 槽 home 迁入 tridea —— 索引是 tridea
的功能，不再依赖任何槽位的 home，任何槽都通过本端点读同一份数据。

路径可经 env `TRIDEA_ISSUE_INDEX` 覆盖（本地开发/测试指向 tmp 文件）。
宿主机直跑（无 /.dockerenv）默认 `backend/data/issue-index.json`，不会往盘根 /data 写。

## 三条硬口径（本仓「不许假装」家族）

1. **文件缺失 ⇒ 503**，detail 里写明「先跑 `scripts/issue_index.py --write-json`」。
   **绝不回 200 空列表** —— 那正是「看起来完全正常的错数据」：前端会把「没生成索引」
   显示成「没有问题」，比报错危险得多（本仓反复消灭的形态：肯定句没有肯定证据）。
2. **JSON 解析失败 ⇒ 503**，detail 带原始异常（哪一行坏了对修的人才有用）。
3. **未声明的 query 参数 ⇒ 422**（`reject_unknown_query`，本仓铁律；列出合法参数名）。

## 过滤语义

`?status=`（等值匹配 `rows[].status`）与 `?project=`（`rows[].projects` 含它）**AND**。
两者都只作用于 `rows`；`by_status` / `by_project` / `refs` / `iss_total` **照原样透传**
（它们是全量统计，过滤后仍描述全库 —— 若跟着过滤，前端就再也看不到「总共有多少」）。
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request

from app.api.query_guard import reject_unknown_query
from app.services.issue_index import STATUS_ORDER, default_index_json_path

logger = logging.getLogger("tridea.issues")

router = APIRouter(tags=["issues"])

#: 索引文件路径。容器内 /data（生产形态）；宿主机直跑 backend/data；env 可覆盖。
DEFAULT_INDEX_PATH = default_index_json_path()

#: 生成命令（503 detail 里要给出的自救路径，逐字可抄）
_REGEN_HINT = (
    f"python -m scripts.issue_index --write-json {DEFAULT_INDEX_PATH}"
    "（脚本 scripts/issue_index.py）"
)

#: 本端点接受的 query 参数（守卫白名单，必须与函数签名逐字一致）
_ISSUES_PARAMS = frozenset({"status", "project"})


def _index_path() -> str:
    return os.environ.get("TRIDEA_ISSUE_INDEX") or DEFAULT_INDEX_PATH


def _load_index() -> dict:
    """读 + 解析索引文件。任何失败都**抛 503**（绝不退化成 200 空列表）。"""
    path = _index_path()
    try:
        with open(path, encoding="utf-8") as fh:
            raw = fh.read()
    except FileNotFoundError:
        raise HTTPException(
            status_code=503,
            detail=(
                f"issue 索引文件不存在：{path} —— 容器内调度每 6h 会自动生成；"
                f"要立即重建就在容器里跑 `{_REGEN_HINT}`。"
                "（本端点不返回空列表：文件缺失 ≠ 没有问题，那是两件事）"
            ),
        )
    except OSError as e:
        raise HTTPException(
            status_code=503,
            detail=f"issue 索引文件读不到：{path}（{type(e).__name__}: {e}）",
        )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise HTTPException(
            status_code=503,
            detail=(
                f"issue 索引不是合法 JSON：{path}（{type(e).__name__}: {e}）—— "
                f"重新生成：`{_REGEN_HINT}`"
            ),
        )
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=503,
            detail=f"issue 索引顶层不是对象：{path}（got {type(data).__name__}）",
        )
    return data


def _allowed_statuses(data: dict) -> set[str]:
    """本索引里可出现的状态集合：词表 ∪ 文件里实际出现的 by_status/by_status_extra。

    B5（2026-10-26）：status 是**枚举**，拼错必须 422 并列出合法值 —— 不能
    200/count=0 把「拼错了」显示成「0 个问题」（同 503 不能装空列表）。
    """
    # "unknown" 是 issue 台账的**合法历史状态**（HINT 词表里也有），不能因为当前快照
    # 恰好没有 unknown 行就 422 —— 否则同一请求的合法性随数据漂移（2026-10-26 复核 P2）。
    allowed = set(STATUS_ORDER) | {"冲突", "unknown"}
    for key in ("by_status", "by_status_extra"):
        bucket = data.get(key) or {}
        if isinstance(bucket, dict):
            allowed |= set(bucket)
    return allowed


def _stale_seconds(generated_at: str) -> int | None:
    """now - generated_at（整数秒）。解析不了 ⇒ None（**不谎报 0**）。"""
    if not generated_at:
        return None
    try:
        # 脚本写的是 `%Y-%m-%dT%H:%M:%SZ`；容忍带偏移的 ISO（fromisoformat 的 Z 要替换）
        ts = datetime.fromisoformat(str(generated_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - ts).total_seconds()))


@router.get("/api/issues")
async def list_issues(
    request: Request,
    status: str | None = Query(None, description="等值匹配 rows[].status（open|fixed|待判定|…）"),
    project: str | None = Query(None, description="rows[].projects 含该项目（如 tridea）"),
):
    """只读索引快照；过滤只作用于 `rows`，统计字段透传全量。"""
    reject_unknown_query(request, _ISSUES_PARAMS, endpoint="GET /api/issues")

    data = _load_index()

    if status is not None:
        allowed = _allowed_statuses(data)
        if status not in allowed:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"status 未登记：{status!r}；合法值 {sorted(allowed)}。"
                    "拼错枚举不会静默返回 0 条（那会把「拼错了」显示成「没有问题」）。"
                ),
            )

    rows = data.get("rows") or []
    if not isinstance(rows, list):
        raise HTTPException(
            status_code=503,
            detail=f"issue 索引的 rows 不是数组：{_index_path()}（got {type(rows).__name__}）",
        )
    if status is not None:
        rows = [r for r in rows if isinstance(r, dict) and r.get("status") == status]
    if project is not None:
        rows = [
            r for r in rows
            if isinstance(r, dict) and project in (r.get("projects") or [])
        ]

    out = dict(data)                      # 透传（generated_at/memories/iss_total/by_status/by_project/refs…）
    out["rows"] = rows
    out["count"] = len(rows)              # 本响应行数（过滤后）
    out["filters"] = {"status": status, "project": project}
    out["stale_seconds"] = _stale_seconds(data.get("generated_at") or "")
    out["index_path"] = _index_path()     # 让前端/排查知道这份数据从哪来
    return out
