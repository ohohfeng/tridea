#!/usr/bin/env python3
"""issue 全量机械索引生成器（tridea 自有；一次性命令，不是守护进程）。

生成器实现已迁入 app/services/issue_index.py（容器 6h 调度复用同一份逻辑）。
本文件只做 CLI 参数与退出码，保持来源脚本的兼容口径：

    python -m scripts.issue_index                # 生成/覆盖 issue-index.md
    python -m scripts.issue_index --json         # 只打摘要（stdout）
    python -m scripts.issue_index --write-json   # 额外写机读 JSON（GET /api/issues 的数据源；
                                                  #  并 append 一行 source=cli 到 refresh.log）
    python -m scripts.issue_index --check        # 与磁盘对比；漂移 exit 1 且不覆盖
    python -m scripts.issue_index --refs <ISS>   # 列出该 ISS 的全部引用来源

容器内手动重建（默认落 /data 卷；env TRIDEA_ISSUE_INDEX 可覆盖 JSON 路径）：

    python -m scripts.issue_index --write-json

（默认落点由 app/services/issue_index.py 的 index_json_path()/index_md_path() 决定：
  容器 /data、宿主机 backend/data —— 与 GET /api/issues 同源，不再各写一份常量。）

退出码：
    0 成功（--check 时：无漂移）｜1 --check 漂移（不写盘）｜2 --refs 没找到/前缀不唯一
    3 API 失败（不写半份文件）｜4 写盘失败｜5 自检失败（摘要列出现 ISS-）
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

# 允许 python scripts/issue_index.py 直接跑（不必 python -m）
BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.services import issue_index as svc  # noqa: E402

# 默认落点与端点/调度**同源**：容器 /data、宿主机 backend/data。
# 不要再自带 DATA_DIR 常量 —— 2026-10-26 复核 B3：脚本默认写 /app/backend/data，
# 而 API 读 /data，照前端提示跑 --write-json（不给路径）会写错地方、索引照旧过期。
DEFAULT_OUT = os.environ.get("ISSUE_INDEX_OUT") or svc.index_md_path()
DEFAULT_JSON_OUT = os.environ.get("ISSUE_INDEX_JSON_OUT") or svc.index_json_path()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="issue 全量机械索引（一次性命令）")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--write-json", dest="write_json", nargs="?", const=DEFAULT_JSON_OUT,
                    default=None, metavar="PATH",
                    help="额外写一份机读 JSON（GET /api/issues 的数据源）。"
                         "不带值 = 默认 %(const)s；与 --json 可同用（stdout 摘要不变）")
    ap.add_argument("--check", action="store_true",
                    help="与磁盘现有文件对比；漂移 exit 1 且不覆盖")
    ap.add_argument("--refs", default=None, metavar="ISS",
                    help="只列出该 ISS 的全部引用来源（memory id + 日期 + 摘要 + metadata.status）")
    ap.add_argument("--api-base", default=None,
                    help="Hindsight API base（默认按容器/宿主机自动选；env HINDSIGHT_API_BASE 覆盖）")
    ap.add_argument("--bank", default=None, help="Hindsight bank（默认 example-user）")
    args = ap.parse_args(argv)

    try:
        mems = svc.fetch_all_issue_memories(api_base=args.api_base, bank=args.bank)
    except Exception as e:
        print(f"[err] 读取记忆失败，未写任何文件：{type(e).__name__}: {e}", file=sys.stderr)
        return 3

    agg = svc.aggregate(mems)

    if args.refs:
        iss = args.refs.strip()
        e = agg.get(iss)
        if e is None:
            cands = [k for k in agg if k.startswith(iss)]
            if len(cands) == 1:
                iss, e = cands[0], agg[cands[0]]
            elif not cands:
                print(f"[refs] 没有这个 ISS：{iss!r}（当前共 {len(agg)} 个编号）", file=sys.stderr)
                return 2
            else:
                print(f"[refs] 前缀 {iss!r} 命中 {len(cands)} 个，请给更长的：", file=sys.stderr)
                for c in cands[:10]:
                    print(f"        {c}", file=sys.stderr)
                return 2
        print(f"# {iss}（{e['status']}）· 记忆数 {e['count']} · "
              f"首见 {e['first'] or '—'} · 最近 {e['last'] or '—'}")
        print(f"# 项目：{','.join(e['projects']) or '—'}")
        print(f"{'memory id':<38} {'日期':<12} {'md.status':<10} 摘要")
        for r in e["ref_detail"]:
            print(f"{str(r['id']):<38} {str(r['day'] or '—'):<12} "
                  f"{str(r['status'] or '—'):<10} {r['text']}")
        return 0

    generated_at = svc.generated_at_now()
    body = svc.render(agg, len(mems), generated_at)
    bad = svc._assert_no_iss_in_summary(body)
    if bad:
        print(f"[err] 自检失败：摘要列仍出现 ISS-（{len(bad)} 行），拒绝写出。样例：", file=sys.stderr)
        for b in bad[:3]:
            print(f"       {b}", file=sys.stderr)
        return 5

    comparable = re.sub(r"^> 生成时间：.*$", "> 生成时间：<ignored>", body, flags=re.M)

    summary = {
        "memories": len(mems),
        "iss_total": len(agg),
        "by_status": {st: sum(1 for v in agg.values() if v["status"] == st) for st in svc.STATUS_ORDER
                      if any(v["status"] == st for v in agg.values())},
        "conflicts": [k for k, v in agg.items() if v["status"] == "冲突"],
        "refs": {k: agg[k]["refs"] for k in sorted(agg)},
    }

    if args.check:
        try:
            old = open(args.out, encoding="utf-8").read()
        except FileNotFoundError:
            print(f"[check] 目标不存在：{args.out} ⇒ 视为漂移（先跑一次生成）", file=sys.stderr)
            return 1
        old_c = re.sub(r"^> 生成时间：.*$", "> 生成时间：<ignored>", old, flags=re.M)
        bad_old = svc._assert_no_iss_in_summary(old)
        if bad_old:
            print(f"[check] 摘要列出现 ISS-（{len(bad_old)} 行）⇒ 视为不合格（未覆盖）", file=sys.stderr)
            for b in bad_old[:3]:
                print(f"        {b}", file=sys.stderr)
            return 1
        if old_c != comparable:
            print(f"[check] 漂移：{args.out} 与当前记忆库不一致（未覆盖，先人工确认再重生成）",
                  file=sys.stderr)
            return 1
        print(f"[check] 无漂移：{args.out}（{summary['iss_total']} 个 ISS）")
        return 0

    payload = svc.build_json(agg, len(mems), generated_at)

    if args.as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if args.write_json:
            try:
                svc.write_json_atomic(payload, args.write_json)
            except Exception as e:
                print(f"[err] JSON 写盘失败：{type(e).__name__}: {e}", file=sys.stderr)
                return 4
            svc._append_refresh_log(
                svc.index_refresh_log_path(), generated_at, payload, source="cli"
            )
        return 0

    if args.write_json:
        try:
            svc.write_json_atomic(payload, args.write_json)
        except Exception as e:
            print(f"[err] JSON 写盘失败：{type(e).__name__}: {e}", file=sys.stderr)
            return 4
        svc._append_refresh_log(
            svc.index_refresh_log_path(), generated_at, payload, source="cli"
        )
        print(f"[ok] {args.write_json}｜机读 JSON 已写（{len(agg)} 个 ISS / "
              f"{len(mems)} 条记忆）")

    try:
        svc.write_text_atomic(body, args.out)
    except Exception as e:
        print(f"[err] 写盘失败：{type(e).__name__}: {e}", file=sys.stderr)
        return 4

    print(f"[ok] {args.out}｜{summary['memories']} 条记忆 → {summary['iss_total']} 个 ISS")
    for st, n in summary["by_status"].items():
        print(f"     {st}: {n}")
    if summary["conflicts"]:
        print(f"     ⚠️ 状态冲突（同 ISS 多条不同 status）：{summary['conflicts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
