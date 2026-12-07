"""**线上指针** ⇄ 活体现测（卡 49e4ce38 的 T-4 / X6）。

## 为什么需要它（样本 X6）

`AGENTS.md` 的交接节长期写着「容器 `411879d7188b` / bundle `index-CkpeNtF7.js`」，
而线上早已换了几轮（容器 10-01 还被重建过）。**读者按它行动 = 按过期指针行动**。

## 它检查什么

  只认**声明了"这是现测"的那一段**（`AGENTS.md` 里带「现测快照」字样的行）。
  同一文件里的其它指针（`411879d7188b` / `index-DD49AVuz.js` …）**是历史留档** ——
  普查**故意不判它们**：把留档也判红 = 制造噪音 = 最后没人看（本卡的口径）。

  三项**可现测**（不一致 ⇒ **红**）：
    · 容器 id（短 12 位）：`docker inspect tridea --format '{{.Id}}'`
    · 镜像 id（短 12 位）：`docker inspect tridea --format '{{.Image}}'`
    · 线上 bundle：`docker exec tridea ls /app/frontend/dist/assets/`

  一项**当前不可现测**（**如实报"判不了"，不静默跳过**）：
    · **迁移号**：容器里没有任何**只读端点**暴露 `schema_migrations`；
      要拿它只能直连库（违反 `rules/contract.md §2`）⇒ 本检查器把它列为
      @@UNCHECKABLE@@ 并建议修法（`/api/health` 增 `schema_version` 字段）。

## 退出码

    0   OK（三项一致）；  1   有不一致（**有差异**）；  2   校验不了（docker 不可用 / 找不到快照段）

## 用法

    cd backend
    ./.venv-p1/Scripts/python.exe -m scripts.verify_live_pointers
    ./.venv-p1/Scripts/python.exe -m scripts.verify_live_pointers --json
    ./.venv-p1/Scripts/python.exe -m scripts.verify_live_pointers --self-test
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_CANNOT_VERIFY = 2

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
AGENTS_MD = REPO_ROOT / "AGENTS.md"
CONTAINER = "tridea"

#: 只认「现测快照」那一行（其余指针是历史留档，故意不判）。
SNAPSHOT_MARKER = "现测快照"
RE_CONTAINER = re.compile(r"容器\s*\*{0,2}`([0-9a-f]{6,64})`")
RE_IMAGE = re.compile(r"镜像\s*\*{0,2}`([0-9a-f]{6,64})`")
RE_BUNDLE_JS = re.compile(r"`(index-[A-Za-z0-9_-]+\.js)`")
RE_BUNDLE_CSS = re.compile(r"`(index-[A-Za-z0-9_-]+\.css)`")


def parse_claims(text: str) -> dict:
    """从文档里抽「现测快照」那一行的**声称值**。找不到 ⇒ 返回空 dict。"""
    for line in text.splitlines():
        if SNAPSHOT_MARKER not in line:
            continue
        m_c = RE_CONTAINER.search(line)
        m_i = RE_IMAGE.search(line)
        m_j = RE_BUNDLE_JS.search(line)
        m_s = RE_BUNDLE_CSS.search(line)
        if not (m_c and m_i and m_j and m_s):
            continue
        return {
            "container": m_c.group(1),
            "image": m_i.group(1),
            "bundle_js": m_j.group(1),
            "bundle_css": m_s.group(1),
            "line": line.strip()[:200],
        }
    return {}


def _docker(*args: str) -> tuple[int, str]:
    try:
        p = subprocess.run(["docker", *args], text=True, capture_output=True,
                           check=False, timeout=60)
        return p.returncode, (p.stdout or "").strip()
    except Exception as exc:  # noqa: BLE001
        return 99, "%s: %s" % (type(exc).__name__, exc)


def live() -> tuple[dict | None, str]:
    """读活体指针；读不到 ⇒ (None, 原因)。"""
    rc, out = _docker("inspect", CONTAINER, "--format", "{{.Id}} {{.Image}}")
    if rc != 0:
        return None, "docker inspect 失败（rc=%d）：%s" % (rc, out[:200])
    parts = out.split()
    if len(parts) != 2:
        return None, "docker inspect 输出形态异常：%r" % out[:200]
    cid, iid = parts[0].replace("sha256:", "")[:12], parts[1].replace("sha256:", "")[:12]
    rc2, names = _docker("exec", CONTAINER, "ls", "/app/frontend/dist/assets/")
    if rc2 != 0:
        return None, "docker exec ls 失败（rc=%d）：%s" % (rc2, names[:200])
    js = sorted(n.strip() for n in names.splitlines() if n.strip().startswith("index-") and n.strip().endswith(".js"))
    css = sorted(n.strip() for n in names.splitlines() if n.strip().startswith("index-") and n.strip().endswith(".css"))
    return {
        "container": cid,
        "image": iid,
        "bundle_js": js[0] if js else None,
        "bundle_css": css[0] if css else None,
        "bundle_js_all": js,
        "bundle_css_all": css,
    }, ""


def verify(claims: dict, actual: dict) -> tuple[int, dict]:
    if not claims:
        return EXIT_CANNOT_VERIFY, {"error": "文档里找不到「%s」段 —— 校验不了" % SNAPSHOT_MARKER}
    diffs = []
    for k, label in (("container", "容器 id"), ("image", "镜像 id"),
                     ("bundle_js", "bundle .js"), ("bundle_css", "bundle .css")):
        c, a = claims.get(k), actual.get(k)
        if c is None or a is None:
            diffs.append({"field": label, "claimed": c, "actual": a, "why": "一侧缺失（判不了）"})
        elif not (str(a).startswith(str(c)) or str(c).startswith(str(a))):
            diffs.append({"field": label, "claimed": c, "actual": a, "why": "不一致"})
    uncheckable = [{
        "field": "迁移号",
        "why": "容器内无只读端点暴露 schema_migrations；取它只能直连库（违反 contract §2）",
        "fix": "在 /api/health 增一个 schema_version 字段（只读、无凭据面），本项即可纳入普查",
    }]
    return (EXIT_DIFF if diffs else EXIT_OK), {
        "ok": not diffs,
        "claimed": claims,
        "actual": actual,
        "diff_count": len(diffs),
        "diffs": diffs,
        "uncheckable": uncheckable,
    }


def self_test() -> int:
    print("=== self-test ===")
    good_claims = {"container": "b2c28b1f54", "image": "001995b004a5",
                   "bundle_js": "index-BFrYAqZT.js", "bundle_css": "index-Cm0K55-6.css"}
    good_actual = dict(good_claims, bundle_js_all=[], bundle_css_all=[])
    rc1, rep1 = verify(good_claims, good_actual)
    print("[1/3] 一致: exit=%d diff=%d" % (rc1, rep1.get("diff_count", -1)))
    bad = dict(good_claims, bundle_js="index-WRONGNAME.js")
    rc2, rep2 = verify(bad, good_actual)
    print("[2/3] 故意改错 bundle 名: exit=%d diff=%d" % (rc2, rep2.get("diff_count", -1)))
    bad2 = dict(good_claims, container="deadbeef0000")
    rc3, rep3 = verify(bad2, good_actual)
    print("[3/3] 故意改错容器 id: exit=%d diff=%d" % (rc3, rep3.get("diff_count", -1)))
    ok = (rc1 == EXIT_OK and rc2 == EXIT_DIFF and rc3 == EXIT_DIFF
          and rep2.get("diff_count") == 1 and rep3.get("diff_count") == 1)
    # 文档侧解析也要自测（否则"解析不到"会被当成"校验不了"而静默）
    text = "· **2026-10-01 现测快照**：容器 **`b2c28b1f54`**（重建）、镜像 **`001995b004a5`**（未变）、bundle **`index-BFrYAqZT.js`** + **`index-Cm0K55-6.css`**（相同）。"
    parsed = parse_claims(text)
    if not parsed or parsed.get("container") != "b2c28b1f54":
        print("  !! 解析器自测失败：%r" % (parsed,))
        return EXIT_DIFF
    print("self-test OK —— 解析可用、改错任一项都会红")
    return EXIT_OK if ok else EXIT_DIFF


def main() -> int:
    ap = argparse.ArgumentParser(description="线上指针 ⇄ 活体现测（只读）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not AGENTS_MD.exists():
        print("!! 校验不了：找不到 %s" % AGENTS_MD)
        return EXIT_CANNOT_VERIFY
    claims = parse_claims(AGENTS_MD.read_text(encoding="utf-8", errors="replace"))
    actual, why = live()
    if actual is None:
        print("!! 校验不了：%s（不算通过）" % why)
        return EXIT_CANNOT_VERIFY
    rc, payload = verify(claims, actual)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("线上指针 ⇄ 活体（容器 %s）" % CONTAINER)
        for k, label in (("container", "容器 id"), ("image", "镜像 id"),
                         ("bundle_js", "bundle.js"), ("bundle_css", "bundle.css")):
            print("  %-10s 文档=%s  活体=%s" % (label, claims.get(k), actual.get(k)))
        for d in payload.get("diffs", []):
            print("  ✗ %s 不一致：文档 %s / 活体 %s" % (d["field"], d["claimed"], d["actual"]))
        for u in payload.get("uncheckable", []):
            print("  ⚠ %s **判不了**：%s" % (u["field"], u["why"]))
            print("      修法：%s" % u["fix"])
        print("  结论：%s" % ("0 差异 ✓（迁移号除外，见上）" if not payload.get("diffs")
                              else "**有差异**（%d 项）" % payload.get("diff_count", 0)))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
