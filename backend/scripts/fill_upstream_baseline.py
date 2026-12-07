"""Fill an absent human baseline only when the local version or nearest git tag exactly matches an upstream tag. Never guess prefixes or overwrite an existing baseline. Explicit --dry-run/--apply modes and optional --normalize-url have separate audit actions; --by agent:demo-maintainer overrides the generic maintenance actor. Evidence includes the method, describe output and source. Writes touch only the declared project field, preserve updated_at, and verify dry-run/idempotency. Unknown or rate-limited evidence remains deferred with a reason."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path

if __package__ in (None, ""):  # pragma: no cover - 直跑引导
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from app.database import DB_PATH, get_async_session  # noqa: E402
from app.schemas.insight import is_valid_actor  # noqa: E402
from app.services import upstream_jobs as upstream  # noqa: E402
from app.services.activity import record_activity  # noqa: E402

try:  # 共用件：配额探针（同类规矩只写一份）、退出码、时间格式化
    from scripts.backfill_upstream_evidence import (  # noqa: E402
        EXIT_DEFERRED,
        EXIT_OK,
        EXIT_USAGE,
        EXIT_FAILED_CARDS as EXIT_FAILED,
        fmt_reset,
        probe_bucket_label,
        probe_github_quota,
    )
except ImportError as exc:  # pragma: no cover - 部署自检
    print(
        f"[E24] 缺少共用模块 scripts/backfill_upstream_evidence.py（需 E17-补 版）：{exc}\n"
        f"      容器内请先：docker cp backend/scripts/backfill_upstream_evidence.py tridea:/app/backend/scripts/",
        file=sys.stderr,
    )
    raise SystemExit(EXIT_USAGE)

ACTION = "fill_upstream_baseline"
ACTION_NORMALIZE = "normalize_upstream_url"
COLUMN = "upstream_known_version"
URL_COLUMN = "upstream_url"
# 落库 SQL（**唯一**两句写）：单列、单行、带主键条件；两列各自独立，不混一条 activity
UPDATE_SQL = f"UPDATE projects SET {COLUMN} = :value WHERE id = :pid"
UPDATE_URL_SQL = f"UPDATE projects SET {URL_COLUMN} = :value WHERE id = :pid"

# 脏 `upstream_url` 的**唯一**清理规则（E24 第 3 条，老板点名的那一种形态，**别泛化**）：
#   尾部多出一段 `/tree/<branch>`（分支名不含斜杠），去掉它；`/tree/<branch>/<子路径>` 与
#   其它任何形态（`.git` 尾巴、http、非 github、`/blob/...`）**一律不动**（不猜、不重写）。
DIRTY_TREE_TAIL_RE = re.compile(
    r"^(?P<base>https?://github\.com/[^/\s]+/[^/\s]+)/tree/[^/\s]+/?$")

OUTCOME_OK = "ok"
OUTCOME_DEFERRED = "deferred"
OUTCOME_FAILED = "failed"

# 基线取值方式（要写进表格与 activity 证据里，让"这条基线怎么来的"一眼可查）
METHOD_EXACT = "exact"
METHOD_NEAREST = "nearest-tag"
METHOD_NONE = "-"


# ---------------------------------------------------------------------------
# 判据（纯函数，全部可被单测单独证伪）
# ---------------------------------------------------------------------------

def version_is_tag(version: str, tag_names: set[str]) -> bool:
    """**逐字**相等才算命中 —— 命中才允许填基线（两种取值方式共用这一道闸）。

    单独成函数有明确目的：**"不许前缀推断/不许模糊匹配"这条判据必须能被独立证伪**
    （见 `test_falsifiability_prefix_and_containment_matching_fill_a_fake_baseline`）：
    把这里换成 `any(t.endswith(version) or version in t for t in tag_names)` 之类的
    前缀/包含匹配，本仓里 `4.2.6-rc.2` vs `demo-v4.2.6-rc.2` 那个负样例就会"通过"⇒ 必红。
    """
    return bool(version) and version in tag_names


def normalize_upstream_url(url: str | None) -> tuple[str | None, str | None]:
    """脏 `upstream_url` 规范化 → `(新值, 说明)`；**不需要动就返回 `(None, None)`**。

    **只清一种形态**（写死在 `DIRTY_TREE_TAIL_RE`，别泛化）：尾部多一段 `/tree/<branch>`
    —— 示例 `https://github.com/demo-org/demo-toolkit/tree/master` 这种（浏览页面
    被当仓库地址存进了档案）。之所以要清：它是**非仓库地址**，`/tree/<branch>` 之后
    已经指向分支内容；虽然现有抓取能容错，但它会让"同一仓库"在去重时算成两个 URL。

    不做的事（明确列举，免得将来有人"顺手加一条"）：不去 `.git` 尾巴、不改 http→https、
    不改 host、不剥 `/blob/...`，不动 `/tree/<branch>/<子路径>`（那不是"尾部"）。
    """
    text = (url or "").strip()
    match = DIRTY_TREE_TAIL_RE.match(text)
    if not match:
        return None, None
    return match.group("base"), f"尾部 `/tree/<branch>` 去掉（{text} → {match.group('base')}）"


def local_probe_path(repo_path: str | None) -> str | None:
    """本机探测路径：与 `_read_local_version()` 内部**同款**映射判据（映射生效才用容器内路径）。

    为什么要在外面再算一遍：本脚本要拿到**原始 `describe` 串**（表格里那列 + 最近 tag 候选），
    而 `_read_local_version()` 只回 `(version, source)` —— 它可能被 package.json 档位先命中，
    根本走不到 describe。所以复用 `upstream._git_describe()`，路径按它自己的规矩算。
    """
    raw = (repo_path or "").strip()
    if not raw:
        return None
    mapped, note = upstream.map_host_path(raw)
    return mapped if (note and mapped and mapped != raw) else raw


def describe_raw(repo_path: str | None) -> str | None:
    """`git describe --tags --always` 原串（**只读**；非 git 仓库/无 git/无提交 ⇒ None）。"""
    probe = local_probe_path(repo_path)
    if not probe:
        return None
    try:
        return upstream._git_describe(Path(probe))
    except Exception:  # noqa: BLE001 —— fail-soft：探不到就当没有候选，不阻断整批
        return None


def nearest_tag_of(describe: str | None) -> str | None:
    """从 describe 原串里取**最近 tag** → tag 名 或 None（取不到就没有这个候选）。

    规则（写死三条，别泛化）：
    1. 带 `-<N>-g<sha>` 尾巴（含 `-dirty`）⇒ 尾巴之前就是最近 tag：`v1.0.0-6-gabcdef4` → `v1.0.0`；
    2. 没尾巴且**不是裸 SHA** ⇒ 整串就是 tag 名（`git describe --tags` 只有在能描述到某个 tag 时
       才输出 tag 名）：`demo-v4.2.6-rc.2` → `demo-v4.2.6-rc.2`；
    3. 裸 SHA（`--always` 兜底：仓库一个可达 tag 都没有）⇒ **None**（`4f18f7f` / `e112c23`）。

    尾巴的判据**复用 `upstream._DESCRIBE_TAIL_RE`**（别自己再写一份正则，那份已经覆盖 `-dirty`）。
    """
    text = (describe or "").strip()
    if not text:
        return None
    tail = upstream._DESCRIBE_TAIL_RE.search(text)
    if tail:
        head = text[: tail.start()].strip()
        return head or None
    if re.fullmatch(r"[0-9a-f]{7,40}", text):
        return None                      # 裸 SHA：不是 tag
    return text


def decide(existing: str | None, local_version: str | None, local_source: str | None,
           tag_names: set[str] | None, url: str, describe: str | None = None) -> dict:
    """决定这个项目要不要填。

    → `{"will_write": str|None, "method": "exact|nearest-tag|-", "tag_hit": "是|否|未知",
        "reason": str, "outcome": str, "nearest_tag": str|None, "describe": str|None}`。

    **纯函数**（不碰 IO），所有分支都有对应单测。判据顺序即优先级：
    已有值 → 本机版本证据 → 上游地址 → tags 证据 → ① exact 逐字命中 → ② nearest-tag 逐字命中。

    ① `exact`：本项目"当前在用的本机版本"字符串本身就是上游 tag（`_read_local_version()` 给的值）。
    ② `nearest-tag`（**E24 老板 2026-09-23 批的新口径**）：`git describe` 的**最近 tag** 逐字命中上游 tag。
       为什么这不是前缀推断：tag 名是 **git 自己给出的**（`demo-v4.2.8-alpha.3-7-gabcdef5` → `demo-v4.2.8-alpha.3`），
       脚本只做"逐字比对 + 留证据"，**没有替 git 猜命名约定**；两条都命中不了 ⇒ 留 NULL。
    """
    nearest = nearest_tag_of(describe)
    base = {"will_write": None, "method": METHOD_NONE, "nearest_tag": nearest, "describe": describe}
    known = (existing or "").strip()
    if known:
        if local_version and known == local_version:
            return {**base, "tag_hit": "未知", "outcome": OUTCOME_OK,
                    "reason": f"已有基线 = 本机版本（{known}）—— 幂等跳过（为省配额未联网核对）"}
        return {**base, "tag_hit": "未知", "outcome": OUTCOME_OK,
                "reason": f"已有基线 {known}（不覆盖；本卡无 --force，为省配额未联网核对）"}
    if not local_version and not nearest:
        return {**base, "tag_hit": "未知", "outcome": OUTCOME_OK,
                "reason": f"没有本机版本证据：{local_source or '未采集（原因未知）'}"}
    if not url:
        return {**base, "tag_hit": "未知", "outcome": OUTCOME_OK,
                "reason": "项目档案没有 upstream_url —— 无从核对该字符串是不是上游 tag"}
    if tag_names is None:
        return {**base, "tag_hit": "未知", "outcome": OUTCOME_DEFERRED,
                "reason": "上游 tags 未取到（限流/未联网）⇒ 不写，等可复核时再跑"}
    if not tag_names:
        # 上游**确实一个 tag 都没有**（实测：几个仓的 `/tags` 返回 200 + `[]`）
        # —— 这不是错误，是"该仓没打过 tag"这一事实 ⇒ skip，别报 failed（免得每轮都红得没意义）
        return {**base, "tag_hit": "否", "outcome": OUTCOME_OK,
                "reason": "上游一个 tag 也没有 ⇒ 无 tag 可作 compare 基线（留 NULL）"}
    if version_is_tag(local_version or "", tag_names):
        return {**base, "will_write": local_version, "method": METHOD_EXACT, "tag_hit": "是",
                "outcome": OUTCOME_OK,
                "reason": f"本机版本逐字命中上游 tag（{len(tag_names)} 个已见 tag）"}
    if version_is_tag(nearest or "", tag_names):
        return {**base, "will_write": nearest, "method": METHOD_NEAREST, "tag_hit": "是",
                "outcome": OUTCOME_OK,
                "reason": (f"`git describe` 最近 tag 逐字命中上游 tag"
                           f"（describe={describe!r}；本机版本 {local_version!r} 未命中）")}
    tries = f"本机版本 {local_version!r} 未命中"
    if describe and nearest:
        tries += f"；describe 最近 tag {nearest!r}（原串 {describe!r}）未命中"
    elif describe:
        tries += f"；describe 原串 {describe!r} 取不到 tag（裸 SHA / 无可达 tag）"
    else:
        tries += "；`git describe` 无输出"
    # 结论放**最前**：表格里原因列会被截断，截掉的必须是细节而不是判词
    return {**base, "tag_hit": "否", "outcome": OUTCOME_OK,
            "reason": f"留 NULL（禁前缀推断/包含匹配）—— {tries}"}


# ---------------------------------------------------------------------------
# 采集：只取 tags（按 upstream_url 去重 + 配额感知，规矩同回填脚本）
# ---------------------------------------------------------------------------

class TagCollector:
    """按 `upstream_url` 去重的 tags 采集器（唯一网络面：`upstream._resolve_latest_version`）。"""

    def __init__(self) -> None:
        self.cache: dict[str, tuple[set[str] | None, str, str]] = {}
        self.fetches = 0
        self.reuses = 0
        self.quota_probes = 0
        self.quota: dict | None = None

    async def quota_now(self, *, refresh: bool = False) -> dict:
        if refresh or self.quota is None:
            self.quota = await probe_github_quota()
            self.quota_probes += 1
        return self.quota

    async def tags_for(self, url: str, *, allow_network: bool = True
                       ) -> tuple[set[str] | None, str, str]:
        """→ `(tag_names | None, outcome, note)`；`None` 表示"这次没拿到证据"。"""
        if url in self.cache:
            self.reuses += 1
            return self.cache[url]
        if not allow_network:
            return None, OUTCOME_DEFERRED, "`--no-network`：本次不发起远端请求"
        # 前置闸：判据是**抓取将使用的那个桶**（`probe_headers()` 与 `upstream._github_headers()`
        # 同源 ⇒ 有 token 就是 token 桶）；探针 None（不可知）不判 deferred，照常抓、靠 403 兜底。
        quota = await self.quota_now()
        if quota.get("remaining") == 0:
            return None, OUTCOME_DEFERRED, (
                f"配额耗尽（{quota.get('bucket') or probe_bucket_label()} remaining=0，"
                f"重置于 {fmt_reset(quota)}）"
            )
        self.fetches += 1
        # 唯一网络入口：既有函数，别自建（返回值不用 —— 我们要的是它留在 `_LAST_FETCH_RAW` 的 tags）
        await upstream._resolve_latest_version(url)
        raw = dict(upstream._LAST_FETCH_RAW)
        quota = await self.quota_now(refresh=True)  # 抓完刷新：下一项目的前置判断 + 末尾报告用
        # 「这次到底有没有拿到属于该 URL 的响应」用模块自己的判据（`_latest_detail()` 同款）：
        # 只要 `url` 对得上就**算拿到了** —— 那时 tags 为空是"该仓没打过 tag"这个**事实**，
        # 不是错误（实测两个仓 200 + `[]`）。url 对不上才是真没响应（404/网络/非 GitHub/被限流）。
        if raw.get("url") != url:
            if quota.get("remaining") == 0:
                res = (None, OUTCOME_DEFERRED,
                       f"被限流（HTTP 403 / remaining=0，重置于 {fmt_reset(quota)}）")
            else:
                res = (None, OUTCOME_FAILED, "上游无任何响应（非限流：404 / 网络异常 / 非 GitHub）")
            self.cache[url] = res
            return res
        names = upstream._tag_names(raw.get("tags"))
        note = f"抓取到 {len(names)} 个 tag（{url}）"
        # tags 为空 ⇒ 返回**空集**（= "无 tag 可核对"，`decide()` 会 skip 并写明），不是 FAILED
        res = (names, OUTCOME_OK, note)
        self.cache[url] = res
        return res


# ---------------------------------------------------------------------------
# 读侧：项目快照 / 指纹 / schema 闸
# ---------------------------------------------------------------------------

# 参与指纹与"单列写入"自证的列（显式列出，别用 SELECT *）
PROJECT_COLUMNS = (
    "id", "name", "slug", "repo_path", "status", "completion", "direction", "pain_points",
    "last_activity_at", "last_review_at", "last_incident_at", "stability_days", "tags",
    "is_locked", "upstream_url", "upstream_latest_version", COLUMN, "upstream_checked_at",
    "created_at", "updated_at",
    # 敏感隔离阶段 3（总卡 267e64a4）：本脚本直写 `projects` 列（upstream_known_version /
    # upstream_url），**没有请求身份** ⇒ 敏感项目一律跳过（见 run() 的敏感跳过段）。
    # 放进 PROJECT_COLUMNS 而不是旁路查询：`_assert_schema` 会顺带 fail-closed 要求
    # 迁移 344 已应用 —— 库太旧时宁可直接报错，也不允许"跳过逻辑静默失效"。
    "sensitive",
)


async def read_projects(db: AsyncSession, only: str | None) -> list[dict]:
    """读项目档案为**纯数据快照**（不实例化 ORM 对象 ⇒ 不存在"脏对象被后续 flush 写回"的风险）。"""
    conn = await db.connection()
    cols = ", ".join(PROJECT_COLUMNS)
    rows = (await conn.execute(text(f"SELECT {cols} FROM projects ORDER BY created_at, id"))).fetchall()
    items = [dict(zip(PROJECT_COLUMNS, row)) for row in rows]
    if only:
        ref = only.strip().casefold()
        items = [i for i in items
                 if ref in (str(i["id"]).casefold(), str(i["slug"]).casefold(),
                            str(i["name"]).casefold())]
    return items


async def fingerprint(db: AsyncSession) -> dict:
    """写域指纹（只读）：`projects` 全表逐行内容 + 本 action 的 activity 行数 + 其它表计数（参考）。"""
    conn = await db.connection()
    cols = ", ".join(PROJECT_COLUMNS)
    rows = (await conn.execute(text(f"SELECT {cols} FROM projects ORDER BY id"))).fetchall()
    payload = json.dumps([list(r) for r in rows], ensure_ascii=False, sort_keys=True, default=str)
    crit = {
        "projects_rows": len(rows),
        "projects_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "baseline_set": sum(1 for r in rows if r[PROJECT_COLUMNS.index(COLUMN)]),
        "our_activity_rows": (
            await conn.execute(text("SELECT COUNT(*) FROM activity_log WHERE action IN (:a1, :a2)"),
                               {"a1": ACTION, "a2": ACTION_NORMALIZE})
        ).scalar() or 0,
    }
    names = [r[0] for r in (await conn.execute(
        text("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"))).fetchall()]
    info = {"all_table_counts": {}}
    for n in names:
        try:
            info["all_table_counts"][n] = (
                await conn.execute(text(f'SELECT COUNT(*) FROM "{n}"'))
            ).scalar() or 0
        except Exception:  # noqa: BLE001
            info["all_table_counts"][n] = -1
    return {"crit": crit, "info": info}


async def _assert_schema(db: AsyncSession) -> None:
    """fail-closed：**不建表不迁移**，只确认库已由应用初始化过且列存在。"""
    conn = await db.connection()
    rows = (await conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='projects'"))).fetchall()
    if not rows:
        raise RuntimeError("库未初始化（缺 projects 表）—— 请先由应用启动完成 init_db，本脚本不建表")
    cols = {r[1] for r in (await conn.execute(text("PRAGMA table_info(projects)"))).fetchall()}
    missing = set(PROJECT_COLUMNS) - cols
    if missing:
        raise RuntimeError(f"projects 表缺列 {sorted(missing)} —— 库版本过旧，请先由应用完成迁移")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _short(value: object, limit: int) -> str:
    text_ = str(value if value is not None else "—").replace("\n", " ").strip()
    return text_ if len(text_) <= limit else text_[: limit - 1] + "…"


TABLE_HEADER = (
    f"{'动作':<6} {'项目':<20} {'本机版本':<14} {'命中方式':<12} {'describe 原串':<34} "
    f"{'tag命中':<8} {'将写入':<16} 原因（来源）"
)


def _row(action: str, name: str, version: object, method: str, describe: object,
         hit: str, will: object, reason: str) -> str:
    return (
        f"{action:<6} {_short(name, 20):<20} {_short(version, 14):<14} {method:<12} "
        f"{_short(describe, 34):<34} {hit:<8} {_short(will, 16):<16} {_short(reason, 70)}"
    )


async def run(args: argparse.Namespace) -> int:
    """执行一轮（返回退出码，不 sys.exit —— 便于单测直调）。"""
    actor = (args.by or "").strip()
    if not is_valid_actor(actor):
        print(f"[E22] --by 非法（应为 human | agent:<name>）：{actor!r}", file=sys.stderr)
        return EXIT_USAGE
    if bool(args.dry_run) == bool(args.apply):
        print("[E22] 必须显式指定 --dry-run 或 --apply（二者其一）", file=sys.stderr)
        return EXIT_USAGE

    mode = "dry-run" if args.dry_run else "apply"
    extra = " · no-network" if args.no_network else ""
    extra += " · normalize-url" if args.normalize_url else ""
    print(f"== E24 人工基线填充（{COLUMN}） · {mode}{extra} · actor={actor} · db={DB_PATH} ==")

    session_factory = get_async_session()
    collector = TagCollector()
    applied = skipped = failed = deferred = candidates = 0
    url_planned = url_applied = 0
    problems: list[str] = []
    defer_reasons: list[str] = []
    url_rows: list[tuple[str, str, str, str]] = []          # (name, old, new, note)
    touched: dict[str, dict[str, tuple]] = {}               # pid -> {列: (old, new)}

    async with session_factory() as db:
        try:
            await _assert_schema(db)
        except RuntimeError as exc:
            print(f"[E24] {exc}", file=sys.stderr)
            return EXIT_USAGE
        before = await fingerprint(db)
        before_rows = {r["id"]: r for r in await read_projects(db, None)}

        projects = await read_projects(db, args.only_project)
        if args.only_project and not projects:
            print(f"[E24] --only-project 没匹配到任何项目：{args.only_project}", file=sys.stderr)
            return EXIT_USAGE

        # ── 敏感隔离阶段 3（总卡 267e64a4）：后台直写默认跳过敏感项目 ──────────
        # 本脚本绕过 API 写闸（裸 SQL 改 `projects` 两列）且**没有调用者身份** ⇒
        # 规则与 `services/upstream_jobs.py` 一致：**无条件跳过 + 日志留痕**。
        # 不给脚本发特权令牌"绕过"：那会造出看不见的第二身份（任何能跑脚本的人都能改
        # 敏感项目）。跳过是**零写入**：既不改基线、也不做 upstream_url 规整。
        sensitive_rows = [p for p in projects if p.get("sensitive")]
        if sensitive_rows:
            for p in sensitive_rows:
                print(_row(
                    "跳过", p["name"] or p["slug"] or p["id"][:8], None, "-", None, "未知", None,
                    "敏感项目（sensitive=1）：后台直写无身份，默认跳过（需特权人工处理）",
                ))
            projects = [p for p in projects if not p.get("sensitive")]
        skipped_sensitive = len(sensitive_rows)
        if not projects:
            print(f"\n汇总（{mode}）：可处理项目 0 个（敏感跳过 {skipped_sensitive} 个）—— 无需写入")
            return EXIT_OK
        candidates = len(projects)

        # 抓取/核对统一用**规范形态**的 URL（尾部 `/tree/<branch>` 去干净）—— 同一仓库等价，
        # 而且能让"同一个仓库的两个 URL 写法"在去重时合成一次抓取。
        eff_urls = set()
        for p in projects:
            raw_u = (p[URL_COLUMN] or "").strip()
            if raw_u:
                canon, _ = normalize_upstream_url(raw_u)
                eff_urls.add(canon or raw_u)
        urls = sorted(eff_urls)
        print(f"项目={candidates}｜去重后上游 URL={len(urls)} 个（每 URL 1 次抓取）")
        if urls and not args.no_network:
            quota0 = await collector.quota_now()
            print(f"配额预算：预计远端抓取 ≤ {len(urls)} 次｜探测 remaining={quota0.get('remaining')}"
                  f"（{quota0.get('bucket') or probe_bucket_label()}，**与抓取同一个桶**）"
                  f" reset={fmt_reset(quota0)}｜{quota0.get('note')}")
            if isinstance(quota0.get("remaining"), int) and quota0["remaining"] < len(urls):
                print(f"  ⚠️ 配额不足以覆盖全部 URL：超出的项目会记为 deferred（**不写库**），"
                      f"重置于 {fmt_reset(quota0)}")
        print(TABLE_HEADER)

        for proj in projects:
            pid = proj["id"]
            name = proj["name"] or proj["slug"] or pid[:8]
            repo_path = proj["repo_path"]
            raw_url = (proj[URL_COLUMN] or "").strip()
            canon_url, url_note = normalize_upstream_url(raw_url)
            eff_url = canon_url or raw_url
            describe = None
            try:
                mapped, mount_note = upstream.map_host_path(repo_path)  # 只为排障提示
                describe = describe_raw(repo_path)                      # 原始 describe 串
                nearest = nearest_tag_of(describe)
                # ---- upstream_url 规整（独立开关；不带 --normalize-url ⇒ 只列不改）----
                if canon_url:
                    url_planned += 1
                    url_rows.append((name, raw_url, canon_url, url_note or ""))
                    if args.normalize_url and args.apply:
                        await db.execute(text(UPDATE_URL_SQL), {"value": canon_url, "pid": pid})
                        await record_activity(
                            db, actor=actor, action=ACTION_NORMALIZE,
                            note=f"规范 upstream_url：{raw_url} → {canon_url}",
                            detail={
                                "endpoint": "scripts.fill_upstream_baseline",
                                "project_id": pid, "project_slug": proj["slug"],
                                "old": raw_url, "new": canon_url,
                                "changed_keys": [URL_COLUMN],   # 本条**只**记 URL 这一列
                                "rule": "尾部 /tree/<branch> 去掉（E24 唯一规则，未泛化）",
                            },
                        )
                        await db.commit()
                        url_applied += 1
                        touched.setdefault(pid, {})[URL_COLUMN] = (proj[URL_COLUMN], canon_url)

                # `_read_local_version` 内部**已**做映射（E14），这里不再乘一遍
                local_version, local_source = upstream._read_local_version(repo_path)
                tag_names: set[str] | None = None
                # 已有基线的项目**不再抓 tags**：`decide()` 反正会跳过它（幂等/不覆盖），
                # 抓了纯属浪费配额 —— 而且 apply 一轮之后**所有**有值的项目都会走这条路。
                need_tags = bool((local_version or nearest) and eff_url
                                 and not (proj[COLUMN] or "").strip())
                blocked: tuple[str, str] | None = None
                if need_tags:
                    tag_names, tag_outcome, tag_note = await collector.tags_for(
                        eff_url, allow_network=not args.no_network)
                    # 取不到 tags 时**保留采集器给出的具体原因**（配额耗尽/被限流/上游无响应），
                    # 不要退化成 decide() 的泛化文案 —— 报告要能直接照着排障。
                    if tag_outcome != OUTCOME_OK:
                        blocked = (tag_outcome, tag_note)
                if blocked is not None:
                    outcome_kind, reason = blocked
                    if outcome_kind == OUTCOME_FAILED:
                        failed += 1
                        problems.append(f"{name}：{reason}")
                        print(_row("失败", name, local_version, METHOD_NONE, describe, "未知", None, reason))
                        continue
                    plan = {"will_write": None, "method": METHOD_NONE, "tag_hit": "未知",
                            "outcome": OUTCOME_DEFERRED, "reason": reason}
                else:
                    plan = decide(proj[COLUMN], local_version, local_source, tag_names,
                                  eff_url, describe)
                reason_show = f"{plan['reason']}〔来源：{local_source}〕"
                if plan["outcome"] == OUTCOME_DEFERRED:
                    deferred += 1
                    defer_reasons.append(f"{name}：{plan['reason']}")
                    print(_row("延迟", name, local_version, plan["method"], describe,
                               plan["tag_hit"], None, reason_show))
                    continue
                will = plan["will_write"]
                if not will:
                    skipped += 1
                    print(_row("跳过", name, local_version, plan["method"], describe,
                               plan["tag_hit"], None, reason_show))
                    continue
                if args.dry_run:
                    applied += 1
                    print(_row("待填", name, local_version, plan["method"], describe,
                               plan["tag_hit"], will, reason_show))
                else:
                    # 唯一写：单列单行（见模块 docstring 的"写入路径"）；两列各自一条 activity
                    await db.execute(text(UPDATE_SQL), {"value": will, "pid": pid})
                    await record_activity(
                        db, actor=actor, action=ACTION,
                        note=f"填人工基线 {COLUMN}={will}",
                        detail={
                            "endpoint": "scripts.fill_upstream_baseline",
                            "project_id": pid,
                            "project_slug": proj["slug"],
                            "old": proj[COLUMN],
                            "new": will,
                            "changed_keys": [COLUMN],       # 本条**只**记基线这一列
                            "evidence": {
                                "method": plan["method"],           # exact | nearest-tag
                                "local_version": local_version,
                                "local_version_source": local_source,
                                "describe": describe,
                                "nearest_tag": plan.get("nearest_tag"),
                                "tag_hit": True,
                                "tag_source_url": eff_url,
                                "tag_count": len(tag_names or ()),
                                "url_normalized_to": canon_url,     # 非 None ⇒ 本次核对的 URL 形态
                            },
                        },
                    )
                    await db.commit()
                    applied += 1
                    touched.setdefault(pid, {})[COLUMN] = (proj[COLUMN], will)
                    print(_row("已填", name, local_version, plan["method"], describe,
                               plan["tag_hit"], will, reason_show))
                if mount_note and not str(mount_note).startswith("经挂载映射"):
                    problems.append(f"{name} 挂载提示：{mount_note}")
            except Exception as exc:  # noqa: BLE001 —— fail-closed：单项目失败不中断全批
                failed += 1
                await db.rollback()
                problems.append(f"{name} 失败：{exc}")
                print(_row("失败", name, None, METHOD_NONE, describe, "未知", None, str(exc)))

        if url_rows:
            verb = "已规整" if (args.normalize_url and args.apply) else \
                   ("待规整" if args.normalize_url else "待规整（未开启 --normalize-url ⇒ 不动）")
            print(f"\nupstream_url 规整（规则：仅去尾部 `/tree/<branch>`；本开关独立于基线）")
            for name, old, new, note in url_rows:
                print(f"  {verb:<6} {_short(name, 20):<20} {_short(old, 52):<52} → {_short(new, 40)}")
        else:
            print("\nupstream_url 规整：没有需要规整的项目（尾部 `/tree/<branch>` 形态一处都没有）")

    print(f"\n汇总（{mode}）：项目={candidates} applied={applied} skipped={skipped} "
          f"failed={failed} deferred={deferred} url规整={(url_applied if (args.normalize_url and args.apply) else url_planned)}"
          f"{'（已写）' if (args.normalize_url and args.apply) else '（仅列出）'}"
          # 敏感跳过**只在非 0 时出现**：默认部署（无敏感项目）的汇总行与改动前逐字相同
          # （既有测试按精确子串断言，不能改前缀）。
          f"{f' 敏感跳过={skipped_sensitive}' if skipped_sensitive else ''}")
    print(f"远端：抓取 {collector.fetches} 次（按 upstream_url 去重）｜复用 {collector.reuses} 个项目"
          f"｜配额探针 {collector.quota_probes} 次"
          f"｜remaining={(collector.quota or {}).get('remaining')}"
          f"（{(collector.quota or {}).get('bucket') or '未知'}，与抓取同桶）")
    if deferred:
        print(f"⚠️ 配额/网络受限：{deferred} 个项目**未写库**（留 NULL，可重跑）")
        print(f"   重置于 {fmt_reset(collector.quota)}")
        for line in defer_reasons:
            print(f"   - {line}")

    async with session_factory() as db2:
        after = await fingerprint(db2)
        after_rows = {r["id"]: r for r in await read_projects(db2, None)}

    if args.dry_run:
        same = before["crit"] == after["crit"]
        print(f"零写入复核：{'PASS' if same else 'FAIL'}"
              f"（projects 行数 {before['crit']['projects_rows']}→{after['crit']['projects_rows']}，"
              f"指纹 {before['crit']['projects_sha256'][:12]}…→{after['crit']['projects_sha256'][:12]}…，"
              f"已有基线条数 {before['crit']['baseline_set']}→{after['crit']['baseline_set']}，"
              f"本脚本 activity {before['crit']['our_activity_rows']}→"
              f"{after['crit']['our_activity_rows']} 行）")
        tb, ta = before["info"]["all_table_counts"], after["info"]["all_table_counts"]
        changed_others = {k: (tb.get(k), ta.get(k)) for k in set(tb) | set(ta) if tb.get(k) != ta.get(k)}
        if changed_others:
            print(f"  参考（不参与判据，可能是别的写入方）：{changed_others}")
        if not same:
            print(f"[E22] dry-run 检测到写库！before={before['crit']}\nafter={after['crit']}",
                  file=sys.stderr)
            return EXIT_USAGE
    else:
        # 单列写入自证：被改的行，**除本次允许写的列外逐列不变**（含 updated_at —— 见 docstring）
        allowed = {COLUMN, URL_COLUMN}
        bad: list[str] = []
        for pid, changes in touched.items():
            b, a = before_rows.get(pid), after_rows.get(pid)
            if b is None or a is None:
                bad.append(f"{pid[:8]}：行丢失")
                continue
            for col, (_old, new) in changes.items():
                if col not in allowed:
                    bad.append(f"{pid[:8]}：写了计划外的列 {col}")
                elif a[col] != new:
                    bad.append(f"{pid[:8]}：{col} 不是 {new!r}（实际 {a[col]!r}）")
            for col in PROJECT_COLUMNS:
                if col in changes:
                    continue
                if b[col] != a[col]:
                    bad.append(f"{pid[:8]}：{col} 被动了（{b[col]!r} → {a[col]!r}）")
        print(f"单列写入复核：{'PASS' if not bad else 'FAIL'}"
              f"（改动行 {len(touched)} 行、共 {sum(len(c) for c in touched.values())} 处写入"
              f"（基线 {sum(1 for c in touched.values() if COLUMN in c)} / URL "
              f"{sum(1 for c in touched.values() if URL_COLUMN in c)}）；"
              f"逐列比对 PROJECT_COLUMNS 全部列，含 updated_at）")
        for line in bad:
            print(f"  ✗ {line}")
        if bad:
            print("[E24] 检测到越界写入！", file=sys.stderr)
            return EXIT_USAGE

    for line in problems:
        print(f"[E24] {line}")
    if failed:
        print(f"[E24] 有 {failed} 个项目失败 —— 退出码 {EXIT_FAILED}", file=sys.stderr)
        return EXIT_FAILED
    if deferred:
        print(f"[E24] 有 {deferred} 个项目因配额/未联网未取到 tags（**未写库**，可重跑）"
              f" —— 退出码 {EXIT_DEFERRED}", file=sys.stderr)
        return EXIT_DEFERRED
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts.fill_upstream_baseline",
        description="E24：填 projects.upstream_known_version（人工基线：exact / 最近 tag 逐字命中）"
                    "＋可选规范 upstream_url —— 只填有证据的；dry-run/apply",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="只打印计划并自证零写入（默认不带 = 报错）")
    mode.add_argument("--apply", action="store_true", help="真正写库（老板已授权；重建镜像后由 Lead 执行）")
    parser.add_argument("--by", default="agent:maintenance", help="activity actor（human | agent:<name>）")
    parser.add_argument("--only-project", default=None, help="只处理这一个项目（id / slug / name 精确匹配）")
    parser.add_argument("--normalize-url", action="store_true",
                        help="启用 upstream_url 规整（只去尾部 `/tree/<branch>`；独立于基线，各记一条 activity）")
    parser.add_argument("--no-network", action="store_true",
                        help="不发起任何远端请求（tags 一律按 deferred 处理、不写库）；预演/排查用，省配额")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
