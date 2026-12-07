# Tridea

### 把想法、需求、任务和决策，放在同一张工作台上。

Tridea 是面向个人与小型协作流程的本地项目工作台。用浏览器整理项目和任务，用 CLI / HTTP API 接入外部 agent，并让完成备注、复核记录与决策来源能够回查。

**本地优先 · 中文工作台 · CLI / API · SQLite**

[文档首页](docs/public/README.md) · [快速开始](docs/public/getting-started.md) · [评估导览](docs/public/evaluation.md) · [配置说明](docs/public/configuration.md) · [架构](docs/public/architecture.md) · [验证与限制](docs/public/verification.md) · [安全边界](SECURITY.md)

> **开发状态与演示免责声明**
>
> Tridea 仍在开发中，功能尚未完善，正在持续优化。当前仓库用于代码审核、功能评估和演示，不是稳定正式版。
>
> 后续可能进行重构，功能、接口与数据结构可能调整。演示及试用过程中可能出现报错或功能不可用，不保证稳定性、兼容性或无错误运行。请仅在隔离环境中使用合成数据评估，不要用于生产或关键业务。
>
> 完整回归、依赖审计和公开 CI 仍有未关闭项，详见[验证与限制](docs/public/verification.md)。上述说明不替代安全检查、数据隔离与备份。

![Tridea 任务板：待分拣、进行中、待复核与任务动态](docs/public/assets/tasks-demo.png)

<sub>真实前端的隔离演示。图中项目、任务、操作者与动态均为合成数据；接口响应由演示夹具提供，未连接现有业务库。它展示界面与信息组织，不代表后端全流程测试。</sub>

图中顶部“在办”只统计待分拣与进行中；右栏“本页在办”另含已受理任务。第三列“待复核”来自已完成但缺少复核凭据的卡，这几项统计口径不同，不应直接相加。

## 一个可追溯的工作闭环

| 从哪里开始 | 在 Tridea 里做什么 | 留下什么 |
| --- | --- | --- |
| 一条零散想法 | 在 Inbox 写纸条，归属到项目 | 原始内容、标签与来源 |
| 一项明确需求 | 追加需求原文，按项目查阅与检索 | 原文记录与状态变更 |
| 一件需要执行的事 | 建卡、设优先级与依赖、认领、记录进展 | 任务状态、操作者与活动流 |
| 一次实现完成 | 填写完成备注与复核凭据 | 完成与复核分别可见 |
| 一个方案取舍 | 在建议与决策谱系中记录采纳、否决或修订 | 建议依据、版本和决策关系 |

任务板提供看板与时间轴，开工台聚焦当前任务，项目页汇总状态与任务完成情况。CLI 与界面使用同一套后端 API，适合把外部脚本和 agent 的工作记录收回到同一处。

## 能力范围

- **项目与任务协作**：项目档案、任务优先级、依赖、等待标记、认领、进展备注、完成记录与复核状态。
- **需求与来源追溯**：按项目追加、查询和检索需求原文；派生需求页读取已有归并结果，详情可回到原始记录。
- **建议与决策**：建议携带依据和风险，支持修订、采纳、搁置与显式转任务；谱系页展示决策分支。
- **CLI / Agent 接入**：提供结构化 JSON、可执行任务视图和机读操作契约。软件记录与约束操作，外部 agent 负责语义判断。
- **可选 AI 工作流**：配置模型服务后，可为纸条生成 embedding、融合组合并生成 App Spec。调用可能产生费用并把输入发送给所配置的服务。
- **文件巡检与处置**：索引已配置目录、搜索与预览文件，记录处置决策并通过队列执行。它具有真实文件访问与移动能力，启用前必须读完[安全说明](SECURITY.md)。

**Tridea 不是自动完成项目的 agent 平台。** 建议、评分和生成文档需要人工复核；采纳建议与转为任务是两个显式动作。基础项目和任务管理不要求配置模型密钥。

## 评估时，先看这几处

| 想了解什么 | 可以直接查看 |
| --- | --- |
| 产品如何组织工作 | 上方真实界面，以及[合成数据验收步骤](docs/public/evaluation.md) |
| 前后端是否有实际连接 | [路由入口](frontend/src/App.tsx)、[API 客户端](frontend/src/services/api.ts)、[后端入口](backend/app/main.py) |
| 任务完成如何留痕 | [任务 API](backend/app/api/tasks.py) 与[完成、复核及权限逻辑](backend/app/api/tasks_ext.py) |
| 需求原文与派生如何分开 | [需求 API](backend/app/api/requirements.py) 与[需求派生页](frontend/src/pages/RequirementsDerivedPage.tsx) |
| 外部工具如何接入 | [CLI 实现](backend/app/cli.py) 与[架构说明](docs/public/architecture.md) |

这是可审阅的源码项目。截图与源码用于理解实现；部署可靠性、AI 输出质量和不同平台上的文件处置仍需在自己的隔离环境实测。仓库尚未授予开源许可证。

## 适合什么，不适合什么

Tridea 适合把个人项目、需求、任务、进展和决策放到一个本地工作台里，并为外部脚本或 agent 提供可回查的 HTTP / CLI 接口。它不适合作为直接暴露公网的多租户 SaaS、无人值守的文件删除器，或可以替人承担工程判断的全自动 agent。

如果你只想了解产品结构，先看[文档首页](docs/public/README.md)和[评估导览](docs/public/evaluation.md)；如果你准备运行它，先从空白实例开始，并阅读[安全策略](SECURITY.md)。

<details>
<summary><strong>查看项目总览演示</strong></summary>

![项目总览：合成项目的状态、技术栈与任务完成情况](docs/public/assets/projects-demo.png)

同样使用合成数据与真实前端，不包含真实仓库路径、业务内容或凭据。

</details>

## 快速开始

推荐先用 Docker Compose 评估本机实例。需要 Docker 与 Compose；构建会下载基础镜像和项目声明的依赖。**只有使用新数据卷才是空白实例**；相同 Compose 项目名会复用原数据卷，不会因重新构建而清空。

```sh
if test -e .env || test -L .env; then
  printf '%s\n' '保留已有 .env，请先检查现有配置。'
else
  cp -i .env.example .env
fi
```

Windows 用户见[不覆盖已有配置的 PowerShell 步骤](docs/public/getting-started.md#docker-compose)。

首次评估可保留示例中的本机默认值：业务后台循环、文件执行器与需求派生同步关闭，模型密钥留空，不添加真实扫描目录。**默认没有鉴权，只能在受信任的本机体验**；接入真实数据前按[访问令牌说明](docs/public/configuration.md#访问令牌)配置读写保护。不要提交 `.env`。

下面以从未使用过的 Compose 项目名 `tridea-preview` 为例；如果该名称已有数据卷，请换用新名称，并在后续命令中保持一致。已有 `.env` 仍须人工检查，项目名不会隔离或清除其中的凭据。详细说明见[快速开始](docs/public/getting-started.md#docker-compose)。

```sh
docker compose -p tridea-preview up --build -d
docker compose -p tridea-preview ps
```

在本机浏览器打开 `http://127.0.0.1:8010`。Compose 仅将服务发布到 loopback；数据存放在独立命名卷中，不挂载宿主整棵目录。异步 AI 作业等后台功能需审阅配置后显式启用，默认不会执行。

停止此评估实例用 `docker compose -p tridea-preview down`。不要随意加 `-v`，它会删除命名卷中的数据。8010 端口被已有实例占用时先停止启动操作，不要为本次评估擅自停止旧实例。

无 Docker 时，见[源码启动步骤](docs/public/getting-started.md#从源码运行)，先指定独立数据目录。仅当指定数据库不存在时才会新建空库；已有库会被复用并运行迁移，不能当作空白评估环境，使用前应先备份。

## CLI 与开发

安装后端依赖后，可先在仓库根离线查看帮助与[公开 CLI / Agent 契约](docs/public/cli.md)：

```sh
python backend/tridea.py --help
python backend/tridea.py skill
```

Windows 可用 `backend/tridea.cmd`，POSIX shell / Git Bash 可用 `sh backend/tridea`；两套入口优先使用[开发指南](docs/public/development.md)建立的 `backend/.venv`，缺席时使用 PATH 上的 `python`。从其它 cwd 调用时给入口完整路径，带空格的路径加引号；也可直接用选定解释器运行 `backend/tridea.py`。

业务命令通过 HTTP API 操作已启动的后端，例如：

```sh
python backend/tridea.py policy --json
python backend/tridea.py task ready --json
python backend/tridea.py task stats --json
```

CLI 默认连接 `http://127.0.0.1:8010`，隔离评估时先用 `TRIDEA_BASE_URL` 显式选择自己的实例；启用鉴权时，从本机受保护环境传入 `TRIDEA_TOKEN`。不要在命令行参数、URL、日志或提交中写令牌值。JSON 模式仍须检查退出码；分页、完成与复核语义见[公开接入契约](docs/public/cli.md)。

前端使用 React、TypeScript 与 Vite，后端使用 FastAPI、SQLAlchemy 与 SQLite。开发检查从以下命令开始：

```sh
npm --prefix frontend ci
npm --prefix frontend run typecheck
npm --prefix frontend run build
```

后端测试、隔离数据目录和前后端联调见[开发指南](docs/public/development.md)。仓库不提供测试全绿或跨平台兼容性保证；以当前环境实际运行结果为准。

## 目录

```text
backend/
  app/             API、CLI、领域模型、后台作业与服务
  tests/           后端回归测试
  requirements.txt 后端运行依赖
frontend/
  src/pages/       工作台页面
  src/components/  共享界面组件
  src/services/    API 客户端与展示逻辑
docs/public/       面向使用者与贡献者的公开文档
.github/           Issue 与 PR 模板
```

## 安全与使用限制

> **只在受信任的本机环境运行。不要直接暴露公网。** loopback 绑定和令牌是基础边界，不能替代操作系统账户、文件权限、网络隔离与备份。

- 未配置写令牌时，写接口处于开放模式；只配置写令牌不会自动保护业务读取。读接口可能返回任务正文、需求、文件名、路径或预览内容。
- 浏览器运行时令牌保存在当前站点的 `localStorage`。不要共享该浏览器配置或使用不可信扩展；绝不把令牌注入 `VITE_*` 或前端构建产物。
- 模型服务配置可能保存在本地 SQLite 中；数据库、备份与生成文档也要按敏感数据保护。截图、Issue、日志和测试夹具只能用脱敏或合成数据。
- 文件巡检只授权最小必要目录。先确认扫描根、可写挂载和处置队列；删除与归档需要谨慎授权，不要把整个用户目录或磁盘根目录交给实例。
- AI 输出不是事实依据或执行授权。网络检索、上游检查和模型请求依赖外部服务，可能失败、限流或产生费用。

详见 [SECURITY.md](SECURITY.md) 与[配置说明](docs/public/configuration.md)。

## 文档与参与

| 文档 | 内容 |
| --- | --- |
| [快速开始](docs/public/getting-started.md) | 首次启动、鉴权、健康检查与常见问题 |
| [评估导览](docs/public/evaluation.md) | 代码阅读路径与合成数据验收 |
| [配置说明](docs/public/configuration.md) | 路径、令牌、模型服务与文件操作边界 |
| [架构](docs/public/architecture.md) | 页面、API、数据与后台工作流 |
| [开发指南](docs/public/development.md) | 安装、联调、构建与隔离测试 |
| [验证与限制](docs/public/verification.md) | 当前候选的验证结果、限制与复核顺序 |
| [路线图](ROADMAP.md) | 当前阶段、下一步与暂不承诺 |
| [贡献指南](CONTRIBUTING.md) | 提交范围、验证与隐私要求 |
| [安全策略](SECURITY.md) | 威胁边界与漏洞报告方式 |
| [变更记录](CHANGELOG.md) | 公开发布内容的变化 |

## 许可状态

本仓库尚未授予开源许可证。公开可见不等于已授予复制、修改、分发或商业使用许可；相关权利保留。依赖项沿用各自许可证。需要使用授权时，请通过仓库中实际可用的联系或讨论渠道联系维护者。
