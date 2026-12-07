"""排期拓扑排序 —— v4.0 P2（§11 #8③：排期只对 open 状态任务计算）。

Kahn 拓扑排序 + 优先队列：
- 输入任务列表（应为 status 不在 done/dropped 的 open 任务，过滤在 API 层做）；
- 边 = Task.depends_on（list[str] 存 task_id）；
- 排序键：priority 升序（0=P0 最高）→ due_at 升序（None 视为无穷大）→ created_at 升序；
- 环处理：环上及被环阻塞的节点归入 cycle_ids（不进 ordered），不抛异常；
- depends_on 引用不存在/不在输入集的 id：忽略该依赖（不报错，不参与入度）——
  由此终态任务退出排期后，依赖它的任务自动不再被它阻塞。
"""

import heapq
from datetime import datetime

from app.models.task import Task

# 时间排序哨兵：None 视为无穷大（排到末尾）
_MAX_DT = datetime.max


def _sort_key(task: Task):
    """(priority asc, due_at asc(空=∞), created_at asc)。"""
    return (
        task.priority if task.priority is not None else 2**31 - 1,
        task.due_at if task.due_at is not None else _MAX_DT,
        task.created_at if task.created_at is not None else _MAX_DT,
    )


def topo_order_tasks(tasks: list[Task]) -> tuple[list[str], list[str]]:
    """Kahn 拓扑排序。返回 (ordered_ids, cycle_ids)。

    - ordered_ids：满足依赖关系的可行执行顺序，同层按排序键取；
    - cycle_ids：环上及被环阻塞、无法进入 ordered 的任务 id（保输入相对顺序）。
    """
    if not tasks:
        return [], []

    by_id = {t.id: t for t in tasks}
    # 去重依赖（depends_on 可能重复写同一 id，重复边只计一次入度）
    edges = {tid: set() for tid in by_id}
    indegree = {tid: 0 for tid in by_id}
    for t in tasks:
        seen = set()
        for dep in t.depends_on or []:
            # 引用不存在/不在输入集的 id：忽略（不建边、不参与入度）
            if dep not in by_id or dep in seen:
                continue
            seen.add(dep)
            edges[dep].add(t.id)
            indegree[t.id] += 1

    heap = []
    for tid, deg in indegree.items():
        if deg == 0:
            # 元组比较：key 相同再比 id，保证确定性
            heapq.heappush(heap, (_sort_key(by_id[tid]), tid))

    ordered: list[str] = []
    while heap:
        _, tid = heapq.heappop(heap)
        ordered.append(tid)
        for child in edges[tid]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(heap, (_sort_key(by_id[child]), child))

    ordered_set = set(ordered)
    # 剩余 = 环上或挂在环后永远无法清零入度的节点，保输入相对顺序
    cycle_ids = [t.id for t in tasks if t.id not in ordered_set]
    return ordered, cycle_ids
