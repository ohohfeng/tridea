"""部署一致性校验：**仓 ⇄ 运行中容器** 逐文件 md5 全量比对（E59 / task-59）。

## 为什么有这个脚本（根因留档）

Lead 2026-09-23 自查发现：**E42/E45/E50（项目档案审计留痕 + 写鉴权 + 未知字段禁写 +
URL 校验）从未部署到容器** —— 容器内 `app/api/projects.py` 停在 `b160a61`（T-33b 时代）。
当时"部署完毕"的判定等于「**我 cp 过这几个文件**」，**从未做过仓 vs 容器的全量比对**；
而那个缺口非常隐蔽：**只有 1 个文件不同**（80/80 里差 1），且它的症状（活动留痕为 0）
要等到有人真去看活动才发现。

本脚本把"全量比对"固化下来：**任何「部署完成」的结论都必须附它的 0 差异输出**。

## 用法

    cd X:/Workspace/tridea/backend
    ./.venv-p1/Scripts/python.exe -m scripts.verify_deploy_parity              # 人类可读
    ./.venv-p1/Scripts/python.exe -m scripts.verify_deploy_parity --json       # 机读
    ./.venv-p1/Scripts/python.exe -m scripts.verify_deploy_parity --self-test  # 红色态自检
    ./.venv-p1/Scripts/python.exe -m scripts.verify_deploy_parity --image-compare
        # 额外回答"容器里哪些文件是 cp 进去的（不是镜像自带）" ⇒ 下次重建要补哪些

## 退出码（**三态，不许合并**）

    0 = 全量一致（`不同` 与 `仓有容器无` 都是 0）
    1 = **有差异**（不同 / 仓有容器无）—— 自动化据此拦人
    2 = **校验不了**（docker 不可用 / 容器没跑 / 目标目录一侧缺失 / 路径参数错）

`2` 与 `1` 分开是刻意的：**"取不到"绝不能被读成"没差异"** —— 这与本仓近期反复处理的
「把取不到说成没有」是同一族问题（前端窗口边界、上游详情 deferred 都是这个病）。

## 语义

- **只读**：容器侧只跑 `python -c <walker>`（只 `os.walk` + 读文件算 md5），不写任何文件；
  镜像侧用 `docker run --rm`（无挂载、跑完自动删容器）。
- **不同（different）**：两侧都有但 md5 不同 ⇒ **致命**（这就是"以为部署了其实没有"的形态）。
- **仓有容器无（missing_in_container）**：⇒ **致命**。
- **容器有仓无（extra_in_container）**：默认**只报告不致命**（容器里常有历史产物，例如
  旧前端 bundle）；要连它一起当差异用 `--strict-extras`。
- 默认比对**同步清单**（与 `compose.yml` 头部注释一致）：`backend/app/`、`backend/scripts/`、
  `backend/migrations/`、`backend/alembic.ini`、`frontend/dist/`。
- 忽略 `__pycache__` / `*.pyc` / `node_modules` / `.pytest_cache` / `.git`。

## 自检（`--self-test`）

在临时目录里复制一份**影子仓**，① 原样比 ⇒ 必须 0 差异（绿态）② 故意改一个文件的字节
⇒ 必须**恰好 1 条不同且退出码 1**（红态）。**不碰容器、不碰仓内文件**（影子是临时副本）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

REPO_ROOT_DEFAULT = Path(__file__).resolve().parents[2]      # backend/scripts/ → 仓根
CONTAINER_ROOT_DEFAULT = "/app"                              # 容器内与仓根对应的前缀
CONTAINER_DEFAULT = "tridea"
IMAGE_DEFAULT = "tridea:latest"

# 默认同步清单（与 compose.yml 头部注释同源）：仓相对路径 → 是否必须是文件
DEFAULT_TARGETS = [
    "backend/app",
    "backend/scripts",
    "backend/migrations",
    "backend/alembic.ini",
    "frontend/dist",
]

SKIP_DIR_NAMES = {"__pycache__", "node_modules", ".pytest_cache", ".git", ".mypy_cache"}
SKIP_SUFFIXES = (".pyc", ".pyo")

# 容器/镜像内跑的 walker：只读目录 + 算 md5，输出 `OK\t<md5>\t<size>\t<path>`
# ⚠️ 必须同时支持**文件 root**：`os.walk` 对文件什么都不产出 —— 早期版本因此把
# `backend/alembic.ini` 误报成"仓有容器无"。
_WALKER = r"""
import hashlib, json, os, sys
skip_dirs = {"__pycache__", "node_modules", ".pytest_cache", ".git", ".mypy_cache"}

# ⚠️ **输出格式在 2026-10-07 从「TAB 分隔」改成「JSON 行」**（自审角度 D 的 CR-3）：
#    旧格式 `OK\t<md5>\t<size>\t<path>` **不转义路径**，而 Linux 文件名可以含 `\n` 与 `\t`。
#    实测两种后果（都在容器内复现过）：
#      · **注入**：文件名 `a\nOK\tdeadbeef\t1\tpwned.txt` ⇒ 解析器吐出**伪造条目** `pwned.txt`，
#        它会进 `extra_in_container` ⇒ **deploy.sh 会照它去 `rm`**（删除发生在门禁之前，且 extras 默认不致命）；
#      · **隐身**：文件名含 TAB ⇒ 那行 `len(parts) != 4` 被**整行丢弃** ⇒
#        真实存在的文件对 parity **不可见**（"取不到说成没有"同族）。
#    ⇒ JSON 行天然免疫这两种（`json.dumps` 会转义）。
def emit(path):
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        print(json.dumps({"t": "ERR", "path": path, "err": str(exc)}))
        return
    print(json.dumps({"t": "OK", "md5": hashlib.md5(data).hexdigest(), "size": len(data), "path": path}))

for root in sys.argv[1:]:
    if not os.path.exists(root):
        print(json.dumps({"t": "NOROOT", "path": root}))
        continue
    if os.path.isfile(root):
        emit(root)
        continue
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for fn in sorted(filenames):
            if fn.endswith((".pyc", ".pyo")):
                continue
            emit(os.path.join(dirpath, fn))
"""

EXIT_OK = 0
EXIT_DIFF = 1
EXIT_CANNOT_VERIFY = 2


# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------

def walk_local(root: Path) -> dict[str, tuple[str, int]]:
    """本地目录 → {绝对路径: (md5, size)}；跳过缓存类目录/文件。"""
    out: dict[str, tuple[str, int]] = {}
    if root.is_file():
        data = root.read_bytes()
        out[str(root)] = (hashlib.md5(data).hexdigest(), len(data))
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIR_NAMES)
        for fn in sorted(filenames):
            if fn.endswith(SKIP_SUFFIXES):
                continue
            p = Path(dirpath) / fn
            try:
                data = p.read_bytes()
            except OSError:
                continue
            out[str(p)] = (hashlib.md5(data).hexdigest(), len(data))
    return out


def _parse_walker_output(text: str) -> tuple[dict[str, tuple[str, int]], list[str]]:
    """解析 walker 输出 → ({路径: (md5, size)}, 无根目录列表)。"""
    files: dict[str, tuple[str, int]] = {}
    noroots: list[str] = []
    # ⚠️ **解析器与 walker 必须同时改**（2026-10-07，自审角度 D 的 CR-3）：
    #    旧格式是 TAB 分隔、**不转义路径** ⇒ 文件名里的 `\n`/`\t` 能伪造条目或让真实文件隐身。
    #    现在两侧都是 JSON 行。
    #    ⚠️ **兼容旧格式是不必要的**：walker 与解析器在**同一次调用**里（`_run` 起容器跑 `_WALKER`），
    #    不存在"新旧混用"的窗口 ⇒ 单格式即可，混用反而会重新引入歧义。
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            # 非 JSON 行 = 容器里有人往 stdout 打了别的东西（或 walker 崩了）⇒
            # **不许静默跳过**（那会把"取不到"说成"没有差异"）。记下来由调用方决定。
            noroots.append("UNPARSEABLE:" + line[:120])
            continue
        t_ = rec.get("t")
        if t_ == "NOROOT":
            noroots.append(rec.get("path", ""))
        elif t_ == "OK":
            files[rec["path"]] = (rec["md5"], int(rec["size"]))
        elif t_ == "ERR":
            noroots.append("ERR:" + rec.get("path", "") + ":" + str(rec.get("err", ""))[:80])
    return files, noroots


class DockerError(RuntimeError):
    """docker 不可用 / 容器没跑 —— 一律落 EXIT_CANNOT_VERIFY，不许当成'没差异'。"""


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, text=True, capture_output=True, check=False)
    except FileNotFoundError as exc:                     # docker 不在 PATH
        raise DockerError(f"命令不可用：{exc}") from exc


def container_running(container: str) -> bool:
    proc = _run(["docker", "inspect", "-f", "{{.State.Running}}", container])
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def walk_in_container(container: str, roots: list[str]) -> tuple[dict[str, tuple[str, int]], list[str]]:
    """在运行中的容器里 walk（只读）。"""
    proc = _run(["docker", "exec", container, "python", "-c", _WALKER, *roots])
    if proc.returncode != 0:
        raise DockerError(f"docker exec 失败（{proc.returncode}）：{proc.stderr.strip()[:400]}")
    return _parse_walker_output(proc.stdout)


def walk_in_image(image: str, roots: list[str]) -> tuple[dict[str, tuple[str, int]], list[str]]:
    """在**镜像**里 walk（`docker run --rm`，无挂载、跑完即删；只读镜像内容）。"""
    proc = _run(["docker", "run", "--rm", "--entrypoint", "python", image, "-c", _WALKER, *roots])
    if proc.returncode != 0:
        raise DockerError(f"docker run 失败（{proc.returncode}）：{proc.stderr.strip()[:400]}")
    return _parse_walker_output(proc.stdout)


# ---------------------------------------------------------------------------
# 比对
# ---------------------------------------------------------------------------

def compare(
    local: dict[str, tuple[str, int]],
    remote: dict[str, tuple[str, int]],
    *,
    local_root: Path,
    remote_root: str,
) -> dict[str, list]:
    """按**仓相对路径**对齐两侧并分类差异。"""
    local_prefix = str(local_root).replace("\\", "/").rstrip("/") + "/"
    remote_prefix = remote_root.rstrip("/") + "/"

    def to_rel(path: str, prefix: str) -> str:
        p = str(path).replace("\\", "/")
        return p[len(prefix):] if p.startswith(prefix) else p

    loc = {to_rel(p, local_prefix): v for p, v in local.items()}
    rem = {to_rel(p, remote_prefix): v for p, v in remote.items()}

    different, missing, extra = [], [], []
    for key in sorted(set(loc) | set(rem)):
        a, b = loc.get(key), rem.get(key)
        if a and b:
            if a[0] != b[0]:
                different.append({"path": key, "repo_md5": a[0], "container_md5": b[0],
                                  "repo_size": a[1], "container_size": b[1]})
        elif a:
            missing.append({"path": key, "repo_md5": a[0], "repo_size": a[1]})
        else:
            extra.append({"path": key, "container_md5": b[0], "container_size": b[1]})
    return {"different": different, "missing_in_container": missing, "extra_in_container": extra}


def parity_report(
    *,
    repo_root: Path,
    targets: list[str],
    container: str,
    container_root: str,
) -> dict:
    if not container_running(container):
        raise DockerError(f"容器 `{container}` 未在运行（docker inspect 未返回 running=true）")

    local: dict[str, tuple[str, int]] = {}
    local_roots: dict[str, bool] = {}
    for t in targets:
        p = repo_root / t
        local_roots[t] = p.exists()
        if p.exists():
            local.update(walk_local(p))

    remote_roots = [f"{container_root}/{t}" for t in targets]
    remote, noroots = walk_in_container(container, remote_roots)

    for t, exists in local_roots.items():
        if not exists:
            raise DockerError(f"仓内目标不存在：{t}（路径参数不对？）")
    if noroots:
        raise DockerError(f"容器内目标不存在：{noroots}（容器根前缀 --container-root 不对？）")

    diff = compare(local, remote, local_root=repo_root, remote_root=container_root)
    counts = {
        "repo_files": len(local),
        "container_files": len(remote),
        "different": len(diff["different"]),
        "missing_in_container": len(diff["missing_in_container"]),
        "extra_in_container": len(diff["extra_in_container"]),
    }
    fatal = counts["different"] + counts["missing_in_container"]
    return {
        "container": container,
        "targets": targets,
        "counts": counts,
        "fatal_count": fatal,
        **diff,
    }


def image_vs_container_report(*, image: str, container: str, targets: list[str],
                             container_root: str) -> dict:
    """镜像 vs 运行中容器：谁不同 / 只在容器里 ⇒ 那些就是 **cp 进去的（非镜像自带）**。"""
    if not container_running(container):
        raise DockerError(f"容器 `{container}` 未在运行")
    roots = [f"{container_root}/{t}" for t in targets]
    img, img_noroots = walk_in_image(image, roots)
    con, con_noroots = walk_in_container(container, roots)
    if img_noroots:
        raise DockerError(f"镜像内目标不存在：{img_noroots}")

    def rel(p: str) -> str:
        return p[len(container_root):].lstrip("/")

    im = {rel(p): v for p, v in img.items()}
    co = {rel(p): v for p, v in con.items()}
    only_in_container, differs, only_in_image = [], [], []
    for key in sorted(set(im) | set(co)):
        a, b = im.get(key), co.get(key)
        if a and b:
            if a[0] != b[0]:
                differs.append({"path": key, "image_md5": a[0], "container_md5": b[0]})
        elif b:
            only_in_container.append({"path": key, "container_md5": b[0]})
        else:
            # 镜像有、容器没有：重建后这些会**冒回来**（是镜像里的旧产物，不一定是我们想要的）
            only_in_image.append({"path": key, "image_md5": a[0]})
    # 重建容器后**不重新同步**就会缺/旧（回到镜像那一版）的清单 = 不同 + 只在容器里
    need_resync = sorted({d["path"] for d in differs} | {d["path"] for d in only_in_container})
    return {
        "image": image,
        "container": container,
        "image_files": len(im),
        "container_files": len(co),
        "differs_from_image": differs,
        "only_in_container": only_in_container,
        "only_in_image": only_in_image,
        "need_resync_after_rebuild": need_resync,
        "need_resync_dirs": sorted({p.rsplit("/", 1)[0].split("/")[0] for p in need_resync}),
        "counts": {
            "differs_from_image": len(differs),
            "only_in_container": len(only_in_container),
            "only_in_image": len(only_in_image),
            "need_resync_after_rebuild": len(need_resync),
        },
    }


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------

def print_report(rep: dict, *, strict_extras: bool, as_json: bool) -> int:
    fatal = rep["fatal_count"] + (rep["counts"]["extra_in_container"] if strict_extras else 0)
    exit_code = EXIT_DIFF if fatal else EXIT_OK
    payload = {**rep, "strict_extras": strict_extras, "ok": fatal == 0, "exit_code": exit_code}

    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True))
        return exit_code

    c = rep["counts"]
    print(f"部署一致性：仓 ⇄ 容器 `{rep['container']}`（{len(rep['targets'])} 个目标）")
    print(f"  仓内文件 {c['repo_files']} ／ 容器内文件 {c['container_files']}")
    for row in rep["different"]:
        print(f"  ✗ 不同      {row['path']}  仓={row['repo_md5'][:8]} 容器={row['container_md5'][:8]}"
              f"（{row['repo_size']}B vs {row['container_size']}B）")
    for row in rep["missing_in_container"]:
        print(f"  ✗ 仓有容器无 {row['path']}（{row['repo_size']}B）")
    for row in rep["extra_in_container"]:
        mark = "✗" if strict_extras else "·"
        print(f"  {mark} 容器有仓无 {row['path']}（{row['container_size']}B）")
    print(f"  结论：{'**有差异（不要声称已部署）**' if fatal else '0 差异 ✓ 可声称已部署'}"
          f"｜不同 {c['different']} / 仓有容器无 {c['missing_in_container']}"
          f" / 容器有仓无 {c['extra_in_container']}"
          f"{'（已计入差异）' if strict_extras else '（默认不致命）'}")
    return exit_code


def print_image_report(rep: dict, *, as_json: bool) -> None:
    if as_json:
        return                      # 已在主 JSON 里
    print()
    print(f"镜像 ⇄ 容器：`{rep['image']}` vs `{rep['container']}`"
          f"（镜像 {rep['image_files']} 文件 / 容器 {rep['container_files']} 文件）")
    if not rep["counts"]["differs_from_image"] and not rep["counts"]["only_in_container"]:
        print("  ✓ 完全一致：容器里没有 cp 进去的文件（全部来自镜像）")
    else:
        print(f"  ⚠ 容器内有 {rep['counts']['differs_from_image']} 个文件与镜像不同、"
              f"{rep['counts']['only_in_container']} 个只在容器里 ⇒ **这些是 cp 进去的**")
        for row in rep["differs_from_image"]:
            print(f"    · 不同镜像  {row['path']}  镜像={row['image_md5'][:8]} 容器={row['container_md5'][:8]}")
        for row in rep["only_in_container"]:
            print(f"    · 容器独有  {row['path']}（{row['container_md5'][:8]}）")
        for row in rep.get("only_in_image", []):
            print(f"    · 仅镜像有  {row['path']}（{row['image_md5'][:8]}）"
                  f" ← 重建后会冒回来（镜像里的旧产物）")
    print(f"  ⇒ **重建容器后不重新同步就会缺/旧** 的文件数 = {rep['counts']['need_resync_after_rebuild']}"
          f"（落在这几棵子树：{rep.get('need_resync_dirs') or '—'} ⇒ 照清单整目录同步即可覆盖）")


# ---------------------------------------------------------------------------
# 自检（红/绿两态；只在临时影子仓里改文件，不碰容器与仓）
# ---------------------------------------------------------------------------

def self_test(*, repo_root: Path, targets: list[str], container: str,
              container_root: str) -> int:
    print("== 自检：绿态（影子仓原样）==")
    with tempfile.TemporaryDirectory() as tmp:
        shadow = Path(tmp) / "shadow"
        for t in targets:
            src = repo_root / t
            dst = shadow / t
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            else:
                shutil.copytree(src, dst,
                                ignore=shutil.ignore_patterns(*SKIP_DIR_NAMES, "*.pyc", "*.pyo"))
        green = parity_report(repo_root=shadow, targets=targets, container=container,
                              container_root=container_root)
        ok_green = green["fatal_count"] == 0
        print(f"  绿态差异数 = {green['fatal_count']}（期望 0）⇒ {'PASS' if ok_green else 'FAIL'}")

        # 红态：故意改一个文件的字节（挑一个仓内真实存在的文件）
        victim = None
        for t in targets:
            p = shadow / t
            if p.is_file():
                victim = p
                break
            if p.is_dir():
                for f in sorted(p.rglob("*.py")):
                    victim = f
                    break
            if victim:
                break
        assert victim is not None, "影子仓里找不到可篡改的文件"
        with victim.open("ab") as fh:
            fh.write(b"\n# tamper by --self-test\n")
        red = parity_report(repo_root=shadow, targets=targets, container=container,
                            container_root=container_root)
        red_paths = [d["path"] for d in red["different"]]
        rel_victim = victim.relative_to(shadow).as_posix()
        ok_red = red["fatal_count"] == 1 and red_paths == [rel_victim]
        print(f"  红态：篡改 {rel_victim} ⇒ 不同 {red['fatal_count']} 条 {red_paths}"
              f"（期望恰 1 条且就是它）⇒ {'PASS' if ok_red else 'FAIL'}")

    all_ok = ok_green and ok_red
    print(f"== 自检结论：{'PASS ✓（红/绿两态都可分）' if all_ok else 'FAIL ✗'} ==")
    return EXIT_OK if all_ok else EXIT_DIFF


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="仓 ⇄ 容器 逐文件 md5 全量比对（只读；退出码 0=一致 / 1=有差异 / 2=校验不了）")
    ap.add_argument("--container", default=CONTAINER_DEFAULT, help="运行中的容器名（默认 tridea）")
    ap.add_argument("--container-root", default=CONTAINER_ROOT_DEFAULT,
                    help="容器内对应仓根的前缀（默认 /app）")
    ap.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="仓根路径")
    ap.add_argument("--target", action="append", default=None,
                    help=f"要比对的仓相对路径（可重复；默认同步清单 {DEFAULT_TARGETS}）")
    ap.add_argument("--json", action="store_true", help="机读输出")
    ap.add_argument("--strict-extras", action="store_true",
                    help="把「容器有仓无」也算作差异（默认只报告不致命）")
    ap.add_argument("--image", default=IMAGE_DEFAULT, help="配合 --image-compare 用的镜像 tag")
    ap.add_argument("--image-compare", action="store_true",
                    help="额外输出「容器里哪些文件是 cp 进去的（非镜像自带）」")
    ap.add_argument("--self-test", action="store_true",
                    help="自检：影子仓原样必须绿、篡改一个文件必须恰好 1 条红（不碰容器/仓）")
    args = ap.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    targets = args.target or DEFAULT_TARGETS

    try:
        if args.self_test:
            return self_test(repo_root=repo_root, targets=targets,
                             container=args.container, container_root=args.container_root)

        rep = parity_report(repo_root=repo_root, targets=targets,
                            container=args.container, container_root=args.container_root)
        image_rep = None
        if args.image_compare:
            image_rep = image_vs_container_report(image=args.image, container=args.container,
                                                 targets=targets,
                                                 container_root=args.container_root)
            rep = {**rep, "image_vs_container": image_rep}
        code = print_report(rep, strict_extras=args.strict_extras, as_json=args.json)
        if image_rep is not None:
            print_image_report(image_rep, as_json=args.json)
        return code
    except DockerError as exc:
        msg = f"无法校验（不是'没差异'）：{exc}"
        if args.json:
            print(json.dumps({"ok": False, "exit_code": EXIT_CANNOT_VERIFY, "error": str(exc)},
                             ensure_ascii=False, indent=1, sort_keys=True))
        else:
            print(f"⚠ {msg}", file=sys.stderr)
        return EXIT_CANNOT_VERIFY


if __name__ == "__main__":
    raise SystemExit(main())
