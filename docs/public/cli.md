# CLI 与 Agent 接入契约

[开发指南](development.md) · [配置](configuration.md) · [安全边界](../../SECURITY.md)

CLI 通过 HTTP API 操作后端，不直连数据库。接入前先读本文件；具体参数以当前命令的 `--help` 为准，实例允许的动作与状态以 `policy --json` 的响应为准。

## 入口与离线命令

按[开发指南](development.md#安装与构建)建立 `backend/.venv` 并安装依赖。Windows 使用 `backend/tridea.cmd`；POSIX shell / Git Bash 使用 `sh backend/tridea`。两套 shell 优先使用本仓 `.venv`，缺席时使用调用进程 PATH 上的 `python`；POSIX 入口依次检查 `.venv/Scripts/python.exe`、`.venv/bin/python`。如需指定其它解释器，直接用该解释器运行 `backend/tridea.py`，无需修改机器 PATH。

以下从仓库根运行；从其它目录运行时，给入口脚本完整路径。入口按自身位置定位源码，保留调用方 cwd；带空格的路径须加引号。

```sh
python backend/tridea.py --help
python backend/tridea.py task done --help
python backend/tridea.py skill
```

`--help` 与 `skill` 不发 HTTP 请求，不需要后端服务；仍需可导入 CLI 依赖，缺少 `httpx` 会明确报错并退出 2。`skill` 原样导出本文件，即使使用顶层 `--json`，成功内容仍是 Markdown；文件缺失时退出 2，没有内置副本。其余业务命令需要目标后端；CLI 不会替调用方启动服务。

## 连接地址与令牌

`TRIDEA_BASE_URL` 选择目标后端，`TRIDEA_TOKEN` 通过 `X-Tridea-Token` 请求头传给后端。环境变量中的非空值优先于 agent 配置文件的 `base_url` / `token`；未配置地址时默认为 `http://127.0.0.1:8010`。隔离评估时务必显式选择自己的实例地址，先确认它属于本次评估。

配置文件在 Windows 的 `%LOCALAPPDATA%/Tridea/agent.json`（未设 LOCALAPPDATA 时回落用户目录的 `AppData/Local`），其它平台为 `~/.tridea/agent.json`。CLI 在执行 `skill` 时也会读取配置并构造 HTTP 客户端，构造本身不发请求。离线测试应同时隔离 HOME、USERPROFILE、LOCALAPPDATA 与 APPDATA，防止读取现有配置。

未配置服务端写令牌时，写接口默认开放；只配置写令牌不会自动保护读取。启用 `TRIDEA_REQUIRE_READ_TOKEN` 后，受保护业务读取也需要相同令牌。令牌仅放在受保护的本机环境或配置中，不写进命令参数、URL、日志、截图、提交或前端 `VITE_*`。

## 输出与退出码

业务命令的 `--json` 输出结构化响应；可放在命令组之前，或支持它的叶子命令之后。JSON 模式仍须同时检查退出码与 stdout / stderr，不能以有输出判断成功。

| 退出码 | 语义 |
| --- | --- |
| 0 | 命令成功或正常显示帮助 |
| 2 | 用法、本地校验或 HTTP 422；也包括缺少公开契约或 httpx |
| 3 | HTTP 401 认证失败 |
| 4 | HTTP 409 冲突 |
| 1 | 其它 HTTP 错误或未处理异常 |

经 CLI 处理的 JSON 错误在 stderr，形如 `{"ok":false,"error":{"message":"…","exit_code":2}}`。依赖导入和连接异常可能发生在该错误处理之外，不保证所有失败都能解析为 JSON；失败时保留脱敏的退出码与错误信息，不将 traceback 作为业务响应。读取命令不会因失败自动转为写操作。

## 分页与任务闭环

```sh
python backend/tridea.py policy --json
python backend/tridea.py task ls --page 1 --size 50 --json
python backend/tridea.py task ready -n 3 --json
python backend/tridea.py task stats --json
```

`task ls` 使用从 1 开始的 `--page` 和 `--size`（服务端上限 200），每次只返回一页；读 `items`、`total` 并继续翻页，单页长度不等于全库数量。`task ready` 是当前可执行视图，`-n` 只限制本次返回数量；统计使用 `task stats`，计数口径从响应的 `criterion` 读取。其它列表的参数与截断范围各异，先看相应帮助，不假定支持同样分页。

先查看目标项目与 `task handoff <id> --json`，再用 `task claim <id> --by agent:<name>` 领取任务。写操作显式声明实际操作者；`task add --source` 与 `--by` 互斥，不把来源引用冒充身份。`task note` 记录进展，不改变状态；`task done` 是完成入口，必须给非空 `--note`。复核可在完成时提供 `--checked-by`、`--check-method` 和可重复的 `--check-evidence`。

`task review <id>` 默认只生成复核 brief；`--record` 才写入复核结果，此时还需非空 `--record-note`、`--checked-by` 和 `--check-method`。复核方法为 `test|probe|dom|pixel|readback|manual`，证据引用使用 `note:|issue:|doc:|commit:|file:` 前缀。复核者独立性、权限与结算条件由服务端当前 policy 校验；记录完成不自动证明独立复核通过。任务卡与 `work` 工作队列是不同对象，不混用其认领和完成操作。

## 路径与操作边界

CLI 文件参数（如 `req add --file`、`spec create --markdown`、`task review --out`）相对调用方 cwd 解析；输出目录须预先准备，CLI 不会把所有相对路径自动变成仓库路径。handoff 中的 `doc:` 等证据引用按项目根核验，与本机文件参数含义不同；绝对路径的存在性依赖当前机器，不能当作通用可用凭据。

仅用合成数据和专用临时目录评估。显式隔离数据库、派生存储、用户配置、扫描、归档、暂存删除与文档输出，保持后台作业、文件执行器、issue 刷新和派生同步关闭；详见[开发指南](development.md#隔离数据后再启动)。CLI、policy、任务卡或 AI 建议均不代替用户对生产变更、真实文件处置、凭据和外发的授权。边界或证据不足时记录未完成项，不降低服务端校验或放宽生产路径拒绝来取得通过。
