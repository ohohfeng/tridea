# 开发与验证

[返回首页](../../README.md) · [架构](architecture.md) · [贡献](../../CONTRIBUTING.md)

建议使用 Python 3.13 与 Node.js 22，分别对应仓库的容器构建线。Python 依赖当前采用版本范围而非完整锁定，环境差异应记录在问题报告中。

## 安装与构建

仓库根目录：

```powershell
python -m venv backend/.venv
& backend/.venv/Scripts/python.exe -m pip install -r backend/requirements-dev.txt
npm --prefix frontend ci
npm --prefix frontend run typecheck
npm --prefix frontend run build
```

POSIX shell 使用 `backend/.venv/bin/python`。后端依赖文件是 `requirements.txt` 与 `requirements-dev.txt`；前端使用提交的 `package-lock.json`。不要混用包管理器生成额外锁文件。

`build` 先运行 TypeScript 类型检查，再生成 Vite 产物。`frontend/dist` 是构建输出，不应提交。若要保留某次运行中的产物，请使用独立输出目录，不要覆盖正在被其他进程使用的构建。

## 隔离数据后再启动

在导入任何应用模块前设置仓外专用临时位置，关闭后台作业、文件执行器、issue 刷新和需求派生同步。以下在专用 PowerShell 终端执行；`$testParent` 必须是本次评估专用的绝对路径，按本机情况选择盘符，不能指向现有业务数据：

```powershell
$testParent = 'D:/tridea-scratch'
$testRoot = Join-Path $testParent ('tridea-tests-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $testRoot | Out-Null
foreach ($name in @('home', 'local', 'roaming', 'derived', 'generated', 'issues', 'scan', 'archive', 'pending-delete', 'staging', 'pytest')) {
  New-Item -ItemType Directory -Path (Join-Path $testRoot $name) | Out-Null
}
# 专用终端仅保留工具和系统变量，避免继承真实配置、代理和模型凭据。
$keep = @('PATH', 'SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT', 'LANG', 'LC_ALL', 'LD_LIBRARY_PATH', 'TZ')
foreach ($item in @(Get-ChildItem Env:)) {
  if ($item.Name -notin $keep) { Remove-Item ('Env:' + $item.Name) }
}
$isolated = @{
  TEMP = $testRoot
  TMP = $testRoot
  TMPDIR = $testRoot
  HOME = (Join-Path $testRoot 'home')
  USERPROFILE = (Join-Path $testRoot 'home')
  LOCALAPPDATA = (Join-Path $testRoot 'local')
  APPDATA = (Join-Path $testRoot 'roaming')
  TRIDEA_DB_PATH = (Join-Path $testRoot 'test.db')
  TRIDEA_REQ_STORE_DIR = (Join-Path $testRoot 'derived')
  DOCS_OUTPUT_DIR = (Join-Path $testRoot 'generated')
  TRIDEA_ISSUE_INDEX = (Join-Path $testRoot 'issues/index.json')
  TRIDEA_ISSUE_INDEX_MD = (Join-Path $testRoot 'issues/index.md')
  TRIDEA_ISSUE_INDEX_LOG = (Join-Path $testRoot 'issues/index.log')
  TRIDEA_SCAN_ROOT = (Join-Path $testRoot 'scan')
  TRIDEA_FILE_SCAN_BASE = (Join-Path $testRoot 'scan')
  TRIDEA_ARCHIVE_ROOT = (Join-Path $testRoot 'archive')
  TRIDEA_PENDING_DELETE_DIR = (Join-Path $testRoot 'pending-delete')
  TRIDEA_STAGING_TEST_ROOT = (Join-Path $testRoot 'staging')
  STAGING_TEST_ROOT = (Join-Path $testRoot 'staging')
  TRIDEA_BACKGROUND_TASKS = '0'
  TRIDEA_FILE_EXECUTOR = '0'
  TRIDEA_ISSUE_INDEX_REFRESH = '0'
  TRIDEA_REQ_DERIVATION_SYNC = '0'
  PYTHONDONTWRITEBYTECODE = '1'
  PYTHONNOUSERSITE = '1'
  PYTHONIOENCODING = 'utf-8'
}
foreach ($item in $isolated.GetEnumerator()) { Set-Item ('Env:' + $item.Key) $item.Value }
```

临时目录、测试输出和数据库都不得提交。每次运行使用新目录，先建全部父目录，再导入应用；已有数据库会复用，不能当作空白夹具。前端演示和截图用合成数据，不导入生产库、用户配置或真实扫描根。CI 使用 runner 自有唯一目录，并让 TEMP / TMP / TMPDIR 相同、pytest basetemp 位于其下；保留现有生产路径拒绝规则。

启动后端（示例使用独立开发端口；先确认空闲）：

```powershell
Set-Location backend
& .venv/Scripts/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8024
```

另开终端从仓库根启动前端：

```powershell
$env:VITE_API_TARGET = 'http://127.0.0.1:8024'
npm --prefix frontend run dev
```

Vite 绑定 `127.0.0.1:3001`，端口冲突会失败。`VITE_API_TARGET` 只选择后端目标，不能放置令牌。需要鉴权的开发实例按[配置说明](configuration.md)设置服务端环境与浏览器运行时令牌。

## 后端回归

在已设置隔离环境的终端，从 `backend` 运行：

```powershell
& .venv/Scripts/python.exe -m pytest tests --collect-only -q --basetemp (Join-Path $testRoot 'pytest') -p no:cacheprovider
& .venv/Scripts/python.exe -m pytest tests -q --basetemp (Join-Path $testRoot 'pytest') -p no:cacheprovider
```

先确认收集范围与数量，再按实际改动选择定向测试；交付前运行适用的完整检查。测试中有各自的临时库装置，外层环境仍应隔离派生存储、文件动作和输出目录。测试失败时保存最小脱敏复现，区分实现问题、隔离问题与环境问题，不改断言只为变绿。

前端仓库目前没有通用 `npm test` 脚本。类型检查和生产构建是基础检查；`src` 内的若干 `*.test.ts` 各有运行方式，执行前查看对应文件，不要把存在测试文件等同于已经执行。

## CLI 核对

使用已安装依赖的解释器，在根目录离线核对：

```sh
python backend/tridea.py --help
python backend/tridea.py task add --help
python backend/tridea.py skill
```

`--help` 与 `skill` 不发 HTTP 请求，不需要服务，但需要 CLI 依赖；`skill` 原样导出[公开接入契约](cli.md)，缺文件退出 2。Windows 的 `backend/tridea.cmd` 与 POSIX / Git Bash 的 `sh backend/tridea` 优先选本仓 `.venv`，缺席时使用 PATH 上的 `python`；其它解释器可直接运行 `backend/tridea.py`。入口支持任意 cwd，路径含空格时加引号，不修改机器 PATH。

`policy` 等业务命令需要正在运行的后端。隔离开发时先设置 `$env:TRIDEA_BASE_URL = 'http://127.0.0.1:8024'`，确保指向上面自行启动的开发实例；CLI 默认地址是本机 8010。地址、令牌、JSON 与退出码、分页及完成复核约定见[CLI 契约](cli.md)。

## 交付证据

记录实际执行的命令、退出码与环境，不引用旧测试总数。UI 改动需要真实渲染截图，注明视口、主题、数据来源和未覆盖状态。带权限、路径或文件处置的变更，应覆盖拒绝路径与边界，并证明没有触碰真实数据。

数据库、凭据、日志、临时目录和构建产物不进入提交。发布前检查完整 diff 与文档相对链接。不要把“构建成功”“测试成功”“已部署”“独立复核通过”互相替代。
