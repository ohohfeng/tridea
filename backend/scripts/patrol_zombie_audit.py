#!/usr/bin/env python
"""僵尸卡只读巡检 —— 把「做完没结 / 卡在 doing 没人动」变成一条命令跑出来的信号。

## 为什么存在（2026-10-27/28「卡做完了但状态没结」根因治理）

实测现场：项目 AI-ops 里 7 张 qoder2api 功能卡 2026-10-20 同批创建、当天就写下了
「已实现并上线 / 已改并验证 / 待用户验收」（含镜像 tag / go test / UI T2 证据），
但状态一直停在 doing，直到 2026-10-28 才被人工发现 —— 卡面上其实早就写着做完了。
同类旧账：2026-10-27 的 39 张 inbox 里 17 张 latest 是 note/update（note 不改状态）。

根因不是「AI 忘了」，而是系统不提醒：
  · 手工状态机：note 永远不改状态，done 要人主动敲；
  · done 有硬闸（checked_by/check_method）⇒「知道做完了」不等于「能结算」；
  · 没有「待验收」状态，也没有 closeout/巡检；
  · 项目只是标签、步骤能力未接 ⇒ 批量工作没有汇总视图。

⇒ 本脚本只做四件可机械判定的事（全部只读，绝不改状态）：
  A. doing 且 > 阈值小时无 activity（默认 6h，可配）；
  B. inbox 且 latest note 有完成证据（实现完成 / 交付完成 / 已上线 / 已部署 /
     待验收 / commit 等关键词）；
  C. done 且 checked_by 为空（完成未复核；总数取 /api/tasks/stats 全库口径）；
  D. doing 且 steps 全 done ⇒ awaiting_acceptance（批次待验收，**从 A 中剔除**）。

## 用法（只读）

    python -m scripts.patrol_zombie_audit                       # 默认 http://127.0.0.1:8010
    python -m scripts.patrol_zombie_audit --base-url http://127.0.0.1:8010
    python -m scripts.patrol_zombie_audit --threshold-hours 12 --json
    python -m scripts.patrol_zombie_audit --fixture board.json  # 离线/测试夹具

- 输出硬上限 2048 字节（人类与 --json 同一上限；超了先截样例、计数不截）。
- 退出码：0 = 跑完（有/无候选都算跑完）；2 = 用法/IO 失败（「跑不起来」绝不冒充「没有」）。
- 不做：不改状态、不写库、不写 activity、不调任何非 GET 端点。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from typing import Any

DEFAULT_BASE_URL = os.environ.get("TRIDEA_BASE_URL") or "http://127.0.0.1:8010"
DEFAULT_THRESHOLD_HOURS = 6.0
OUTPUT_LIMIT_BYTES = 2048

#: B 类「完成证据」关键词 —— 只做文本提示，不是自动判定（是否完成仍由人看卡）。
EVIDENCE_WORDS = (
    "实现完成", "交付完成", "已实现并上线", "已改并验证", "已修复并上线",
    "已上线", "已部署", "待验收", "已修", "结案", "commit",
)

EXIT_OK = 0
EXIT_USAGE = 2


def _parse_ts(value: str) -> datetime:
    """API 时间统一按 UTC 解析（Z 或无时区后缀都当 UTC）。"""
    raw = (value or "").strip().replace("Z", "")
    if not raw:
        raise ValueError("empty timestamp")
    dt = datetime.fromisoformat(raw[:26])
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _get_json(base_url: str, path: str) -> Any:
    url = base_url.rstrip("/") + path
    req = urllib.request.Request(url, method="GET")  # 只读：方法写死 GET
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - 本机显式基址
        return json.loads(resp.read().decode("utf-8"))


def load_live(base_url: str) -> dict[str, Any]:
    """从运行中的 tridea 拉三张清单 + 每卡最新 activity + 全库统计（全部只读 GET）。"""
    stats = _get_json(base_url, "/api/tasks/stats")
    doing = _get_json(base_url, "/api/tasks?status=doing&size=200")["items"]
    inbox = _get_json(base_url, "/api/tasks?status=inbox&size=200")["items"]
    done_unchecked = _get_json(base_url, "/api/tasks?status=done&unchecked=true&size=20")["items"]
    ids = [t["id"] for t in doing + inbox]
    latest: dict[str, Any] = {}
    if ids:
        latest = _get_json(base_url, "/api/activity/latest?task_ids=" + ",".join(ids)).get("items", {})
    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stats": stats,
        "doing": doing,
        "inbox": inbox,
        "done_unchecked": done_unchecked,
        "latest": latest,
    }


def load_fixture(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    for key in ("stats", "doing", "inbox", "done_unchecked", "latest"):
        if key not in data:
            raise ValueError("fixture 缺键 %r（需要 stats/doing/inbox/done_unchecked/latest）" % key)
    data.setdefault("generated_at", "")
    return data


def classify(snapshot: dict[str, Any], *, now: datetime, threshold_hours: float) -> dict[str, Any]:
    """纯函数：输入快照（不修改）+ now/阈值，输出三类候选与全库计数。"""
    latest = snapshot.get("latest") or {}
    stale_doing: list[dict[str, Any]] = []
    awaiting_acceptance: list[dict[str, Any]] = []
    for t in snapshot.get("doing") or []:
        # 2026-10-28：批次卡 steps 全 done 仍在 doing = 等用户验收，**不是僵尸**。
        # 先判 D 类并 continue，确保它绝不计入 A（否则批次卡每天都会被自己催结）。
        steps = t.get("step_summary") or {}
        try:
            step_total = int(steps.get("total") or 0)
            step_done = int(steps.get("done") or 0)
        except (TypeError, ValueError):
            step_total = step_done = 0
        if step_total > 0 and step_done == step_total:
            awaiting_acceptance.append({
                "id": t["id"],
                "title": t.get("title") or "",
                "steps": "%d/%d" % (step_done, step_total),
                "suggestion": "批次待验收：保持 doing；用户验收后再 done（审计不催结）",
            })
            continue
        act = latest.get(t["id"])
        last_raw = (act or {}).get("created_at") or t.get("created_at") or ""
        try:
            last = _parse_ts(last_raw)
        except ValueError:
            continue
        hours = (now - last).total_seconds() / 3600.0
        if hours >= threshold_hours:
            stale_doing.append({
                "id": t["id"],
                "title": t.get("title") or "",
                "last_activity_at": last.strftime("%Y-%m-%dT%H:%MZ"),
                "hours": round(hours, 1),
                "suggestion": "先看 task log：已完成 ⇒ done（带复核凭据）；未完成 ⇒ planned/drop 或写清下一步",
            })

    inbox_evidence: list[dict[str, Any]] = []
    for t in snapshot.get("inbox") or []:
        act = latest.get(t["id"]) or {}
        note = act.get("note") or ""
        if act.get("action") not in ("note", "update") or not note:
            continue
        hit = [w for w in EVIDENCE_WORDS if w in note]
        if hit:
            inbox_evidence.append({
                "id": t["id"],
                "title": t.get("title") or "",
                "latest_action": act.get("action"),
                "latest_at": (act.get("created_at") or "")[:16].replace("T", " "),
                "matched": hit,
                "suggestion": "note 不改状态：核实后 claim→done（带复核凭据），或退回 planned",
            })

    done_unchecked_items = [
        {"id": t["id"], "title": t.get("title") or "", "completed_at": (t.get("completed_at") or "")[:16].replace("T", " ")}
        for t in snapshot.get("done_unchecked") or []
    ]
    done_total = int(((snapshot.get("stats") or {}).get("unchecked_done") or {}).get("total") or len(done_unchecked_items))

    stale_doing.sort(key=lambda x: -x["hours"])
    awaiting_acceptance.sort(key=lambda x: x["id"])
    return {
        "read_only": True,
        "generated_at": snapshot.get("generated_at") or now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "threshold_hours": threshold_hours,
        "counts": {
            "doing_stale": len(stale_doing),
            "inbox_completion_evidence": len(inbox_evidence),
            "done_unchecked": done_total,
            "awaiting_acceptance": len(awaiting_acceptance),
        },
        "items": {
            "doing_stale": stale_doing,
            "inbox_completion_evidence": inbox_evidence,
            "done_unchecked": done_unchecked_items,
            "awaiting_acceptance": awaiting_acceptance,
        },
        "notes": [
            "只读扫描：不改状态、不写库、不写 activity",
            "C 类 done_unchecked 是全库统计（/api/tasks/stats），items 只列前 20 个样例",
            "D 类 awaiting_acceptance（steps 全 done 的 doing）已从 doing_stale 剔除，不是僵尸",
        ],
    }


def _shrink_to_limit(result: dict[str, Any], render, limit: int = OUTPUT_LIMIT_BYTES):
    """保留计数、逐步截样例，直到渲染结果 <= limit 字节。返回 (text, result)。"""
    keys = list(result["items"].keys())
    truncated = {k: 0 for k in keys}
    while True:
        # ⚠️ truncated 必须参与渲染（它会在末尾多一行说明）—— 先写再量，否则量的是
        # 「没有说明行」的那一版，加上说明行就会重新超限（实测 2109B > 2048B）。
        result["truncated"] = truncated
        text = render(result)
        if len(text.encode("utf-8")) <= limit:
            return text, result
        moved = False
        for k in keys:
            if result["items"][k]:
                result["items"][k].pop()
                truncated[k] += 1
                moved = True
                break
        if not moved:  # 连摘要都已超限（不应发生）—— 兜底截断，绝不静默失败
            raw = render(result)
            return raw.encode("utf-8")[: limit - 20].decode("utf-8", "ignore") + "\n[truncated]\n", result


def render_json(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def render_human(result: dict[str, Any]) -> str:
    c = result["counts"]
    lines = [
        "[zombie-audit] %s · 阈值 %.1fh · 只读（不改状态）" % (result["generated_at"], result["threshold_hours"]),
        "A doing>阈值 无 activity：%d" % c["doing_stale"],
    ]
    for it in result["items"]["doing_stale"]:
        lines.append("  - %s %s｜最后动态 %s（%.1fh）｜%s" % (
            it["id"][:8], (it["title"] or "")[:38], it["last_activity_at"], it["hours"], it["suggestion"]))
    lines.append("B inbox 有完成证据：%d" % c["inbox_completion_evidence"])
    for it in result["items"]["inbox_completion_evidence"]:
        lines.append("  - %s %s｜%s %s｜命中 %s｜%s" % (
            it["id"][:8], (it["title"] or "")[:34], it["latest_action"], it["latest_at"], "/".join(it["matched"]), it["suggestion"]))
    lines.append("C done 未复核（全库）：%d（样例 %d 条）" % (c["done_unchecked"], len(result["items"]["done_unchecked"])))
    for it in result["items"]["done_unchecked"]:
        lines.append("  - %s %s｜completed %s" % (it["id"][:8], (it["title"] or "")[:40], it["completed_at"]))
    lines.append("D doing 但 steps 全 done（批次待验收）：%d" % c["awaiting_acceptance"])
    for it in result["items"]["awaiting_acceptance"]:
        lines.append("  - %s %s｜steps %s｜%s" % (
            it["id"][:8], (it["title"] or "")[:44], it["steps"], it["suggestion"]))
    trunc = result.get("truncated") or {}
    if any(trunc.values()):
        lines.append("（摘要 ≤2KB，已截样例：%s；计数不截）" % ", ".join("%s-%d" % (k, v) for k, v in trunc.items() if v))
    else:
        lines.append("（摘要 ≤2KB；无截断）")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="patrol_zombie_audit", description="僵尸卡只读巡检（doing 无 activity / inbox 有完成证据 / done 未复核 / 批次待验收）")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL, help="tridea API 基址（只发 GET），默认 $TRIDEA_BASE_URL 或 http://127.0.0.1:8010")
    p.add_argument("--threshold-hours", type=float, default=DEFAULT_THRESHOLD_HOURS, help="doing 多久无 activity 算僵尸（默认 6）")
    p.add_argument("--json", action="store_true", dest="as_json", help="机读输出（同样 <=2048 字节）")
    p.add_argument("--fixture", default=None, help="离线快照 JSON（测试/复盘用；给了就不访问网络）")
    p.add_argument("--now", default=None, help="把 now 固定为 ISO 时间（可复跑；默认取当前 UTC）")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.threshold_hours < 0:
        print("用法错误：--threshold-hours 不能为负", file=sys.stderr)
        return EXIT_USAGE
    try:
        snapshot = load_fixture(args.fixture) if args.fixture else load_live(args.base_url)
        now = _parse_ts(args.now) if args.now else datetime.now(timezone.utc)
        result = classify(snapshot, now=now, threshold_hours=args.threshold_hours)
        text, _ = _shrink_to_limit(result, render_json if args.as_json else render_human)
    except Exception as exc:  # noqa: BLE001 - fail-loud：跑不起来 != 没有候选
        print("巡检失败（%s: %s）—— 不能把「跑不起来」当成「没有僵尸卡」" % (type(exc).__name__, exc), file=sys.stderr)
        return EXIT_USAGE
    sys.stdout.write(text)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
