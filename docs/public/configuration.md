# 配置说明

[返回首页](../../README.md) · [快速开始](getting-started.md) · [安全策略](../../SECURITY.md)

后端从进程环境读取配置；Compose 会按其配置加载本机 `.env`，源码运行建议通过 Uvicorn 的 `--env-file` 显式加载。CLI 使用自己的环境与配置文件，不会自动继承另一个终端的变量。

## 路径与本地服务

| 项目 | 配置与行为 |
| --- | --- |
| 主数据库 | `TRIDEA_DB_PATH`。未设置时，Windows 为 `%LOCALAPPDATA%/Tridea/tridea.db`，其他系统为 `~/.tridea/tridea.db` |
| 生成文档 | `DOCS_OUTPUT_DIR`，默认位于用户数据目录的 `generated` 下 |
| 静态前端 | `TRIDEA_FRONTEND_DIST`，须为包含 `index.html` 与 `assets` 的构建目录；未配置时后端只提供 API |
| CLI 地址 | `TRIDEA_BASE_URL`，默认 `http://127.0.0.1:8010` |
| 开发代理 | `VITE_API_TARGET`，仅 Vite 开发服务器的后端目标；默认本机 8010。不要用于存储凭据 |
| 需求派生存储 | `TRIDEA_REQ_STORE_DIR` 指向派生结果目录，`TRIDEA_REQ_DERIVATION_SYNC=0` 关闭自动同步 |
| 文件目录 | `TRIDEA_SCAN_ROOT`、`TRIDEA_ARCHIVE_ROOT`、`TRIDEA_PENDING_DELETE_DIR`，默认分别为用户数据目录下的 `inbox`、`archive`、`pending-delete`；Compose 对应 `/data` 内目录 |
| 宿主映射 | `TRIDEA_HOST_PREFIX` / `TRIDEA_HOST_MOUNTS` 仅用于明确配置的容器路径映射；原生运行通常无需设置 |

优先使用独立数据目录；不要复制他人的用户配置、数据库或绝对路径。相对路径会相对启动进程的工作目录解析，长期使用建议明确配置绝对路径并限制文件权限。

## 访问令牌

### 本地读写访问

`TRIDEA_TOKEN` 非空时，受保护写请求要求 `X-Tridea-Token`。默认读请求仍可访问业务内容；同时设置 `TRIDEA_REQUIRE_READ_TOKEN=1` 才能保护 `/api/**` 的 GET / HEAD。三条健康端点豁免。

读令牌的开启值是 `1`、`true`、`on`；`0`、`false`、`off`、`no` 关闭。开启读保护却未配置令牌会返回 503。未知值不会替你开启保护，请检查启动警告。

浏览器在 **设置 → 接入与令牌** 接收运行时令牌；它保存在当前 origin 的 `localStorage`。切换主机名或端口后是不同存储空间。不要把任何令牌放入前端环境变量、构建参数、仓库示例或页面 URL。

CLI 从环境中的 `TRIDEA_TOKEN` 取值，优先于用户数据目录的 `agent.json`。CLI 配置文件位于 Windows 的 `%LOCALAPPDATA%/Tridea/agent.json` 或其他系统的 `~/.tridea/agent.json`，支持 `base_url` 与 `token`；该文件属于本机秘密，不应提交或分享。

### 敏感数据特权视图

`TRIDEA_SENSITIVE_TOKEN` 是独立的敏感身份凭据，不能代替普通写令牌。未配置时没有特权访问者。界面可运行时保存敏感令牌；它同样受浏览器本地存储边界限制。

数据过滤与文件权限是两回事。即使启用了敏感视图隔离，与服务进程同一操作系统账户的用户仍可能直接读取文件。需要更强隔离时使用独立系统账户、目录权限和受控网络。

读令牌中间件只管 GET / HEAD。使用 POST 的语义检索等路径不能由该开关概括，详见[安全边界](../../SECURITY.md#必须理解的鉴权行为)。请保持 loopback；不要把配置令牌当作公网部署方案。

### 操作者与完成复核

客户端的操作者名是审计标签，不应当作身份认证。高级部署可通过 `TRIDEA_ACTOR_BINDING_MODE` 等机制绑定令牌身份；修改前应核对后端契约与实际客户端兼容性。

`TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK=1` 可要求完成记录包含复核人和方法。记录了一个不同名字不等于已经做过独立复核，仍需保存真实证据。

## 模型与外部访问

发布默认 `TRIDEA_BACKGROUND_TASKS=0`，不启动调度器、持久作业 worker 和文件执行循环。需要异步 AI 作业时显式设置为 `1` 并重启；同时审阅各功能开关。`TRIDEA_FILE_EXECUTOR`、`TRIDEA_ISSUE_INDEX_REFRESH` 和 `TRIDEA_REQ_DERIVATION_SYNC` 默认各自关闭。关闭三条业务循环并不禁止所有手动 API、连接测试或外部请求。

基础项目、任务、需求查询和决策记录不要求模型服务。需要 AI 功能时在设置页分别配置 Chat 与 Embedding 的地址、模型及密钥；配置会保存到本地数据库。服务端也有 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`OPENAI_MODEL`、`EMBEDDING_MODEL` 环境入口，具体工作流可能读取数据库内配置，不应假定一个变量能覆盖所有功能。

定时融合和自动扇出有各自开关；默认关闭不代表整个进程绝无网络请求。项目上游检查、手动生成、连接测试和文件视觉分析有各自触发路径。`GITHUB_TOKEN` 只供服务端可选上游查询使用，不应授予超过该用途所需的权限，也不应传入前端。

启用前先确认输入会发往哪里、服务是否可信、费用和数据保留条款。生成结果仍需复核，不承诺可用性或准确率。

## 文件巡检与处置

首次体验保持默认 `TRIDEA_FILE_EXECUTOR=0`。文件巡检的定时扫描默认关闭，显式扫描与处置是不同路径；关闭定时扫描不能替代关闭处置执行器。

通过界面或文件 API 添加最小扫描根；路径和预览都可能包含敏感信息。容器不默认挂载宿主目录，后续如需挂载，应先只读并缩小到专用目录。`TRIDEA_FILE_SCAN_BASE` 是测试/隔离扫描覆盖入口，不是多目录访问控制策略。

只有在核对了队列、目标目录、备份和人工授权后才启用执行器。`TRIDEA_PENDING_DELETE_DIR` 配置删除暂存位置，必须是有效绝对路径；归档与暂存目录也需独立权限和容量检查。不要把删除暂存视为备份或自动恢复保证。

## 首次使用核对

- 监听地址与 Compose 端口发布均为 loopback。
- 为业务读写设置独立长令牌，浏览器运行时输入，前端产物没有凭据。
- 使用新的数据库和派生目录；不把旧配置或真实业务数据带入演示。
- 文件执行器、扫描目录和外部模型调用按需逐项开启。
- 日志、备份与截图分享前人工脱敏。
