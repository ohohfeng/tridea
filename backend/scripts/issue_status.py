#!/usr/bin/env python3
"""issue 终态写入闸 —— M3 v2.1 §8.2「写前必做」的机械化实现。

## 为什么需要它

Hindsight 的 `retain` 是 **append-only、没有 upsert**：一次超时重投就多一份副本。
实测（2026-10-21）：6 条逻辑记录 → 17 条物理记录（**2.8× 放大**），其中 4 组重复、多出 11 条。

契约里写了「同 issue_id + 同 status 已存在 ⇒ 不写」，但**靠纪律执行不可靠**——
写这份脚本的人自己就在超时重投时没回头查。所以把判据做成唯一入口：

  1. 先按 `q=<ISS-id>` 查，按 `metadata.issue_id` **精确匹配**（q 是子串召回，会带进同源记忆）
  2. 若已存在同 `status` 的记录 ⇒ **跳过**（并打印已有 id，供人核对）
  3. 若状态不同 ⇒ 正常写入（这是合法的状态变更，不是重复）
  4. `--dry-run` 只查不写

## 用法

    cd backend
    ./.venv-p1/Scripts/python.exe -m scripts.issue_status \\
        --issue-id ISS-20261020-qoder-global-eof --status fixed \\
        --evidence "chat.go:46,95 包装为 *upstream.Error" \\
        --criterion "*.qoder.sh 出现 0 EOF 窗口" \\
        --project qoder2api-pool

    --dry-run   只查不写
    --json      机读输出
    --wait N    写入后最多等 N 秒确认 operation 完成（默认 0 = 不等）

## 退出码

    0  写入成功 / 因重复而跳过（都是"已达目的"）
    2  参数非法
    3  查询失败（连不上 / 非 200）—— **不会盲写**
    4  写入失败
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("HINDSIGHT_API_BASE", "http://127.0.0.1:8889").rstrip("/")
BANK = os.environ.get("HINDSIGHT_BANK", "example-user")

#: 建一个**不走系统代理**的 opener：本机 127.0.0.1 走代理会 502（本仓踩过）
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_ISS_RE = re.compile(r"^ISS-\d{8}-[a-z0-9][a-z0-9-]*$")
STATUSES = ("fixed", "wontfix", "open", "unknown")


def _req(method: str, path: str, params: dict | None = None, body: dict | None = None):
    url = f"{BASE}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _OPENER.open(req, timeout=40) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:  # 非 2xx：把 body 带出去便于排错
        try:
            payload = json.loads(e.read().decode("utf-8") or "{}")
        except Exception:
            payload = {"raw": "unreadable"}
        return e.code, payload
    except Exception as e:  # 连接失败等
        return 0, {"error": f"{type(e).__name__}: {e}"}


def find_existing(issue_id: str) -> list[dict]:
    """按 q 召回 → 按 metadata.issue_id **精确**过滤。返回带 status 的记录。

    B8（2026-10-26）：必须**翻页**到取尽。修前只取 limit=50 一页；同一 ISS 的记忆超过
    50 条时，同 status 的记录可能落在第二页 ⇒ 漏判重复 ⇒ 重复写入（正是本脚本要治的病）。

    ⚠️ 翻页有 **20 页硬上限**（200×20 = 4000 条候选）；单个 ISS 候选超过它时**静默截断**，
    会退化为"可能重复"的旧风险 —— 这是防 offset 失效时写库前无限循环的边界，不是无穷。
    """
    out: list[dict] = []
    off = 0
    page_size = 200
    # 硬上限：即使服务端忽略 offset（或对 q 返回恒定满页），也不能在写库前无限循环。
    # 20 页 = 4000 条，单个 ISS 的引用远到不了。
    max_pages = 20
    for _ in range(max_pages):
        status, data = _req(
            "GET",
            f"/v1/default/banks/{BANK}/memories/list",
            params={"q": issue_id, "limit": page_size, "offset": off},
        )
        if status != 200:
            raise RuntimeError(f"查询失败 HTTP {status}: {data}")
        items = data.get("items", []) or []
        for it in items:
            md = it.get("metadata") or {}
            if md.get("issue_id") == issue_id and md.get("status"):
                out.append({"id": it.get("id"), "status": md.get("status"), "date": it.get("date")})
        if len(items) < page_size:
            return out
        off += page_size
    return out


def compose(issue_id: str, status: str, evidence: str, criterion: str) -> str:
    """正文给人读；**机读字段在 metadata**（正文会被 retain 的 LLM 抽取重写，见 §8.1）。"""
    return (
        f"issue {issue_id} 终态记录：{status}。\n"
        f"凭据：{evidence}\n"
        f"翻案判据：{criterion}\n"
        f"（本条为权威记录；旧记录为历史。机读字段见 metadata.status。）"
    )


def write(issue_id: str, status: str, content: str, project: str, env: str, async_mode: bool):
    body = {
        "items": [
            {
                "content": content,
                "context": "problem-ledger",
                "tags": ["issue", env, f"project:{project}"],
                "metadata": {
                    "kind": "issue",
                    "issue_id": issue_id,
                    "status": status,
                    "evidence": "",
                    "criterion": "",
                },
            }
        ],
        # async=True：retain 可能跑几十秒，同步会撞 MCP/HTTP 超时（本仓已有 503 先例）
        "async": async_mode,
    }
    # metadata 的值必须是字符串（schema: additionalProperties string）
    body["items"][0]["metadata"]["evidence"] = content.split("凭据：", 1)[-1].split("\n", 1)[0]
    body["items"][0]["metadata"]["criterion"] = content.split("翻案判据：", 1)[-1].split("\n", 1)[0]
    status_code, data = _req("POST", f"/v1/default/banks/{BANK}/memories", body=body)
    if status_code not in (200, 201, 202):
        raise RuntimeError(f"写入失败 HTTP {status_code}: {data}")
    return data


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="issue 终态写入闸（M3 §8.2）")
    ap.add_argument("--issue-id", required=True)
    ap.add_argument("--status", required=True, choices=STATUSES)
    ap.add_argument("--evidence", required=True, help="可复现载体：commit / file:line / image tag / task id")
    ap.add_argument("--criterion", required=True, help="翻案判据：发生什么即视为本条作废")
    ap.add_argument("--project", default="tridea")
    ap.add_argument("--env", default="env:vm2")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--wait", type=int, default=0, help="写入后最多等 N 秒确认 operation")
    args = ap.parse_args(argv)

    if not _ISS_RE.match(args.issue_id):
        print(f"非法 issue id：{args.issue_id!r}（应形如 ISS-20261020-slug）", file=sys.stderr)
        return 2

    try:
        existing = find_existing(args.issue_id)
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 3

    same = [r for r in existing if r["status"] == args.status]
    result = {
        "issue_id": args.issue_id,
        "status": args.status,
        "existing": existing,
        "action": None,
        "detail": None,
    }

    if same:
        result["action"] = "skipped"
        result["detail"] = f"已存在同 status 记录 {[r['id'] for r in same]} ⇒ 不写（避免重复副本）"
    elif args.dry_run:
        result["action"] = "would-write"
        result["detail"] = f"现有状态 {sorted({r['status'] for r in existing}) or '无'} ⇒ 会写一条 {args.status}"
    else:
        content = compose(args.issue_id, args.status, args.evidence, args.criterion)
        try:
            data = write(args.issue_id, args.status, content, args.project, args.env, async_mode=True)
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            return 4
        result["action"] = "written"
        result["detail"] = data
        op = (data or {}).get("operation_id")
        if op and args.wait > 0:
            deadline = time.time() + args.wait
            while time.time() < deadline:
                st, od = _req("GET", f"/v1/default/banks/{BANK}/operations/{op}")
                if st == 200 and od.get("status") in ("completed", "failed"):
                    result["operation"] = {"id": op, "status": od.get("status"),
                                           "error": od.get("error_message")}
                    break
                time.sleep(3)

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"[{result['action']}] {args.issue_id} → {args.status}")
        if isinstance(result["detail"], str):
            print(f"  {result['detail']}")
        elif result["detail"]:
            print(f"  operation：{result['detail'].get('operation_id')}")
        if result.get("operation"):
            print(f"  operation 结果：{result['operation']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
