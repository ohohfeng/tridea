# 快速开始

[返回首页](../../README.md) · [配置](configuration.md) · [安全](../../SECURITY.md)

目标是先得到一个使用独立数据位置、只对本机开放的评估实例，再逐项接入自己的数据。基础项目和任务管理无需模型密钥。以下命令不会清空已有数据：只有新数据卷或新数据库才是空白实例。

## Docker Compose

安装 Docker 与 Compose 后，在仓库根目录运行。评估实例应使用从未用过的 Compose 项目名；下文以 `tridea-preview` 为例。先检查是否已有对应数据卷：

```sh
docker volume ls --filter name=tridea-preview_tridea-data
```

若列出已有卷，换一个新项目名并在全部命令中使用它；不要删除或复用旧卷来做空白评估。另需确认本机 8010 端口未被已有实例使用，冲突时停止本次启动操作，不擅自关停旧服务。

创建或保留配置文件：

```sh
if test -e .env || test -L .env; then
  printf '%s\n' '保留已有 .env，请先检查现有配置。'
else
  cp -i .env.example .env
fi
```

Windows PowerShell 使用同样的保留策略：

```powershell
if (Get-Item -LiteralPath '.env' -Force -ErrorAction SilentlyContinue) {
  Write-Output '保留已有 .env，请先检查现有配置。'
} else {
  Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
```

存在配置文件或链接时先人工检查并保留，不自动覆盖。上面的命令只在首次创建时复制示例。新 Compose 项目名只隔离数据卷，不隔离当前目录 `.env` 或终端中继承的凭据；评估前须确认它们没有接入真实服务或扫描目录。

在本地编辑该文件：

1. 首次评估保留 `TRIDEA_BACKGROUND_TASKS=0`、`TRIDEA_FILE_EXECUTOR=0`、`TRIDEA_REQ_DERIVATION_SYNC=0`。
2. 模型密钥留空，不添加真实扫描根或宿主目录挂载。
3. 默认令牌为空，读写处于本地开放模式；只使用合成数据和受信任的本机浏览器。
4. 接入真实数据前，按[访问令牌](configuration.md#访问令牌)配置独立长令牌和读保护；不要改变监听地址向外暴露。

```sh
docker compose -p tridea-preview up --build -d
docker compose -p tridea-preview ps
```

Compose 将主机端口绑定到 `127.0.0.1:8010`。打开 `http://127.0.0.1:8010`。如果已启用服务端令牌，进入 **设置 → 接入与令牌** 保存相同的运行时令牌，再刷新业务页面；只打开页面不等于业务请求已通过认证。

使用新数据卷时会创建数据库并运行内置迁移。数据与生成内容由该项目的命名卷保存；源码没有附带真实项目、私有配置或业务数据。复用已有卷则会打开已有数据库，不能视为全新实例。

```sh
curl http://127.0.0.1:8010/api/health/live
curl http://127.0.0.1:8010/api/health/ready
```

`live` 说明进程存活；`ready` 为 200 且 `ready: true` 才说明数据库就绪。健康端点不要求业务令牌，但可能带运行状态信息，不要随意公开响应。

停止用 `docker compose -p tridea-preview down`。这会保留数据卷；追加 `-v` 会删除该项目卷中数据，只有明确要丢弃数据时才使用。

## 从源码运行

建议用 Python 3.13 与 Node.js 22（与仓库 Docker 构建线一致），为项目建立独立 Python 环境。以下为仓库根目录的 PowerShell 示例：

```powershell
python -m venv backend/.venv
& backend/.venv/Scripts/python.exe -m pip install -r backend/requirements.txt
npm --prefix frontend ci
npm --prefix frontend run build
```

按上面的规则创建本机 `.env`。Uvicorn 使用 `--env-file` 显式加载它；不要以为所有启动方式都会自动读取仓库 `.env`。

**先指定新的评估数据位置。** 默认用户数据目录可能已属于已有实例；下面在临时目录创建唯一名称，并把数据库、派生存储、生成文档与文件操作目录指向它。不把旧库复制进去，也不要把这些环境变量改回真实数据目录。

```powershell
$previewRoot = Join-Path ([System.IO.Path]::GetTempPath()) ('tridea-preview-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $previewRoot | Out-Null
$env:TRIDEA_DB_PATH = Join-Path $previewRoot 'tridea.db'
$env:TRIDEA_REQ_STORE_DIR = Join-Path $previewRoot 'derived'
$env:DOCS_OUTPUT_DIR = Join-Path $previewRoot 'generated'
$env:TRIDEA_SCAN_ROOT = Join-Path $previewRoot 'inbox'
$env:TRIDEA_ARCHIVE_ROOT = Join-Path $previewRoot 'archive'
$env:TRIDEA_PENDING_DELETE_DIR = Join-Path $previewRoot 'pending-delete'
$env:TRIDEA_BACKGROUND_TASKS = '0'
$env:TRIDEA_FILE_EXECUTOR = '0'
$env:TRIDEA_ISSUE_INDEX_REFRESH = '0'
$env:TRIDEA_REQ_DERIVATION_SYNC = '0'
$env:TRIDEA_FRONTEND_DIST = (Resolve-Path frontend/dist).Path
Set-Location backend
& .venv/Scripts/python.exe -m uvicorn app.main:app --env-file ../.env --host 127.0.0.1 --port 8010
```

POSIX shell 激活虚拟环境后，可从仓库根运行：

```sh
preview_root="$(mktemp -d "${TMPDIR:-/tmp}/tridea-preview.XXXXXX")"
export TRIDEA_DB_PATH="$preview_root/tridea.db"
export TRIDEA_REQ_STORE_DIR="$preview_root/derived"
export DOCS_OUTPUT_DIR="$preview_root/generated"
export TRIDEA_SCAN_ROOT="$preview_root/inbox"
export TRIDEA_ARCHIVE_ROOT="$preview_root/archive"
export TRIDEA_PENDING_DELETE_DIR="$preview_root/pending-delete"
export TRIDEA_BACKGROUND_TASKS=0 TRIDEA_FILE_EXECUTOR=0
export TRIDEA_ISSUE_INDEX_REFRESH=0 TRIDEA_REQ_DERIVATION_SYNC=0
export TRIDEA_FRONTEND_DIST="$PWD/frontend/dist"
cd backend
.venv/bin/python -m uvicorn app.main:app --env-file ../.env --host 127.0.0.1 --port 8010
```

未设置独立路径时，原生模式默认数据目录是 Windows 的 `%LOCALAPPDATA%/Tridea`，其他系统是 `~/.tridea`；可能复用已有数据。上述评估步骤的环境变量必须在导入应用前设置，更多路径配置见[配置说明](configuration.md)。不要同时启动多个后端共用同一数据库；也不要把临时评估目录当作长期数据存储。停止后先确认不再需要其中的合成数据，再按实际目录处理。

## 试走一次基础流程

1. 在项目页新建一个合成项目，不填写真实仓库路径。
2. 在任务板建一张卡，写清目标和验收条件。
3. 将它认领为进行中，补充一条进展备注。
4. 完成时填写完成备注；复核人和方法缺失时，界面仍会提示待复核。
5. 回看动态和决策记录，确认信息能串起来。

AI、扫描、文件处置和派生需求不是完成这条流程的前提。逐项启用前先确认配置和数据权限。

异步 AI 生成等作业需要 `TRIDEA_BACKGROUND_TASKS=1` 启动调度器与 worker，并重启实例。它也会允许其他已启用后台任务运行，应先检查调度设置和外部服务配置；文件执行器仍有独立开关，不要为了让 AI 作业运行而开启文件处置。

## 常见问题

| 现象 | 先检查 |
| --- | --- |
| 页面出现 401 | 服务端已要求令牌；在设置页保存同一令牌，确认访问的是同一个 origin |
| 业务读取返回 503 | 是否开启读令牌却未设置 `TRIDEA_TOKEN`；同时检查 `health/ready` |
| 后端正常，首页 404 | 前端是否已构建，`TRIDEA_FRONTEND_DIST` 是否指向有 `index.html` 的目录 |
| CLI 连不上 | 后端是否已启动，`TRIDEA_BASE_URL` 是否正确，当前 Python 是否已安装运行依赖 |
| 配置了模型仍失败 | 分别核对 Chat / Embedding 的地址、模型、授权与额度；不要把密钥贴到 Issue |
| 文件页没有内容 | 新实例没有扫描数据；先配置最小演示目录，而不是扩大扫描到整个磁盘 |
| 数据库繁忙 | 先核对写入结果与重复实例，不要自动重放写请求 |

后台能力与具体平台有关，尤其文件处置包含平台相关实现；首次使用应在可丢弃的合成文件上验证。
