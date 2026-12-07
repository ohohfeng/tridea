# 架构与能力边界

[返回首页](../../README.md) · [配置](configuration.md) · [开发](development.md)

Tridea 由 React 工作台、FastAPI 服务、SQLite 数据库与进程内后台任务组成。CLI 是 HTTP 薄客户端，不直接操作数据库。外部 agent 通过 CLI 或 API 接入；仓库没有内置一个能自主完成全部工程任务的通用 agent。

```mermaid
flowchart LR
    UI[React 工作台] --> API[FastAPI /api]
    CLI[CLI 与外部 agent] --> API
    API --> DB[(SQLite)]
    API --> Jobs[持久作业队列]
    Jobs --> Worker[进程内 worker]
    Scheduler[进程内 scheduler] --> Jobs
    Worker --> Optional[可选模型 / 搜索 / 上游服务]
    API --> FileQueue[文件处置队列]
    FileQueue --> Executor[受配置与授权约束的执行器]
    Executor --> Files[已授权本地目录]
```

## 界面入口

| 路由 | 职责 |
| --- | --- |
| `/` | 开工台，按状态聚焦当前任务 |
| `/projects`、`/tasks` | 项目档案、任务看板与时间轴 |
| `/inbox`、`/wall` | 想法捕获与纸条回看 |
| `/insights`、`/lineage` | 建议处置、版本与决策谱系 |
| `/combos`、`/recommend`、`/specs` | 可选 AI 组合与方案文档 |
| `/requirements-derived` | 已生成需求归并结果的读取与回源 |
| `/files` | 文件巡检、预览与处置工作流 |
| `/cli`、`/orch`、`/flow` | 接入说明、后台工作与流程信息 |
| `/settings` | 模型、调度、令牌与外观设置 |

上表为逻辑路由。`frontend/src/main.tsx` 使用 HashRouter，浏览器直达地址带 `/#/`，例如 `http://127.0.0.1:8010/#/tasks`。路由在 `frontend/src/App.tsx` 注册；页面说明与导航分组在 `pagemeta.ts`，API 客户端在 `services/api.ts`。界面存在入口不代表相关外部服务已经配置或全部能力在当前平台可用。

## 后端与数据

`backend/app/main.py` 注册领域路由与生命周期。核心 API 分为项目、任务与动态、纸条、建议、需求、谱系、作业、设置、文件等模块。请求经 schema 校验与权限依赖后访问 SQLAlchemy 模型；SQLite 保存记录、配置、活动和作业状态。

启动时运行数据库初始化与增量迁移。主库路径在 import 数据库模块时确定，因此测试必须先设隔离环境，再导入应用。静态前端通过 `TRIDEA_FRONTEND_DIST` 可由后端同源提供，并支持前端子路由刷新。

任务使用 `inbox / planned / doing / done / dropped` 状态。界面的“待复核”由完成记录及复核字段派生，不是一个独立持久状态。完成动作有专用入口，备注和复核凭据与状态一起记录；普通字段修改不能替代这个入口。

需求原文按项目追加，原文与来源保留；状态变化另行留痕。派生页读取已有归并结果，不能把摘要当作对原文的替代。建议的“采纳”先记录判断，只有显式转任务才进入执行计划。

## 后台生命周期

后端在同一生命周期内管理调度器、作业 worker 和文件执行器，并在退出时取消。发布配置默认 `TRIDEA_BACKGROUND_TASKS=0`，不启动这三条业务循环；显式启用后仍受各功能开关与单实例锁约束。没有拿到锁的第二实例仍可能服务 HTTP，所以“端口能访问”不等于所有后台循环在运行。

部分耗时 AI 操作先返回作业信息，由 worker 后续处理。模型服务不可达、密钥缺失、限流或超时都可能导致作业失败，不能用提交成功代替生成成功。

## 安全边界

写令牌、可选读令牌与敏感数据特权视图是不同边界。浏览器使用运行时本地存储；数据访问过滤不等于磁盘加密或系统账户隔离。文件执行器是真实磁盘写入组件，数据库与文件系统无法组成同一原子事务。

部署时保持 loopback 与最小目录权限；API、CLI、后台和文件功能共享同一安全边界，任何新入口都应复核。详见[安全策略](../../SECURITY.md)。
