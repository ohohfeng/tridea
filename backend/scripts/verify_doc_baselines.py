"""文档里的 **pytest 基线** ⇄ 实测收集数（卡 49e4ce38 的 T-4 / X5）。

## 为什么需要它（样本 X5）

手册里写过「`pytest` 全绿只增不减（**现 217+**）」，而当时的真实收集数早已远高于此。
后果不是"数字难看"，而是：**"只增不减"这句话失去了比较对象** ——
后来的每一份报告都引用一个不同的数（585 / 1008 / 1034 / 1076 / 1093…），
谁也无法据此判定"这次是不是漏跑了测试"。

## 它检查两件事（都会红）

  C1 **裸数字**：文档里出现"基线型"的 pytest 数字，但**同行/同段没有日期**（`YYYY-MM-DD`）
     也没有「截至 / 历史」这类**显式时效标记** ⇒ **红**。
     理由：一个不带时刻的数字，读的人无法判断它是今天测的还是半年前测的。
  C2 **基线倒退**：文档里写了「**≥ N（截至 DATE）**」而**实测收集数 < N** ⇒ **红**。
     这是"只增不减"唯一可机械化的那一半。

## 退出码（与 verify_deploy_parity / verify_doc_cli_commands 同款）

    0   OK
    1   发现裸数字 或 基线倒退（**有差异**）
    2   校验不了（扫不到文档 / pytest 跑不起来）—— **不算通过**

## 用法

    cd backend
    ./.venv-p1/Scripts/python.exe -m scripts.verify_doc_baselines
    ./.venv-p1/Scripts/python.exe -m scripts.verify_doc_baselines --json
    ./.venv-p1/Scripts/python.exe -m scripts.verify_doc_baselines --self-test
    ./.venv-p1/Scripts/python.exe -m scripts.verify_doc_baselines --collected 1093   # 跳过实测（自检/离线用）

## 它**不**做什么

  · 不改文档；· 不跑全量测试（只 `--collect-only`，约 6 秒）；· 不判"测试是不是真的都过了"。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_CANNOT_VERIFY = 2

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent

#: 默认要扫的文档：**agent 会读的那几份**（不是全部 docs —— 任务单/历史报告里的数字是留档）。
DOCS = (
    REPO_ROOT / "AGENTS.md",
    REPO_ROOT / "docs" / "agent" / "MANAGEMENT.md",
    REPO_ROOT / "docs" / "agent" / "SKILL.md",
)

#: 「基线型数字」的行特征：提到 pytest 且带一个 ≥2 位的数字（collected / + / "现 N"）。
BASELINE_LINE_RE = re.compile(r"pytest", re.I)
NUMBER_RE = re.compile(r"\b(\d{2,5})\s*(?:collected|\+)?")
#: 时效标记：日期 或 显式时效词。
DATED_RE = re.compile(r"20\d\d-\d\d-\d\d")
TIMELINESS_WORDS = ("截至", "历史", "已清零", "留档", "会过期", "别抄死数")
#: **基线槽位**里的那个数字：`pytest` 之后 60 字内的第一个数字（或 `N collected`）。
#: 为什么不能拿"整行最大数字"当基线（实测踩到）：`AGENTS.md:5` 那一行同时含
#: `585`（真基线）、`961d5e0`（提交号）、`518/536`（正文里的更正数）——
#: 用 max() 会得到 961，于是"585 明显偏低"这件事**永远查不出来**（假绿）。
CLAIM_RE = re.compile(r"pytest[^0-9\n]{0,60}?(\d{2,5})", re.I)
COLLECTED_RE = re.compile(r"(\d{2,5})\s*collected", re.I)

#: 「≥ N（截至 DATE）」形态。
LOWER_BOUND_RE = re.compile(r"≥\s*(\d{2,5})\s*[（(]?\s*截至\s*(20\d\d-\d\d-\d\d)")


def _collected_count() -> int | None:
    """跑 `pytest --collect-only -q` 并按 node id 行求和（`-qq` 会吞摘要行，故数行）。"""
    py = sys.executable
    for cand in (BACKEND_ROOT / ".venv-p1" / "Scripts" / "python.exe",
                 BACKEND_ROOT / ".venv-p1" / "bin" / "python"):
        if cand.exists():
            py = str(cand)
            break
    try:
        # ⚠️ **必须带 `-p no:warnings`**：否则警告摘要会混进 stdout，且其中
        #     `  app\\schemas\\note.py:75: PydanticDeprecated...` 这类行与"按文件计数行"
        #     **形状完全相同**（见下方长注释）。带与不带实测差 107（1235 vs 1128）。
        p = subprocess.run([py, "-m", "pytest", "--collect-only", "-q", "-p", "no:warnings"],
                           cwd=BACKEND_ROOT, text=True, capture_output=True,
                           check=False, timeout=600)
    except Exception:  # noqa: BLE001
        return None
    # ⚠️ 实测（pytest 9）：`--collect-only -q` 输出的是**按文件的计数**
    #     `tests/test_x.py: 7`（不是 node id 列表，也不是"共 N 个"摘要行）。
    #     别用 `::` 计数 —— 那会恒得 0，然后被误判成"跑不起来"（我第一次就是这么错的）。
    #
    # ⚠️⚠️ **卡 d50be7be 复核轮（2026-10-01）抓到的假数**：本函数原先把**所有**形如
    #      `<path>.py: <n>` 的行都算进来，而**警告摘要行也是这个形状**：
    #          `  app\\config.py:26: PydanticDeprecatedSince20: ...`  ← 被算成 26 个测试
    #          `  app\\schemas\\combo.py:6: PydanticDeprecatedSince20: ...` ← 算成 6 个
    #          `  app\\schemas\\note.py:75: PydanticDeprecatedSince20: ...`  ← 算成 75 个
    #      ⇒ 实测 **1235**，而真实收集数是 **1128**（差 **107** = 26+6+75）。
    #      这个数被写进报告当"基线"，而"只增不减"的比较对象因此**整体偏高**——
    #      正是本脚本自己要防的那类病（数字失去比较对象），只不过这次是它自己造的。
    #      为什么现在才暴露：警告条数随**依赖/模型类**变化，只在有 Deprecation 警告时出现。
    #
    # 修法两条（都必要）：
    #   ① **排除 `app/` 路径**：本函数数的是**测试**收集数，`app/` 下的行不可能是测试计数行；
    #   ② **行必须以 `tests/` 开头**（去空白后），进一步收紧。
    #      保留原有的"按文件计数行求和"口径（不改口径本身，只把噪声行剔掉）。
    total = 0
    per_file: dict[str, int] = {}
    for ln in (p.stdout or "").splitlines():
        s = ln.strip()
        if not s.startswith("tests"):        # ① 只认测试路径（`tests/...` 或 `tests\\...`）
            continue
        m = re.match(r"^(\S+\.py):\s*(\d+)\s*$", s)
        if m:
            per_file[m.group(1)] = int(m.group(2))
    if per_file:
        return sum(per_file.values())
    # 兜底：老版本/别的 reporter 会给 node id 行
    n = sum(1 for ln in (p.stdout or "").splitlines() if "::" in ln)
    return n or None


#: 「这不是当前值」的措辞（带这些词的数字**允许**低于实测 —— 它们在讲历史）。
NOT_CURRENT_WORDS = ("≥", ">=", "历史", "留档", "已清零", "曾经", "当时", "回落到", "旧")


def understated_line(r: dict) -> bool:
    """该行是否已明确声明「这不是当前基线」。"""
    return any(w in (r.get("excerpt") or "") for w in NOT_CURRENT_WORDS)


def scan_docs(docs=DOCS) -> list[dict]:
    """扫文档，找出「基线型数字」的行，并判定它是否带时效标记。"""
    out: list[dict] = []
    for md in docs:
        if not md.exists():
            continue
        for lineno, line in enumerate(md.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if not BASELINE_LINE_RE.search(line):
                continue
            # ⚠️ 先把**日期**抠掉再抽数字（实测踩到）：`2026-09-23` 里的 `2026` 会被
            #    `\b\d{2,5}\b` 抓成一个"基线数字"，于是 max(nums)=2026 ⇒ C3 永不触发（假绿）。
            line_wo_dates = DATED_RE.sub(" ", line)
            nums = [int(m.group(1)) for m in NUMBER_RE.finditer(line_wo_dates) if int(m.group(1)) >= 100]
            if not nums:
                continue
            m_claim = CLAIM_RE.search(line_wo_dates) or COLLECTED_RE.search(line_wo_dates)
            claim = int(m_claim.group(1)) if m_claim else None
            dated = bool(DATED_RE.search(line)) or any(w in line for w in TIMELINESS_WORDS)
            lb = LOWER_BOUND_RE.search(line)
            try:
                where = md.relative_to(REPO_ROOT).as_posix()
            except ValueError:   # 仓外/临时目录（自检用）—— relative_to 会抛，别让它炸
                where = md.name
            out.append({
                "where": "%s:%d" % (where, lineno),
                "nums": nums,
                "claim": claim,
                "dated": dated,
                "lower_bound": int(lb.group(1)) if lb else None,
                "bound_date": lb.group(2) if lb else None,
                "excerpt": line.strip()[:160],
            })
    return out


def verify(*, collected: int | None, docs=DOCS) -> tuple[int, dict]:
    rows = scan_docs(docs)
    if not rows:
        return EXIT_CANNOT_VERIFY, {"error": "扫不到任何 pytest 基线行（文档缺失？）—— 校验不了"}
    # C1 只对"**确实声称了一个基线数字**"的行生效（claim 非空）—— 否则会误伤
    # "写法是 ≥ 上一次"这类**教怎么写**的行。
    bare = [r for r in rows if r["claim"] is not None and not r["dated"]]
    regressions = []
    understated = []
    if collected is not None:
        for r in rows:
            if r["lower_bound"] is not None and collected < r["lower_bound"]:
                regressions.append({**r, "collected": collected})
            # C3（2026-10-01 加）：**数字明显低于实测**、且**没有用 ≥ / 历史类措辞**说明它不是当前值
            # ⇒ 红。为什么 C1 拦不住它：那一行**因为别的原因带了日期**（例如同行的 HEAD 日期），
            # 于是被判「有时效标记」—— 但读者看到的仍是一个**看起来像当前基线**的小数字。
            if (r["claim"] is not None and not understated_line(r)
                    and r["claim"] * 1.5 < collected):
                understated.append({**r, "collected": collected})
    bad = bool(bare or regressions or understated)
    return (EXIT_DIFF if bad else EXIT_OK), {
        "ok": not bad,
        "collected_actual": collected,
        "scanned_lines": len(rows),
        "bare_count": len(bare),
        "bare": bare,
        "regression_count": len(regressions),
        "regressions": regressions,
        "understated_count": len(understated),
        "understated": understated,
    }


def self_test() -> int:
    print("=== self-test ===")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ok_md = root / "ok.md"
        bad_md = root / "bad.md"
        ok_md.write_text("- **测试基线**：`pytest` ≥ 100（截至 2026-10-01）\n", encoding="utf-8")
        bad_md.write_text("- **测试基线**：`pytest` 585 collected / exit 0\n", encoding="utf-8")
        rc_ok, rep_ok = verify(collected=9999, docs=(ok_md,))
        rc_bad, rep_bad = verify(collected=9999, docs=(bad_md,))
        rc_reg, rep_reg = verify(collected=50, docs=(ok_md,))
        print("[1/3] 带时刻的基线: exit=%d bare=%d" % (rc_ok, rep_ok.get("bare_count", -1)))
        print("[2/3] 裸数字基线  : exit=%d bare=%d" % (rc_bad, rep_bad.get("bare_count", -1)))
        print("[3/3] 基线倒退    : exit=%d regressions=%d" % (rc_reg, rep_reg.get("regression_count", -1)))
        if rc_ok != EXIT_OK or rc_bad != EXIT_DIFF or rep_bad.get("bare_count") != 1:
            print("  !! 绿态或裸数字红态不符预期")
            return EXIT_DIFF
        if rc_reg != EXIT_DIFF or rep_reg.get("regression_count") != 1:
            print("  !! 基线倒退本应变红")
            return EXIT_DIFF
    print("self-test OK —— 绿态可信、裸数字与倒退都可红")
    return EXIT_OK


def main() -> int:
    ap = argparse.ArgumentParser(description="文档 pytest 基线 ⇄ 实测收集数（只读、只报告）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--collected", type=int, default=None, help="跳过实测，直接给收集数（自检/离线）")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    collected = args.collected if args.collected is not None else _collected_count()
    if collected is None:
        print("!! 校验不了：pytest --collect-only 跑不起来（不算通过）")
        return EXIT_CANNOT_VERIFY
    rc, payload = verify(collected=collected)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        import datetime as _dt
        print("文档 pytest 基线 ⇄ 实测：实测收集数 = %d（取样 %s）"
              % (collected, _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        print("  扫到基线行 %d 条" % payload.get("scanned_lines", 0))
        for b in payload.get("bare", []):
            print("  ✗ 裸数字（无日期/无时效标记）：%s" % b["where"])
            print("      %s" % b["excerpt"])
        for r in payload.get("regressions", []):
            print("  ✗ 基线倒退：%s 声明 ≥%d（截至 %s），实测 %d"
                  % (r["where"], r["lower_bound"], r["bound_date"], r["collected"]))
        for r in payload.get("understated", []):
            print("  ✗ 数字明显低于实测：%s 写 %s，实测 %d，且未声明「不是当前值」"
                  % (r["where"], r["nums"], r["collected"]))
            print("      %s" % r["excerpt"])
        n = (payload.get("bare_count", 0) + payload.get("regression_count", 0)
             + payload.get("understated_count", 0))
        print("  结论：%s" % ("0 差异 ✓" if not n else "**有差异**（%d 处）" % n))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
