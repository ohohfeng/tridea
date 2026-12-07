"""上游更新检查 job。

设计要点（Coordinator 锁定方案，勿随意改动）：

1. **锁 = 唯一总闸**：加锁项目连检查都不做。防护做在**两层**——
   - 调度侧 `enqueue_scheduled_upstream_check` 就过滤掉 `is_locked` 的项目（不进队）
   - handler 内第一步再次 `if project.is_locked: return`（防止绕过调度直接入队的路径）
   两层缺一不可：只靠 handler 会让队列里堆满无用 job；只靠调度则无法防御其他入队入口。

2. **`upstream_has_update` 不物化**：它是 `latest != known` 的派生结果，
   存成列会在比对逻辑变更时产生不一致。这里只写**事实**（查到什么版本、何时查的），
   判断由 `ProjectResponse` 的 `model_validator` 读取时现算。

3. **搜索失败静默降级**：搜不到上游仓库就保持 `upstream_url` 为空、不抛错。
   抛错会让 job 进入重试/死信，周期检查会反复失败刷日志。

4. 落新版本卡时，按统一关闭实现回收同项目未处置的旧版本卡。
   adopted/dismissed 的终态历史保留，状态变更与谱系分别留痕。
5. 同项目只保留一张活的上游更新提醒；活卡判据由 ACTIVE_INSIGHT_STATES
   与 plan_upstream_dedup 共享，一次性去重脚本复用同一关闭实现。
"""

import json
import logging
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import BRANCH_LABEL_MAX, INSIGHT_STATE_DEFAULT, LINEAGE_TITLE_MAX
from app.database import get_async_session
from app.models.insight import Insight
from app.models.lineage import LineageNode
from app.models.project import Project
from app.services.activity import record_activity
from app.services.jobs import JobContext, register_job_handler
from app.services.lineage import record_lineage, unique_branch_label

logger = logging.getLogger("tridea.upstream")

# 参与上游检查的项目标签（自有项目无上游，不检查）
TRACKING_TAGS = {"开源", "只跟踪更新"}

# 上游版本变化落为建议卡，使客观信号可见；该信号不授予执行升级的权限。
# 此路径仅记录确定性 API 事实，writer/model 分别标明操作者与数据来源。
UPSTREAM_INSIGHT_KIND = "optimize"
UPSTREAM_INSIGHT_WRITER = "agent:upstream-check"
UPSTREAM_INSIGHT_MODEL = "github-releases-api"  # 非 LLM：确定性 API 探测
UPSTREAM_INSIGHT_CONFIDENCE = 1.0

# 只读信号同时写入 rationale 和结构化 evidence；前端按精确全文匹配收进页面说明条。
# API 正文保留原文。结构化 marker 与页面级文案必须同源，避免各端复制第二份。
UPSTREAM_READONLY_SIGNAL = "上游仓库出现新版本，本条是**只读信号**，不构成执行指令。"

# 建议卡正文里的处置约束：写死在卡面，避免下游 agent 只看标题就动手
UPSTREAM_AUTH_NOTE = (
    '⚠️ 处置约束：升级包括修改依赖、拉取代码和重建部署，必须获得人类负责人的明确授权。AI 与 agent 不得仅凭本建议执行 pull、升级、改版本号或重建容器；应先调查上游差异与影响面，再由人类负责人决策。采纳（adopt）本建议只表示「值得做」，不建任务、也不授予执行权；只有显式调用 `POST /api/insights/{id}/to_task` 才创建任务卡。'
)

# Keep one active upstream-update insight per project. Project-level compare links track
# the current version, so superseded active cards close with an explicit successor record.
#
# 「活卡」界定（**本模块是唯一定义处**，job 与一次性脚本 `scripts/dedup_upstream_insights.py`
# 都从这里 import，禁止两处各写一份判据）：
#   - new：待人类负责人决策，属于活卡。
#   - `snoozed`  = 「稍后」（中间态，可经 `resurface=true` 回到 new）→ **活**：它同样占着坑，
#                  留着就会与最新版卡同屏堆卡 —— 正是本卡要治的观感。
#   - adopted: terminal decision; preserve its history and any resulting task.
#   - `dismissed`= 已是终态（历史留档）→ **不动**；"反复关闭同一张"只会刷 activity。
ACTIVE_INSIGHT_STATES: tuple[str, ...] = ("new", "snoozed")
TERMINAL_INSIGHT_STATES: tuple[str, ...] = ("adopted", "dismissed")

# 自动关闭这条**状态账**的动作名（机读；`GET /api/activity?action=insight_supersede` 可精确筛）。
# 为什么与谱系那条 `lineage_reject` **各记一条**（不是重复留痕）：两张账记的是两件事 ——
#   谱系账（lineage_reject）：**这个候选被否了**（决策轴，人的账本，人工理由优先、不覆盖）；
#   状态账（insight_supersede）：**卡被系统关闭、由哪张卡接管**（处置轴，机读 from→to + 两张卡 id）。
# 需求"每次自动关闭 ⇒ 一条 activity，写明 from_status→to_status、被关闭卡 id、指向的新卡 id"
# 要的正是后者：`record_lineage` 的留痕没有 from/to，也没有结构化的"接管者"字段。
SUPERSEDE_ACTION = "insight_supersede"
# 既有上游卡的「本机版本」证据被刷新的动作名（机读，可精确筛日志）。
# 只有值**真的变了**才写 —— 避免每 6 小时刷一条无意义记录。
REFRESH_ACTION = "upstream_evidence_refreshed"


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _is_tracking(project: Project) -> bool:
    """是否属于"跟踪上游更新"的项目。

    条件：显式填了 upstream_url（任何项目都可主动跟踪）
          或 tags 含"开源"/"只跟踪更新"。
    自有项目若无 url，返回 False —— 自有项目没有上游可查。
    """
    if project.upstream_url:
        return True
    tags = set(project.tags or [])
    return bool(tags & TRACKING_TAGS)


def select_upstream_candidates(projects: list[Project]) -> list[Project]:
    """挑选应进入周期检查的项目：未加锁 且 属跟踪类 且 **非敏感项目**。

    加锁项目在此处即被排除（第一层防护）——不进队、不搜索、不比对。

    敏感隔离阶段 3：`sensitive=1` 的项目同样**在此处即排除** ——
    后台直写没有调用者身份，规则是"默认跳过 + 日志留痕"，不是"拿特权令牌绕过"
    （见 `handle_upstream_check()` 的第二层防护与 `scripts/fill_upstream_baseline.py`）。
    本函数是纯过滤（零 DB、零日志），第二层在 handler 里，两层都保留：调度侧入口不进队、
    存量/手工入队的 job 执行时再拦一次。
    """
    return [
        p for p in projects
        if not p.is_locked and not getattr(p, "sensitive", False) and _is_tracking(p)
    ]


def _commit_already_in_local(commit_ref: str | None, repo_path: str | None) -> bool | None:
    """`commit:<sha>` 型上游版本 —— 那个 commit **是否已在本地历史里**（只读、本地、不联网）。

    返回三态：`True`=已是本地祖先（⇒ 不是"有更新"）｜`False`=真的不在本地（⇒ 是更新）｜
    `None`=**判不了**（非 commit 型 / 无本地仓库 / 判据本身失败）—— 此时**保持既有行为**，
    绝不把"判不了"当成"有更新"或"没更新"任意一边（宁缺勿假，与本模块既有纪律一致）。

    commit 型标识不能直接与人工 tag 基线作字符串比较来推断更新。
    使用本地祖先关系区分已包含、未包含和无法判定，避免重复产生无效提醒。

    判据用 `git merge-base --is-ancestor`（**只读**，与 `_git_describe` 同款：
    不写任何文件、不联网、不改变仓库状态）。
    """
    ref = (commit_ref or "").strip()
    if not ref.startswith("commit:"):
        return None  # 非 commit 型：本函数不表态
    sha = ref[len("commit:"):].strip()
    if not sha:
        return None
    path = (repo_path or "").strip()
    if not path:
        return None  # 项目档案没填 repo_path ⇒ 判不了
    mounted, _note = map_host_path(path)
    probe = mounted or path
    root = Path(probe)
    try:
        if not (root.exists() and root.is_dir()):
            return None
    except OSError:
        return None
    try:
        # --is-ancestor <commit> HEAD：0=是祖先｜1=不是｜其它=出错（都按"判不了"处理）
        # 用 HEAD 而不是分支名：我们只关心"这个 commit 在不在当前检出的历史里"。
        proc = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", sha, "HEAD"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except Exception as exc:  # git 不存在 / 超时 / 权限 —— 一律判不了，不抛
        logger.debug("merge-base probe failed for %s: %s", probe, exc)
        return None
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None


def _pick_version(release: object, tags: object, commits: object) -> str | None:
    """按优先级从三个 GitHub API 响应里挑版本标识（纯函数，便于回归）。

    优先级：releases/latest → tags 首个 → 默认分支 HEAD commit 短哈希。
    第三档是给「既没发 release 也没打 tag」的仓库兜底（个人 fork / 内部镜像很常见）：
    这类仓库不是"没有上游可跟"，而是"没有版本号可跟"，退化成跟踪 commit 推进，
    并用 `commit:` 前缀标明它不是版本号（不伪造 vX.Y.Z）。
    """
    if isinstance(release, dict):
        tag = release.get("tag_name") or release.get("name")
        if tag:
            return str(tag)
    if isinstance(tags, list) and tags:
        tag = (tags[0] or {}).get("name")
        if tag:
            return str(tag)
    if isinstance(commits, list) and commits:
        sha = (commits[0] or {}).get("sha")
        if sha:
            return f"commit:{str(sha)[:12]}"
    return None


# 上游 release 详情与本机版本分别采集；upstream_known_version 保持人工基线的含义。
# 版本号、发布正文、发布时间和原始链接来自同一次响应，本机版本不替代人工基线。

# 上游更新说明的落库上限：`evidence` 是 JSON 列，但原文可以有几十 KB（大版本 changelog），
# 全量落库会让建议卡响应体膨胀。**显式截断 + 记 `latest_body_truncated`** ——
# 不许静默丢内容（前端可以据此显示"已截断，见 release 页"）。
UPSTREAM_BODY_MAX = 4000

# 本机版本文件读取上限（防某个仓库里放了个巨大的 package.json 把 job 拖死）。
_MAX_VERSION_FILE_BYTES = 64 * 1024

# VERSION / VERSION.md 里认的版本号形态（取首个匹配）。
_VERSION_TOKEN_RE = re.compile(r"\bv?\d+(?:\.\d+){1,3}(?:[-+][0-9A-Za-z.\-]+)?\b")

# 占位值黑名单（E10-补）：命中即视为"没有版本信息"，继续往下一档来源走。
# 只列这几种 —— 它们在实践中专门用作占位（脚手架默认值 / 空文件），
# 而不是"版本号为 0"（`0.0.1`、`0` 都不在此列，照常算有效值）。
_PLACEHOLDER_VALUES = {"", "0.0.0", "0.0.0.0"}

# compare 接受含数字点号的 ref，包括前缀或命名空间；拒绝 describe、裸 SHA 和 commit 标识。
# 这里仅判断形态，不推断目标仓库的 tag 命名约定。
_VERSIONISH_RE = re.compile(r"\d+\.\d+")
# `git describe` 尾巴：`-<提交数>-g<短 sha>`，允许 `--dirty` 后缀（人工写进基线时可能带）
_DESCRIBE_TAIL_RE = re.compile(r"-\d+-g[0-9a-f]{7,}(-dirty)?$")
# 裸 sha（`git describe --always` 在没有可达 tag 时的兜底输出）：**不是 tag 名**，不许当 tag 用
_SHA_ONLY_RE = re.compile(r"^[0-9a-f]{7,40}$")


def _looks_like_ref(value: str | None) -> bool:
    r"""compare 基线准入：`含 \d+\.\d+` 且非 describe 串 → 视为可解析的真 ref。

    接受：`demo-v4.2.4-alpha.2` / `v6.5.2` / `demo-tools/v0.1.1` / `v1.0.0-rc.40`
    拒绝：`v1.0.0-6-gabcdef4`（describe）、`e112c23`（裸短 sha）、`commit:abc123`、
          `backup/intl-backend-deploy-20260912`（带日期无点号）、空串
    """
    text = (value or "").strip()
    if not text:
        return False
    if _DESCRIBE_TAIL_RE.search(text):
        return False
    return bool(_VERSIONISH_RE.search(text))

# `_resolve_latest_version()` 最近一次抓取的原始响应（**同 URL 才复用**，读完即清）。
# 为什么要这个中转：详情（body/时间/链接）与版本号来自**同一次** GitHub 响应，而
# 版本入口 `_resolve_latest_version(url)` 是既有测试 monkeypatch 的**唯一**网络栅栏
# （`tests/test_upstream_insight.py:74`）——再开第二个网络入口会让那些测试直接打真网。
# 故让它把原始响应留在这里、`_latest_detail()` 读一次即清；URL 不匹配（或没人抓过）
# 一律返回 None，**不猜、不伪造**。
_LAST_FETCH_RAW: dict[str, object] = {
    "url": None, "release": None, "tags": None, "commits": None,
}


def _remember_fetch_raw(url: str | None, release: object, tags: object, commits: object) -> None:
    _LAST_FETCH_RAW.update({"url": url, "release": release, "tags": tags, "commits": commits})


def _read_version_text(path: Path) -> str | None:
    """读版本文件（**只读、限量**）；不存在/无权限/异常 → None。"""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(_MAX_VERSION_FILE_BYTES)
    except OSError:
        return None


def _git_describe(root: Path) -> str | None:
    """`git describe --tags --always`（**只读**）。

    - 用 `-C <dir>` 指定仓库，不依赖进程 cwd；
    - 带 `GIT_OPTIONAL_LOCKS=0`：否则 git 可能顺手刷新 `.git/index` ——
      那也是**写被跟踪项目的文件**，本卡明令禁止；
    - **只跑 describe**：fetch / pull / checkout / clean 这类会改状态的命令一律不许出现；
    - 非 git 目录 / 超时 / git 缺失 → None（fail-soft，不抛错）。
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "describe", "--tags", "--always"],
            capture_output=True, text=True, timeout=5,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip() or None


def _is_placeholder_version(value: str | None) -> bool:
    """只跳过空串、0.0.0 与 0.0.0.0，忽略大小写和首尾空白；其它版本形态继续有效。"""
    return (value or "").strip().lower() in _PLACEHOLDER_VALUES


def _classify_source(raw: str | None, label: str, empty_note: str) -> tuple[str | None, str | None]:
    """把候选值分为可用值或带原因的跳过说明，缺失来源不可静默丢弃。"""
    value = (raw or "").strip()
    if not value:
        return None, empty_note
    if _is_placeholder_version(value):
        return None, f"{label} 为占位值 {value}，已跳过"
    return value, None


def _with_notes(source: str, notes: list[str]) -> str:
    """把跳过说明附在来源后面：`git describe（package.json 为占位值 0.0.0，已跳过）`。"""
    return f"{source}（{'；'.join(notes)}）" if notes else source


def _pick_package_json(text: str) -> tuple[str | None, str | None]:
    """`package.json` 里的 `version` → `(值, 跳过说明)`。"""
    try:
        data = json.loads(text)
        raw = data.get("version") if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None, "package.json 非法 JSON，已跳过"
    if isinstance(raw, str):
        return _classify_source(raw, "package.json", "package.json 的 version 为空，已跳过")
    if raw is None:
        if not text.strip():
            return None, "package.json 为空文件，已跳过"
        return None, "package.json 无 version 字段，已跳过"
    return None, f"package.json 的 version 不是字符串（{type(raw).__name__}），已跳过"


def _github_headers() -> dict[str, str]:
    """上游 GitHub API 的请求头（E17）。**存在 `GITHUB_TOKEN` 才带 `Authorization: Bearer`。**

    - **缺失 / 空串 / 纯空白 ⇒ `{}`**（空串必须当"没有"处理）—— 调用方此时传 `headers=None`
      给 httpx，即与改动前的匿名请求**逐字一致**；
    - 凭据只影响请求头；请求顺序与次数保持既有成功/回退/tagless 契约。

    **保密纪律（结构性问题，与 token 权限大小无关）**：
    本函数只把 token 交给 HTTP 客户端；**调用方不得**把它写进任何返回值、`evidence`、
    `rationale`、`local_version_source`、日志或异常消息。为什么强调：`evidence` 会**落库**
    成为长期留存数据，一旦带进去就是"凭据进数据库"。
    实现上靠三点保证：① header 只在 `_get()` 的调用参数里出现，不进任何 dict；
    ② `_get()` 的 `except` **静默**（不打印异常文本 —— 异常里可能带请求上下文）；
    ③ 落库的 `evidence` 只取 GitHub **响应体**字段，与请求头无关。
    回归用例用哨兵串扫过全部返回结构与日志（含"假客户端抛带 token 的异常"这一路径）。
    """
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


# 无 token 且实际发请求时，每进程提示一次匿名额度与配置方式；不输出凭据值。
_ANON_QUOTA_WARNING = (
    "未配置 GITHUB_TOKEN：上游检查按 GitHub 匿名额度（60/小时）运行，多项目时可能被判限流。"
    "修法：在 X:\\Workspace\\tridea\\.env 写一行 GITHUB_TOKEN=<只读 PAT：fine-grained 公开库只读，或零 scope / public_repo 的 classic>"
    "（compose 会注入容器，改完 docker compose up -d）；"
    "凭证与轮换入口见 X:\\Workspace\\CREDENTIALS.md「GitHub API Token」段"
    "（上面是**宿主路径**，给看宿主日志的人；容器内读同一份文件用 /host-ai/CREDENTIALS.md 与 /host-ai/tridea/.env）"
)
_anon_quota_warned = False


def _warn_anonymous_quota_once() -> None:
    """无 token 且**即将发出网络请求**时，每进程只警告一次（E19）。

    - **每进程一次**（模块级标志）：不给日志刷屏；多项目时一行足够定位问题。
    - **只在真要发请求时调用**（`_get()` 内、发请求前）：`--no-network`/非 GitHub URL/纯缓存
      命中都不该报 —— 否则是误报，会让人以为自己在匿名抓取。
    - **只报状态，不报值**：文本里没有 token（也不可能有，此处根本没配）。
    """
    global _anon_quota_warned
    if _anon_quota_warned:
        return
    _anon_quota_warned = True
    logger.warning(_ANON_QUOTA_WARNING)


def _normalize_path_text(text: str | None) -> str:
    """路径归一化（只用于**比较与拼接**，不碰文件系统）：

    - 折叠重复分隔符：`X:\\\\Workspace\\\\x`（脏数据双反斜杠）→ `X:/Workspace/x`
    - `\\` 与 `/` 等价（Windows 路径在 Linux 容器里原样躺平，只做字符串处理）
    - 去首尾空白与**结尾分隔符**（`X:/Workspace/x/` → `X:/Workspace/x`）
    """
    return re.sub(r"[\\/]+", "/", (text or "").strip()).rstrip("/")


def _host_mount_pairs() -> list[tuple[str, str, str, str]]:
    """解析 `TRIDEA_HOST_MOUNTS` → `[(宿主原文, 容器原文, 宿主归一化, 容器归一化)]`。

    环境契约（E14，由 compose.yml 注入；**未设置 ⇒ 空列表 ⇒ 零行为变化**）：
        TRIDEA_HOST_MOUNTS=X:\\Workspace=/host-ai;D:\\code=/host-code

    - 只按**第一个** `=` 切分（宿主路径里有盘符冒号，`:` 不能当分隔符）
    - 条目缺 `=`、或某一侧为空 ⇒ 跳过该条（配置写错当作没配这条，**不抛错**）
    - note 里展示**原文**（与 compose.yml 逐字对应，便于排障），匹配用归一化形式
    """
    raw = (os.environ.get("TRIDEA_HOST_MOUNTS") or "").strip()
    if not raw:
        return []
    pairs: list[tuple[str, str, str, str]] = []
    for item in raw.split(";"):
        entry = item.strip()
        if not entry or "=" not in entry:
            continue
        host, _, container = entry.partition("=")
        host_norm, container_norm = _normalize_path_text(host), _normalize_path_text(container)
        if not host_norm or not container_norm:
            continue
        pairs.append((host.strip(), container.strip(), host_norm, container_norm))
    return pairs


def map_host_path(repo_path: str | None) -> tuple[str | None, str | None]:
    """Map a configured host path to a container mount without probing existence. Unset TRIDEA_HOST_MOUNTS preserves input and returns no note. Matching ignores case and separator style, collapses repeated separators and chooses the longest prefix. A miss or empty input preserves the original path and explains the miss."""
    raw = (repo_path or "").strip()
    pairs = _host_mount_pairs()
    if not pairs:
        return repo_path, None
    if not raw:
        return repo_path, "未命中宿主挂载映射（repo_path 为空）"
    norm = _normalize_path_text(raw)
    folded = norm.casefold()
    best: tuple[str, str, str, str] | None = None
    for pair in pairs:
        host_folded = pair[2].casefold()
        if folded == host_folded or folded.startswith(host_folded + "/"):
            if best is None or len(pair[2]) > len(best[2]):
                best = pair
    if best is None:
        configured = "；".join(f"{h} → {c}" for h, c, _, _ in pairs)
        return repo_path, f"未命中宿主挂载映射（已配置：{configured}）"
    host_raw, container_raw, host_norm, container_norm = best
    rest = norm[len(host_norm):].lstrip("/")
    return (f"{container_norm}/{rest}" if rest else container_norm,
            f"经挂载映射 {host_raw} → {container_raw}")


def _reason_with_notes(reason: str, notes: list[str]) -> str:
    """`未采集（<原因>；<说明…>）` —— notes 为空时与既有文案**逐字相同**。"""
    return f"未采集（{'；'.join([reason, *notes])}）"


def _nearest_tag_of(described: str | None) -> str | None:
    """`git describe` 原串 → **最近 tag 名**（逐字，不做任何推断）。

    三条规则（每条都有单测）：
    - 带尾巴 `-<提交数>-g<短sha>`（可带 `-dirty`）⇒ 尾巴之前**就是**最近 tag（`describe` 的语义）；
    - **裸短 sha**（`--always` 兜底：一个可达 tag 都没有）⇒ `None` ——
      **绝不把 sha 当 tag**（这正是"用信号骗人"的一种：sha 与 tag 永远不相等）；
    - 其余（无尾巴）⇒ 整串**本身就是** tag 名（git 只有在能描述到 tag 时才这么输出）。

    ⚠️ 与"版本串"无关：`package.json` 的 `4.2.6-rc.2` 是**另一种写法**，不能冒充 tag
    （真 tag 是 `demo-v4.2.6-rc.2`）。本函数只认 git 给的字符串。
    """
    text = (described or "").strip()
    if not text:
        return None
    if _DESCRIBE_TAIL_RE.search(text):
        return _DESCRIBE_TAIL_RE.sub("", text).strip() or None
    if _SHA_ONLY_RE.match(text):   # 裸 sha：没有可达 tag
        return None
    return text


def _local_tag(repo_path: str | None) -> str | None:
    """只读探测 project.repo_path 的最近 tag，返回 tag 或 None。

    tag 与版本文件里的版本串是不同的比较量，不能互相替代。先使用显式配置的
    路径映射，再调用本地只读 describe；取不到时不回落到 local_version，不联网。
    """
    path = (repo_path or "").strip()
    if not path:
        return None
    mounted, mount_note = map_host_path(path)
    mapped_applied = bool(mount_note and mounted and mounted != path)
    probe = mounted if mapped_applied else path
    try:
        return _nearest_tag_of(_git_describe(Path(probe)))
    except Exception as exc:  # noqa: BLE001 —— fail-soft：取 tag 失败不该打断落卡主流程
        logger.warning("本机 tag 探测失败（%s）：%s", probe[:60], exc)
        return None


# compose 的 image tag 里那类**非版本**的浮动标签：见到就跳过（宁缺勿假：
# 把 `latest` 当成版本号等于编造一个我们并不知道的版本）。
_NON_VERSION_TAGS = {"latest", "stable", "main", "master", "edge", "nightly", "dev", "prod"}


def _compose_image_version(repo_path: str | None) -> tuple[str | None, str | None]:
    """从 `docker-compose*.yml` 的 `image:` 行里取**被钉住的版本**。

    非 git 项目的部署版本可以只存在于被固定的服务镜像 tag 中。

    ⚠️ **两条纪律**（否则会造假）：
      ① 只认**版本样**的 tag：除占位值外还须过 `_VERSIONISH_RE`（含数字点号），
         `latest`/`stable` 一律判为"无版本号"并**把原因写进 source**（可解释）；
      ② 只读文件文本，不运行 docker 或联网，也不依赖容器引擎 socket。

    只扫顶层与 `deploy/` 下的常见 compose 文件名，找不到就 `(None, None)`
    （调用方据此继续降级，**不改变既有任何一档的行为**）。
    """
    path = (repo_path or "").strip()
    if not path:
        return None, None
    root = Path(path)
    try:
        if not (root.exists() and root.is_dir()):
            return None, None
    except OSError:
        return None, None

    candidates = []
    for sub in ("", "deploy"):
        for name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
            candidates.append(root / sub / name if sub else root / name)

    skipped: list[str] = []
    for fp in candidates:
        text = _read_version_text(fp)
        if text is None:
            continue
        # 只取首个 services 块的首个服务镜像；依赖服务版本不能冒充项目版本。
        rel = str(fp.relative_to(root)).replace("\\", "/")
        in_services = False
        seen_service = False
        for line in text.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            indent = len(line) - len(line.lstrip())
            ls = line.strip()
            # 顶层键（缩进 0）= 一个新段；我们只认 services:
            if indent == 0:
                in_services = ls.startswith("services:")
                continue
            if not in_services:
                continue
            # services 下一层（缩进 > 0）的第一个键 = 第一个服务名；
            # 它的**子键**才是该服务的配置。一旦出现第二个服务名就停（只认第一个服务）。
            if ls.endswith(":") and "image:" not in ls and indent <= 2:
                if seen_service:
                    break
                seen_service = True
                continue
            if seen_service and ls.startswith("image:"):
                ref = ls[len("image:"):].strip().strip("\"'")
                if not ref:
                    break
                # 只有"repo:tag"形式才有 tag；无 tag ⇒ 浮动默认 latest，跳过
                last_seg = ref.split("/")[-1]
                tag = last_seg.rsplit(":", 1)[1].strip() if ":" in last_seg else ""
                if not tag:
                    skipped.append(f"{rel} 的第一个服务 image 无 tag，已跳过")
                    break
                if tag.lower() in _NON_VERSION_TAGS:
                    # 浮动标签：**明确记原因**，不当版本用
                    skipped.append(f"{rel} 的第一个服务 image tag 是浮动标签 {tag}，已跳过")
                    break
                value, note = _classify_source(tag, f"{rel}:image", "")
                # 占位值校验不等于版本形态校验；本地构建标签不能冒充版本号。
                if value and _VERSIONISH_RE.search(value):
                    return value, _with_notes(f"{rel}:image", skipped)
                skipped.append(
                    f"{rel} 的第一个服务 image tag 不是版本号（{tag}），已跳过"
                )
                break
    return None, None


def _read_local_version(repo_path: str | None) -> tuple[str | None, str | None]:
    """从 `project.repo_path` **只读**探测本机版本 → `(version, source)`。

    优先级：`package.json:version` → `pyproject.toml:version` →
    `VERSION` / `VERSION.md` 首个版本号 → `git describe`。

    **逐档降级**：某档读到占位值/空值不算命中，继续往下一档走，并把
    "跳过了哪个来源及其值"写进 `source`（见 `_classify_source`）—— 例如
    `git describe（package.json 为占位值 0.0.0，已跳过）`。全部来源都不可用且
    确有跳过记录时，返回 `(None, "未采集（…）")`，让"为什么没有当前版本"可解释。

    纪律（勿放宽）：
    - **只读**：不写被跟踪项目的任何文件，git 只用 describe（见 `_git_describe`）；
    - **不联网**：本函数不碰网络，只读本地文件与本地 git 元数据；
    - **不伪造**：读不到就是 `None`，**绝不用上游版本冒充本机版本**；
    - fail-soft：路径缺失、读取异常或 git 失败返回 None，并把原因写进 source。
    - 探测前使用显式配置的 map_host_path；未配置时输入不变，映射成功不代表目录存在。
    """
    path = (repo_path or "").strip()
    if not path:
        # 项目档案没填 repo_path：这是"没有可探的目录"，原因本身就要能看见
        return None, "未采集（项目档案未填 repo_path）"
    mounted, mount_note = map_host_path(path)
    # 只有**真的发生了映射**才改写探测路径、才把说明写进 source；
    # 未命中（或未配置）时**一字不加** —— 保持既有文案逐字不变（E14 回归闸）。
    # `map_host_path()` 自己的返回值仍带"未命中"说明，供调用方/排障使用。
    mapped_applied = bool(mount_note and mounted and mounted != path)
    probe = mounted if mapped_applied else path
    skipped: list[str] = [mount_note] if mapped_applied else []
    root = Path(probe)
    try:
        if not root.exists():
            return None, _reason_with_notes(f"路径不存在：{probe}", skipped)
        if not root.is_dir():
            return None, _reason_with_notes(f"路径不是目录：{probe}", skipped)

        # ① package.json → version
        text = _read_version_text(root / "package.json")
        if text is not None:
            value, note = _pick_package_json(text)
            if value:
                return value, _with_notes("package.json:version", skipped)
            skipped.append(note)

        # ② pyproject.toml → 只认**字面量** `version = "x"`（PEP 621 / poetry 均如此）；
        #    `dynamic = ["version"]` 的 pyproject 自然落到下一档，不猜。
        text = _read_version_text(root / "pyproject.toml")
        if text is not None:
            m = re.search(r"(?m)^\s*version\s*=\s*[\"']([^\"']+)[\"']", text)
            if m:
                value, note = _classify_source(m.group(1), "pyproject.toml", "")
            else:
                value, note = None, "pyproject.toml 无字面量 version，已跳过"
            if value:
                return value, _with_notes("pyproject.toml:version", skipped)
            skipped.append(note)

        # ③ VERSION / VERSION.md → 首个版本号
        for name in ("VERSION", "VERSION.md"):
            text = _read_version_text(root / name)
            if text is None:
                continue
            empty_note = f"{name} 为空文件，已跳过" if not text.strip() else f"{name} 里没有版本号，已跳过"
            m = _VERSION_TOKEN_RE.search(text)
            value, note = _classify_source(m.group(0) if m else None, name, empty_note)
            if value:
                return value, _with_notes(name, skipped)
            skipped.append(note)

        # ③b compose image tag—— **非 git 项目的版本来源**。
        #     放在 git describe 之前：对"部署靠 compose 钉镜像"的项目，镜像 tag 比
        #     仓库里的 tag 更贴近"我们实际跑的是哪一版"。浮动标签（latest 等）会被跳过
        #     并把原因写进 source，绝不冒充版本号。
        #     ⚠️ 注意本档**只对非 git 项目生效**是**不必要**的：git 项目若前三档都没读到，
        #     走这里也无害（读到真版本就返回；读不到就带着跳过说明继续往 git describe 走）。
        value, note = _compose_image_version(probe)
        if value:
            return value, _with_notes(note, skipped)
        if note:
            skipped.append(note)

        # ④ git describe（只读命令，见 _git_describe）
        described = _git_describe(root)
        if described:
            value, note = _classify_source(described, "git describe", "")
            if value:
                return value, _with_notes("git describe", skipped)
            skipped.append(note)
        elif (root / ".git").exists():
            # `.git` 存在却没输出：空仓库（无提交）或 git 命令不可用/超时 —— 不猜死因
            skipped.append("git describe 无输出（仓库无可达提交或命令不可用），已跳过")
        else:
            skipped.append("非 git 仓库，已跳过")
    except Exception as exc:  # noqa: BLE001 —— fail-soft：任何意外都不许打断落卡主流程
        logger.warning("本机版本探测失败（%s）：%s", path[:60], exc)
        return None, None
    # 全部档位都没有可用值：如实 None；确有跳过记录就把原因带上（供 UI 解释"为什么未采集"）
    return (None, _with_notes("未采集", skipped)) if skipped else (None, None)


def _tag_names(tags: object) -> set[str]:
    """从 `/tags` 响应里取 tag 名集合（用于"本机版本基线是否真是该仓 tag"的精确校验）。

    只认 `name` 字段里**非空字符串**；列表缺失/畸形 → 空集（= 校验不通过 → 不拼链接）。
    ⚠️ 只取首页 N 条：老基线可能查不到 ⇒ 该拼而不拼（**宁可缺链接，不可给 404**，已知代价）。
    """
    if not isinstance(tags, list):
        return set()
    return {str(t.get("name")) for t in tags if isinstance(t, dict) and t.get("name")}


def _compare_baseline(project: Project, local_version: str | None,
                      local_source: str | None) -> tuple[str | None, bool]:
    """决定 compare 用哪个基线 → `(baseline, baseline_must_match_tag)`（E10-补4，裁定 A+B）。

    **A：优先且默认只认人工基线** `upstream_known_version` —— 它的语义就是"我们决定站在哪一版"，
    是**人的决定**。人工基线只过 `_looks_like_ref()` 格式门，**不**再过 tags 校验：
    tags 只包含本次抓取的有限窗口，不能用局部列表否决人工记录的老基线。

    **B：机器推导的本机版本必须在本次 tags 中逐字命中同名 tag**，命中不了就不拼。

    **C（前缀推断）不做** —— 猜 tag 命名约定与"宁缺勿假"冲突。
    """
    known = (project.upstream_known_version or "").strip()
    if known:
        return known, False
    if local_version and (local_source or "").startswith(
        ("package.json", "pyproject.toml", "VERSION")
    ):
        return local_version, True
    return None, True


def _latest_detail(upstream_url: str | None, baseline: str | None, *,
                   baseline_must_match_tag: bool = False) -> dict:
    """从**最近一次**上游响应里取更新详情（纯读取，一次性）。

    返回契约里那 5 个 `latest_*` 键；没有任何一项是编造的 —— 取不到就是 None。

    baseline_must_match_tag 为真时，机器推导的基线必须在 tags 中精确命中；
    版本文件的值不证明仓库存在同名 tag。人工基线按 _compare_baseline 的规则处理。

    Exact tag equality is required; a version string never implies a repository-specific tag prefix.
    """
    detail = {
        "latest_published_at": None,
        "latest_body": None,
        "latest_body_truncated": False,
        "latest_html_url": None,
        "latest_compare_url": None,
        # Commit time and release time have distinct meanings. Reuse the already-fetched
        # commit object for tagless repositories; never invent one time from the other.
        "upstream_last_commit_at": None,
    }
    if not upstream_url or _LAST_FETCH_RAW.get("url") != upstream_url:
        # 没抓到过（例如版本入口被替换成假实现）→ 如实全 None，不猜
        return detail

    release = _LAST_FETCH_RAW.get("release")
    tags = _LAST_FETCH_RAW.get("tags")
    # 提交时间复用同一次抓取的 commits，不新增网络入口。
    commits = _LAST_FETCH_RAW.get("commits")
    release = release if isinstance(release, dict) else None
    tags = tags if isinstance(tags, list) else None
    _LAST_FETCH_RAW["url"] = None  # 一次性消费，读后即清（避免被无关调用复用）

    tag: str | None = None
    if release:
        published = release.get("published_at")
        if isinstance(published, str) and published:
            detail["latest_published_at"] = published
        body = release.get("body")
        if isinstance(body, str) and body:
            detail["latest_body"] = body[:UPSTREAM_BODY_MAX]
            detail["latest_body_truncated"] = len(body) > UPSTREAM_BODY_MAX
        html = release.get("html_url")
        if isinstance(html, str) and html.startswith("http"):
            detail["latest_html_url"] = html
        tag_name = release.get("tag_name")
        tag = str(tag_name) if tag_name else None
    if tag is None and tags:
        name = (tags[0] or {}).get("name")
        tag = str(name) if name else None

    # 上游提交时间复用已抓取的 commits，不新增请求。
    # 形态防御：`/commits?per_page=1` 返回的是**数组**，取第一条；
    # 日期在 `commit.committer.date`（`commit.author.date` 是作者本地时间，
    # 作者可能 rebase/改时间，committer 才是进入仓库的时间 ⇒ 用 committer）。
    # 取不到一律 None —— **不拿 release 时间冒充**（两者语义不同，冒充即造数据）。
    if isinstance(commits, list) and commits:
        first = commits[0]
        if isinstance(first, dict):
            c = first.get("commit")
            if isinstance(c, dict):
                committer = c.get("committer")
                when = committer.get("date") if isinstance(committer, dict) else None
                if not isinstance(when, str) or not when:
                    author = c.get("author")
                    when = author.get("date") if isinstance(author, dict) else None
                if isinstance(when, str) and when:
                    detail["upstream_last_commit_at"] = when

    base = (baseline or "").strip()
    if tag and base and tag != base and _looks_like_ref(base):
        # 机器推导的基线（本机版本文件）还要过"tags 里精确命中同名"这一关：
        # 版本文件写 `4.2.6-rc.2` 不代表该仓有同名 tag（真实 tag 可能是 `demo-v4.2.6-rc.2`）。
        # 命中不了 → 不拼（宁可缺链接，不可给 404）。人工基线不走这条（见 `_compare_baseline`）。
        if baseline_must_match_tag and base not in _tag_names(tags):
            return detail
        m = re.match(r"https?://github\.com/([^/]+)/([^/#?]+)", upstream_url)
        if m:
            owner, repo = m.group(1), m.group(2).removesuffix(".git")
            detail["latest_compare_url"] = (
                f"https://github.com/{owner}/{repo}/compare/{base}...{tag}"
            )
    return detail


def _pick_release_for_version(releases: object, version: str) -> dict | None:
    """从 `/releases` 列表里挑出与**已选定版本**匹配的那一条（E10-补2 回退用）。

    只按 `tag_name` 精确相等匹配（`name` 仅作次选，与 `_pick_version` 的优先级一致）。
    **跳过 draft**（草稿 release 不该被当成已发布说明展示；无 token 时公开 API 本就不返回
    draft，这里是配置了 token 时的防御）。**不取列表第一条**：`/releases` 是按发布时间倒序的，
    第一条未必是我们选定的版本，取它会把 A 版本的说明挂到 B 版本上（比空更坏）。
    匹配不到 → None（如实留空）。
    """
    if not isinstance(releases, list):
        return None
    published = [r for r in releases if isinstance(r, dict) and not r.get("draft")]
    for rel in published:
        if str(rel.get("tag_name") or "") == version:
            return rel
    for rel in published:
        if str(rel.get("name") or "") == version:
            return rel
    return None


async def _resolve_latest_version(url: str) -> str | None:
    """从上游仓库 URL 解析最新版本标识。

    优先走 GitHub API（releases/latest → tags → 默认分支 HEAD commit）；
    非 GitHub 域名返回 None（不猜、不伪造版本号）。失败一律返回 None 由调用方静默降级。

    ⚠️ 本函数是**唯一的网络入口**，签名与请求顺序不许改（既有测试 monkeypatch 的
    正是它）。E10 起它额外把原始响应留在 `_LAST_FETCH_RAW` 供 `_latest_detail()` 取详情；
    E10-补2 起在 `releases/latest` 不可用时**补一次** release 列表回退（见下），
    仍走同一个 `_get`/client 路径 —— **没有第二个网络入口，也没有独立抓取函数**。

    请求数语义：
    - 成功路径（`releases/latest` 200 或 tags 命中且 release 详情已有）：**2 次**
      （releases/latest + tags；命中后不再打 commits、不再回退）；
    - 回退路径（`releases/latest` 404/不可用、但已从 tags 选定版本）：**3 次**
      （多一次 `releases?per_page=10`）；
    - tagless 兜底（release/tags 都空）：commits 那次照旧（第 3 次）；选定值是
      `commit:<sha>`、**没有 tag 可匹配**，故**不再**打列表（避免无意义第 4 次）。
    """
    _remember_fetch_raw(None, None, None, None)  # 先清：避免上一轮残留被当成本轮结果
    m = re.match(r"https?://github\.com/([^/]+)/([^/#?]+)", url or "")
    if not m:
        return None
    owner, repo = m.group(1), m.group(2).removesuffix(".git")
    try:
        from app.ai.llm import get_shared_http_client
        client = get_shared_http_client()
    except Exception:
        client = None

    async def _get(path: str):
        api = f"https://api.github.com/repos/{owner}/{repo}/{path}"
        # E17：**有 token 才把 `headers` 传给客户端**（没有 token 时连这个关键字都不传 ⇒
        # 与改动前的匿名调用**逐字一致**，也不影响任何"只实现了 (url, timeout)"的桩客户端）。
        # 请求顺序/次数不受影响（成功 2 / 回退 3 / tagless 3）。
        request_kwargs: dict = {"timeout": 10}
        headers = _github_headers()
        if headers:
            request_kwargs["headers"] = headers
        else:
            # E19：确认"真要发请求了"才报（`--no-network` 等不发请求的路径不会走到这里）
            _warn_anonymous_quota_once()
        try:
            if client is not None:
                r = await client.get(api, **request_kwargs)
            else:
                import httpx
                async with httpx.AsyncClient() as c:
                    r = await c.get(api, **request_kwargs)
            if r.status_code != 200:
                return None
            return r.json()
        except Exception:
            # 静默降级：**不打印异常文本**（异常里可能带请求上下文，是 token 外泄的
            # 唯一现实通道）——详见 `_github_headers()` 的保密纪律。
            return None

    release = await _get("releases/latest")
    tags = await _get("tags")
    commits = None
    picked = None
    if isinstance(release, dict) or (isinstance(tags, list) and tags):
        picked = _pick_version(release, tags, None)
    if not picked:
        # 两档都空才多打一次 API：tagless 仓库（fork/镜像）靠 commit 推进才有信号
        commits = await _get("commits?per_page=1")
        picked = _pick_version(release, tags, commits)

    # latest 会跳过预发布；已选定非 commit 版本且详情缺失时才补一次 release 列表。
    # 按已选定的 tag_name 精确匹配，不能取列表第一条冒充。
    if picked and not isinstance(release, dict) and not str(picked).startswith("commit:"):
        releases = await _get("releases?per_page=10")
        release = _pick_release_for_version(releases, str(picked))

    _remember_fetch_raw(url, release, tags, commits)
    return picked


async def handle_upstream_check(ctx: JobContext, payload: dict) -> dict | None:
    """检查单个项目的上游是否有新版本。

    payload: {"project_id": str}

    行为：
    - 加锁 → 直接返回（第二层防护）
    - **敏感项目 → 直接返回 + 日志留痕（阶段 3 后台直写规则）**
    - 非跟踪类 → 直接返回
    - url 为空 → 尝试 AI 搜索回填；搜不到静默返回
    - 解析到版本 → 写 upstream_latest_version + upstream_checked_at

    ## 敏感隔离阶段 3：为什么后台直写"跳过"而不是"提权"

    本 handler 直接改 `projects.upstream_latest_version / upstream_checked_at`、
    可能建建议卡、回填 `upstream_url` —— 全部是对隐藏项目的真实写入，而它**没有请求
    身份**（job 由调度器/脚本入队）。给后台进程发 `TRIDEA_SENSITIVE_TOKEN` 等于造出
    "看不见的第二身份"：任何能写 job 行的人都能借它改敏感项目。所以规则是**无条件跳过**
    （不是 fail-open、也不是提权），并用 warning 留痕，让人知道"这个敏感项目没有被自动
    检查过，需要特权人工处理"。对称实现见 `scripts/fill_upstream_baseline.py`。
    """
    project_id = (payload or {}).get("project_id")
    if not project_id:
        return None

    # 与 derived_jobs 一致：session 从全局 factory 取，不用 ctx.session_factory
    session_factory = get_async_session()
    async with session_factory() as db:  # type: AsyncSession
        project = await db.get(Project, project_id)
        if project is None:
            return None
        # 第二层防护：敏感项目 —— 零写入、零网络，只留一条可 grep 的 warning。
        if getattr(project, "sensitive", False):
            logger.warning(
                "upstream_check: 跳过敏感项目 %s（sensitive=1；后台直写无身份，"
                "默认跳过敏感项目，需特权身份人工处理）", str(project_id)[:8],
            )
            return {"project_id": project_id, "skipped": "sensitive"}
        # 第二层防护：加锁项目连检查都不做
        if project.is_locked:
            return {"project_id": project_id, "skipped": "locked"}
        if not _is_tracking(project):
            return {"project_id": project_id, "skipped": "not_tracking"}

        if not project.upstream_url:
            await _try_search_fill(db, project)
            if not project.upstream_url:
                # 搜不到：保持为空、不抛错、不重试风暴
                return {"project_id": project_id, "skipped": "no_upstream_url"}

        version = await _resolve_latest_version(project.upstream_url)
        project.upstream_checked_at = utcnow()
        insight_id = None
        contained: bool | None = None
        converged: list[str] = []
        if version:
            project.upstream_latest_version = version
            # ── commit 型上游不能只靠"字符串不相等"判更新 ──────────────
            #
            # `commit:<sha>` 是"上游没 release 也没 tag"时的兜底形态，它与
            # `known_version`（人工基线或空）**永不相等** ⇒ 每轮都落卡、永远消不掉。
            # 判别：那个 commit **已在本地历史里** ⇒ 我们早就包含了它 ⇒ **不是更新**。
            # 判不了（None）时**保持既有行为**（宁缺勿假，不擅自从任何一边）。
            contained = _commit_already_in_local(version, project.repo_path)
            is_new = version != project.upstream_known_version and contained is not True
            if is_new:
                # 捡到新版本 → 立刻落一张建议卡（去重见 _ensure_update_insight）
                insight_id = await _ensure_update_insight(db, project, version)
            else:
                # 反过来 —— 已经追平（known == latest）时**要能把旧卡收掉**。
                # 修前没有任何收敛路径，于是"升完了卡还在"，卡面也看不出已升过。
                converged.extend(await _converge_upstream_insights(db, project))
        await db.commit()
        return {
            "project_id": project_id,
            "latest_version": version,
            "has_update": bool(
                version and version != project.upstream_known_version
                and contained is not True
            ),
            # 把判别结果回传，便于巡检日志/排障看出"为什么这次没落卡"
            "commit_contained_locally": contained,
            "insight_id": insight_id,
            # 本次自动收敛关掉的旧卡（追平上游时）
            "converged_insight_ids": converged,
        }


async def _try_search_fill(db: AsyncSession, project: Project) -> None:
    """无上游链接时，用搜索回填仓库 URL（T-33 路径①）。

    失败静默：搜不到就留空，等下一轮周期检查再试（间隔 6h，不会形成风暴）。
    """
    try:
        from app.ai.searcher import search_web
        result = await search_web(f"{project.name} github repository", num_results=3)
    except Exception as exc:
        logger.warning("Upstream search failed for %s: %s", project.name[:20], exc)
        return

    for item in (result or {}).get("results", []) or []:
        url = item.get("url") or item.get("link") or ""
        if "github.com" in url:
            project.upstream_url = url
            await db.commit()
            logger.info("Upstream URL backfilled for %s: %s", project.name[:20], url)
            return


def _upstream_version(ins: Insight) -> str | None:
    """该建议卡如果是「上游更新」卡，返回它记的版本号；不是则 None。

    「怎么认定一张上游卡」只在这里定义一次 —— 去重与旧卡回收共用同一判据，
    避免两处口径漂移（历史上正是这处口径只管同版本，才留下旧版本堆卡）。
    """
    for ev in (ins.evidence or []):
        if isinstance(ev, dict) and ev.get("type") == "upstream":
            return ev.get("latest_version")
    return None


def _card_sort_key(ins: Insight) -> tuple:
    """活卡排序键：`created_at` 新的优先，并列用 id 兜底。

    `created_at` 兼容 aware/naive 两种形态（SQLite 回读是 naive、对象默认是 aware）——
    混着比会抛 `TypeError`，故统一去 tzinfo 再比。返回包含 id ⇒ **结果与输入顺序无关**，
    同一份数据每次都能算出同一个 keeper（幂等与可复现的前提）。
    """
    created = ins.created_at
    if isinstance(created, datetime):
        created = created.replace(tzinfo=None) if created.tzinfo is not None else created
    else:
        created = datetime.min
    return (created, ins.id or "")


def active_upstream_cards(cards: list[Insight]) -> list[Insight]:
    """筛出「上游卡 且 仍是活卡」的那些（活卡口径见 `ACTIVE_INSIGHT_STATES` 注释）。"""
    return [
        c for c in cards
        if _upstream_version(c) is not None and c.state in ACTIVE_INSIGHT_STATES
    ]


def plan_upstream_dedup(
    cards: list[Insight], *, latest_version: str | None = None,
) -> tuple[Insight | None, list[Insight]]:
    """同项目上游卡的「留哪张 / 关哪张」判据（**纯函数**：不碰 DB、不改进出对象）。

    返回 `(keeper, to_close)`：keeper = 保留的那一张活卡（项目无活卡则 None）；
    to_close = **其余活卡**（按 id 稳定排序，便于脚本逐卡打表）。

    keeper 选取（两级，判据只此一处）：
    1. **版本逐字等于 `latest_version` 的活卡优先** —— 它就是「升级到当前最新」这个目标的卡；
       `latest_version` 由调用方给（job 传本轮解析到的新版本，脚本传 `projects.upstream_latest_version`），
       为空/命不中则退到第 2 级（**不猜、不比较大小**：版本串形态五花八门，比大小必然出错）。
    2. 其余情况取 `created_at` 最新（同刻用 id 兜底）：最新的那张代表"当前这轮提醒"。

    注意**不含任何"关掉 adopted"的分支**：adopted 是"已采纳 → 已建待办卡"，
    关闭它等于暗示那张待办卡被撤销（见 `ACTIVE_INSIGHT_STATES` 注释）。
    """
    active = active_upstream_cards(cards)
    if not active:
        return None, []
    target = (latest_version or "").strip()
    pool = active
    if target:
        matching = [c for c in active if (_upstream_version(c) or "").strip() == target]
        if matching:
            pool = matching
    keeper = max(pool, key=_card_sort_key)
    return keeper, sorted(
        (c for c in active if c.id != keeper.id), key=lambda c: c.id or ""
    )


async def close_superseded_insight(
    db: AsyncSession,
    ins: Insight,
    *,
    old_version: str,
    keep_version: str,
    new_insight_id: str | None,
    actor: str = UPSTREAM_INSIGHT_WRITER,
    via: str = "job:upstream_check",
    reason_override: str | None = None,
) -> bool:
    """把一张**活卡**关闭（job 与一次性脚本的**唯一**关闭实现）。

    返回 `True` = 本次真的把它置为 dismissed；`False` = 它本来就不是活卡（终态）⇒ **零写入**。

    两种原因（按版本自动判定，调用方无需传）：
    - `superseded`：`old_version != keep_version` —— 上游出了新版本，本卡被新卡接管（方案 A）。
    - `duplicate`：`old_version == keep_version` —— 同项目同版本存在多张活卡（存量脏数据），
      保留 latest 那张、关掉其余。**注意**：周期检查（job）路径**永远不会**走到这里 ——
      它在调用前就跳过同版本（见 `_supersede_stale_upstream_insights`），保证"上游没变化时零动作"；
      只有存量清理脚本会显式关掉重复卡。

    `reason_override`：提供收敛等追加原因，不改变统一关闭实现的留痕规则。
    `"converged"` —— **我们已把已知版本追平上游**，这张卡不再需要处置。
    ⚠️ 它**只改理由文案与 `reason` 字段**，关闭语义（快照规则/谱系不覆盖人工理由/activity 形状）
    **完全复用本函数** —— 不许在别处再写第二份关闭实现（E48 治本口径）。

    语义（与 `api/insights.py::dismiss_insight` 的 dismissed 分支逐条对齐，勿放宽）：
    - `state → dismissed`（终态），`decision_note/decided_by/decided_at` 决策快照按下方规则写；
    - **谱系 reject 节点**只在"还没有"时新建：人工已给过理由的卡，自动化的理由**不得覆盖**
      （谱系是人的账本）；这种情况仍要补 `_fill_branch_root_meta`（D2 契约的幂等义务）。
    - **状态账留痕**（治本口径）：无论哪条分支都写一条 `action=insight_supersede` 的 activity，
      带 `from_status → to_status`、`closed_insight_id`、`superseded_by`（保留卡 id）、两个版本号、
      `reason` 与 `via`（谁干的：job 还是脚本）。**可逆**：事后据这条账能说出谁在什么时候关了
      哪张、为什么、交给了谁。
    - 调用方负责 `commit`（与 job 的既有事务口径一致）。
    """
    if ins.state not in ACTIVE_INSIGHT_STATES:
        return False  # 终态：不动（幂等；重复调用零写入）

    from_state = ins.state
    if reason_override:
        reason = reason_override
        generated_note = (
            f"已追平上游：已知版本 {keep_version} == 上游最新 {old_version} ⇒ "
            f"本条不再需要处置，系统自动收敛关闭（tridea upstream_check，每 6h 一轮）。"
            f"若上游后续发布更新的版本，会另落新卡。"
        )
    else:
        reason = "duplicate" if old_version == keep_version else "superseded"
        if reason == "superseded":
            generated_note = (
                f"上游更新到 {keep_version}，本卡（{old_version}）被自动忽略 —— "
                f"同项目旧版提醒由新卡接管，"
                f"避免新旧版本同屏堆卡；后续处置见新卡 {new_insight_id}。"
            )
        else:
            generated_note = (
                f"同项目（{keep_version}）存在多张活卡，本卡被自动关闭以保留唯一活卡"
                f"；后续处置见保留卡 {new_insight_id}。"
            )
    ins.state = "dismissed"
    reject_node = await db.scalar(
        select(LineageNode)
        .where(
            LineageNode.source_ref == ins.id,
            LineageNode.node_type == "reject",
        )
        .order_by(LineageNode.created_at)
    )
    reason_kind = "system_generated"
    if reject_node is None:
        reject_node = await record_lineage(
            db,
            node_type="reject",
            source_ref=ins.id,
            project_id=ins.target_project_id,
            note=generated_note,
            actor=actor,
        )
        ins.decision_note = generated_note
        ins.decided_by = actor
        ins.decided_at = utcnow()
    else:
        # 人工理由已在：保留它（不覆盖），本动作只落"卡被关闭"这个事实
        reason_kind = "human_reason_preserved"
    # 自动取代产生的分支根也要补齐显示元数据，保证与人工否决可区分。
    # 已存在的 reject 节点同样走幂等补齐，不覆盖人工理由。
    await _fill_branch_root_meta(db, reject_node, ins)
    await record_activity(
        db,
        actor=actor,
        action=SUPERSEDE_ACTION,
        from_status=from_state,
        to_status="dismissed",
        # note 记**当前生效的那条理由**（人工理由优先）：与卡面/谱系看到的是同一句话
        note=ins.decision_note or generated_note,
        detail={
            "closed_insight_id": ins.id,
            "superseded_by": new_insight_id,
            "old_version": old_version,
            "new_version": keep_version,
            "project_id": ins.target_project_id,
            "reason": reason,
            "reason_kind": reason_kind,
            "via": via,
        },
    )
    return True


async def _supersede_stale_upstream_insights(
    db: AsyncSession,
    candidates: list[Insight],
    keep_version: str,
    new_insight_id: str,
    *,
    actor: str = UPSTREAM_INSIGHT_WRITER,
    via: str = "job:upstream_check",
) -> list[str]:
    """落新版本卡时，自动忽略同项目未处置的旧上游卡，只保留当前活卡。

    逐卡关闭动作全部走 `close_superseded_insight()`（单一实现：状态 + 谱系 + 状态账留痕），
    本函数只负责**选卡**：

    边界（勿放宽）：
    - 只动未处置（`new` / `snoozed` = 活卡）；`adopted` / `dismissed` 是决策终态，一律不碰。
    - **同版本（`old_version == keep_version`）在此跳过** —— 那不是"被取代"，关它属于 churn。
      这条是"上游没变化时零动作"的关键闸：上游版本没变时根本不会走到本函数（`_ensure_update_insight`
      在去重阶段就返回），就算走到，同版本卡也不会被关。
    - 别的项目的卡不在此列（候选由调用方按 `target_project_id` 取）。

    返回被自动忽略的旧卡 id（调用方写日志，测试据此断言）。
    """
    superseded: list[str] = []
    for ins in candidates:
        old_version = _upstream_version(ins)
        if old_version is None or old_version == keep_version:
            continue  # 非上游卡 / 同版本重复 → 不关（零 churn）
        if await close_superseded_insight(
            db,
            ins,
            old_version=old_version,
            keep_version=keep_version,
            new_insight_id=new_insight_id,
            actor=actor,
            via=via,
        ):
            superseded.append(ins.id)
    return superseded


# 上游自动取代的分支显示名（§2 #4 建议的常量；**勿混入用户分支名**）。
# 仍走 unique_branch_label 唯一化：同 root 内出现第二条自动取代分支时得到「上游旧版2」，
# 避免前端把两条分支压进同一条泳道（L3 雷1 泳道坍缩）。
UPSTREAM_BRANCH_LABEL = "上游旧版"


async def _fill_branch_root_meta(db: AsyncSession, node: LineageNode, ins: Insight) -> None:
    """补齐分支根的 `branch_label` + `title`（幂等：已填不覆盖）。

    `title` 取被忽略建议的标题（截到列宽 LINEAGE_TITLE_MAX）；`branch_label` 取常量
    「上游旧版」并经 `unique_branch_label` 树内唯一化。

    ⚠️ 必须**显式截断**：`lineage_nodes.branch_label` 声明为 VARCHAR(20)，但实测
    SQLite（本仓唯一后端库，`database.py:26`）**既不截断也不报错**（写入 30 字符原样
    存回，无 CHECK 约束）—— 列宽不构成防线，写入侧截断是唯一防线。
    """
    if not node.branch_label:
        node.branch_label = await unique_branch_label(
            db,
            root_id=node.root_id or node.id,
            base=UPSTREAM_BRANCH_LABEL[:BRANCH_LABEL_MAX],
        )
    if not node.title:
        node.title = (ins.title or "")[:LINEAGE_TITLE_MAX]


async def _converge_upstream_insights(
    db: AsyncSession,
    project: Project,
    *,
    actor: str = UPSTREAM_INSIGHT_WRITER,
    via: str = "job:upstream_check",
) -> list[str]:
    """**收敛路径**：我们把已知版本追平上游之后，自动关掉该项目的活卡。

    人工基线追平上游后，旧提醒需要显式收敛；本函数不会替人修改人工基线。

    触发条件（**人工基线追平**，不是自动改基线）：
      `upstream_known_version` 有值 **且** == 本次抓到的 `upstream_latest_version`。
      —— 语义就是 `upstream_known_version` 的既有定义："我们决定站在哪一版"。
      **本函数不写 known**（那是人的决定，自动化不该替人做判断，与 `_compare_baseline` 同口径）。

    实现只关闭 new，保留 snoozed 的稍后决定与 adopted/dismissed 的终态历史；
    关闭理由明确记录自动收敛及版本依据。

    返回被关闭的卡 id 列表（供 job result 与日志）。
    """
    known = (project.upstream_known_version or "").strip()
    latest = (project.upstream_latest_version or "").strip()
    if not known or not latest or known != latest:
        return []

    rows = (await db.scalars(
        select(Insight).where(
            Insight.target_project_id == project.id,
            Insight.kind == UPSTREAM_INSIGHT_KIND,
        )
    )).all()
    closed: list[str] = []
    for ins in rows:
        # 只关闭 new；snoozed 表示人类暂缓，自动关闭后不能对等恢复该决定。
        if ins.state != "new":
            continue
        # 复用唯一关闭实现，统一保留人工决策快照与谱系理由。
        ok = await close_superseded_insight(
            db,
            ins,
            old_version=latest,
            keep_version=known,
            new_insight_id=None,
            actor=actor,
            via=via,
            reason_override="converged",
        )
        if ok:
            closed.append(ins.id)
    return closed


async def _refresh_upstream_insight_evidence(
    db: AsyncSession,
    project: Project,
    ins: Insight,
    *,
    actor: str = UPSTREAM_INSIGHT_WRITER,
    via: str = "job:upstream_check",
) -> bool:
    """刷新**既有上游卡**里那些「世界现在的样子」的字段。

    Rechecking the same upstream version must still refresh current local evidence;
    deduplication must not freeze the card at its creation-time snapshot.

    刷新范围（**只增不改语义**）：
      · `local_version` / `local_version_source` / `local_tag` —— 本机现在装的是哪版；
      · `checked_at` —— 本轮检查时刻；
      · `detail`（compare 链接等）—— 它随基线走，基线没变时值也不变。
    绝不动的：`known_version`（人的决定）、`state` / `decision_note` / `decided_by` /
    `decided_at`（人的处置痕迹）、`revision`（乐观锁）、`title`（判据是 version）。

    留痕：只有**值真的变了**才写 activity（`upstream_evidence_refreshed`）+ 记旧新值，
    避免每 6 小时刷一条无意义记录（本仓反对"看起来在工作"的噪音）。
    返回是否发生了实际变化（测试据此断言；幂等调用第二次应返回 False）。
    """
    ev = ins.evidence if isinstance(ins.evidence, list) else []
    node = None
    for item in ev:
        if isinstance(item, dict) and item.get("type") == "upstream":
            node = item
            break
    if node is None:
        # 非上游形态的证据（理论上不该走到这里）：不猜、不改，直接返回。
        return False

    checked_at = project.upstream_checked_at or utcnow()
    local_version, local_source = _read_local_version(project.repo_path)
    local_tag = _local_tag(project.repo_path)
    baseline, baseline_must_match_tag = _compare_baseline(project, local_version, local_source)
    detail = _latest_detail(
        project.upstream_url, baseline, baseline_must_match_tag=baseline_must_match_tag
    )

    before = {
        "local_version": node.get("local_version"),
        "local_version_source": node.get("local_version_source"),
        "local_tag": node.get("local_tag"),
    }
    node["local_version"] = local_version
    node["local_version_source"] = local_source
    node["local_tag"] = local_tag
    node["checked_at"] = checked_at.isoformat()
    # `detail` 的键（compare_html_url / latest_published_at / latest_body 等）随基线走：
    # 逐键覆盖，**不删**旧键（上游这次没给的字段保留上次的值 —— 删掉等于信息倒退）。
    for k, v in (detail or {}).items():
        if v is not None:
            node[k] = v

    # evidence 包含就地修改的嵌套 dict；仅复制外层列表不足以通知 ORM。显式标脏。
    ins.evidence = list(ev)
    flag_modified(ins, "evidence")

    after = {
        "local_version": node.get("local_version"),
        "local_version_source": node.get("local_version_source"),
        "local_tag": node.get("local_tag"),
    }
    changed = before != after
    if changed:
        await record_activity(
            db,
            actor=actor,
            action=REFRESH_ACTION,
            note=(f"本机版本证据已刷新：{before.get('local_version')} → {after.get('local_version')}"),
            detail={
                "insight_id": ins.id,
                "project_id": project.id,
                "before": before,
                "after": after,
                "via": via,
            },
        )
    return changed

def _upstream_card_title(project: Project, version: str) -> str:
    """上游建议卡的标题。

    ## 为什么要分档

    修前标题恒为「「X」上游有新版本 <ver>（升级需老板授权）」—— **即便 `known_version` 为空**。
    而 `known_version` 为空时，"有新版本"这句话**没有可操作信息**：
    读者不知道"新"是相对**什么**而言的（没有基线可比）。

    ⇒ 与既有四态精神一致（`baselineVerdict()` 的 `no-local-tag` 用**中性文案**而非告警）：
      · **有基线** ⇒ 「上游有新版本 X」（可操作：与基线比确实新）；
      · **无基线** ⇒ 「上游有版本 X（**基线未知，需人工确认**）」——
        把「判不了」与「有新版本」分开，**不冒充**一个我们并不知道的判断。

    ⚠️ **不写成"有新版本"再附注**：那仍会让读者先读到"新"这个结论。
    """
    known = (project.upstream_known_version or "").strip()
    if known:
        return f"「{project.name}」上游有新版本 {version}（升级需老板授权）"
    return f"「{project.name}」上游有版本 {version}（基线未知，需人工确认；升级需老板授权）"

async def _ensure_update_insight(db: AsyncSession, project: Project, version: str) -> str | None:
    """为「上游有新版本」落一张建议卡；同项目同版本只落一次，并回收旧版未处置卡。

    去重口径：
    - 命中判据 = 该项目的既有建议卡里，任一 evidence 项
      `{"type": "upstream", "latest_version": <version>}` 相同 → 已提醒过，直接返回 None。
    - 包括 dismissed：已忽略的同版本不自动复活，只有不同版本才产生新提醒。

    落新卡时顺带按方案 A 忽略旧版未处置卡（`_supersede_stale_upstream_insights`）。

    返回新卡 id；无需落卡时返回 None（调用方只把它写进 job result，不据此改判定）。
    """
    existing = (await db.scalars(
        select(Insight).where(Insight.target_project_id == project.id)
    )).all()
    for ins in existing:
        if _upstream_version(ins) == version:
            # 同版本已有卡时仍刷新可变证据，避免本机版本停留在最初落卡的快照。
            # 例如合成项目 demo-app 的本机版本更新后，现有卡应展示新采集的版本与时间。
            #
            # 边界（勿放宽）：**只刷新"世界现在的样子"，绝不碰人的决定与处置痕迹**。
            #   可刷新：local_version / local_version_source / local_tag / checked_at /
            #           latest_version 之外的 detail（compare 链接等随基线走）
            #   不得动：known_version（人的决定）、state / decision_note / decided_*（人的处置）、
            #           revision（乐观锁）、title（判据是 version，version 没变标题就不会变）
            await _refresh_upstream_insight_evidence(db, project, ins)
            return None

    checked_at = project.upstream_checked_at or utcnow()
    # E10：本机版本（只读探测）+ 上游更新详情（来自同一次抓取）+ 约束结构化标记。
    local_version, local_source = _read_local_version(project.repo_path)
    # 本机**最近 tag**（只读 git；取不到 = None，绝不用 local_version 冒充）。
    # 它与人记录的人工基线是**同一把尺子**（都是 tag 名），前端"tag 对 tag"才判得出真不一致。
    local_tag = _local_tag(project.repo_path)
    # compare 基线取值（E10-补4 裁定 A+B，判据集中在 `_compare_baseline()`）：
    #   A 人工基线 `upstream_known_version` 优先且默认只认它（人的决定，不过 tags 校验）；
    #   B 退回本机版本时**必须**在本次抓到的 tags 里精确命中同名才拼；
    #   C 前缀推断不做。
    baseline, baseline_must_match_tag = _compare_baseline(project, local_version, local_source)
    detail = _latest_detail(project.upstream_url, baseline,
                            baseline_must_match_tag=baseline_must_match_tag)
    evidence = [
        {
            "type": "upstream",
            "source": "github_releases_api",
            "url": project.upstream_url,
            "latest_version": version,
            "known_version": project.upstream_known_version,
            "checked_at": checked_at.isoformat(),
            "project_id": project.id,
            "project_slug": project.slug,
            # ── E10 新增 7 键（既有键一个不动）──
            "local_version": local_version,
            "local_version_source": local_source,
            # ── 本机最近 tag（tag 对 tag 才判得出"真不一致"）──
            "local_tag": local_tag,
            **detail,
        },
        # 约束文案的**结构化标记**：`rationale` 里那段
        # `UPSTREAM_AUTH_NOTE` **逐字保留**（agent 读正文必须仍看得到，原设计意图），
        # 这里额外给一条机读元素，让前端**按精确文本匹配**从正文尾部剥除 ——
        # 免得前后端各写一份"魔法前缀"（两处口径必然会漂移）。
        {
            "type": "constraint",
            "key": "upstream_auth_note",
            "text": UPSTREAM_AUTH_NOTE,
        },
        # 只读信号使用同样的结构化 marker；正文与页面说明条按全文精确匹配。
        {
            "type": "constraint",
            "key": "upstream_readonly_signal",
            "text": UPSTREAM_READONLY_SIGNAL,
        },
    ]
    # rationale 保留稳定判断及通知文案；版本、链接和检查时间只由可刷新的 evidence 承载。
    # 不复制动态快照，避免同一事实在多个位置独立过期。
    rationale = "\n".join([
        # 同一常量同时供 API 正文、结构化 marker 和页面级精确匹配使用。
        UPSTREAM_READONLY_SIGNAL,
        "",
        UPSTREAM_AUTH_NOTE,
    ])
    insight = Insight(
        kind=UPSTREAM_INSIGHT_KIND,
        target_project_id=project.id,
        title=_upstream_card_title(project, version),
        rationale=rationale,
        evidence=evidence,
        risk="升级动作可能改变运行时行为；未查清上游变更前动手有回归风险。",
        risk_level="medium",
        effort="未知（取决于上游变更规模）",
        state=INSIGHT_STATE_DEFAULT,
        writer=UPSTREAM_INSIGHT_WRITER,
        model=UPSTREAM_INSIGHT_MODEL,
        confidence=UPSTREAM_INSIGHT_CONFIDENCE,
    )
    db.add(insight)
    await db.flush()
    superseded = await _supersede_stale_upstream_insights(db, list(existing), version, insight.id)
    if superseded:
        logger.info(
            "上游卡回收：项目 %s 的 %s 张旧版未处置卡被 %s 取代 → dismissed（%s）",
            project.slug, len(superseded), version, superseded,
        )
    return insight.id


def register_upstream_job_handlers() -> None:
    register_job_handler("upstream_check", handle_upstream_check)
