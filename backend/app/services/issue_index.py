"""issue 全量机械索引生成器（tridea 自有能力，2026-10-26 从 B 槽脚本迁入）。

## 为什么它在 tridea 里，而不是某个 DSH 槽的 home

索引是任务板「问题」面的数据源，属于 tridea 的功能；放在槽位 home 里会让
「哪个槽在用」变成数据能否刷新的前提（B 槽一关，A 槽的板面就静默过期）。
迁入后：生成器在本仓、索引在容器 /data、刷新由容器内调度负责 —— 任何槽都能通过
GET /api/issues 读同一份数据，不再读写任何槽的 home。

## 数据来源

Hindsight（记忆库）里带 issue 标签的记忆。后端不连 Hindsight；本模块由
容器内 6h 调度调用（见 app/engine/scheduler.py），生成 /data/issue-index.json，
GET /api/issues 只读该文件（文件缺失/坏 JSON 一律 503，绝不退化 200 空列表）。

## 两条硬纪律（沿用来源脚本）

1. status 只取 metadata.status，缺失写「待判定」。严禁从正文猜。
2. 正文在 text 字段，不是 content（历史踩坑：读 content 得到空串）。

## 幂等

同一份输入除 generated_at 外逐字节相同（rows / by_project / refs 的排序都是确定的）。
测试：backend/tests/test_issue_index_service.py。
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("tridea.issue_index")

#: Hindsight 数据面。容器内走 host.docker.internal（宿主端口映射 8889→8888）；
#: 宿主机直跑走 127.0.0.1。env HINDSIGHT_API_BASE 可覆盖（测试/迁移期用）。
API_BASE_CONTAINER = "http://host.docker.internal:8889"
API_BASE_HOST = "http://127.0.0.1:8889"
BANK_DEFAULT = "example-user"

#: 生成物落点。容器内是 /data 命名卷（容器重建不丢）；env 可覆盖（本地开发/测试）。
DEFAULT_INDEX_JSON = "/data/issue-index.json"
DEFAULT_INDEX_MD = "/data/issue-index.md"
DEFAULT_INDEX_LOG = "/data/issue-index.refresh.log"
#: 宿主机直跑（无 /.dockerenv）的默认落点 —— 不往盘根 /data 写（Windows 上会变成 C:\data）。
HOST_INDEX_JSON = str(Path(__file__).resolve().parents[2] / "data" / "issue-index.json")
HOST_INDEX_MD = str(Path(__file__).resolve().parents[2] / "data" / "issue-index.md")
HOST_INDEX_LOG = str(Path(__file__).resolve().parents[2] / "data" / "issue-index.refresh.log")

#: 6 小时刷新一次（卡 8896068f；与「索引过期提示」的 6h 阈值同源）。
REFRESH_INTERVAL_SECONDS = 6 * 3600

#: 未来时间戳超过这个容差 ⇒ 视为坏值（时钟回拨/写坏），别让索引冻结到「未来值+6h」。
FUTURE_TOLERANCE_SECONDS = 3600

ISS = re.compile(r"ISS-\d{8}-[a-z0-9][a-z0-9-]*", re.I)

#: 状态排序：未处理的排前面（人最需要看的在前），已结的沉底。
STATUS_ORDER = ["open", "upstream-pending", "worked-around", "fixed", "wontfix", "待判定"]

#: 正文里的状态线索 —— 只作线索，绝不作裁决（metadata.status 才是裁决）。
HINT = re.compile(r"\b(open|upstream-pending|worked-around|fixed|wontfix|unknown)\b", re.I)

#: hint 词序：STATUS_ORDER + unknown（unknown 是合法历史状态，只是不进 by_status 分组）。
#: B4（2026-10-26）：修前 hint 按 STATUS_ORDER 拼，unknown 永远被丢掉。
HINT_ORDER = [*STATUS_ORDER, "unknown"]

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _api_base(api_base: str | None = None) -> str:
    if api_base:
        return api_base.rstrip("/")
    env = (os.environ.get("HINDSIGHT_API_BASE") or "").strip()
    if env:
        return env.rstrip("/")
    # 容器内 / .dockerenv 存在；宿主机直跑走回环。两者都不需要人工 export。
    return API_BASE_CONTAINER if os.path.exists("/.dockerenv") else API_BASE_HOST


def _bank(bank: str | None = None) -> str:
    return bank or (os.environ.get("HINDSIGHT_BANK") or BANK_DEFAULT)


def default_index_json_path() -> str:
    """默认落点：容器 /data；宿主机 backend/data（避免 Windows 盘根 /data）。"""
    if os.path.exists("/.dockerenv"):
        return DEFAULT_INDEX_JSON
    return HOST_INDEX_JSON


def index_json_path() -> str:
    """机读索引路径（与 GET /api/issues 同一 env TRIDEA_ISSUE_INDEX）。"""
    return os.environ.get("TRIDEA_ISSUE_INDEX") or default_index_json_path()


def default_index_md_path() -> str:
    """人读 md 的默认落点：容器 /data；宿主机 backend/data（与 JSON 同口径）。"""
    if os.path.exists("/.dockerenv"):
        return DEFAULT_INDEX_MD
    return HOST_INDEX_MD


def index_md_path() -> str:
    return os.environ.get("TRIDEA_ISSUE_INDEX_MD") or default_index_md_path()


def default_index_log_path() -> str:
    """刷新留痕日志：容器 /data、宿主机 backend/data（append-only，一行一次刷新）。"""
    if os.path.exists("/.dockerenv"):
        return DEFAULT_INDEX_LOG
    return HOST_INDEX_LOG


def index_refresh_log_path() -> str:
    return os.environ.get("TRIDEA_ISSUE_INDEX_LOG") or default_index_log_path()


def _get(path: str, params: dict | None = None, *, api_base: str | None = None):
    url = _api_base(api_base) + path
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/json")
    with _OPENER.open(req, timeout=90) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def fetch_all_issue_memories(*, api_base: str | None = None, bank: str | None = None) -> list[dict]:
    """分页取全量带 issue 标签的记忆（limit=200/页，直到最后一页）。"""
    out: list[dict] = []
    off = 0
    while True:
        d = _get(
            f"/v1/default/banks/{_bank(bank)}/memories/list",
            {"tags": "issue", "limit": 200, "offset": off},
            api_base=api_base,
        )
        items = d.get("items", []) or []
        out += items
        if len(items) < 200:
            return out
        off += 200


def _day(m: dict) -> str:
    for k in ("date", "mentioned_at", "occurred_start", "updated_at"):
        v = m.get(k)
        if v:
            return str(v)[:10]
    return ""


def _summary(text: str) -> str:
    """摘要里必须把 ISS 编号抹干净（否则下游会把摘要再解析成幽灵编号）。

    四步都做：替换 → 归一空白 → 截断 → 再清一次。截断可能切出残片（只有日期没 slug），
    所以最后一步用宽松正则兜底。
    """
    t = ISS.sub("〈id〉", text or "")
    t = re.sub(r"\s+", " ", t).strip()
    t = (t[:60] + "…") if len(t) > 60 else t
    return re.sub(r"ISS-[\w.-]*", "〈id〉", t)


def _assert_no_iss_in_summary(body: str) -> list[str]:
    """机械断言：表格行的最后一列（摘要）不得出现 ISS-。"""
    bad = []
    for line in body.splitlines():
        if not line.startswith("| ISS-"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 7 and "ISS-" in cells[-1]:
            bad.append(line[:140])
    return bad


def aggregate(mems: list[dict]) -> dict[str, dict]:
    """ISS -> {status, count, first, last, projects, summary, hints, refs}。"""
    agg: dict[str, dict] = {}
    for m in mems:
        md = m.get("metadata") or {}
        text = " ".join(x for x in (m.get("text") or "", m.get("content") or "") if x)
        ids = set(ISS.findall(text))
        if md.get("issue_id"):
            ids.add(md["issue_id"])
        day = _day(m)
        projects = sorted({t[8:] for t in (m.get("tags") or []) if t.startswith("project:")})
        for iss in ids:
            e = agg.setdefault(iss, {
                "status": None, "count": 0, "first": "", "last": "",
                "projects": set(), "summary": "", "_first_day": "9999", "hints": {},
                "_refs": [],
            })
            e["count"] += 1
            e["_refs"].append({
                "id": m.get("id"),
                "day": day,
                "text": (text.strip().replace("\n", " ")[:40]),
                "status": md.get("status") if md.get("issue_id") == iss else None,
            })
            e["projects"].update(projects)
            for h in HINT.findall(text):
                h = h.lower()
                e["hints"][h] = e["hints"].get(h, 0) + 1
            if day:
                if not e["first"] or day < e["first"]:
                    e["first"] = day
                if day > e["last"]:
                    e["last"] = day
            # summary 取最早那条记忆的正文，位置固定 ⇒ 幂等
            if day and day < e["_first_day"]:
                e["_first_day"] = day
                e["summary"] = _summary(text)
            # status 只认 metadata，且同 ISS 多条时取唯一非空值；冲突则如实标冲突
            st = md.get("status")
            if md.get("issue_id") == iss and st:
                if e["status"] in (None, st):
                    e["status"] = st
                else:
                    e["status"] = "冲突"
    for e in agg.values():
        e.pop("_first_day", None)
        e["projects"] = sorted(e["projects"])
        if not e["status"]:
            e["status"] = "待判定"
        h = e.pop("hints", {}) or {}
        e["hint"] = ",".join(f"{k}×{h[k]}" for k in HINT_ORDER if k in h) or "—"
        # refs 排序必须确定：按 (日期, id)
        refs = sorted(e.pop("_refs", []) or [], key=lambda r: (r.get("day") or "", r.get("id") or ""))
        e["ref_detail"] = refs
        e["refs"] = [r["id"] for r in refs]
    return agg


def render(agg: dict[str, dict], mem_count: int, generated_at: str) -> str:
    """人读 markdown（保留来源脚本的形态；容器调度只写 JSON，CLI 可手跑生成 .md）。"""
    groups: dict[str, list[str]] = {}
    for iss, e in agg.items():
        groups.setdefault(e["status"], []).append(iss)
    order = [s for s in STATUS_ORDER if s in groups] + sorted(s for s in groups if s not in STATUS_ORDER)

    lines = [
        "# Issue 索引（机械生成 · 全量）",
        "",
        f"> 生成时间：{generated_at} · 来源 {mem_count} 条记忆 · 覆盖 **{len(agg)}** 个 ISS · "
        f"由 scripts/issue_index.py 机械生成，**勿手改**",
        "> 每条 ISS 的引用来源（哪些 memory）用 python -m scripts.issue_index --refs <ISS> 查；"
        "--json 的 refs 字段给的是机器读形态。",
        "> 叙述（症状/根因/教训/上游追踪）见 Hindsight 心智模型 mm-issue-ledger，"
        "它只写叙述，不承诺全量清单。",
        "",
    ]
    for st in order:
        ids = sorted(groups[st], key=lambda i: (agg[i]["last"] or "", i), reverse=True)
        lines.append(f"### {st}（{len(ids)} 条）")
        lines.append("")
        lines.append("| ISS | 记忆数 | 首见 | 最近 | 项目 | 线索（未验证） | 摘要 |")
        lines.append("|---|---|---|---|---|---|---|")
        for iss in ids:
            e = agg[iss]
            proj = ",".join(e["projects"]) or "—"
            summ = (e["summary"] or "—").replace("|", "\\|")
            lines.append(
                f"| {iss} | {e['count']} | {e['first'] or '—'} | {e['last'] or '—'} | "
                f"{proj} | {e['hint']} | {summ} |"
            )
        lines.append("")
    lines.append("> 「线索（未验证）」只说明正文里出现过哪些状态词，机械抽取、不作裁决。")
    lines.append("> 唯一裁决是 metadata.status（有则在上面的分组里）；没有就是「待判定」，不许猜。")
    return "\n".join(lines).rstrip() + "\n"


def build_json(agg: dict[str, dict], mem_count: int, generated_at: str) -> dict:
    """机读形态 —— GET /api/issues 的唯一数据源。"""
    def _row_key(item: tuple[str, dict]):
        iss, e = item
        st = e["status"]
        rank = STATUS_ORDER.index(st) if st in STATUS_ORDER else len(STATUS_ORDER)
        return (rank, e["last"] or "", iss)

    rows = []
    for iss, e in sorted(agg.items(), key=_row_key):
        rows.append({
            "id": iss,
            "status": e["status"],
            "count": e["count"],
            "first": e["first"] or "",
            "last": e["last"] or "",
            "projects": list(e["projects"]),
            "summary": e["summary"] or "",
            "hint": e["hint"],
        })
    # 组内 last 倒序：先按 (rank, last 升序, id) 排完，再把每个 status 组内反转。
    by_rank: dict[int, list[dict]] = {}
    for r in rows:
        st = r["status"]
        rank = STATUS_ORDER.index(st) if st in STATUS_ORDER else len(STATUS_ORDER)
        by_rank.setdefault(rank, []).append(r)
    rows = []
    for rank in sorted(by_rank):
        group = by_rank[rank]
        group.reverse()
        rows.extend(group)

    proj_total: dict[str, int] = {}
    proj_open: dict[str, int] = {}
    for e in agg.values():
        for p in e["projects"]:
            proj_total[p] = proj_total.get(p, 0) + 1
            if e["status"] == "open":
                proj_open[p] = proj_open.get(p, 0) + 1
    by_project = [
        {"project": p, "total": proj_total[p], "open": proj_open.get(p, 0)}
        for p in sorted(proj_total, key=lambda x: (-proj_total[x], x))
    ]

    by_status: dict[str, int] = {}
    for e in agg.values():
        by_status[e["status"]] = by_status.get(e["status"], 0) + 1

    return {
        "generated_at": generated_at,
        "memories": mem_count,
        "iss_total": len(agg),
        "by_status": {st: by_status[st] for st in STATUS_ORDER if st in by_status},
        "by_status_extra": {st: by_status[st] for st in sorted(by_status)
                            if st not in STATUS_ORDER},
        "by_project": by_project,
        "rows": rows,
        "refs": {k: agg[k]["refs"] for k in sorted(agg)},
        "source": "scripts/issue_index.py --write-json（机械生成，勿手改）",
    }


def _replace_with_retry(tmp: str, target: str, attempts: int = 5) -> None:
    """os.replace 原子替换；Windows 上目标被读者打开时短暂重试。

    Windows 的 os.replace 在目标文件有打开的读句柄时会 PermissionError；端点/CLI
    可能并发读同一份索引 ⇒ 最多重试 5 次（约 0.5s），失败再抛。Linux 容器第一次即成功。
    """
    for i in range(attempts):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if os.name != "nt" or i == attempts - 1:
                raise
            time.sleep(0.05 * (i + 1))


def write_json_atomic(payload: dict, path: str) -> None:
    """原子写 JSON（tmp + os.replace）—— 读者永远看不到半份文件。"""
    target = os.path.abspath(path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".issue-index-", suffix=".json.tmp",
                               dir=os.path.dirname(target))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        _replace_with_retry(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_text_atomic(body: str, path: str) -> None:
    target = os.path.abspath(path)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
        _replace_with_retry(tmp, target)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def generated_at_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_generated_at(value) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def needs_refresh(path: str | None = None, *, now: datetime | None = None,
                  interval_seconds: int = REFRESH_INTERVAL_SECONDS) -> bool:
    """文件缺失 / 解析失败 / generated_at 超过 interval ⇒ True。

    now 可注入（测试）；默认 UTC now。未来时间戳（时钟漂移）按 0 处理，不反复刷新。
    """
    p = path or index_json_path()
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return True
    if not isinstance(data, dict):
        return True
    ts = parse_generated_at(data.get("generated_at"))
    if ts is None:
        return True
    now = now or datetime.now(timezone.utc)
    age = (now - ts).total_seconds()
    if age < -FUTURE_TOLERANCE_SECONDS:
        # 未来时间戳（时钟回拨/写坏）不当作"刚生成" —— 否则会冻结刷新。
        return True
    return max(0.0, age) >= interval_seconds


def _append_refresh_log(path: str, generated_at: str, payload: dict,
                        source: str = "service") -> None:
    """刷新留痕（append-only，一行一次）。写失败只 warning，不影响索引写出。

    source: scheduler（容器 6h 调度）/ cli（手动 --write-json）/ service（直接调 refresh_index）。
    """
    line = (
        f"{generated_at_now()} source={source} generated_at={generated_at} "
        f"iss_total={payload.get('iss_total')} memories={payload.get('memories')}\n"
    )
    try:
        target = os.path.abspath(path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
    except OSError as e:
        logger.warning("issue index refresh log write failed: %s", e)


def refresh_index(*, json_path: str | None = None, md_path: str | None = None,
                  log_path: str | None = None, log_source: str = "service",
                  api_base: str | None = None, bank: str | None = None,
                  write_md: bool = False, generated_at: str | None = None) -> dict:
    """抓 Hindsight → 聚合 → 原子写 JSON（可选 md + append-only 刷新日志）。

    日志是**机械证据**：容器内调度每 6h 成功刷新一次就追加一行，供事后核
    "generated_at 什么时候真的前进了"（不再依赖 docker logs / 实现者观察）。
    """
    mems = fetch_all_issue_memories(api_base=api_base, bank=bank)
    agg = aggregate(mems)
    gen = generated_at or generated_at_now()
    payload = build_json(agg, len(mems), gen)
    write_json_atomic(payload, json_path or index_json_path())
    if write_md:
        write_text_atomic(render(agg, len(mems), gen), md_path or index_md_path())
    _append_refresh_log(log_path or index_refresh_log_path(), gen, payload, source=log_source)
    return payload


def maybe_refresh_index(*, json_path: str | None = None, now: datetime | None = None,
                        interval_seconds: int = REFRESH_INTERVAL_SECONDS,
                        log_source: str = "scheduler", **kwargs) -> dict | None:
    """给容器内调度用：只在过期/缺失时刷新；新鲜时零网络请求。"""
    path = json_path or index_json_path()
    if not needs_refresh(path, now=now, interval_seconds=interval_seconds):
        return None
    return refresh_index(json_path=path, log_source=log_source, **kwargs)
