"""Backfill upstream evidence contract keys and the constraint element. Select --dry-run or --apply explicitly; the generic maintenance actor can be overridden with --by agent:demo-maintainer. Preserve all fields outside the declared writable keys, do not overwrite existing data with missing evidence, and report per-card failures/deferred requests. Dry-run verifies its write domain is unchanged; repeated apply is idempotent. Collection reuses upstream_jobs helpers and deduplicates remote URLs. Respect rate limits; a deferred lookup is not evidence that upstream data is absent."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

# 支持两种跑法：`python -m scripts.backfill_upstream_evidence`（容器内）与
# `python scripts/backfill_upstream_evidence.py`（直跑，必要时用 backend/ 补 sys.path）。
if __package__ in (None, ""):  # pragma: no cover - 直跑引导
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from app.database import DB_PATH, get_async_session  # noqa: E402
from app.models.insight import Insight  # noqa: E402
from app.models.project import Project  # noqa: E402
from app.schemas.insight import is_valid_actor  # noqa: E402
from app.services import upstream_jobs as upstream  # noqa: E402
from app.services.activity import record_activity  # noqa: E402

# 留在 activity_log 里的动作名（机读；`/api/activity?action=` 可精确过滤）
ACTION = "backfill_upstream_evidence"
UPSTREAM_ELEMENT_TYPE = "upstream"
CONSTRAINT_ELEMENT = {
    "type": "constraint",
    "key": "upstream_auth_note",
    "text": upstream.UPSTREAM_AUTH_NOTE,
}
# 只增/更新的契约键 —— **顺序即写入顺序**（changed_keys 的可读顺序，勿随意调整）
# `local_tag` 是 E25/task-47 新增的第 8 键（本机最近 tag，**本地可采、不需网络**）：
# 人记录的基线是 tag 形态、`local_version` 是版本串形态，前端只有拿到它才能"tag 对 tag"判
# 真不一致（否则同一件事被当成不一致 —— 3 张有基线的卡永远亮告警）。
NEW_KEYS = (
    "local_version",
    "local_version_source",
    "local_tag",
    "latest_published_at",
    "latest_body",
    "latest_body_truncated",
    "latest_html_url",
    "latest_compare_url",
)
# 远端（网络）那 5 键：限流时**一个都不写**（写了就等于把"取不到"说成"没有"）
REMOTE_KEYS = (
    "latest_published_at",
    "latest_body",
    "latest_body_truncated",
    "latest_html_url",
    "latest_compare_url",
)
# 「详情缺失」判据用的 4 键：**不含** `latest_body_truncated` —— 它是 bool，
# `False` 正是"无 body"的缺省值，拿它当"取到过"的标记会把限流卡误判成已齐备。
DETAIL_CONTENT_KEYS = (
    "latest_published_at",
    "latest_body",
    "latest_html_url",
    "latest_compare_url",
)
# ---------------------------------------------------------------------------
# **既有键里允许被刷新的白名单** —— 当前**只有这一个**，加进来之前先想清楚（E24-补 / task-44）
# ---------------------------------------------------------------------------
# 回填的契约是「只增键 + **既有键逐键深等**」；E16 的独立复核正是拿后半句证明"回填不越界"
# （非 evidence 列逐列全等 + 既有键逐键深等，逐卡断言 9/9）。放任何一个既有键进这个集合，
# 就等于给那条复核判据开一个口子，所以：
#   ① **集中定义在这里**（`merge_upstream_element()` 是唯一读取方，测试也直接引用本常量）；
#   ② 集合**之外**的既有键仍然逐键深等（`_assert_add_only_contract()` 的断言不变）；
#   ③ 往集合里加键 = 改契约 ⇒ 必须走独立复核，并同步更新那条测试的例外声明。
#
# 为什么 `known_version` 必须进来（2026-09-23 生产实测，不是推测）：
#   它和 `latest_compare_url` **同源** —— 两者都取自 `projects.upstream_known_version`
#   （`_compare_baseline()` 用它拼 compare 链接，元素里的 `known_version` 是卡面
#   "我们当前在 X → 上游 Y"里的 X）。E24 写入 3 条人工基线后实测：compare 链接出来了
#   （0 → 3 张卡），而同一份证据里的 `known_version` 仍是 `null`（37 张卡非空 = 0）
#   ⇒ **链接用了基线、卡面却读不到基线**。根因就是本白名单缺席：它是**既有的 null 键**，
#   被"既有键逐键深等"挡住；而 `latest_compare_url` 在 `NEW_KEYS` 里所以能刷新。
REFRESHABLE_KEYS = (
    "known_version",
)
# 远端取不到时的占位（只在**确实没有远端可取**时用：无 upstream_url）
EMPTY_DETAIL = {key: None for key in REMOTE_KEYS}
EMPTY_DETAIL["latest_body_truncated"] = False

GITHUB_RATE_LIMIT_URL = "https://api.github.com/rate_limit"  # 该端点**不计入配额**

# 采集结论（三态，勿合并：deferred 是"没取到"、failed 是"出错了"，语义不同）
OUTCOME_OK = "ok"
OUTCOME_DEFERRED = "deferred"
OUTCOME_FAILED = "failed"

EXIT_OK = 0
EXIT_FAILED_CARDS = 1
EXIT_USAGE = 2
EXIT_DEFERRED = 3


# ---------------------------------------------------------------------------
# 纯函数：定位元素 / 合并键 / 规划本次改动（可单测，无 IO）
# ---------------------------------------------------------------------------

def find_upstream_index(evidence: object) -> int | None:
    """第一个 `{"type": "upstream"}` 元素的下标；没有 → None。"""
    if not isinstance(evidence, list):
        return None
    for i, item in enumerate(evidence):
        if isinstance(item, dict) and item.get("type") == UPSTREAM_ELEMENT_TYPE:
            return i
    return None


def has_constraint_element(evidence: object) -> tuple[bool, bool]:
    """→ `(是否存在 upstream_auth_note 约束元素, 文本是否与常量逐字相等)`。"""
    if not isinstance(evidence, list):
        return False, False
    for item in evidence:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "constraint" and item.get("key") == CONSTRAINT_ELEMENT["key"]:
            return True, item.get("text") == CONSTRAINT_ELEMENT["text"]
    return False, False


def is_detail_missing(element: dict) -> bool:
    """「远端详情从未取到」判据：4 个内容键**全部**为 None/缺失（`--refetch-missing` 的选择器）。

    为什么需要这个模式：普通幂等按「值有没有变化」判跳过，而"限流导致的 None"在值上与
    "上游本来没写说明"长得一模一样 —— 一旦落了 None，普通 `--apply` 就再也不会去补。
    代价：tag-only 仓库（本来就没有 release 说明）会被反复选中 ⇒ 所以这个模式**显式开关**，
    且可配 `--only-id` 做外科手术式重跑。
    """
    return all(element.get(key) is None for key in DETAIL_CONTENT_KEYS)


def merge_upstream_element(element: dict, collected: dict) -> tuple[dict, list[str]]:
    """把采集结果合并进 upstream 元素 → `(新元素, 真正改动的键)`。**纯函数**。

    规则（每条都有对应单测）：
    - 既有键先整份浅拷贝再动 → 未列进 `NEW_KEYS` / `REFRESHABLE_KEYS` 的键**一个字不改**（含顺序）；
    - 键**缺失**（老卡）→ 补键，值可以是 `None`/`False` —— 键齐备 UI 才渲染得出
      「未采集（原因）」，缺键才会显示不出原因；
    - 键**已存在** → 只有「新值非空 且 与旧值不同」才更新：**绝不拿空值覆盖既有值**
      （采集失败/无网络时宁可留旧值，也不把已经采到的信息抹掉）；
    - `latest_body_truncated` 与 `latest_body` **同源耦合**：body 没被写就不许改它
      （否则会出现 body 还在、截断标记从 True 掉回 False 的假降级）；
    - **既有键的唯一例外**：`REFRESHABLE_KEYS`（白名单，当前仅 `known_version`）**允许被刷新** ——
      规则与 `NEW_KEYS` 一致（空值不覆盖、同值不写、缺键补齐），但它是**既有键**，所以
      必须在白名单里显式列名；集合外的既有键仍然逐键深等（E16 复核判据）。
    """
    merged = dict(element)
    changed: list[str] = []
    body_written = False
    # 既有键白名单**先跑**：`changed_keys` 的第一项就是"刷新的既有关键" —— 报告里
    # 「将新增/更新的键」列是定长截断的，把它排在后面会被 `…` 吃掉（老板要看的就是这一项）。
    for key in REFRESHABLE_KEYS:
        if key not in collected:
            continue  # 没给这个键 ⇒ 一个字不改（含"这次没解析到项目"的情形）
        new = collected[key]
        if new is None or (isinstance(new, str) and not new.strip()):
            continue  # **空值绝不覆盖既有值**：项目基线被清空时，卡面不该被抹成 null
        if key in merged and merged[key] == new:
            continue  # 同值不写（幂等：第二次跑 changed_keys 为空）
        merged[key] = new
        changed.append(key)
    for key in NEW_KEYS:
        if key not in collected:
            continue  # 采集函数没给这个键（契约外的情况，不猜）
        new = collected[key]
        if key not in merged:
            merged[key] = new
            changed.append(key)
            if key == "latest_body":
                body_written = new is not None
            continue
        if key == "latest_body_truncated":
            if body_written and merged[key] != new:
                merged[key] = new
                changed.append(key)
            continue
        if new is None:
            continue  # 空值不覆盖既有值
        if merged[key] != new:
            merged[key] = new
            changed.append(key)
            if key == "latest_body":
                body_written = True
    return merged, changed


def plan_backfill(evidence: object, collected: dict) -> dict:
    """算出这张卡要写什么（**不改任何东西**）→ plan dict。

    字段：`index`（upstream 元素下标，None = 不是目标卡）、`evidence`（新列表，没变化时
    与入参**内容相同**）、`changed_keys`、`add_constraint`、`warnings`。
    """
    idx = find_upstream_index(evidence)
    if idx is None:
        return {"index": None, "evidence": None, "changed_keys": [], "add_constraint": False,
                "warnings": []}
    items = list(evidence)  # 不动入参
    merged, changed = merge_upstream_element(items[idx], collected)
    items[idx] = merged

    warnings: list[str] = []
    n_upstream = sum(
        1 for item in evidence
        if isinstance(item, dict) and item.get("type") == UPSTREAM_ELEMENT_TYPE
    )
    if n_upstream > 1:
        warnings.append(f"该卡有 {n_upstream} 个 upstream 元素，只处理第一个（其余未动）")
    existed, text_ok = has_constraint_element(evidence)
    add_constraint = not existed
    if add_constraint:
        items.append(dict(CONSTRAINT_ELEMENT))
    elif not text_ok:
        # 已存在但文本漂移：**不改**（本卡的写域只增元素，不改既有内容），但要让人看见
        warnings.append("constraint 元素已存在但文本与 UPSTREAM_AUTH_NOTE 不一致（未改动）")

    return {"index": idx, "evidence": items, "changed_keys": changed,
            "add_constraint": add_constraint, "warnings": warnings}


def remote_url(project: Project | None, element: dict) -> str:
    """这张卡要抓哪个 URL：项目档案优先，回退元素里记的 `url`。"""
    if project is None:
        return ""
    return (project.upstream_url or element.get("url") or "").strip()


def fmt_reset(quota: dict | None) -> str:
    """把配额重置时间（epoch 秒）打成**本地时间**人话；未知 → 「未知」。"""
    epoch = (quota or {}).get("reset_epoch")
    if not isinstance(epoch, int):
        return "未知"
    try:
        return f"{datetime.fromtimestamp(epoch).astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}（epoch {epoch}）"
    except Exception:  # noqa: BLE001
        return f"epoch {epoch}"


# ---------------------------------------------------------------------------
# 配额探针（唯一"额外"的网络动作；`/rate_limit` 不计入配额，fail-soft）
# ---------------------------------------------------------------------------

def probe_headers() -> dict[str, str]:
    """探针要带的 headers —— **必须与抓取同一套**（`upstream._github_headers()`）。

    **为什么必须同源（E17-补，task-34）**：GitHub 的额度是**按凭据分桶**的 ——
    匿名桶 60/h（**同一出口 IP 的所有工具共用**），带 token 桶 5000/h。抓取走
    `upstream._resolve_latest_version()`，它带 `_github_headers()`；探针若读匿名桶，
    就会出现两种错：① 别的工具把匿名桶耗光时，前置闸判"没额度"⇒**整批 deferred、一条都不写库**，
    而 token 桶其实还有几千（表现为"明明有额度却啥也没干"）；② 报告里的 remaining 与实际
    可用额度无关。所以这里把"探针用哪套 headers"单独成函数，语义只有一条：**跟抓取一样**。
    """
    return upstream._github_headers()


def _probe_request_kwargs(timeout: int = 10) -> dict:
    """探针的请求参数：**有 token 才传 `headers` 关键字**，没有就完全不传。

    与 `upstream._resolve_latest_version()._get()` 的写法逐字一致：无 token 时连
    `headers=None` 都不传 —— 一是保持匿名路径与改动前**逐字相同**，二是不给任何
    "只实现了 `(url, timeout)`"的桩客户端多塞一个 kwarg（E17 实测：多传的参数会被
    静默 `except` 吞掉，症状是"取值全 None"的假红）。
    """
    kwargs: dict = {"timeout": timeout}
    headers = probe_headers()
    if headers:
        kwargs["headers"] = headers
    return kwargs


def probe_bucket_label() -> str:
    """本次探针读的是哪个桶（报告里必须注明来源，别让人误以为那是匿名额度）。"""
    return "token 桶" if probe_headers() else "匿名桶"


def bucket_advisory() -> str:
    """无 token 时给**预算行**补一句"你现在走匿名桶、建议配 token"（E19）。

    为什么单独提示：`compose.yml` 的 `"GITHUB_TOKEN=${GITHUB_TOKEN:-}"` 是 `:-` 兜底，而 `.env`
    被 `.gitignore` 忽略、`.env.example` 里也没有这一项 ⇒ 换机/重建/清工作区都会**静默**退回
    `60/h`，报告里只看到"匿名桶"三个字，不一定会联想到"我本该有 token"。
    **有 token 时返回空串** —— 保持 E17-补 的 token 桶文案一字不动。
    """
    if probe_headers():
        return ""
    return ("｜⚠️ 未配置 GITHUB_TOKEN：本次按**匿名桶 60/h**运行（同一出口 IP 的其他工具共用），"
            "多项目时可能被判限流而整批 deferred；建议在 `X:\\Workspace\\tridea\\.env` 配 "
            "`GITHUB_TOKEN=<fine-grained PAT>`（见 `X:\\Workspace\\CREDENTIALS.md`「GitHub API Token」段）")


async def probe_github_quota() -> dict:
    """探测**抓取将要使用的那个桶**的 GitHub 额度。

    → `{"remaining": int|None, "reset_epoch": int|None, "note": str, "bucket": str}`。

    - **桶**：带 `GITHUB_TOKEN` ⇒ token 桶（5000/h）；否则匿名桶（60/h）—— 与抓取同源，
      见 `probe_headers()` 的说明；
    - 优先读 JSON 的 `resources.core`，回退读响应头 `x-ratelimit-remaining` /
      `x-ratelimit-reset`（task-31 要求读头）；
    - 任何异常一律 fail-soft 成 `remaining=None`（**且 `bucket="未知"`**）：探针成败不该让
      整批回填崩掉，也不该被当成"没额度" —— `None` 的含义是「配额不可知」，此时**照常尝试抓取**，
      靠 403 兜底（与 `Collector._judge_empty_raw()` 的既有语义一致）。
    """
    try:
        from app.ai.llm import get_shared_http_client
        client = get_shared_http_client()
    except Exception:  # noqa: BLE001
        client = None
    kwargs = _probe_request_kwargs()
    bucket = probe_bucket_label()
    try:
        if client is not None:
            resp = await client.get(GITHUB_RATE_LIMIT_URL, **kwargs)
        else:
            import httpx
            async with httpx.AsyncClient() as c:
                resp = await c.get(GITHUB_RATE_LIMIT_URL, **kwargs)
    except Exception as exc:  # noqa: BLE001
        return {"remaining": None, "reset_epoch": None, "note": f"探针失败：{exc}", "bucket": "未知"}

    remaining: int | None = None
    reset: int | None = None
    try:
        body = resp.json()
        core = body.get("resources", {}).get("core", {}) if isinstance(body, dict) else {}
        if isinstance(core, dict):
            if isinstance(core.get("remaining"), int):
                remaining = core["remaining"]
            if isinstance(core.get("reset"), int):
                reset = core["reset"]
    except Exception:  # noqa: BLE001
        pass
    header = str(resp.headers.get("x-ratelimit-remaining") or "").strip()
    if remaining is None and header.lstrip("-").isdigit():
        remaining = int(header)
    hreset = str(resp.headers.get("x-ratelimit-reset") or "").strip()
    if reset is None and hreset.isdigit():
        reset = int(hreset)
    return {"remaining": remaining, "reset_epoch": reset,
            "note": f"HTTP {resp.status_code}", "bucket": bucket}


# ---------------------------------------------------------------------------
# 采集器：按 upstream_url 去重 + 配额感知（E15-补 ①②）
# ---------------------------------------------------------------------------

class Collector:
    """去重采集器。**缓存的是"算好的结果"，不是让 `_latest_detail` 反复读缓存**。

    - `local_cache`：`repo_path -> (version, source)` —— 磁盘探测，无网络，同项目多卡复用；
    - `fetch_cache`：`url -> {"raw":…, "picked":…}` —— **每个 URL 只抓一次**（唯一网络面）；
    - `detail_cache`：`(url, baseline, must_match) -> 5 键结果` —— 已算好的结果直接复用；
      键里带 baseline 是因为 `latest_compare_url` 依赖基线，不同项目共用同一 URL 时各自算。

    实测背景：25 张卡只对应 10 个项目，按 URL 去重把请求从每卡 2~3 次降到每 URL 2~3 次
    （≈50~75 → ≈20~30），匿名 60/h 才装得下。
    """

    def __init__(self) -> None:
        self.local_cache: dict[object, tuple[str | None, str | None]] = {}
        self.local_tag_cache: dict[object, str | None] = {}
        self.fetch_cache: dict[str, dict] = {}
        self.detail_cache: dict[tuple, dict] = {}
        self.fetches = 0          # 真实远端抓取次数（去重后）
        self.reuses = 0           # 因去重而省掉的采集次数
        self.quota_probes = 0     # 配额探针次数
        self.quota: dict | None = None

    # ── 配额 ────────────────────────────────────────────────────────────
    async def quota_now(self, *, refresh: bool = False) -> dict:
        """取配额；`refresh=True` 强制重新探测（每次抓取后刷一次，保证前置判断新鲜）。"""
        if refresh or self.quota is None:
            self.quota = await probe_github_quota()
            self.quota_probes += 1
        return self.quota

    # ── 本机版本（磁盘） ────────────────────────────────────────────────
    def local_version(self, repo_path: str | None) -> tuple[str | None, str | None]:
        if repo_path not in self.local_cache:
            self.local_cache[repo_path] = upstream._read_local_version(repo_path)
        return self.local_cache[repo_path]

    def local_tag(self, repo_path: str | None) -> str | None:
        """本机最近 tag（E25/task-47）：**本地可采、不碰网络**，同样按 repo_path 缓存。

        与 `local_version()` 同源同风格；取不到就是 `None`（**绝不用版本串冒充**）。
        """
        if repo_path not in self.local_tag_cache:
            self.local_tag_cache[repo_path] = upstream._local_tag(repo_path)
        return self.local_tag_cache[repo_path]

    # ── 远端（网络） ────────────────────────────────────────────────────
    async def fetch_once(self, url: str) -> dict:
        """抓一次并**快照**原始响应（`_LAST_FETCH_RAW` 是一次性消费的，缓存必须留底）。"""
        if url not in self.fetch_cache:
            self.fetches += 1
            # 返回值故意丢弃：卡上既有的 `latest_version` 是落卡那一刻的事实，一个字不许改
            picked = await upstream._resolve_latest_version(url)
            self.fetch_cache[url] = {"raw": dict(upstream._LAST_FETCH_RAW), "picked": picked}
        return self.fetch_cache[url]

    def detail_from(self, raw: dict, url: str, baseline: str | None, must_match: bool) -> dict:
        """用留底的原始响应算出 5 键详情（**复用 app 自己的提取逻辑**：截断/pre-release/compare）。"""
        upstream._remember_fetch_raw(url, raw.get("release"), raw.get("tags"), raw.get("commits"))
        return upstream._latest_detail(url, baseline, baseline_must_match_tag=must_match)

    def _judge_empty_raw(self, quota: dict) -> tuple[str, str]:
        """远端**什么都没有**时的判据 → `(outcome, note)`。

        返回 `OUTCOME_OK` 表示"按普通路径继续算详情"（**生产判据永不返回 OK**：空响应只有
        两种解释——限流（可重跑）或真出错）。留这个出口有两个用处：① 全函数好推理，
        不会出现"OK 但 collected 为 None"这种自相矛盾的返回；② 让"去掉限流保护"这个
        坏实现可以被单测独立注入证伪（见 `test_falsifiability_without_throttle_guard_writes_none_detail`）。
        """
        if quota.get("remaining") == 0:
            return OUTCOME_DEFERRED, f"被限流（HTTP 403 / remaining=0，重置于 {fmt_reset(quota)}）"
        return OUTCOME_FAILED, "远端无任何响应（非限流：404 / 网络异常 / 非 GitHub 仓库）"

    async def collect(
        self, element: dict, project: Project, *, allow_network: bool = True
    ) -> tuple[dict | None, str, str]:
        """→ `(collected, outcome, note)`；`deferred`/`failed` 时 `collected is None`。

        `collected` 缺席就是"限流时零写入"的实现方式：调用方拿不到值，自然写不出 None。
        """
        local_version, local_source = self.local_version(project.repo_path)
        # `known_version` = 项目的人工基线，**与 `latest_compare_url` 同源**（同一句
        # `projects.upstream_known_version`，strip 方式也照抄 `_compare_baseline()`）——
        # 见 `REFRESHABLE_KEYS` 的说明：两条必须一起动，否则"链接用了基线、卡面读不到"。
        # 刻意**不用** `_compare_baseline()` 的返回值：那会在没有人工基线时回退成机器基线，
        # 那条不是 `projects.upstream_known_version`，写进卡面就等于把"机器猜的"说成"我们定的"。
        known = (project.upstream_known_version or "").strip() or None
        base = {"local_version": local_version, "local_version_source": local_source,
                # E25/task-47：本机**最近 tag**（本地只读 git，与 known_version 是同一把尺子）
                "local_tag": self.local_tag(project.repo_path),
                "known_version": known}
        url = remote_url(project, element)
        if not url:
            # 结构上就没有远端可取（不是抓取失败）→ 远端键按"不适用"落 None，键仍补齐
            return {**base, **EMPTY_DETAIL}, OUTCOME_OK, "无 upstream_url（远端详情不适用）"

        baseline, must_match = upstream._compare_baseline(project, local_version, local_source)
        cache_key = (url, baseline, must_match)
        if cache_key in self.detail_cache:
            self.reuses += 1
            return {**base, **self.detail_cache[cache_key]}, OUTCOME_OK, f"复用同 URL 采集结果（{url}）"
        if not allow_network:
            return None, OUTCOME_DEFERRED, "`--no-network`：本次不发起远端请求"

        # 前置闸（E17-补）：`quota` 是**抓取将使用的那个桶**（`probe_headers()` 与
        # `upstream._github_headers()` 同源 ⇒ 有 token 就是 token 桶）。`remaining is None`
        # （探针失败）**不判 deferred** —— 那只是"不可知"，照常抓、靠 403 与
        # `_judge_empty_raw()` 兜底，否则探针一抖就整批不干活。
        quota = await self.quota_now()
        if quota.get("remaining") == 0:
            return None, OUTCOME_DEFERRED, (
                f"配额耗尽（{quota.get('bucket') or probe_bucket_label()} remaining=0，"
                f"重置于 {fmt_reset(quota)}）"
            )

        fetched = await self.fetch_once(url)
        raw = fetched["raw"]
        quota = await self.quota_now(refresh=True)  # 抓完刷新：给下一张卡的前置判断 + 末尾报告用
        if not (raw.get("release") or raw.get("tags") or raw.get("commits")):
            outcome, note = self._judge_empty_raw(quota)
            if outcome != OUTCOME_OK:
                return None, outcome, note
            # 判据说"照写" → 落回普通路径：空的原始响应算出来就是全 None（这就是旧行为）

        detail = self.detail_from(raw, url, baseline, must_match)
        self.detail_cache[cache_key] = detail
        return {**base, **detail}, OUTCOME_OK, f"远端抓取（{url}）"


# ---------------------------------------------------------------------------
# 项目解析（读侧）/ 零写入复核 / schema 闸
# ---------------------------------------------------------------------------

async def _fresh_project(db: AsyncSession, project_id: str) -> Project | None:
    """取一个**未过期**的项目对象。

    为什么要 refresh：失败路径会 `db.rollback()`，而 rollback 把本 session 里**所有** ORM
    实例 expire —— 之后再读它们的属性会触发隐式懒加载，在 async SQLAlchemy 里直接炸
    `MissingGreenlet`（第一版踩过一次，循环里持有 Project 又踩了第二次）。取用前显式
    刷一次，代价是一条 SELECT，换来"任何 rollback 之后都还能继续"。
    """
    project = await db.get(Project, project_id)
    if project is not None:
        await db.refresh(project)
    return project


async def resolve_project(
    db: AsyncSession, target_project_id: str | None, element: dict
) -> tuple[Project | None, str]:
    """解析卡关联的项目 → `(project, 命中方式)`；找不到 → `(None, "")`。

    三条路按可信度排序：卡上的 `target_project_id` → 元素里的 `project_id` → 元素里的
    `project_slug` 查 slug（存量卡里两条都出现过，slug 是最后兜底）。
    """
    seen: set[str] = set()
    for pid, how in ((target_project_id, "target_project_id"),
                     (element.get("project_id"), "evidence.project_id")):
        if not pid or pid in seen:
            continue
        seen.add(pid)
        project = await db.get(Project, pid)
        if project is not None:
            return project, how
    slug = (element.get("project_slug") or "").strip()
    if slug:
        project = await db.scalar(select(Project).where(Project.slug == slug))
        if project is not None:
            return project, "evidence.project_slug"
    return None, ""


async def fingerprint(db: AsyncSession) -> dict:
    """写域指纹（**只读**）：`{"crit": 判据, "info": 参考}`。

    判据（**只判本脚本有写权限的面**）：
    - `insights` 全表关键列内容哈希 + 行数（本脚本唯一的数据写目标）；
    - `insight_revisions` / `lineage_nodes` 行数（本脚本绝不写，放进来防误伤）；
    - `activity_log` 里 `action='backfill_upstream_evidence'` 的行数（本脚本的留痕面）。

    参考（**不参与判据**）：其它表的行数 —— 生产库上容器是活的，调度/UI 随时可能写别的
    activity；拿它当判据会把「别人写入」误判成「我写了库」。这里只把它们打印出来给人看。

    用内容指纹而不是 db 文件 sha256：SQLite 打开/journal 就可能动文件字节，
    那会把「没写数据」误报成「写了」。这里只认**行数 + 关键列内容**。
    """
    conn = await db.connection()
    rows = (
        await conn.execute(
            text(
                "SELECT id, evidence, state, decision_note, revision, title "
                "FROM insights ORDER BY id"
            )
        )
    ).fetchall()
    payload = json.dumps([list(r) for r in rows], ensure_ascii=False, sort_keys=True, default=str)
    crit = {
        "insights_rows": len(rows),
        "insights_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "insight_revisions_rows": await _count(db, "insight_revisions"),
        "lineage_nodes_rows": await _count(db, "lineage_nodes"),
        "script_activity_rows": (
            await conn.execute(
                text("SELECT COUNT(*) FROM activity_log WHERE action = :a"), {"a": ACTION}
            )
        ).scalar()
        or 0,
    }
    names = [
        row[0]
        for row in (
            await conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            )
        ).fetchall()
    ]
    info = {"all_table_counts": {n: await _count(db, n) for n in names}}
    return {"crit": crit, "info": info}


async def _count(db: AsyncSession, table: str) -> int:
    conn = await db.connection()
    try:
        return (await conn.execute(text(f'SELECT COUNT(*) FROM "{table}"'))).scalar() or 0
    except Exception:  # noqa: BLE001 —— 老库可能没有这张表，不是本脚本的判据失败
        return -1


async def _assert_schema(db: AsyncSession) -> None:
    """fail-closed：**不建表、不迁移**，只确认库已由应用初始化过。"""
    conn = await db.connection()
    rows = (
        await conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='insights'"))
    ).fetchall()
    if not rows:
        raise RuntimeError("库未初始化（缺 insights 表）—— 请先由应用启动完成 init_db，本脚本不建表")
    cols = {r[1] for r in (await conn.execute(text("PRAGMA table_info(insights)"))).fetchall()}
    missing = {"evidence", "state", "decision_note", "revision"} - cols
    if missing:
        raise RuntimeError(f"insights 表缺列 {sorted(missing)} —— 库版本过旧，请先由应用完成迁移")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _short(text_: str, limit: int = 28) -> str:
    text_ = (text_ or "").replace("\n", " ").strip()
    return text_ if len(text_) <= limit else text_[: limit - 1] + "…"


TABLE_HEADER = (
    f"{'卡 id':<9} {'动作':<9} {'state':<10} {'项目':<22} "
    f"{'将新增/更新的键':<32} {'body':>6}  {'constraint':<10} 备注"
)


def _table_row(ins_id: str, action: str, state: str, slug: str, keys: str,
               body: str, const: str, note: str = "") -> str:
    return (
        f"{ins_id[:8]:<9} {action:<9} {_short(state, 10):<10} {_short(slug, 22):<22} "
        f"{_short(keys, 32):<32} {body:>6}  {const:<10} {_short(note, 46)}"
    )


async def run(args: argparse.Namespace) -> int:
    """执行一轮（返回退出码，不 sys.exit —— 便于单测直调）。"""
    actor = (args.by or "").strip()
    if not is_valid_actor(actor):
        print(f"[E15] --by 非法（应为 human | agent:<name>）：{actor!r}", file=sys.stderr)
        return EXIT_USAGE
    if bool(args.dry_run) == bool(args.apply):
        print("[E15] 必须显式指定 --dry-run 或 --apply（二者其一）", file=sys.stderr)
        return EXIT_USAGE

    mode = "dry-run" if args.dry_run else "apply"
    extra = []
    if args.refetch_missing:
        extra.append("refetch-missing")
    if args.no_network:
        extra.append("no-network")
    print(f"== E15 上游卡 evidence 回填 · {mode}"
          f"{' · ' + '+'.join(extra) if extra else ''} · actor={actor} · db={DB_PATH} ==")

    session_factory = get_async_session()
    collector = Collector()
    applied = skipped = failed = deferred = not_selected = candidates = 0
    refreshed_cards = 0   # 本次刷新到白名单既有关键（known_version）的卡数
    problems: list[str] = []
    defer_reasons: list[str] = []

    async with session_factory() as db:
        try:
            await _assert_schema(db)
        except RuntimeError as exc:
            print(f"[E15] {exc}", file=sys.stderr)
            return EXIT_USAGE
        before = await fingerprint(db)

        query = select(Insight)
        if args.only_id:
            query = query.where(Insight.id == args.only_id)
        insights = (await db.scalars(query)).all()
        if args.only_id and not insights:
            print(f"[E15] --only-id 没匹配到任何建议卡：{args.only_id}", file=sys.stderr)
            return EXIT_USAGE
        # ⚠️ 先读成**纯数据快照**再逐卡处理：失败路径会 `db.rollback()`，而 rollback 会把
        # 本 session 里的 ORM 实例全部 expire —— 之后再访问它们的属性会触发隐式懒加载，
        # 在 async SQLAlchemy 里直接炸 `MissingGreenlet`（第一版就踩了这个）。
        # 快照与 ORM 解耦后，单卡失败不再污染后续卡片。
        snapshots = [
            {"id": r.id, "title": r.title, "evidence": r.evidence,
             "state": r.state, "target_project_id": r.target_project_id}
            for r in insights
        ]

        # ① 目标筛选 + 项目解析（**只读**），顺带算出"按 URL 去重后的抓取预算"
        selected: list[dict] = []
        for snap in snapshots:
            idx = find_upstream_index(snap["evidence"])
            if idx is None:
                continue  # 非 upstream 卡：零触碰（连采集都不进）
            candidates += 1
            element = snap["evidence"][idx]
            if args.refetch_missing and not is_detail_missing(element):
                not_selected += 1
                continue
            project, how = await resolve_project(db, snap["target_project_id"], element)
            selected.append({**snap, "idx": idx, "element": element,
                             # 只留**纯数据**（id/url），不留 ORM 对象 —— 见 _fresh_project 的注释
                             "project_id": project.id if project is not None else None,
                             "project_slug": project.slug if project is not None else "",
                             "project_match": how,
                             "url": remote_url(project, element)})

        url_list = sorted({s["url"] for s in selected if s["url"]})
        print(f"上游卡={candidates} 选中={len(selected)}"
              f"{f'（--refetch-missing 未选中 {not_selected} 张：明细已有值）' if not_selected else ''}"
              f"｜去重后远端 URL={len(url_list)} 个")
        if url_list and not args.no_network:
            quota0 = await collector.quota_now()
            print(f"配额预算：预计远端抓取 ≤ {len(url_list)} 次（按 upstream_url 去重）"
                  f"｜探测 remaining={quota0.get('remaining')}"
                  f"（{quota0.get('bucket') or probe_bucket_label()}，**与抓取同一个桶**）"
                  f" reset={fmt_reset(quota0)}｜{quota0.get('note')}"
                  f"{bucket_advisory()}")
            if isinstance(quota0.get("remaining"), int) and quota0["remaining"] < len(url_list):
                print(f"  ⚠️ 配额不足以覆盖全部 URL：超出的卡会记为 deferred（**不写库**），"
                      f"重置于 {fmt_reset(quota0)}")

        print(TABLE_HEADER)

        # ② 逐卡处理
        for job in selected:
            ins_id, element = job["id"], job["element"]
            try:
                project = None
                if job["project_id"]:
                    project = await _fresh_project(db, job["project_id"])
                if project is None:
                    raise RuntimeError(
                        "关联项目找不到（target_project_id/project_id/project_slug 都没命中 projects）"
                    )
                collected, outcome, note = await collector.collect(
                    element, project, allow_network=not args.no_network
                )
                if outcome == OUTCOME_DEFERRED:
                    deferred += 1
                    defer_reasons.append(f"{ins_id[:8]}（{project.slug}）：{note}")
                    print(_table_row(ins_id, "延迟", job["state"], project.slug, "-", "-", "-", note))
                    continue
                if outcome == OUTCOME_FAILED:
                    raise RuntimeError(f"采集失败：{note}")
                if collected is None:  # 防御：契约要求 OK 必须给出 collected（不许"OK 但空"）
                    raise RuntimeError(f"采集结果缺失（outcome={outcome}）—— 拒绝按空值写库")

                plan = plan_backfill(job["evidence"], collected)
                body = collected.get("latest_body")
                body_bytes = len(body.encode("utf-8")) if isinstance(body, str) else "-"
                const_col = "补" if plan["add_constraint"] else "已存在"

                if not plan["changed_keys"] and not plan["add_constraint"]:
                    skipped += 1
                    print(_table_row(ins_id, "已幂等", job["state"], project.slug, "-",
                                     str(body_bytes), const_col, note))
                else:
                    cols = "、".join(plan["changed_keys"]) or "-"
                    if [k for k in plan["changed_keys"] if k in REFRESHABLE_KEYS]:
                        refreshed_cards += 1   # 本卡刷到了白名单既有关键（known_version）
                    if args.dry_run:
                        applied += 1
                        print(_table_row(ins_id, "待回填", job["state"], project.slug, cols,
                                         str(body_bytes), const_col, note))
                    else:
                        card = await db.get(Insight, ins_id)  # 只取回要写的那一行（async 安全）
                        card.evidence = plan["evidence"]
                        await record_activity(
                            db,
                            actor=actor,
                            action=ACTION,
                            note=f"回填上游卡 evidence（{len(plan['changed_keys'])} 键"
                                 f"{' + constraint 元素' if plan['add_constraint'] else ''}）",
                            detail={
                                "endpoint": "scripts.backfill_upstream_evidence",
                                "insight_id": ins_id,
                                "project_id": project.id,
                                "project_slug": project.slug,
                                "project_match": job["project_match"],
                                "changed_keys": plan["changed_keys"],
                                # 本次刷新到的**既有关键**（白名单里那些）—— 单独可查，
                                # 便于复核"到底放开了哪个既有键、改成了什么"
                                "refreshed_keys": [k for k in plan["changed_keys"]
                                                   if k in REFRESHABLE_KEYS],
                                "constraint_added": plan["add_constraint"],
                            },
                        )
                        await db.commit()
                        applied += 1
                        print(_table_row(ins_id, "已回填", job["state"], project.slug, cols,
                                         str(body_bytes), const_col, note))
                for warn in plan["warnings"]:
                    problems.append(f"{ins_id[:8]} 警告：{warn}")
                    print(f"{'':<9} └─ {warn}")
            except Exception as exc:  # noqa: BLE001 —— fail-closed：单卡失败不中断全批
                failed += 1
                await db.rollback()  # 该卡绝不留下半写状态（快照与 ORM 已解耦，不影响后续卡）
                problems.append(f"{ins_id[:8]} 失败：{exc}")
                print(_table_row(ins_id, "失败", job["state"], "-", "-", "-", "-", str(exc)))

    print(f"\n汇总（{mode}）：上游卡={candidates} 选中={len(selected)} "
          f"applied={applied} skipped={skipped} failed={failed} deferred={deferred}"
          f"{f' 未选中={not_selected}' if not_selected else ''}")
    if refreshed_cards:
        print(f"既有关键刷新（白名单 {', '.join(REFRESHABLE_KEYS)}）：{refreshed_cards} 张卡"
              f" —— 取值与 `latest_compare_url` **同源**（都来自 projects.upstream_known_version）；"
              f"白名单之外既有键仍逐键深等")
    print(f"远端：抓取 {collector.fetches} 次（按 upstream_url 去重）｜复用 {collector.reuses} 张卡的采集结果"
          f"｜配额探针 {collector.quota_probes} 次"
          f"｜remaining={(collector.quota or {}).get('remaining')}"
          f"（{(collector.quota or {}).get('bucket') or '未知'}，与抓取同桶；"
          f"reset={fmt_reset(collector.quota)}）")
    if deferred:
        print(f"⚠️ 配额/网络受限：{deferred} 张卡未取到远端详情 —— **一条都没写库**"
              f"（键保持缺失，页面不会显示成「有字段没数据」的那种假象）")
        print(f"   重置于 {fmt_reset(collector.quota)}；届时用 "
              f"`--apply --refetch-missing` 只补这些卡（幂等逻辑平时会把它们判成已齐备而跳过）")
        for line in defer_reasons:
            print(f"   - {line}")
    if args.dry_run:
        # dry-run 自证：**实测**这次运行有没有改动任何行/字段（判据 = 本脚本的写域，见 fingerprint）
        async with session_factory() as db2:
            after = await fingerprint(db2)
        crit_b, crit_a = before["crit"], after["crit"]
        same = crit_b == crit_a
        print(f"零写入复核：{'PASS' if same else 'FAIL'}"
              f"（insights 行数 {crit_b['insights_rows']}→{crit_a['insights_rows']}，"
              f"指纹 {crit_b['insights_sha256'][:12]}…→{crit_a['insights_sha256'][:12]}…，"
              f"本脚本 activity {crit_b['script_activity_rows']}→{crit_a['script_activity_rows']} 行，"
              f"insight_revisions {crit_b['insight_revisions_rows']}→{crit_a['insight_revisions_rows']} 行）")
        tb, ta = before["info"]["all_table_counts"], after["info"]["all_table_counts"]
        changed_others = {k: (tb.get(k), ta.get(k)) for k in set(tb) | set(ta) if tb.get(k) != ta.get(k)}
        if changed_others:
            print(f"  参考（不参与判据，可能是别的写入方）：{changed_others}")
        if not same:
            print(f"[E15] dry-run 检测到写库！before={crit_b}\nafter={crit_a}", file=sys.stderr)
            return EXIT_USAGE
    for line in problems:
        print(f"[E15] {line}")
    if failed:
        print(f"[E15] 有 {failed} 张卡失败 —— 退出码 {EXIT_FAILED_CARDS}", file=sys.stderr)
        return EXIT_FAILED_CARDS
    if deferred:
        print(f"[E15] 有 {deferred} 张卡因配额/未联网未取到详情（**未写库**，可重跑）"
              f" —— 退出码 {EXIT_DEFERRED}", file=sys.stderr)
        return EXIT_DEFERRED
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts.backfill_upstream_evidence",
        description="E15：存量上游卡 evidence 回填（契约键 + constraint 元素；dry-run/apply；幂等；配额感知）",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="只打印计划并自证零写入（默认不带 = 报错）")
    mode.add_argument("--apply", action="store_true", help="真正写库（老板已授权存量回填）")
    parser.add_argument("--by", default="agent:maintenance", help="activity actor（human | agent:<name>）")
    parser.add_argument("--only-id", default=None, help="只处理这一张建议卡（排查/重跑用）")
    parser.add_argument(
        "--refetch-missing", action="store_true",
        help="只处理「远端详情从未取到」的卡（4 个内容键全为 None）—— 幂等平时会把它们判成已齐备而跳过",
    )
    parser.add_argument(
        "--no-network", action="store_true",
        help="不发起任何远端请求（远端键一律按 deferred 处理、不写库）；预演/排查用，省配额",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
