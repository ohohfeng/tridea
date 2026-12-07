"""Check documented tridea CLI group/subcommand calls against CLI --help, without modifying documents or calling business endpoints. Repository docs are selected by --root. External docs are opt-in through nonempty TRIDEA_SKILL_ROOT; a relative configured path is relative to --root. Report disabled/missing/scanned external state separately. Exit 0 means no unknown commands or stale exemptions; 1 means drift; 2 means verification could not run. --self-test exercises green, injected unknown-command and stale-exemption controls."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_CANNOT_VERIFY = 2

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent

#: 已知的命令组（CLI 顶层子命令）。只认这些，避免把「tridea 是…」之类误判成命令。
GROUPS = (
    "task", "project", "spec", "lineage", "insight", "note",
    "work", "agent", "skill", "policy", "search",
)

#: 形如 `tridea task ls` / `tridea lineage rejected`（只取前两级）。
CMD_RE = re.compile(r"\btridea\s+(" + "|".join(GROUPS) + r")\s+([a-z][a-z0-9_-]*)")


def _venv_python() -> str:
    for cand in (BACKEND_ROOT / ".venv-p1" / "Scripts" / "python.exe",
                 BACKEND_ROOT / ".venv-p1" / "bin" / "python"):
        if cand.exists():
            return str(cand)
    return sys.executable


def _run_help(python: str, *args: str) -> tuple[int, str]:
    """跑 `tridea <args> --help`，返回 (exit_code, 输出)。

    注：argparse 对**未知子命令**给 exit=2；对**合法**子命令给 exit=0。
    我们只用退出码判存在性 —— 不去解析文本（文本会随 argparse 版本变）。
    """
    try:
        p = subprocess.run(
            [python, "-m", "app.cli", *args, "--help"],
            cwd=BACKEND_ROOT, text=True, capture_output=True, check=False, timeout=60,
        )
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return 99, f"{type(exc).__name__}: {exc}"


def _collect_markdown(root: Path) -> tuple[list[Path], dict]:
    """Collect repository docs and an explicitly opted-in external directory.

    TRIDEA_SKILL_ROOT is read at invocation time. Unset/empty/whitespace disables
    external traversal; a relative configured path is relative to --root, never
    to the caller's current directory. The report contains state, not host paths.
    """
    root = Path(root).resolve()
    docs = root / "docs"
    files = sorted(p for p in docs.glob("**/*.md") if p.is_file()) if docs.is_dir() else []
    configured = os.environ.get("TRIDEA_SKILL_ROOT", "").strip()
    if not configured:
        return files, {"status": "disabled", "scanned_docs": 0}
    external = Path(configured).expanduser()
    if not external.is_absolute():
        external = root / external
    if not external.is_dir():
        return files, {"status": "missing", "scanned_docs": 0}
    extra = sorted(p for p in external.glob("**/*.md") if p.is_file())
    return list(dict.fromkeys(files + extra)), {"status": "scanned", "scanned_docs": len(extra)}


def _iter_markdown(root: Path) -> list[Path]:
    """仓内 docs/**；仅配置 TRIDEA_SKILL_ROOT 后加入仓外文档。"""
    return _collect_markdown(root)[0]


def _scan_docs(root: Path, *, files: list[Path] | None = None) -> dict[tuple[str, str], list[str]]:
    """扫 docs/ 与技能根下的 .md，返回 {(group, sub): [出现位置...]}。"""
    found: dict[tuple[str, str], list[str]] = {}
    if files is None:
        files = _iter_markdown(root)
    if not files:
        return found
    for md in files:
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in CMD_RE.finditer(line):
                key = (m.group(1), m.group(2))
                # 技能根在**仓外** ⇒ relative_to 会抛 ValueError（实测踩到）。
                # 策略：仓内用相对路径（简洁），仓外用「技能:<文件名>」标明来源
                # （不暴露绝对路径，报告更好读）。
                try:
                    where = md.relative_to(root).as_posix()
                except ValueError:
                    where = "skill:%s" % md.name
                found.setdefault(key, []).append("%s:%d" % (where, lineno))
    return found


def _stale_exemptions(found, valid, allow):
    """**豁免清单腐化检测**（2026-10-01 加，卡 49e4ce38 的 T-4）。

    为什么需要它：豁免是「已接受的差异」，但它**没有过期机制** ——
    一旦某条命令被实现（或被文档删掉），那一行豁免会**永远留着**，
    于是它从「记录一处已知差异」退化成「**静默掩盖将来的回归**」：
    命令后来又被删掉时，本检查器会安静地放过它（因为它还在豁免表里）。

    判据（两条，任一命中 ⇒ 该豁免已不需要，应删掉那一行）：
      ① 该命令**现在存在**（在真实子命令集里）；
      ② 文档里**已不再出现**该命令（扫不到 ⇒ 没有差异可接受）。
    """
    stale = []
    for key in sorted(allow):
        g, _, s = key.partition(".")
        if g in valid and s in valid[g]:
            stale.append({
                "exempt": key,
                "why": "该命令**已存在** ⇒ 豁免不再需要（删掉 scripts/doc-cli-ignore.txt 里那一行）",
            })
        elif (g, s) not in found:
            stale.append({
                "exempt": key,
                "why": "文档里**已不再出现**该命令 ⇒ 豁免不再需要（同上，删掉那一行）",
            })
    return stale

def verify(*, root: Path, allow: set[str]) -> tuple[int, dict]:
    root = Path(root).resolve()
    files, external = _collect_markdown(root)
    scan_state = {"external_docs": external, "scanned_docs": len(files)}
    python = _venv_python()
    found = _scan_docs(root, files=files)
    if not found:
        return EXIT_CANNOT_VERIFY, {**scan_state, "error": "待检文档中没有扫到任何 tridea <group> <sub> 调用"}

    # 先确认 CLI 本身可用（否则每个命令都会被判「不存在」，那就成了假红）
    rc, out = _run_help(python, "policy")
    if rc != 0:
        return EXIT_CANNOT_VERIFY, {
            **scan_state,
            "error": "CLI 不可用（tridea policy --help 退出码 %d）" % rc,
            "detail": out[:300],
        }

    # 逐 group 拿一次合法子命令集合（比逐个 (group,sub) 跑省事且更准）
    valid: dict[str, set[str]] = {}
    for g in GROUPS:
        rc, out = _run_help(python, g)
        if rc != 0:
            continue
        subs: set[str] = set()
        for m in re.finditer(r"\{([a-z0-9_,\s-]+)\}", out):
            for s in m.group(1).split(","):
                s = s.strip()
                if s:
                    subs.add(s)
        valid[g] = subs

    bad: list[dict] = []
    for (g, s), locs in sorted(found.items()):
        if f"{g}.{s}" in allow:
            continue
        if g not in valid:
            bad.append({"cmd": f"{g} {s}", "reason": "命令组无法取得子命令集", "where": locs})
            continue
        if s not in valid[g]:
            bad.append({
                "cmd": f"{g} {s}",
                "reason": "子命令不存在（该组实际有：%s）" % ", ".join(sorted(valid[g])),
                "where": locs,
            })

    # ⚠️ **扫不到文档 ≠ 没有差异**（实测踩到）：容器里只同步了 backend/，没有 docs/，
    # 于是扫描结果为空却报「0 差异 ✓」—— 那是最坏的一种假绿：**看起来通过，其实什么都没查**。
    # 与本仓铁律一致（「校验不了不算通过」，同 verify_deploy_parity 的 EXIT_CANNOT_VERIFY）。
    scanned = len(files)
    if scanned == 0:
        return EXIT_CANNOT_VERIFY, {
            "error": "扫不到任何待检文档（%s 下无 docs/*.md，技能根也不存在）—— 校验不了，不算通过" % root,
            "scanned_docs": 0,
            "hint": "容器内只有 backend/；本检查器要在**仓库根**跑（或其 --root 指向仓库根）",
        }

    # 豁免清单腐化（2026-10-01 加）：已不需要的豁免 ⇒ 也算差异，
    # 否则它会把将来的回归静默吃掉（本仓铁律：不会失败的自检比没有更危险）。
    stale = _stale_exemptions(found, valid, allow)
    rc = EXIT_DIFF if (bad or stale) else EXIT_OK
    payload = {
        **scan_state,
        "ok": not bad and not stale,
        "exit_code": rc,
        "scanned_docs": scanned,
        "distinct_commands": len(found),
        "unknown_count": len(bad),
        "unknown": bad,
        "stale_exemption_count": len(stale),
        "stale_exemptions": stale,
    }
    return rc, payload


def self_test(*, root: Path) -> int:
    """红/绿两态自检：先证明「当前仓是绿的」，再证明「注入一条假命令会变红」。

    ⚠️ 只证明一态的自检等于没自检 —— 一个永远红的检查会被忽略，
       一个永远绿的检查会给虚假的安全感（本仓铁律）。
    """
    print("=== self-test ===")
    # ⚠️ 必须与 main() 用**同一套豁免**，否则自检报的「绿态」与真实运行不一致 ——
    # 那本身就是一处假象（实测踩到：漏读 ignore 文件时 self-test 恒红，
    # 而正式运行其实是绿的）。
    ignore = _load_ignore(root)
    rc, rep = verify(root=root, allow=set(ignore))
    print("[1/3] 当前仓扫描: exit=%d unknown=%d" % (rc, rep.get("unknown_count", -1)))
    if rc == EXIT_CANNOT_VERIFY:
        print("  !! 校验不了：%s" % rep.get("error"))
        return EXIT_CANNOT_VERIFY
    if rc != EXIT_OK:
        print("  !! 当前仓本应是绿的，实际不是 —— 先修文档/命令，再来自检")
        for u in rep.get("unknown", []):
            print("     %s  (%s)" % (u["cmd"], u["reason"]))
        return EXIT_DIFF

    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        (tmp_root / "docs").mkdir(parents=True)
        (tmp_root / "docs" / "injected.md").write_text(
            "# injected\ntridea task definitely_not_a_subcommand\n", encoding="utf-8"
        )
        # 注入阶段**故意不带豁免**：要证明的是「未知命令能被发现」
        rc2, rep2 = verify(root=tmp_root, allow=set())
        n2 = rep2.get("unknown_count", -1)
        print("[2/3] 注入假命令: exit=%d unknown=%d" % (rc2, n2))
        if rc2 != EXIT_DIFF or n2 != 1:
            print("  !! 注入后本应变红（exit=1/unknown=1），实际 exit=%d unknown=%d" % (rc2, n2))
            return EXIT_DIFF

        # [3/3] 负向对照（2026-10-01 加）：**豁免一条已经存在的命令** ⇒ 必须变红。
        # 这一步证明「豁免腐化检测」自己会红 —— 否则它就是一条永远绿的假守卫。
        (tmp_root / "docs" / "injected.md").write_text(
            "# injected\ntridea task definitely_not_a_subcommand\ntridea task ls\n",
            encoding="utf-8",
        )
        rc3, rep3 = verify(root=tmp_root, allow={"task.ls"})
        s3 = rep3.get("stale_exemption_count", -1)
        print("[3/3] 豁免一条已存在的命令(task.ls): exit=%d stale=%d" % (rc3, s3))
        if rc3 != EXIT_DIFF or s3 != 1:
            print("  !! 豁免腐化本应变红（exit=1/stale=1），实际 exit=%d stale=%d" % (rc3, s3))
            return EXIT_DIFF
    print("self-test OK —— 绿态可信、红态可触发（含豁免腐化）")
    return EXIT_OK


def _load_ignore(root: Path) -> dict[str, str]:
    """读豁免清单 `scripts/doc-cli-ignore.txt`，返回 {group.sub: 理由}。

    为什么要**带理由**而不是只列名字：豁免是「已知且已接受」的差异，
    没有理由的豁免半年后没人敢删（也不知道还能不能删）。
    格式：每行 `group.sub  # 理由`；`#` 开头与空行忽略。
    """
    path = root / "backend" / "scripts" / "doc-cli-ignore.txt"
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "#" in line:
            key, reason = line.split("#", 1)
            out[key.strip()] = reason.strip()
        else:
            out[line.strip()] = "(未写理由)"
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="文档 ⇄ CLI 命令一致性校验（只读、只报告）")
    ap.add_argument("--root", default=str(REPO_ROOT), help="仓库根（默认自动定位）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true", help="红/绿两态自检")
    ap.add_argument("--allow", action="append", default=[],
                    help="额外豁免的 group.sub（可重复）；持久豁免请写 scripts/doc-cli-ignore.txt")
    args = ap.parse_args()
    root = Path(args.root).resolve()

    if args.self_test:
        return self_test(root=root)

    ignore = _load_ignore(root)
    allow = set(args.allow) | set(ignore)
    rc, payload = verify(root=root, allow=allow)
    payload["ignored"] = {k: ignore[k] for k in sorted(ignore)}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("文档 ⇄ CLI 命令一致性：%s" % root)
        print("  扫描文档 %d 篇 / 出现 %d 个不同的 tridea <group> <sub>"
              % (payload.get("scanned_docs", 0), payload.get("distinct_commands", 0)))
        for u in payload.get("unknown", []):
            print("  ✗ %s  (%s)" % (u["cmd"], u["reason"]))
            for w in u["where"][:4]:
                print("      %s" % w)
            if len(u["where"]) > 4:
                print("      …还有 %d 处" % (len(u["where"]) - 4))
        if payload.get("error"):
            # ⚠️ 校验不了时**绝不能说「0 差异」** —— 那是最坏的一种假绿
            print("  !! %s" % payload["error"])
            if payload.get("hint"):
                print("     hint: %s" % payload["hint"])
            ign0 = payload.get("ignored") or {}
            if ign0:
                print("  （豁免清单 %d 条，本次未参与判定）" % len(ign0))
            print("  结论：**校验不了（不算通过）**")
            return rc
        ign = payload.get("ignored") or {}
        if ign:
            print("  已豁免 %d 条（scripts/doc-cli-ignore.txt）：" % len(ign))
            for k in sorted(ign):
                print("    · %s —— %s" % (k, ign[k]))
        for st in payload.get("stale_exemptions", []):
            print("  ✗ 豁免已不需要：%s  (%s)" % (st["exempt"], st["why"]))
        n = payload.get("unknown_count", 0)
        ns = payload.get("stale_exemption_count", 0)
        if ns:
            print("  结论：**有差异**（%d 个不存在的命令 + %d 条已不需要的豁免）" % (n, ns))
        else:
            print("  结论：%s" % ("0 差异 ✓" if not n else "**有差异**（%d 个不存在的命令）" % n))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
