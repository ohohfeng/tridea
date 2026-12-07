#!/usr/bin/env python
"""谱系完整性**只读**校验 —— 把「删数据前先查子引用」变成**软件能力**（防复发）。

## 为什么存在（卡 fd8aa1e9 的根因）

E86 那轮授权清理删探针节点时，验收只查了「脏节点 = 0」，**没有查有没有别人指着它** ⇒
全库留下**一个悬空父**（b35c3da4.parent_id = ca611971，而 ca611971 已被删除）⇒
主线尾部 **42 个节点静默掉出主线**，/api/lineage/branches 的 unassigned_mainline_count
从 **0 变 41**，直到下一轮审计才被发现。

⇒ 教训不是「下次记得查」，而是：这类检查必须在手术前后都能**一条命令跑**，
并且**有违规就必须非零退出**（「全部通过」式的假绿比不查更坏）。

## 检查项

| # | 检查 | 判据 |
|---|---|---|
| ① | **悬空父** | 任何节点的 parent_id 非空却指向**不存在的节点** ⇒ 违规（逐条给出 node id / 期望 / 实际） |
| ② | **unassigned_mainline_count** | 与 GET /api/lineage/branches **同口径**（直接复用 app.api.lineage.compute_branches，不另写第二份判据）⇒ **必须为 0**（后端注释原文：大于 0 即说明分类有漏洞） |
| ③ | **主线链头 / 段自洽** | 每棵树的**主线段数 == 主线链头数**，且每个主线节点**恰好**从某个链头可达（不可达 = 环 / 断链；可达两次 = 多父） |
| ④ | **覆盖守恒**（§6.1 A1） | Σ branch.node_count + mainline_count + unassigned == 节点总数 |
| ⑤ | **占位/夹具文本残留** | 扫 lineage_nodes.note 与 tasks.completed_note：**同一字符连续重复 >= 12 次且占文本 >= 60%** ⇒ 违规（阈值取"占比"是为了不误报文档/代码块里的缩进与分隔线）。现场：卡 6a7d4f68 的夹具产物在 cline2api 页面显示成一串「丙」 |
| 统计 | **空标题 + 长 note**（**仅 --verbose**） | title 空/纯空白 且 note >= 80 字符 —— **形态统计，不是缺陷判据**：生产 200/246 命中，「title 空、正文在 note 里」是本系统常态（节点由卡驱动）。默认不打印、不进 json、不影响退出码；保留它只为将来「标签回退加长度上限」的渲染修复提供影响面 |

## 用法（**只读**，绝不写库）

    # 直连库（只读打开：file:...?mode=ro；缺省 = $TRIDEA_DB_PATH 或 backend/tridea.db）
    python -m scripts.check_lineage_integrity --db <path>
    # 走 API（生产 8010 就是这条路；只发 GET）
    python -m scripts.check_lineage_integrity --url http://127.0.0.1:8010

- --json：机读（可直接贴进卡 / 报告）
- **退出码**：0 = 全绿；1 = **有违规**；2 = 用法 / IO 错（fail-loud，不把「跑不起来」当成「通过」）

## 与删除类操作的纪律（MANAGEMENT §三.2）

**任何「删数据」（清理节点 / 项目归档 / 授权删行）之前跑一次、之后复跑一次**；
判据是 **悬空父 0 且 unassigned 0**。删前跑是「手术前知道基线」，删后跑是「确认没留下断链」。
"""


from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.api.lineage import compute_branches  # noqa: E402  （复用端点判据，不另造第二份）

EXIT_OK = 0
EXIT_VIOLATION = 1
EXIT_USAGE = 2

#: lineage_nodes 里参与判定的列（与 app/api/lineage.py::_node_dict 同集合）
_NODE_COLUMNS = (
    "id", "node_type", "source_ref", "project_id", "root_id", "parent_id",
    "title", "actor", "note", "branch_label", "depth", "is_mainline", "status",
    "merged_from", "created_at",
)

#: 占位/夹具文本判据（卡 fd8aa1e9 之后的老板实报：cline2api 页面上出现「丙丙丙…」）
#: 命中 = **同一字符连续重复 >= 12 次** 且 **该串占文本 >= 60%**；
#: 后者是关键：正常文档/代码块里的缩进、分隔线（如 6 个连字符）占比低 ⇒ 不误报。
_PLACEHOLDER_RUN_MIN = 12
_PLACEHOLDER_SHARE_MIN = 0.6
#: 「空标题 + 长 note」的**形态统计**阈值（节点标签会回退成整段正文的最小长度）。
#: ⚠️ **这是形态统计，不是缺陷判据**（Lead 2026-10-01 裁决）：生产 200/246 命中 —— 「节点 title
#: 为空、正文写在 note 里」在本系统是**常态**（节点由卡驱动），报出来会把真信号淹掉。
#: ⇒ 只在 --verbose 打印；**真缺陷由第 5 项「占位/夹具文本残留」承载**。
#: 保留它有价值：将来做「标签回退加长度上限」那个渲染修复时，这条统计给出影响面。
_EMPTY_TITLE_NOTE_MIN = 80


def _as_merged_from(raw) -> list:
    """JsonList 列可能是 JSON 文本 / NULL / 已解析的 list —— 一律归一成 list。"""
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return raw
    try:
        v = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


def _node_row_to_dict(row) -> dict:
    d = {k: row[k] for k in _NODE_COLUMNS}
    d["is_mainline"] = bool(d["is_mainline"])
    d["depth"] = int(d["depth"] or 0)
    d["merged_from"] = _as_merged_from(d["merged_from"])
    return d


def load_nodes_from_db(db_path: str):
    """只读打开 SQLite（URI mode=ro）→ (节点 dict 列表, task_id→status)。"""
    if not Path(db_path).exists():
        raise FileNotFoundError("数据库不存在：" + str(db_path))
    con = sqlite3.connect("file:" + Path(db_path).as_posix() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT " + ", ".join(_NODE_COLUMNS) + " FROM lineage_nodes").fetchall()
        nodes = [_node_row_to_dict(r) for r in rows]
        # 占位文本扫描源（只读）：节点 note + 已完成卡的 completed_note
        placeholders = {
            "lineage_nodes": [{"id": r["id"], "note": r["note"]} for r in rows],
            "tasks": [
                {"id": tid, "completed_note": cn}
                for tid, cn in con.execute(
                    "SELECT id, completed_note FROM tasks "
                    "WHERE completed_note IS NOT NULL AND completed_note != ''"
                ).fetchall()
            ],
        }
        refs = [n["source_ref"] for n in nodes if n["node_type"] == "complete" and n["source_ref"]]
        task_status = {}
        if refs:
            q = ",".join("?" * len(refs))
            task_status = {
                tid: st
                for tid, st in con.execute("SELECT id, status FROM tasks WHERE id IN (" + q + ")", refs).fetchall()
            }
    finally:
        con.close()
    return nodes, task_status, placeholders


def load_from_api(base_url: str):
    """走 API（**只发 GET**）：节点取 /api/lineage/tree。

    ⚠️ 本模式拿不到 task_status（那只影响 complete 节点的 terminal 判定与分支收敛统计），
    **不影响**本脚本四条判据：悬空父 / unassigned / 段自洽 / 覆盖守恒都不看它。
    """
    import httpx

    # ⚠️ trust_env=False：**本机已知陷阱** —— DSH 的 pwsh/子进程会把 no_proxy 还原成含
    #    `[::1]` 的值，httpx 0.28.1 构造客户端时就崩（InvalidURL: Invalid port: ':1]'）。
    #    本脚本只连本地只读端点，直接不吃环境代理最省事（否则要 export no_proxy=127.0.0.1,localhost）。
    with httpx.Client(base_url=base_url.rstrip("/"), timeout=30, trust_env=False) as c:
        r = c.get("/api/lineage/tree")
        r.raise_for_status()
        nodes = [dict(n) for n in (r.json().get("nodes") or [])]
    for n in nodes:
        n["merged_from"] = _as_merged_from(n.get("merged_from"))
        n["is_mainline"] = bool(n.get("is_mainline"))
        n["depth"] = int(n.get("depth") or 0)
    placeholders = {"lineage_nodes": [{"id": n["id"], "note": n.get("note")} for n in nodes], "tasks": []}
    # tasks.completed_note：分页只读扫一遍（size 上限由服务端夹；扫多少如实报，不假装全量）
    scanned = 0
    with httpx.Client(base_url=base_url.rstrip("/"), timeout=30, trust_env=False) as c:
        for page in range(1, 6):
            r = c.get("/api/tasks", params={"size": 200, "page": page})
            if r.status_code != 200:
                break
            items = r.json().get("items") or []
            if not items:
                break
            for it in items:
                scanned += 1
                if it.get("completed_note"):
                    placeholders["tasks"].append({"id": it["id"], "completed_note": it["completed_note"]})
            if len(items) < 200:
                break
    placeholders["tasks_scanned"] = scanned
    return nodes, {}, placeholders


def check_dangling_parents(nodes) -> list:
    """① 悬空父：parent_id 有值但节点不存在。"""
    ids = {n["id"] for n in nodes}
    out = []
    for n in nodes:
        pid = n.get("parent_id")
        if pid and pid not in ids:
            out.append({
                "node_id": n["id"],
                "parent_id": pid,
                "expected": "存在的父节点",
                "actual": "父节点不存在（已被删除 / 从未存在）",
            })
    return out


def _longest_run_and_share(text: str):
    """最长「同一字符连续重复」的长度与其占文本的比例。"""
    best = 0
    cur = 0
    prev = None
    for ch in text:
        if ch == prev:
            cur += 1
        else:
            prev = ch
            cur = 1
        if cur > best:
            best = cur
    n = len(text)
    return best, (best / n if n else 0.0)


def check_placeholder_text(placeholders) -> list:
    """①bis 占位/夹具文本残留（**违规**）：lineage_nodes.note 与 tasks.completed_note。

    现场（老板 2026-10-01 实报）：卡 6a7d4f68「#10 生产实测夹具（跑完即 drop）」的
    lineage_complete 产物留在 cline2api 项目里，note 是 2000 个「丙」；该节点 title 为空 ⇒
    谱系页把它整串当标题画出来。三处同源（tasks.completed_note / lineage_nodes.note /
    activity_log 两条 note），本脚本扫前两处（activity_log 归 §7 记录面）。
    """
    out = []
    for table, col in (("lineage_nodes", "note"), ("tasks", "completed_note")):
        for r in placeholders.get(table, []):
            text = (r.get(col) or "")
            if not text.strip():
                continue
            run, share = _longest_run_and_share(text)
            if run >= _PLACEHOLDER_RUN_MIN and share >= _PLACEHOLDER_SHARE_MIN:
                out.append({
                    "table": table,
                    "column": col,
                    "id": r.get("id"),
                    "run": run,
                    "share": round(share, 3),
                    "length": len(text),
                    "head": text[:40],
                    "expected": "真实内容",
                    "actual": "疑似占位/夹具填充文本（同一字符连续重复 " + str(run) + " 次，占 " + str(round(share * 100)) + "%）",
                })
    return out


def check_empty_title_long_note(nodes) -> list:
    """**形态统计**（既不是违规、默认也不打印）：title 空/纯空白 且 note 长度 >= 80 的节点。

    ⚠️ 为什么降为 --verbose（Lead 2026-10-01 裁决）：生产 **200/246** 命中 —— 「节点 title 为空、
    正文在 note 里」是**本系统的常态**（节点由卡驱动），把它当信号报出来 = 告警疲劳，
    真缺陷（占位/夹具残留）会被淹。**保留统计**是为了将来做「标签回退加长度上限」的渲染
    修复时能给出影响面（那时它才是判据）。
    """
    out = []
    for n in nodes:
        title = (n.get("title") or "").strip()
        note = n.get("note") or ""
        if not title and len(note) >= _EMPTY_TITLE_NOTE_MIN:
            out.append({
                "node_id": n["id"],
                "note_length": len(note),
                "head": note[:40],
                "hint": "title 为空 ⇒ 画布会把 note 当标签显示（LineagePage 标签回退），建议补 title",
            })
    return out


def check_mainline_segments(nodes) -> dict:
    """③ 主线链头 / 段自洽：段数 == 链头数，且每个主线节点恰好从某个链头可达。"""
    mainline_ids = {n["id"] for n in nodes if n.get("is_mainline")}
    children = {}
    for n in nodes:
        pid = n.get("parent_id")
        if pid and n["id"] in mainline_ids and pid in mainline_ids:
            children.setdefault(pid, []).append(n["id"])

    heads = []
    for n in nodes:
        if not n.get("is_mainline"):
            continue
        pid = n.get("parent_id")
        if not pid or pid not in mainline_ids:
            heads.append(n["id"])

    visited = {}
    cycles = []
    for h in heads:
        stack = [h]
        seen_local = set()
        while stack:
            cur = stack.pop()
            if cur in seen_local:
                cycles.append(cur)
                continue
            seen_local.add(cur)
            visited[cur] = visited.get(cur, 0) + 1
            stack.extend(children.get(cur, []))

    unreachable = sorted(mainline_ids - set(visited))
    multi = sorted(k for k, v in visited.items() if v > 1)
    violations = []
    for nid in unreachable:
        violations.append({"node_id": nid, "expected": "从某个主线链头可达", "actual": "不可达（断链或环）"})
    for nid in multi:
        violations.append({"node_id": nid, "expected": "只被一个链头可达", "actual": "被 " + str(visited[nid]) + " 条路径可达（多父 / 钻石）"})
    for nid in cycles:
        violations.append({"node_id": nid, "expected": "无环", "actual": "遍历中出现环"})
    return {
        "mainline_nodes": len(mainline_ids),
        "chain_heads": len(heads),
        "segments": len(heads),
        "head_ids": heads,
        "unreachable": unreachable,
        "multi_reached": multi,
        "cycles": cycles,
        "violations": violations,
    }


def run_checks(nodes, task_status, placeholders=None) -> dict:
    """检查项（含覆盖守恒恒等式 / 占位残留）+ 告警（空标题长 note）。"""
    placeholders = placeholders or {}
    dangling = check_dangling_parents(nodes)
    placeholders_hits = check_placeholder_text(placeholders)
    empty_title = check_empty_title_long_note(nodes)
    branches = compute_branches(nodes, task_status)
    totals = branches["totals"]
    unassigned = totals["unassigned_mainline_count"]
    seg = check_mainline_segments(nodes)
    branches_sum = sum(b["node_count"] for b in branches["branches"])
    conservation_ok = branches_sum + totals["mainline_count"] + unassigned == len(nodes)

    return {
        "nodes": len(nodes),
        "checks": {
            "dangling_parents": {"ok": not dangling, "count": len(dangling), "items": dangling},
            "unassigned_mainline_count": {
                "ok": unassigned == 0,
                "value": unassigned,
                "hint": "大于 0 = 分类有漏洞（非主线却归不进任何分支）：多为 parent 链断了 / 悬空",
            },
            "mainline_segments": dict({"ok": not seg["violations"]}, **seg),
            "placeholder_text": {
                "ok": not placeholders_hits,
                "count": len(placeholders_hits),
                "items": placeholders_hits,
                "rule": "同一字符连续重复 >= " + str(_PLACEHOLDER_RUN_MIN)
                        + " 次且占文本 >= " + str(int(_PLACEHOLDER_SHARE_MIN * 100)) + "%",
                "scanned": {
                    "lineage_nodes.note": len(placeholders.get("lineage_nodes", [])),
                    "tasks.completed_note": len(placeholders.get("tasks", [])),
                    "tasks_scanned": placeholders.get("tasks_scanned"),
                },
            },
            "coverage_conservation": {
                "ok": conservation_ok,
                "formula": "Sigma branch.node_count + mainline_count + unassigned == nodes",
                "branches_sum": branches_sum,
                "mainline_count": totals["mainline_count"],
                "unassigned": unassigned,
            },
        },
        "warnings": {
            "empty_title_long_note": {
                "count": len(empty_title),
                "items": empty_title,
                "threshold": _EMPTY_TITLE_NOTE_MIN,
            },
        },
        "totals_from_api_semantics": totals,
    }


def format_human(result, source, verbose: bool = False) -> str:
    c = result["checks"]
    lines = []
    lines.append("谱系完整性校验（只读） · " + source + " · " + result["generated_at"])
    lines.append("节点总数：" + str(result["nodes"]))
    lines.append("")
    def mark(ok):
        return "OK  " if ok else "FAIL"
    lines.append("[" + mark(c["dangling_parents"]["ok"]) + "] (1) 悬空父：" + str(c["dangling_parents"]["count"]) + " 个（期望 0）")
    for it in c["dangling_parents"]["items"]:
        lines.append("       - node " + it["node_id"] + " -> parent_id " + it["parent_id"] + "（" + it["actual"] + "）")
    u = c["unassigned_mainline_count"]
    lines.append("[" + mark(u["ok"]) + "] (2) unassigned_mainline_count（与 /api/lineage/branches 同口径）：" + str(u["value"]) + "（期望 0）")
    if not u["ok"]:
        lines.append("       - " + u["hint"])
    s = c["mainline_segments"]
    lines.append(
        "[" + mark(s["ok"]) + "] (3) 主线段自洽：主线节点 " + str(s["mainline_nodes"])
        + " / 链头 " + str(s["chain_heads"]) + " / 段数 " + str(s["segments"])
    )
    for it in s["violations"][:20]:
        lines.append("       - node " + it["node_id"] + "：期望 " + it["expected"] + "，实际 " + it["actual"])
    cc = c["coverage_conservation"]
    lines.append(
        "[" + mark(cc["ok"]) + "] (4) 覆盖守恒：Sigma 分支 " + str(cc["branches_sum"])
        + " + 主线 " + str(cc["mainline_count"]) + " + unassigned " + str(cc["unassigned"])
        + " == 节点 " + str(result["nodes"])
    )
    ph = c["placeholder_text"]
    lines.append(
        "[" + mark(ph["ok"]) + "] (5) 占位/夹具文本残留：" + str(ph["count"]) + " 处（期望 0）"
        + " · 规则 " + ph["rule"]
        + " · 已扫 " + str(ph["scanned"]["lineage_nodes.note"]) + " 条节点 note / "
        + str(ph["scanned"]["tasks.completed_note"]) + " 条卡 completed_note"
        + ("（API 模式共扫 " + str(ph["scanned"]["tasks_scanned"]) + " 张卡）" if ph["scanned"].get("tasks_scanned") is not None else "")
    )
    for it in ph["items"][:20]:
        lines.append(
            "       - " + it["table"] + "." + it["column"] + " id=" + str(it["id"])
            + "（" + it["actual"] + "；前 40 字：" + it["head"] + "）"
        )
    lines.append("")
    if verbose:
        w = result.get("warnings", {}).get("empty_title_long_note",
                                           {"count": 0, "items": [], "threshold": _EMPTY_TITLE_NOTE_MIN})
        lines.append(
            "形态统计（--verbose；**不是缺陷判据** —— title 为空、正文在 note 里是本系统常态）："
            "空标题 + 长 note " + str(w["count"]) + " 个（note >= " + str(w["threshold"]) + " 字符）"
        )
        for it in w["items"][:20]:
            lines.append(
                "       - node " + it["node_id"] + "（note " + str(it["note_length"]) + " 字符；前 40 字：" + it["head"] + "）"
            )
        lines.append("")
    bad = [k for k, v in c.items() if not v["ok"]]
    if bad:
        lines.append("结论：**有违规**（" + str(len(bad)) + " 项：" + ", ".join(bad) + "）⇒ 退出码 1。")
        lines.append("处置：删数据类操作**不得继续**；先查清是谁的引用被删（本轮 fd8aa1e9 即此形态），修复后复跑本脚本。")
    else:
        lines.append("结论：全绿（悬空父 0 / unassigned 0 / 段自洽 / 守恒成立）。")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="check_lineage_integrity",
        description="谱系完整性只读校验（悬空父 / unassigned / 主线段自洽 / 覆盖守恒）。有违规 => 退出码非 0。",
    )
    src = p.add_mutually_exclusive_group(required=False)
    src.add_argument("--db", default=None, help="SQLite 路径（只读打开）。缺省：TRIDEA_DB_PATH 或 backend/tridea.db")
    src.add_argument("--url", default=None, help="API 基址（只发 GET），如 http://127.0.0.1:8010")
    p.add_argument("--json", action="store_true", dest="as_json", help="机读输出（可直接贴卡）")
    p.add_argument("--verbose", action="store_true",
                   help="额外打印形态统计（空标题 + 长 note）。默认不打印：它是常态、不是缺陷")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.url:
            nodes, task_status, placeholders = load_from_api(args.url)
            source = "API " + args.url
        else:
            db_path = args.db or os.environ.get("TRIDEA_DB_PATH") or str(BACKEND_ROOT / "tridea.db")
            nodes, task_status, placeholders = load_nodes_from_db(db_path)
            source = "DB " + str(db_path) + "（只读 mode=ro）"
    except FileNotFoundError as e:
        print("用法/IO 错误：" + str(e), file=sys.stderr)
        return EXIT_USAGE
    except Exception as e:  # noqa: BLE001 —— fail-loud：跑不起来 != 通过
        print("读取失败（" + type(e).__name__ + ": " + str(e) + "）—— 注意：**不能**把「跑不起来」当成「通过」", file=sys.stderr)
        return EXIT_USAGE

    result = run_checks(nodes, task_status, placeholders)
    result["source"] = source
    result["generated_at"] = datetime.now(timezone.utc).isoformat()
    bad = [k for k, v in result["checks"].items() if not v["ok"]]
    result["ok"] = not bad
    result["violations"] = bad

    if not args.verbose:
        # 形态统计默认不出现在输出与 json 里（它不是违规面的一部分，也不是缺陷判据）
        result.pop("warnings", None)

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_human(result, source, verbose=args.verbose))
    return EXIT_OK if not bad else EXIT_VIOLATION


if __name__ == "__main__":
    raise SystemExit(main())
