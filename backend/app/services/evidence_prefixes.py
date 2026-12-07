"""evidence 前缀约定的**唯一真源**（叶子模块）。

为什么单独一个文件（卡 0ad57557 · W5b / 审计 F-10）：
    「note / doc / commit / file」这份约定同时被三端消费 —— 后端分组
    （app/api/tasks_ext.py）、CLI 的本地校验与分组渲染（app/cli.py）、
    前端展示（frontend/src/pages/TasksPage.tsx）。此前后端与 CLI **各写一份字面量**，
    于是单点改动就是一处静默不一致：
      · CLI 分组整条不显示（表头按 raw 计数、展示按本地表取值 ⇒ 数目自相矛盾、exit=0 零信号）
      · 前端分组键 undefined ⇒ groups[prefix].push 抛 TypeError ⇒ 整张卡面崩
    收敛到本模块后，后端与 CLI **结构上不可能**再各写一份。

⚠️ 依赖纪律：本模块是叶节点 —— **禁止** import app.api.* / app.schemas.* / app.database /
fastapi / sqlalchemy。理由是 CLI 的启动路径会 import 它（app/cli.py 顶层），
把 Web 框架拖进 CLI 启动 = 用一个新缺陷换旧缺陷。
守卫：tests/test_evidence_prefix_parity.py 里
  · test_leaf_module_pulls_no_web_framework（子进程 import 后断言 sys.modules 里没有 fastapi/sqlalchemy）
  · test_cli_still_starts_without_the_web_stack（子进程跑 tridea --help ⇒ exit 0）
"""

#: evidence 引用前缀（**顺序即分组展示顺序**）。改这里 = 改契约，三端同步生效。
#: `issue` 是 issue 台账的引用前缀（`issue:ISS-YYYYMMDD-slug`，见
#: app/schemas/task.py 的 `_issue_source_form` 校验与 api/tasks.py 的 `source_prefix` 读面）——
#: 它复用本表做**单一真源**，不另建第二份字面量（那份字面量正是本模块要消灭的东西）。
EVIDENCE_PREFIXES: tuple[str, ...] = ("note", "issue", "doc", "commit", "file")

#: 兜底分组名：无前缀 / 未知前缀都落这里（原样展示，不丢不猜）。
#: 放这里是为了让 "other" 也只有一份真源（CLI 的顺序表尾部 + 前端分组键尾部都用它）。
EVIDENCE_OTHER_GROUP = "other"
