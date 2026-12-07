"""文件巡检扫描器（P1：只读，磁盘零变更）。

## 三条硬约束（设计稿 §5，全部有实测依据）

1. **junction / 符号链接一律跳过**（用户 2026-11-04 拍板"拒绝，安全起见"）。
   判定原语在容器内是 `os.lstat` + `stat.S_ISLNK`（实测：Windows junction 经
   /host-ai 进来后 mode=0o120777、is_symlink=True、os.walk 不进入）。
   ⚠️ **宿主侧不一样**：Windows 上 `islink=False`、只有 `os.path.isjunction()=True`。
   两处必须各用各的原语，别抄。
2. **只读**。本模块不出现任何 remove / move / unlink。
3. **sha256 是身份**：同内容多路径 ⇒ 1 个 entry + N 个 location。

## 为什么扫描要在 jobs 里跑

首扫 193.6MB 会把 8010 端口卡死（实测诉求）。API 只创建 run 并返回 run_id，
扫描在 `asyncio.to_thread` 里跑，前端轮询 run 状态。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path, PurePath

from sqlalchemy import bindparam, delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

import asyncio

from app.models.file_scan import (
    FileEntry,
    FileLocation,
    FileNote,
    FileScanRun,
    FileSearchSrc,
    GitRepo,
    PathRule,
    ScanRoot,
)
from app.config import to_host_path
from app.services import git_probe, loop_lag

logger = logging.getLogger("tridea.file_scan")

#: 正文抽取上限（设计稿 §2：content_text ≤ 64KB）
MAX_CONTENT_BYTES = 64 * 1024

#: 只有这些扩展名才抽正文（P1 不装 docx/pdf 解析器 —— 没解析器就进 needs_human）
#: 能抽正文的扩展名。**必须覆盖本机真实存在的代码类型** ——
#: 第一版漏了 .tsx/.jsx/.mjs/.cjs/.rs/.go 等，导致 64 个 .tsx 被当成"无正文"
#: 直接进 needs_human（2026-11-04 实测：按扩展名统计发现 .tsx null 64 条）。
#: 判据不是"我知道哪些是文本"，而是"这台机器上真的有哪些文本文件"。
TEXT_EXTS = {
    # 文档 / 配置
    ".txt", ".md", ".rst", ".log", ".csv", ".tsv",
    ".json", ".jsonl", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".env", ".properties",
    # 前端
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".css", ".scss", ".less", ".html", ".htm", ".vue", ".svelte",
    # 后端 / 脚本
    ".py", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".bat", ".cmd",
    ".go", ".rs", ".java", ".kt", ".cs", ".rb", ".php", ".lua", ".pl",
    # 数据 / 查询
    ".sql", ".graphql", ".proto",
    # 构建 / 清单（文本形式）
    ".gradle", ".cmake", ".mk", ".makefile", ".dockerfile", ".gitignore", ".gitattributes",
}

#: 归档分类（用户拍板：按「文件类型/用途」通用分类，不按项目）
CATEGORY_BY_EXT = {
    "文档": {".md", ".txt", ".pdf", ".doc", ".docx", ".rtf", ".odt"},
    "图片": {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico"},
    "数据": {".json", ".csv", ".xlsx", ".xls", ".db", ".sqlite", ".parquet", ".xml"},
    "代码": {".py", ".js", ".ts", ".tsx", ".jsx", ".sh", ".ps1", ".bat", ".mjs", ".cjs", ".go", ".rs", ".java"},
    "压缩包": {".zip", ".tar", ".gz", ".7z", ".rar", ".tgz", ".bz2", ".xz"},
    "音视频": {".mp4", ".mp3", ".wav", ".m4a", ".mov", ".mkv", ".flac", ".avi"},
}
CATEGORY_BUILD = {"构建产物"}
BUILD_DIR_NAMES = {"dist", "build", "node_modules", ".next", "__pycache__", ".pytest_cache", "target", "out"}
BUILD_EXTS = {".pack", ".sample", ".map", ".pyc", ".o", ".obj", ".pdb"}

#: 正在写入的判定窗口（mtime 距 now < 10 分钟）
WRITING_WINDOW = timedelta(minutes=10)

#: 逾期阈值（用户第 4 条：>7d 允许 AI 处置，≤7d 必须人工）
OVERDUE_DAYS = 7


def utcnow() -> datetime:
    return datetime.utcnow()


def classify(ext: str, rel_path: str) -> str:
    """按扩展名 + 路径判归档分类。构建产物优先（dist/ 里的 .js 不该进「代码」）。"""
    parts = {p.lower() for p in Path(rel_path).parts[:-1]}
    if parts & BUILD_DIR_NAMES:
        return "构建产物"
    low = ext.lower()
    if low in BUILD_EXTS:
        return "构建产物"
    for cat, exts in CATEGORY_BY_EXT.items():
        if low in exts:
            return cat
    return "其他"


def _is_excluded_path(host_path: str) -> bool:
    """这条路径是否属于「按设计不该建 location」的（git 内部）。

    判据纯字符串 + 路径段，不碰磁盘（reaper 时文件可能已经不在了）。
    """
    norm = (host_path or "").replace("\\", "/")
    parts = norm.split("/")
    if ".git" in parts:
        return True
    # 裸仓库：路径里出现 xxx.git/objects 或 xxx.git/refs 或 xxx.git/HEAD
    for i, seg in enumerate(parts[:-1]):
        if seg.endswith(".git"):
            nxt = parts[i + 1] if i + 1 < len(parts) else ""
            if nxt in ("objects", "refs", "HEAD", "hooks", "info", "logs", "packed-refs", "config", "description"):
                return True
    return False


def _is_bare_git_dir(path: str) -> bool:
    """裸仓库判据：目录里同时有 objects/ 与 refs/ 且没有工作区特征。

    实测（2026-11-05）：`X:/Workspace/temp/bare-test/bk.git` 就是裸仓库 —— 它不是
    「某某项目/.git」，而是仓库根本身。只判目录名 == '.git' 会漏掉它，
    结果 345 行 git 内部文件照样进队列（.sample 182 个、objects 161 个）。

    判据（三者同时成立才算）：
      ① 有 objects/ 目录
      ② 有 refs/ 目录
      ③ 有 HEAD 文件
    ⚠️ 不能只看名字以 .git 结尾：普通目录也可能这么命名。
    """
    try:
        return (
            os.path.isdir(os.path.join(path, "objects"))
            and os.path.isdir(os.path.join(path, "refs"))
            and os.path.isfile(os.path.join(path, "HEAD"))
        )
    except OSError:
        return False


def is_link(path: str) -> bool:
    """链接 / junction 判据 —— 必须两侧都能判（2026-11-04 实测差异，别只写一套）。

    环境对照（同一个 junction X:/Workspace/.../node_modules/zod）：
      容器内 /host-ai : S_ISLNK=True  (mode 0o120777)
      宿主 Windows py : S_ISLNK=False (mode 0o40777)，只有 os.path.isjunction()=True

    ⇒ 两个判据取「或」：容器里靠 S_ISLNK，宿主上靠 isjunction。
    **不要换成 st_reparse_tag**：容器里没这个属性（实测 hasattr=False）。
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None:
        try:
            return bool(is_junction(path))
        except OSError:
            return False
    return False


def sha256_of(path: str, limit: int | None = None) -> str | None:
    """算 sha256。读失败返回 None（**不要抛**）。

    ## 为什么要容忍

    扫描 1000 个文件要几十秒，期间文件会被别的程序改写/删除 —— 实测撞上
    `[Errno 5] Input/output error`，整个 run 直接 failed（2026-11-04，UI 子代理并发写截图时）。
    「扫描期间世界在变」是常态，不是异常。单文件读不到 ⇒ 跳过它，不要毁掉整轮扫描。
    """
    h = hashlib.sha256()
    remaining = limit
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024 if remaining is None else min(1024 * 1024, remaining))
                if not chunk:
                    break
                h.update(chunk)
                if remaining is not None:
                    remaining -= len(chunk)
                    if remaining <= 0:
                        break
    except OSError:
        return None
    return h.hexdigest()


#: 已知的二进制扩展名 —— 直接跳过不读头，省 IO。
#: 这不是「白名单」（白名单思维正是本文件要推翻的那个错误），
#: 而是「**已知不是文本**」的黑名单，命中就直接判二进制。
KNOWN_BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tiff", ".psd",
    ".mp3", ".mp4", ".wav", ".flac", ".avi", ".mkv", ".mov", ".webm",
    ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".tar",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".obj", ".lib", ".a",
    ".pyc", ".pyo", ".class", ".jar", ".war",
    ".pack", ".idx", ".rev", ".dat", ".db", ".sqlite", ".sqlite3",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
}

#: 判定文本时读取的头部字节数。4096 足够覆盖 git hook / 配置 / 源码的开头，
#: 也足够遇到二进制文件里的 NUL。
SNIFF_BYTES = 4096


def is_text_file(path: str) -> bool:
    """**看字节**判断是不是文本，不看扩展名（2026-11-05，P1 核心）。

    ## 为什么要推翻扩展名白名单

    实测（2026-11-05，1142 个文件）：
      · `.sample` 182 个 —— **182/182 全是纯文本**（git hook 脚本），被白名单挡在外面
      · 无扩展名 161 个 —— **119 个是文本**（bare-test/bk.git/config 这类）
      · `.bak` 1 个 —— 文本
    这三类加起来 300+ 个文件，AI 全都读不到，占全库的 26%。

    根因是**靠扩展名猜内容**。判据错在方法上：扩展名是命名习惯，不是内容事实。

    ## 判据

      ① 扩展名在 KNOWN_BINARY_EXTS 里 -> 二进制（省 IO，不读头）
      ② 头部含 NUL 字节              -> 二进制（png/pack/pyc 都靠这条）
      ③ 头部 UTF-8 可解码            -> 文本
      ④ 否则                         -> 二进制

    ⚠️ ③ 用 errors='strict'：截断在多字节字符中间会失败，但那说明文件本身
       不是干净的 UTF-8 文本（中文文件截断在中间是常见情形，所以这里允许
       'replace' 兜底 —— 只要 NUL 没命中，容忍个别替换字符比误判成二进制好）。
    """
    ext = os.path.splitext(path)[1].lower()
    if ext in KNOWN_BINARY_EXTS:
        return False
    try:
        with open(path, "rb") as f:
            head = f.read(SNIFF_BYTES)
    except OSError:
        return False
    if not head:
        # 空文件：算文本（0 字节 txt 与「读不到」必须可区分，见 /raw 的 415 语义）
        return True
    if b"\x00" in head:
        return False
    try:
        head.decode("utf-8")
        return True
    except UnicodeDecodeError:
        # 截断在多字节字符中间是常见情形：去掉最后几个字节再试
        for cut in (1, 2, 3):
            try:
                head[:-cut].decode("utf-8")
                return True
            except UnicodeDecodeError:
                continue
        return False


def read_text_excerpt(path: str, size: int) -> tuple[str | None, int, bool]:
    """返回 (正文, 原字节数, 是否截断)。抽不出（二进制/超大）返回 (None, size, truncated)。"""
    if size > MAX_CONTENT_BYTES:
        truncated = True
        read_n = MAX_CONTENT_BYTES
    else:
        truncated = False
        read_n = size
    try:
        with open(path, "rb") as f:
            raw = f.read(read_n)
    except OSError:
        return None, size, truncated
    if b"\x00" in raw:
        return None, size, truncated
    try:
        return raw.decode("utf-8", errors="replace"), size, truncated
    except Exception:
        return None, size, truncated


def deterministic_summary(text: str | None) -> str | None:
    """P1 的"摘要"是确定性抽取（不接 LLM，零 token、可复现）。

    取首个非空段落，压到 160 字内；标题行（# 开头）优先。
    """
    if not text:
        return None
    lines = [ln.strip() for ln in text.splitlines()]
    for ln in lines:
        if ln.startswith("#"):
            return ln.lstrip("#").strip()[:160] or None
    for ln in lines:
        if ln:
            return ln[:160]
    return None


@dataclass
class ScanResult:
    scanned: int = 0
    new: int = 0
    #: **真的变了**的文件数（新建 entry 或更新 location）。未变文件不再混进这里
    #: —— 旧实现把 last_seen 回写也算 updated，等于声称"每轮 46k 个文件都在变"。
    updated: int = 0
    #: mtime+size 未变且正文已抽 ⇒ 本轮**零写**的文件数（R-20261122-03 新增字段；
    #: 有默认值，既有调用方只读 new/updated 的代码不受影响）。
    unchanged: int = 0
    #: 本轮 scan_root 内部完成的分批 commit 次数（写锁让出次数；日志/测试用，
    #: 有默认值 ⇒ 只造 6 个字段的 fake ScanResult 不受影响）。
    commits: int = 0
    skipped_links: int = 0
    skipped_size: int = 0
    #: 被本根 include_glob/exclude_glob 排除的文件数（批次 2 卡 2c50f95d）。
    #: 只进日志，不进 run 行 —— run 行列集被 r16/r25 冻结测试钉死，零迁移不加列。
    skipped_glob: int = 0
    incomplete: bool = False
    io_errors: int = 0
    git_repos: int = 0
    git_files_skipped: int = 0
    fts: dict | None = None
    #: 本 root 的**精确 FTS 变更清单**（每项含 rid + 旧/新 filename/content_text）。
    #: 卡 task-5：run 收尾用它逐行增量同步 file_fts，不再全量 rebuild。
    #: 有默认值 ⇒ 只造 6 个字段的 fake ScanResult（r16/r25）不受影响。
    fts_changes: list[dict] | None = None


def resolve_scan_base(host_root: str, host_prefix: str | None = None) -> str:
    """宿主路径 → 容器内可读路径。

    生产：X:/Workspace/temp → /host-ai/temp（容器只读挂载 X:/Workspace）。
    测试/本地：env `TRIDEA_FILE_SCAN_BASE` 直接给出要扫的目录（免挂载、免猜映射）。

    为什么需要这个缝：扫描器要能在**宿主机直跑**的测试里跑，否则所有测试只能进容器，
    而容器里没有 fixture。这是个纯读取路径，不改变生产行为（不设 env 时逐字同旧逻辑）。

    ⚠️ 缝守卫（批次 2 卡 2c50f95d；守卫打在编排层 run_scan_worker，这里只写契约）：
    设了该 env 后**所有根都 resolve 成同一个目录** —— 多根形态下除代表根外的根
    会被 run_scan_worker 的 scan_base 去重跳过，即「多根退化为只扫代表根」。
    该 env 是隔离测试缝，生产多根时绝不许设；run_scan_worker 在 env 生效且
    enabled 根 >1 时每 run 打恰一条 warning，不在这里打（每根/每文件各打一遍会刷屏）。
    """
    override = os.environ.get("TRIDEA_FILE_SCAN_BASE")
    if override:
        return override
    # 原生模式（前缀空串）⇒ 原样返回宿主路径，不拼任何前缀
    # 判据：to_host_path 的契约就是「空前缀 = 逐字返回」
    return to_host_path(host_root, host_prefix)


def _glob_allows(rel: str, include_glob: str, exclude_glob: str) -> bool:
    """这条 rel_path 是否落在本根的 include_glob / exclude_glob 范围内（批次 2 卡 2c50f95d）。

    - 匹配对象 = **相对该根的 rel_path**（os.walk 产物，已归一 "/"）。
    - include_glob 空白视为 "**/*"（与列默认值同义）：空 = 全收，
      绝不把"忘了填"静默解释成"什么都不收" —— 那会让一个根静默清空。
    - exclude_glob 空白 = 不排除。include 不命中或 exclude 命中 ⇒ False。
    - **默认值（"**/*" / ""）下判据恒真** ⇒ 行为与未加过滤前逐字一致
      （cpy3.13 PurePath.full_match 支持 **；探针实测对顶层与嵌套文件都命中，
      负向对照见 tests/test_file_scan_roots3.py 的 G2）。
    - 大小写：full_match 跟随路径风味（Windows 不区分、POSIX 区分），与扫描器
      既有的大小写语义（scan_base 去重 casefold）一致取向。
    """
    inc = (include_glob or "").strip() or "**/*"
    exc = (exclude_glob or "").strip()
    p = PurePath(rel)
    if not p.full_match(inc):
        return False
    if exc and p.full_match(exc):
        return False
    return True


# ---------------------------------------------------------------------------
# 增量扫描的机械底座（R-20261122-03，2026-11-22）
#
# 用户原话：「不应该 全文件巡检吧，只做增量才对。」现役 46k 库的失效链：
# 每文件 2 次 SELECT + 未变行回写 last_seen + reaper/src 全表载入 + 每轮全量
# FTS rebuild = 7–21 分钟长写事务，期间写 503 / 读超时 / ready=false。
# 这一段的三个原语（预载 / 前缀范围 / 分批提交）就是为拆掉那条链而存在。
# ---------------------------------------------------------------------------

#: 扫描内部分批提交的默认变更阈值（让出 SQLite 写锁，别把 46k 文件压进一条长事务）。
DEFAULT_COMMIT_BATCH = 500

#: 覆盖阈值的环境变量（隔离测试与调参用；非法 / ≤0 一律回退默认值并 warning）。
COMMIT_BATCH_ENV = "TRIDEA_FILE_SCAN_COMMIT_BATCH"

#: 单条 SQL 的 IN(...) id 上限。按 id 批处理的语句（reaper 的 missing 状态 / purge /
#: purged src 删除）统一封顶，env 把批次调大也不会撞 SQLite 绑参上限。
MAX_IDS_PER_STATEMENT = 500


def commit_batch_size() -> int:
    """本 run 的分批提交阈值（每次调用现读 env —— 测试要在 run 之间改它）。"""
    raw = (os.environ.get(COMMIT_BATCH_ENV) or "").strip()
    if not raw:
        return DEFAULT_COMMIT_BATCH
    try:
        n = int(raw)
    except ValueError:
        logger.warning("%s=%r 不是整数，回退默认 %d", COMMIT_BATCH_ENV, raw, DEFAULT_COMMIT_BATCH)
        return DEFAULT_COMMIT_BATCH
    if n <= 0:
        logger.warning("%s=%r 必须 > 0，回退默认 %d", COMMIT_BATCH_ENV, raw, DEFAULT_COMMIT_BATCH)
        return DEFAULT_COMMIT_BATCH
    return n


#: 只按条数分批在"变更很少"时最糟：写事务从第一个变更一直开到整轮走完（生产实测：
#: 仅 16 个变更 ⇒ 事务开约 90 秒，其他写者 p95 8 秒、4 次 503）。因此再加一条
#: **时间上限**：距上次提交超过这个秒数就提交、让出写锁。
COMMIT_INTERVAL_ENV = "TRIDEA_FILE_SCAN_COMMIT_SECONDS"
DEFAULT_COMMIT_INTERVAL_SECONDS = 2.0


def commit_interval_seconds() -> float:
    """提交间隔上限（秒）。每次调用现读 env，便于测试与运维调整。"""
    raw = (os.environ.get(COMMIT_INTERVAL_ENV) or "").strip()
    if not raw:
        return DEFAULT_COMMIT_INTERVAL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if value <= 0:
        logger.warning("%s=%r 非法（必须 > 0），回退 %ss",
                       COMMIT_INTERVAL_ENV, raw, DEFAULT_COMMIT_INTERVAL_SECONDS)
        return DEFAULT_COMMIT_INTERVAL_SECONDS
    return value


def commit_due(pending: int, batch_size: int, last_commit: float, now: float,
               interval: float) -> bool:
    """现在该不该提交：攒满批次 **或** 已有变更且距上次提交超过 interval。

    纯函数（时钟与阈值都由调用方传入），便于把两条判据分别钉住。
    """
    if pending <= 0:
        return False
    return pending >= batch_size or (now - last_commit) >= interval


def session_has_uncommitted(session: AsyncSession) -> bool:
    """session 里是否还有未提交的写（new/dirty/deleted）。

    卡 task-6 A：`commit_due()` 只看 pending（文件级变更计数）——若某条写路径
    弄脏了 session 却没计入 pending，写事务会一直开着。走盘循环用它兜底：
    **有脏写 + 时间到 ⇒ 一样让锁**，不依赖计数是否同步。
    """
    return bool(session.new) or bool(session.dirty) or bool(session.deleted)


def _like_prefix(prefix: str) -> str:
    """把字面前缀转成 SQL LIKE 模式（转义 `\\` `%` `_`，调用方配 escape="\\\\"）。

    ⚠️ 必须转义：46k 文件的路径里大量出现 `_`（node_modules、__pycache__），
    不转义时它会被当成单字符通配符 —— 静默把**别的 root 的行**带进来，
    而 this root 的 reaper 就能改到别人的数据。这是范围过滤唯一的安全前提。
    """
    esc = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return esc + "%"


def _chunks(ids: list[str], size: int = MAX_IDS_PER_STATEMENT) -> list[list[str]]:
    """把 id 列表切成 ≤size 的块（保持顺序；size 由常量兜底，不信任 env）。"""
    return [ids[i:i + size] for i in range(0, len(ids), size)]


# ---------------------------------------------------------------------------
# 事件循环侧大读的分页原语（卡 task-10，2026-11-22）
#
# ## 事故形态（生产实测 2026-11-22 11:1x，稳态 100,366 文件、0 新增）
#
# 走盘移出事件循环（task-8）之后 ready 最长仍有 **6982ms**。剩下的是三处
# **一次性物化 10 万行**的同步读，全在事件循环上：
#   A) `_preload_location_states`：一次 select 10 万行列（仍是同步物化）；
#   B) reaper：一次 select 10 万行 + Python 比对；
#   C) `rebuild_search_src`：`select(FileLocation, FileEntry)` 物化 ~20 万 ORM 对象。
# 10 万行合成库实测单段连续占用：C 3.3s / A 154ms / B 120ms（C 的 ORM 实例化是大头）。
#
# ## 拆法
#
# 三处都改成「**主键游标分页 + 每页之间 `await asyncio.sleep(0)`**」：
#   · 每页是**独立短查询**（不是一条长事务里的流式游标）⇒ 中途 commit / 写别的表
#     都不影响下一页；reaper 的 `commit_batch()` 也能安全插在页与页之间。
#   · 只 select 需要的列（不实例化 ORM 对象）；页大小默认 1000（env 可调）。
# 10 万行实测单段连续占用降到 ~10–40ms（见 task-10 交付报告的修前/修后数字）。
# ---------------------------------------------------------------------------

#: 事件循环侧分批读的默认页大小（preload / reaper / rebuild_search_src 共用）。
DEFAULT_READ_BATCH = 1000

#: 覆盖读页大小的环境变量（隔离测试与调参用；非法 / ≤0 回退默认并 warning）。
READ_BATCH_ENV = "TRIDEA_FILE_SCAN_READ_BATCH"

#: 写阶段每批的行数（卡 task-13）：一份 executemany + 一次 commit = 一次短写锁窗。
#: 与读页大小**分开**成两个 env：读页大小管事件循环让出频率，写批大小管写锁窗宽度；
#: 合成一个旋钮会让「把读页调小」意外把写批也调碎（10 万行 × 页 50 = 2000 次 commit）。
DEFAULT_WRITE_BATCH = 1000
WRITE_BATCH_ENV = "TRIDEA_FILE_SCAN_WRITE_BATCH"


def read_batch_size() -> int:
    """本 run 的读页大小（每次调用现读 env —— 测试要在 run 之间改它）。"""
    raw = (os.environ.get(READ_BATCH_ENV) or "").strip()
    if not raw:
        return DEFAULT_READ_BATCH
    try:
        n = int(raw)
    except ValueError:
        logger.warning("%s=%r 不是整数，回退默认 %d", READ_BATCH_ENV, raw, DEFAULT_READ_BATCH)
        return DEFAULT_READ_BATCH
    if n <= 0:
        logger.warning("%s=%r 必须 > 0，回退默认 %d", READ_BATCH_ENV, raw, DEFAULT_READ_BATCH)
        return DEFAULT_READ_BATCH
    return n


def write_batch_size() -> int:
    """写阶段每批的行数（每次调用现读 env —— 测试要在 run 之间改它）。

    默认 1000：合成 10 万行实测 Core executemany 1000 行 ≈ 16ms，一次批提交的
    写锁窗远小于验收阈值 300ms；非法 / ≤0 回退默认并 warning（与 read_batch_size 同口径）。
    """
    raw = (os.environ.get(WRITE_BATCH_ENV) or "").strip()
    if not raw:
        return DEFAULT_WRITE_BATCH
    try:
        n = int(raw)
    except ValueError:
        logger.warning("%s=%r 不是整数，回退默认 %d", WRITE_BATCH_ENV, raw, DEFAULT_WRITE_BATCH)
        return DEFAULT_WRITE_BATCH
    if n <= 0:
        logger.warning("%s=%r 必须 > 0，回退默认 %d", WRITE_BATCH_ENV, raw, DEFAULT_WRITE_BATCH)
        return DEFAULT_WRITE_BATCH
    return n


async def _paginate(
    session: AsyncSession,
    stmt,
    cursor_col,
    batch_size: int,
):
    """按 `cursor_col` 升序做 **keyset 分页**，每页之间 `await asyncio.sleep(0)`。

    为什么是 keyset（`WHERE cursor > last`）而不是 OFFSET：OFFSET 在大表上越翻越慢
    （SQLite 要数过前面所有行），keyset 每页都从上一页末尾直接续查，总代价线性。

    `cursor_col` 必须是**单列、非空、可排序**的主键/唯一列；本模块用
    `FileLocation.id`（UUID 字符串）/ `FileSearchSrc.rid`（自增整数）/ `FileNote.id`。
    查询结果的**第一列**必须就是 `cursor_col`（这里用 `rows[-1][0]` 取下一页游标）。

    收尾用 `len(rows) < batch_size` 判定：少发一次必然空的查询（0 变更扫描的
    SELECT 计数判据见 test_file_scan_incremental）。
    """
    if batch_size <= 0:      # 防御：调用方传坏值时退回默认，不让死循环
        batch_size = DEFAULT_READ_BATCH
    last = None
    while True:
        page_stmt = stmt if last is None else stmt.where(cursor_col > last)
        rows = (await session.execute(
            page_stmt.order_by(cursor_col).limit(batch_size))).all()
        if not rows:
            return
        yield rows
        if len(rows) < batch_size:
            return
        last = rows[-1][0]
        # 让出事件循环：本页的 SQL 物化 + 调用方处理都发生在这次 await 之前，
        # 所以单段连续占用的上界 = 一页 + 一页的处理时间（实测 ~10–40ms/千行）。
        await asyncio.sleep(0)


@dataclass(frozen=True)
class _LocationState:
    """扫描开始时预载的一条位置行 —— 纯内存判据，**不持有 ORM 对象**。

    只带判定"能不能零写跳过"所需的 4 个值（id/mtime/size/正文是否已抽）。
    正文是否已抽用布尔表达，绝不把 FileEntry.content_text（≤64KB/行）读进内存。
    """

    id: str
    mtime: float
    size: int
    entry_text_missing: bool


async def _preload_location_states(
    session: AsyncSession, scope_prefix: str
) -> dict[str, _LocationState]:
    """分页预载本 root 的位置行 → `host_path -> _LocationState`。

    ## 为什么必须预载

    旧实现每个文件先 SELECT FileLocation、再 SELECT FileEntry（2 次/文件）：
    46k 文件 = 9.3 万次往返，这是 7–21 分钟的主要来源。预载把"逐文件查库"
    变成"每 root 一次范围读 + 纯内存字典查找"。

    ## 卡 task-10：一次 `.all()` 物化 10 万行会堵事件循环

    生产 10 万文件稳态实测 ready 最长 6982ms。本函数原先一次 `.all()` 把 10 万行
    全部拉进内存（合成 10 万行实测单段连续占用 154ms，叠加其它读即进入秒级）。
    现在按 `FileLocation.id` 游标分页（`_paginate`），每页之间让出事件循环，
    单段占用降到个位毫秒；**只取需要的列**（不实例化 ORM 对象），语义逐项不变：
    返回的仍是同一个 `host_path -> _LocationState` 字典。

    ## 为什么范围过滤用 host_path 前缀而不是 root_id

    root_id 是后加列（有回填）；而本函数要判的是"磁盘上这个 host_path 是否已经
    见过"，判据与写入路径（`host_path` 构造）必须同源 —— 前缀才是同一件事。
    前缀已转义（见 `_like_prefix`），不会把别的 root 带进来。
    """
    stmt = (
        select(
            FileLocation.id,
            FileLocation.host_path,
            FileLocation.mtime,
            FileLocation.size,
            FileEntry.id,
            FileEntry.content_text.is_(None),
            FileEntry.is_text,
        )
        .select_from(FileLocation)
        .outerjoin(FileEntry, FileEntry.id == FileLocation.file_entry_id)
        .where(FileLocation.host_path.like(_like_prefix(scope_prefix), escape="\\"))
    )
    out: dict[str, _LocationState] = {}
    async for page in _paginate(session, stmt, FileLocation.id, read_batch_size()):
        for loc_id, host_path, mtime, size, entry_id, text_is_null, is_text in page:
            # 与旧实现逐字同义：entry 缺失，或「没有正文 + 未曾判定为二进制」⇒ 正文还没抽
            text_missing = (entry_id is None) or (bool(text_is_null) and is_text is not False)
            out[host_path] = _LocationState(
                id=loc_id, mtime=mtime or 0.0, size=size or 0, entry_text_missing=text_missing,
            )
    return out


# ---------------------------------------------------------------------------
# 走盘移出事件循环（卡 task-8 / a6445d72，2026-11-22）
#
# ## 事故形态（生产实测 2026-11-22 09:53-09:54）
#
# 数据库锁窗都修掉之后（FTS 增量、入口提前 commit、图注短事务、git 探测前后
# commit），全窗口写探测的 p95 从 8.0s 降到 0.72s，但一轮 78,379 文件的扫描里
# `/api/health/ready` 最长仍有 **5.1 秒**，而同时段日志**没有**持续
# `database is locked` ⇒ 剩下的不是锁，是**事件循环被同步走盘堵住**：
# `os.walk` + 每文件多次 `os.lstat`（`is_link` 里就两次）+ glob 过滤 +
# 「未变文件」的纯内存判定，全部在 async 函数里同步跑；7.8 万文件几十秒，
# 期间所有 HTTP 请求排队。
#
# ## 拆法
#
# 工作线程只做**纯只读**：`os.walk` / `lstat` / 软链与 junction 判定 /
# `.git` 与裸仓库判定 / glob 过滤 —— 每 `batch_size` 条交回一批
# `(entries, done)`。事件循环侧消费批次做 preload 查表、`_upsert_location`、
# 按既有 `commit_due` 分批提交。
#
# **数据库写仍全部在事件循环上**（async session / ORM 绝不跨线程 —— 硬约束，
# 代码审查与 tests/test_scan_walk_offload.py 的断言都盯这一条）。
# ---------------------------------------------------------------------------

#: 走盘线程每批交回事件循环的候选文件数。
#: 太小 ⇒ 线程往返次数多；太大 ⇒ 事件循环单批处理变长（每批之间才让出）。
DEFAULT_WALK_BATCH = 500

#: 覆盖走盘批次的环境变量（隔离测试与调参用；非法 / ≤0 一律回退默认值并 warning）。
WALK_BATCH_ENV = "TRIDEA_FILE_SCAN_WALK_BATCH"


def walk_batch_size() -> int:
    """本 run 的走盘批次（每次调用现读 env —— 测试要在 run 之间改它）。"""
    raw = (os.environ.get(WALK_BATCH_ENV) or "").strip()
    if not raw:
        return DEFAULT_WALK_BATCH
    try:
        n = int(raw)
    except ValueError:
        logger.warning("%s=%r 不是整数，回退默认 %d", WALK_BATCH_ENV, raw, DEFAULT_WALK_BATCH)
        return DEFAULT_WALK_BATCH
    if n <= 0:
        logger.warning("%s=%r 必须 > 0，回退默认 %d", WALK_BATCH_ENV, raw, DEFAULT_WALK_BATCH)
        return DEFAULT_WALK_BATCH
    return n


@dataclass(frozen=True)
class WalkEntry:
    """走盘线程交回事件循环的一条候选文件（纯数据，**不含任何 ORM 对象**）。

    字段刻意只有 4 个标量 / 不可变值：线程里不许出现 session 或 ORM 对象，
    交回事件循环的也只能是这种可安全跨线程的普通值。
    """

    #: 入索引用的宿主路径（= host_base + "/" + rel，与 preload/reaper 判据同源）
    host_path: str
    #: 相对扫描根的路径（已归一 "/"，glob 过滤与 path_rule 用的就是它）
    rel: str
    #: 磁盘上真正可读的绝对路径（sha256 / 正文抽取用）
    full: str
    #: 走盘线程里的 lstat 结果（S_ISREG 已在产出前判过）
    st: os.stat_result


@dataclass
class WalkStats:
    """走盘线程里的只读计数（线程累加、事件循环收尾读走）。

    这些计数与 `ScanResult` 的 4 个字段同名同义，但**不在线程里写 ScanResult** ——
    ScanResult 是事件循环侧的对象，线程碰它就越界了。
    """

    skipped_links: int = 0
    skipped_glob: int = 0
    git_files_skipped: int = 0
    files: int = 0          # 交回的候选文件数（= 走盘侧看见的 scanned 候选）
    dirs: int = 0           # 走过的目录数（日志用）


def walk_root_batched(
    scan_base: str,
    root,
    batch_size: int = DEFAULT_WALK_BATCH,
    *,
    host_base: str | None = None,
    stats: WalkStats | None = None,
):
    """把「走盘」挪进工作线程，按批产出 `(list[WalkEntry], done)`（卡 task-8）。

    ## 调用位置与线程边界（硬约束）

    本函数**在事件循环线程被调用**：只做参数快照（`include_glob` / `exclude_glob`
    两个字符串 + 路径），**不碰磁盘**。真正的 `os.walk` / `lstat` / 链接判定 /
    `.git` 判定 / glob 过滤在 `_walk_batched_impl` 里，由 `asyncio.to_thread`
    在**工作线程**执行 —— 那里只用 os / os.path / stat 原语，**绝不**碰
    async session / ORM（先快照再进线程，就是为了不让 ORM 属性跨线程求值）。

    `root`：任何带 `include_glob` / `exclude_glob` 的根对象（生产是 ScanRoot）。
    两个值在这里（事件循环侧）读成 str 再传下去。

    `stats`：可选的 `WalkStats` 收集器（跳过/候选计数由线程累加）。
    不传则内部新建；调用方要读计数就得自己传一个进来。

    产出的最后一批带 `done=True`（可能为空批）；之后生成器结束。
    """
    if batch_size is None or batch_size <= 0:
        logger.warning("walk batch_size=%r 非法（必须 > 0），回退默认 %d",
                       batch_size, DEFAULT_WALK_BATCH)
        batch_size = DEFAULT_WALK_BATCH
    include_glob = getattr(root, "include_glob", "") or ""
    exclude_glob = getattr(root, "exclude_glob", "") or ""
    if not isinstance(include_glob, str) or not isinstance(exclude_glob, str):
        raise TypeError(
            "walk_root_batched: include_glob/exclude_glob 必须在线程外快照成 str "
            "（不许把 ORM 对象带进工作线程）")
    return _walk_batched_impl(
        scan_base,
        host_base if host_base is not None else scan_base,
        include_glob,
        exclude_glob,
        int(batch_size),
        stats if stats is not None else WalkStats(),
    )


def _walk_batched_impl(
    scan_base: str,
    host_base: str,
    include_glob: str,
    exclude_glob: str,
    batch_size: int,
    stats: WalkStats,
):
    """**工作线程内执行**的走盘分页器（纯只读：无 await、无 session、无 ORM）。

    语义与改造前的同步走盘逐项一致（逐条对照 `scan_root` 旧实现）：
      · 软链 / junction ⇒ `skipped_links += 1`，不产出；
      · `.git` 子树与裸仓库 ⇒ `git_files_skipped += 1`，不产出；
      · glob 不在范围 ⇒ `skipped_glob += 1`，不产出；
      · lstat 失败 / 非普通文件 ⇒ 静默跳过（与旧实现一样不计数）；
      · 产出的每条带 host_path / rel / full / stat 结果。
    """
    if not isinstance(include_glob, str) or not isinstance(exclude_glob, str):
        raise TypeError("_walk_batched_impl 只接受 str glob（工作线程内不许出现 ORM 对象）")
    batch: list[WalkEntry] = []
    for dirpath, dirnames, filenames in os.walk(scan_base, followlinks=False):
        stats.dirs += 1
        # 逐目录剔除链接（os.walk 自己不跟随，但会把链接目录列进 dirnames）
        keep = []
        for d in dirnames:
            full = os.path.join(dirpath, d)
            if is_link(full):
                stats.skipped_links += 1
                continue
            # .git 整个子树跳过：里面的文件归 git 管，不建 location
            # ⚠️ 还要认**裸仓库**：`bk.git` 这种本身就是仓库根（里面直接是
            #    objects/refs/HEAD，没有外层工作区）。实测漏掉它会让 345 行
            #    .git 内部文件重新进队列 —— 判据不能只认 ".git" 这个字面名。
            if d == ".git" or _is_bare_git_dir(full):
                stats.git_files_skipped += 1
                continue
            keep.append(d)
        dirnames[:] = keep

        for fn in filenames:
            full = os.path.join(dirpath, fn)
            if is_link(full):
                stats.skipped_links += 1
                continue
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = os.path.relpath(full, scan_base).replace("\\", "/")
            # 本根的 glob 过滤（批次 2 卡 2c50f95d）：不在范围 ⇒ 不进 seen、不计数。
            # reaper 会把"上轮扫过、本轮被排除"的路径标 missing —— 正确语义：
            # 改 glob 就是把那条路径移出该根的巡检范围，不是扫描器漏了它。
            if not _glob_allows(rel, include_glob, exclude_glob):
                stats.skipped_glob += 1
                continue
            batch.append(WalkEntry(
                host_path=host_base + "/" + rel, rel=rel, full=full, st=st,
            ))
            stats.files += 1
            if len(batch) >= batch_size:
                yield batch, False
                batch = []
    yield batch, True


def _advance_walk(walk_gen):
    """**工作线程侧**：把走盘生成器推进一批，返回 `(batch, thread_seconds)`；结束返回 None。

    线程耗时在这里就地测量 —— 只计真正走盘的时间，不含线程排队/切换，
    与事件循环侧 `await to_thread(...)` 的等待耗时是两条独立口径（日志分开记）。
    除推进生成器外什么都不做（不碰 session / ORM）。
    """
    t0 = time.monotonic()
    try:
        batch = next(walk_gen)
    except StopIteration:
        return None
    return batch, time.monotonic() - t0


async def scan_root(session: AsyncSession, root: ScanRoot, host_prefix: str | None = None) -> ScanResult:
    """扫描一个 root。只读磁盘；不移动、不删除任何文件。

    ## 增量语义（R-20261122-03，2026-11-22）

    用户原话：「不应该 全文件巡检吧，只做增量才对。」分三层落实：

    1. **一次性预载**本 root 的位置行（`_preload_location_states`，SQL 前缀过滤，
       不整表载入）→ 逐文件在内存判 mtime+size+正文是否齐；齐 ⇒ **零 ORM 写**
       （旧实现每文件 2 次 SELECT 且回写 last_seen，等于每轮把所有未变行弄脏）。
    2. **真有变更的文件**才走原 upsert（哈希 / 复用 entry / 更新 location）。
    3. **分批提交**：变更攒到 `TRIDEA_FILE_SCAN_COMMIT_BATCH`（默认 500）就 commit
       一次、让出 SQLite 写锁；异常时 rollback 只丢当前未提交批，已提交批保留，
       run 由调用方（run_scan_worker）标 failed 并写 error_message。

    不变项：磁盘零变更、软链/.git/裸仓库/glob 过滤、first_seen 只写一次、
    status=indexed/missing、`ScanResult` 既有字段语义（未变计入新增的 `unchanged`，
    **不再**混进 `updated`）。

    ## last_seen 的口径（本卡明确取舍）

    未变文件**不**回写 last_seen。理由：用户点名的根因就是"每轮把所有未变行弄脏"；
    而 last_seen 只被展示/排序消费（判定/闸门不用它，grep 结论见卡 task-1）。
    代价：未变行的 last_seen 不再前进（停在它上次真的变更/被判 missing 的时刻）。
    """
    result = ScanResult()
    root_host = root.host_root.rstrip("/\\")
    scan_base = resolve_scan_base(root_host, host_prefix)
    base_override = os.environ.get("TRIDEA_FILE_SCAN_BASE")
    if not os.path.isdir(scan_base):
        logger.warning("scan root missing: %s (mapped %s)", root.host_root, scan_base)
        return result

    if root.first_scan_at is None:
        root.first_scan_at = utcnow()
    root.last_scan_at = utcnow()
    now = utcnow()

    # host_path 的构造与 reaper/preload 的范围判据必须同源：
    # 测试缝生效时扫描落在 scan_base，两边都换成 scan_base（否则在缝下范围过滤会全落空）。
    host_base = scan_base if base_override else root_host
    scope_prefix = host_base + "/"
    batch_size = commit_batch_size()
    interval = commit_interval_seconds()

    pending = 0                     # 自上次 commit 以来累积的变更条数（文件级 + reaper 级）
    purged_ids: list[str] = []      # 本轮待 purge 的 location id（与 src 同批删，见 rebuild）
    last_commit = time.monotonic()  # 时间上限判据的起点（见 commit_interval_seconds）

    async def commit_batch(*, force: bool = False) -> None:
        """提交本批写入、让出 SQLite 写锁。

        `force=True` 用于「session 有未提交写但 pending==0」的形态（见走盘循环）：
        正常批提交要求 pending>0，否则一次无变更扫描会被入口那笔元数据写拖住。
        """
        nonlocal pending, last_commit
        if pending <= 0 and not force:
            return
        await session.flush()
        await session.commit()
        result.commits += 1
        pending = 0
        last_commit = time.monotonic()

    try:
        # ── 入口元数据先落地（卡 task-6 A/R-A，2026-11-22）────────────────
        # 上面 root.first_scan_at/last_scan_at 是入口就赋值的脏写；不先落库的话，
        # `_sync_git_repos` 的查询 autoflush 会把写事务打开，然后**在写事务里**跑
        # `.git` 目录遍历 + git 子进程（git_probe.probe_repo，可达数秒）；而
        # commit_due() 只在 pending>0 时提交 ⇒ 零变更/稀疏变更的扫描全程没有中途
        # 提交点，写事务一直开到收尾，横跨 preload + 整段 os.walk（生产实测 ~35s）。
        # 先提交一次把入口元数据落库，接着的 git 探测/走盘就不持写事务。
        # ⚠️ 这次提交**不计入 result.commits**：该口径是「中途分批让锁」次数
        #    （见 test_file_scan_incremental 的 0 变更断言），元数据落库不算批。
        await session.commit()
        last_commit = time.monotonic()

        # ── git 仓库探测（P1，2026-11-05）──────────────────────────────
        # 为什么要先探：.git 下几百个 objects 文件如果都建 location，
        # 会在队列/统计/覆盖率里变成永远不处置的噪声。改为「文件不建行 + 仓库建聚合行」。
        try:
            loop_lag.set_phase("git_probe")
            await _sync_git_repos(session, root, scan_base, root_host, base_override, result)
        except Exception:  # noqa: BLE001
            # git 探测失败不许毁掉整轮扫描（可能没装 git / 权限问题）
            logger.warning("git repo probe failed", exc_info=True)

        # git 聚合行落库、并让出写锁：走盘/preload 之前不允许持写事务（卡 task-6 A）。
        await session.commit()
        last_commit = time.monotonic()

        # 本轮生效的规则（一次性载入，避免每个文件查一次库）
        all_rules = (await session.execute(select(PathRule))).scalars().all()
        rules = [r for r in all_rules if r.root_id in (None, root.id)]

        # 与本次扫描**同一解析基地址**的根集合：run_scan_worker 会把"解析后相等/嵌套"的
        # 启用根去重成一次扫描，但它们名下的历史行属于同一棵物理树 —— src 同步必须覆盖
        # 它们（root_id、以及各自的 host_root 前缀），否则被跳过根的 src 行会从范围查询里
        # 静默消失（r20 冻结夹具正是这种形态：/fixture 根与默认根在同一条测试缝下解析成
        # 同一目录，只有代表根被扫；且那行是 root_id=NULL 的老行，只能靠路径认领）。
        scope_root_ids: list[str] = [root.id]
        scope_root_hosts: list[str] = [root_host]
        for rid, hr in (await session.execute(
            select(ScanRoot.id, ScanRoot.host_root).where(ScanRoot.enabled == True)  # noqa: E712
        )).all():
            if rid == root.id:
                continue
            hr = (hr or "").rstrip("/\\")
            if resolve_scan_base(hr, host_prefix) == scan_base:
                scope_root_ids.append(rid)
                if hr and hr not in scope_root_hosts:
                    scope_root_hosts.append(hr)

        # ── 增量核心：一次性预载本 root 的位置行（逐文件判定改在内存里做）──
        loop_lag.set_phase("preload")
        preloaded = await _preload_location_states(session, scope_prefix)

        seen_paths: set[str] = set()

        # ── 走盘：工作线程分批产出，事件循环侧消费（卡 task-8 / a6445d72）──────
        # 旧实现把 os.walk + 每文件 lstat/is_link/glob 过滤全放在本协程里同步跑：
        # 生产实测 7.8 万文件一轮，期间几乎没有 await ⇒ 事件循环被独占数十秒、
        # `/api/health/ready` 最长 5.1s。现在线程只产数据（纯只读），下面的循环体
        # 是事件循环侧：消耗批次 → preload 查表 → upsert → commit_due 分批提交。
        # ⚠️ 线程侧绝不碰 session / ORM；ScanResult 只在这里（事件循环侧）写。
        walk_batch = walk_batch_size()
        walk_stats = WalkStats()
        walk_gen = walk_root_batched(
            scan_base, root, batch_size=walk_batch, host_base=host_base, stats=walk_stats,
        )
        walk_batches = 0
        walk_thread_seconds = 0.0
        walk_wait_seconds = 0.0
        while True:
            # phase 归因（卡 task-11）：等线程时事件循环是自由的（"walk"），
            # 真正可能阻塞的是下面的逐条 upsert（"upsert"）。
            loop_lag.set_phase("walk")
            t_wait = time.monotonic()
            advanced = await asyncio.to_thread(_advance_walk, walk_gen)
            wait_s = time.monotonic() - t_wait
            if advanced is None:
                break
            walk_wait_seconds += wait_s
            (entries, done), thread_s = advanced
            walk_thread_seconds += thread_s
            walk_batches += 1
            loop_lag.set_phase("upsert")
            for entry in entries:
                host_path = entry.host_path
                seen_paths.add(host_path)
                result.scanned += 1
                try:
                    changed = await _upsert_location(
                        session, root, rules, host_path, entry.rel, entry.full, entry.st,
                        now, result, preloaded=preloaded,
                    )
                except OSError:
                    # 单文件 IO 错误不许毁掉整轮（并发写是常态）
                    result.io_errors += 1
                    logger.debug("skip unreadable file during scan: %s", entry.full)
                    changed = False
                if changed:
                    pending += 1
                # 条数满 **或** 时间到就提交（时间判据要每文件都查：变更稀少时
                # 可能很久才来下一个变更，只靠 changed 分支会让事务一直开着）。
                now_ts = time.monotonic()
                due = commit_due(pending, batch_size, last_commit, now_ts, interval)
                if not due and pending == 0 and (now_ts - last_commit) >= interval:
                    # 卡 task-6 A 兜底：有未提交脏写但 pending 没记到 ⇒ 时间到也让锁
                    # （正常路径 entry 元数据写已在走盘前 commit，这里防未来新增写路径复发）。
                    due = session_has_uncommitted(session)
                if due:
                    await commit_batch(force=True)
            if done:
                break

        # 线程侧计数在走盘结束后一次回填（线程不写 ScanResult —— 那是事件循环的对象）。
        result.skipped_links += walk_stats.skipped_links
        result.skipped_glob += walk_stats.skipped_glob
        result.git_files_skipped += walk_stats.git_files_skipped
        # 线程累计耗时 vs 事件循环等待耗时**分开记**（口径见 _advance_walk 注释）：
        #   thread_walk = 线程里真正走盘的时间；loop_wait = 事件循环等线程的时间。
        # 两者差距大 ⇒ 批次大小 / 线程池排队值得调（TRIDEA_FILE_SCAN_WALK_BATCH）。
        logger.info(
            "scan root %s: walk offloaded — batches=%d walk_batch=%d files=%d dirs=%d "
            "skipped_links=%d skipped_glob=%d git_files_skipped=%d "
            "thread_walk=%.2fs loop_wait=%.2fs",
            root.host_root, walk_batches, walk_batch, walk_stats.files, walk_stats.dirs,
            walk_stats.skipped_links, walk_stats.skipped_glob, walk_stats.git_files_skipped,
            walk_thread_seconds, walk_wait_seconds,
        )

        if result.skipped_glob:
            logger.info("scan root %s: %d paths outside include_glob/exclude_glob",
                        root.host_root, result.skipped_glob)

        # 走盘尾批不足条数/时间阈值时也必须在后续只读分页前结束事务。
        # session 的 ORM 对象可能已被 autoflush，不能只看 new/dirty 判断写锁。
        # 尾批收尾仍不计入 result.commits（既有口径只数循环中的分批让锁）。
        if pending:
            await session.commit()
            pending = 0
            last_commit = time.monotonic()

        # ── reaper：上轮有、本轮无 ⇒ missing（不删行，保留审计轨迹）──────
        #
        # R-20261122-03：范围在 SQL 里过滤（只载本 root 的行，不整表载入）；
        # 判定语义不变 —— 以**本轮 seen 集合**为准。
        #
        # ⚠️ 例外：**被规则排除的路径**（.git 子树 / 裸仓库）要真删，不是标 missing。
        #    理由：它们不是「暂时不见了」，而是「按设计不该在索引里」。留着标 missing
        #    会让每次扫描都带着几百条假 missing（实测漏掉裸仓库时 345 条）。
        #
        # 卡 task-10：这里原先一次 `.all()` 物化 10 万行 + Python 比对（合成 10 万行
        # 实测单段连续占用 ~120ms，生产整数万行时随行数线性放大）。改成按
        # `FileLocation.id` 游标分页（`_paginate`），每页之间让出事件循环；
        # 判定语义（seen 集合 / 排除路径真删 / 只标 missing 不删行）逐项不变。
        reaper_stmt = (
            select(FileLocation.id, FileLocation.host_path, FileLocation.status)
            .where(FileLocation.host_path.like(_like_prefix(scope_prefix), escape="\\"))
        )
        loop_lag.set_phase("reaper")
        missing_ids: list[str] = []
        purge_ids: list[str] = []

        async def flush_reaper_batch(and_commit: bool = False) -> None:
            nonlocal pending
            if missing_ids:
                for chunk in _chunks(missing_ids):
                    # 单条语句批量把状态置 missing；last_seen 只在原值为 NULL 时补 now
                    #（与旧实现 `loc.last_seen = loc.last_seen or now` 逐字同义）。
                    await session.execute(
                        update(FileLocation)
                        .where(FileLocation.id.in_(chunk))
                        .values(status="missing",
                                last_seen=func.coalesce(FileLocation.last_seen, now))
                    )
                missing_ids.clear()
            if purge_ids:
                # 保留 location 作为失败后的范围锚：src 读完后再同批删两表。
                # 若先删并提交，后续 src 读取失败会留下无法按 root 找回的孤儿。
                purged_ids.extend(purge_ids)
                purge_ids.clear()
            if and_commit and pending:
                await commit_batch()

        async for reaper_page in _paginate(
            session, reaper_stmt, FileLocation.id, read_batch_size()
        ):
            for loc_id, host_path, status in reaper_page:
                if host_path in seen_paths:
                    continue
                if _is_excluded_path(host_path):
                    purge_ids.append(loc_id)
                elif status not in ("missing", "disposed"):
                    missing_ids.append(loc_id)
                else:
                    continue
                pending += 1
                if commit_due(pending, batch_size, last_commit, time.monotonic(), interval):
                    await flush_reaper_batch(and_commit=True)
        await flush_reaper_batch()
        # reaper 尾批也要在 src 的三处只读分页前让锁；execute 后 ORM 可以是净的，
        # 但 SQLite 仍持写事务。没有变更时不增加提交，尾批也不计 result.commits。
        if pending:
            await session.commit()
            pending = 0
            last_commit = time.monotonic()

        if purged_ids:
            logger.info("purged %d excluded paths (git-internal)", len(purged_ids))

        # ── FTS 源表同步（只处理本 root 的范围；purged 行的 src 显式删）──────
        loop_lag.set_phase("src_sync")
        result.fts = await rebuild_search_src(
            session,
            scope_prefix=scope_prefix,
            scope_root_ids=scope_root_ids,
            scope_root_hosts=scope_root_hosts,
            purged_location_ids=purged_ids,
        )
        # 精确变更清单（rid + 旧/新值）走 session.info 旁路带出：run 收尾要用它逐行
        # 增量同步 file_fts（不再全量 rebuild）。返回 dict 恰好 4 键的冻结契约不能动。
        result.fts_changes = take_fts_changes(session)
        # 本根收尾提交：让「位置行 + src 同步」一起落地。不提交的话，多根场景里
        # 下一根失败触发 rollback 时，会把已扫描根**未提交**的 src 变更一起回滚
        # ⇒ 留下"location 已提交、src 缺失"的窗口（搜索暂时看不到新文件）。
        await session.commit()
    except BaseException:
        # 异常（含任务取消）：只丢"当前未提交批"，已 commit 的批保留。
        # 必须回滚到 session 可用，否则调用方连 `run.status=failed` + error_message
        # 都写不进去（api/files.py 的 finally 还要 commit 一次）。
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001
            logger.warning("rollback after scan failure failed", exc_info=True)
        raise
    return result


#: origin_kind 的规则判定表。**纯规则、可枚举、不猜**。
#: 判据优先级从高到低，命中即返回。
ORIGIN_RULES = [
    # 路径里出现 .git/ 或 build 目录名 -> 对应来源
    (r"(?i)(^|/)\.git(/|$)", "repo_internal"),
    (r"(?i)(^|/)(node_modules|dist|build|out|target|__pycache__|\.venv|\.next|\.cache)(/|$)", "build_artifact"),
    (r"(?i)(^|/)(vendor|third_party|external)(/|$)", "vendored"),
]

#: 已知的一次性产物扩展名（构建产物）
BUILD_ARTIFACT_EXTS = {
    ".pyc", ".pyo", ".o", ".obj", ".lib", ".a", ".class", ".jar",
    ".pack", ".idx", ".rev",
}


def compute_origin_kind(rel_path: str, ext: str) -> str:
    """按**纯规则**判定来源。判不出就是 unknown —— 不猜。

    ## 为什么要分类

    用户痛点：「不知道要不要删，不删就越积越多」。分类是让「该不该问人」
    变成可判定的第一步：unknown 才需要问，已知来源可以直接给建议。

    ## 边界

    本函数**不判断文件能不能删**，只判断「它大概从哪来」。
    删除永远人工（API 层硬闸）。
    """
    rel = rel_path or ""
    for pattern, kind in ORIGIN_RULES:
        if re.search(pattern, rel):
            return kind
    if ext.lower() in BUILD_ARTIFACT_EXTS:
        return "build_artifact"
    return "unknown"


def match_path_rule(
    rel_path: str,
    rules: list[PathRule],
) -> PathRule | None:
    """按 longest-prefix 找命中的 path_rule。

    ## 匹配顺序（三段式，来自多角色裁决 2026-11-05）

      1. rel_dir_prefix 必须前缀匹配 rel_path 所在目录
      2. name_pattern（若有）必须等于**最后一段**（不做通配）
      3. 多条命中取 rel_dir_prefix 最长的；同长取带 name_pattern 的（更具体）

    ⚠️ 不允许通配符：`*` / `?` / `**` 一律不当模式用，按字面比对。
    """
    if not rel_path:
        return None
    rel = rel_path.replace("\\", "/")
    name = rel.rsplit("/", 1)[-1]
    dir_part = rel.rsplit("/", 1)[0] if "/" in rel else ""

    best: PathRule | None = None
    for rule in rules:
        prefix = (rule.rel_dir_prefix or "").strip("/")
        if prefix:
            if not (dir_part == prefix or dir_part.startswith(prefix + "/")):
                continue
        if rule.name_pattern:
            if name != rule.name_pattern:
                continue
        if best is None:
            best = rule
        else:
            best_len = len((best.rel_dir_prefix or "").strip("/"))
            cur_len = len(prefix)
            if cur_len > best_len:
                best = rule
            elif cur_len == best_len and rule.name_pattern and not best.name_pattern:
                best = rule
    return best


async def _sync_git_repos(
    session: AsyncSession,
    root: ScanRoot,
    scan_base: str,
    root_host: str,
    base_override: str | None,
    result: ScanResult,
) -> None:
    """探测扫描根下所有 git 仓库，写 git_repos 聚合行。**只读、不联网。**

    ## 卡 task-11：探测挪进工作线程（事件循环不再被 os.walk + git 子进程堵住）

    生产 `X:\\Workspace\\temp` 约 7 个仓库：`find_repos` 要对整棵 10 万文件树做一次
    `os.walk`，`probe_repo` 每个仓库还要起 4 个 `git` 子进程 + 遍历 `.git`。
    task-10 的 20k 夹具（仅 2 仓）实测这段就 **30 + 129 + 153ms**；10 万行 +
    多仓的生产形态下它正好落在「ready max 2538ms / 写 p95 1005ms」的量级。

    线程边界与 task-8 走盘完全同法：
      · 线程里只做 `os.walk` / `os.lstat` / `git` 子进程（纯只读，不碰 session/ORM）；
      · 回事件循环再写 `git_repos`（async session 不跨线程 —— 硬约束）；
      · 每个仓库一次 `to_thread`：仓库之间回事件循环一次，长探测不会把多个仓库的
        耗时叠成一段连续占用（单段上限 = 最慢的那一个仓库）。
    语义逐项不变：同样的 `find_repos` 结果、同样的 `probe_repo` 字段、同样的
    「消失仓库删聚合行」判据。
    """
    loop_lag.set_phase("git_probe")
    # 线程侧：纯只读的仓库枚举（os.walk + 链接判定）
    repos = await asyncio.to_thread(git_probe.find_repos, scan_base)
    existing = {
        r.repo_root: r for r in (await session.execute(select(GitRepo))).scalars().all()
    }
    seen = set()
    for repo_abs in repos:
        rel = os.path.relpath(repo_abs, scan_base).replace("\\", "/")
        if rel == ".":
            rel = ""
        repo_host = ((scan_base if base_override else root_host) + "/" + rel).rstrip("/")
        seen.add(repo_host)
        # 线程侧：只读探测（git 子进程 + .git 目录统计），失败一律降级不抛
        info = await asyncio.to_thread(git_probe.probe_repo, repo_abs)
        row = existing.get(repo_host)
        if row is None:
            row = GitRepo(repo_root=repo_host)
            session.add(row)
        row.root_id = root.id
        row.remote_url = info.remote_url
        row.remote_kind = info.remote_kind
        row.last_commit_at = info.last_commit_at
        row.last_commit_sha = info.last_commit_sha
        row.worktree_clean = info.worktree_clean
        row.size_bytes = info.size_bytes
        row.pack_bytes = info.pack_bytes
        row.file_count = info.file_count
        row.scanned_at = utcnow()
        result.git_repos += 1
    # 仓库消失（被删/被移走）=> 删聚合行（它不是业务数据，是探测快照）
    for repo_host, row in existing.items():
        if repo_host not in seen and repo_host.startswith(root_host):
            await session.delete(row)
    await session.flush()


async def _upsert_location(
    session, root, rules, host_path, rel, full, st, now, result: ScanResult,
    *, preloaded: dict[str, _LocationState],
) -> bool:
    """落一条 location/entry。返回 True = 本轮真的写库（需计入批），False = 未变零写。

    ## 增量判据（R-20261122-03）

    `preloaded` 是扫描开始时一次性预载的 `host_path -> _LocationState`（唯一调用点
    scan_root 必传）：未变 = 「mtime 相同 + size 相同 + 正文已抽」⇒ **不查库、不写库**，
    计入 `unchanged`。旧实现这里会 `existing.last_seen = now` 再 return，且把未变计进
    `updated` —— 结果是每轮把 46k 行全部弄脏，还对外声称"每轮 46k 更新"。
    """
    ext = os.path.splitext(full)[1].lower()
    category = classify(ext, rel)
    size = st.st_size

    existing = None
    state = preloaded.get(host_path)
    if state is None:
        # 本 root 的位置行里没有它 ⇒ 新文件（不用再 SELECT 一次确认）
        existing = None
    elif state.mtime == st.st_mtime and state.size == size and not state.entry_text_missing:
        # 未变：零 ORM 写、零 SELECT。last_seen 也不回写（见 scan_root 的取舍说明）。
        result.unchanged += 1
        return False
    else:
        # 有变更：只按预载的 id 取回这一行（1 次 SELECT，且只对真变了的文件）
        existing = await session.get(FileLocation, state.id)

    # mtime + size 变了的文件才重算哈希（省 IO）。
    #
    # ⚠️ 例外：**正文还没抽过而现在该抽**时也走这条路径（否则 TEXT_EXTS 扩容对存量
    #    数据完全无效 —— 实测：改了 config，.tsx 的 content_text 仍是 null，因为
    #    mtime/size 没变。这是个"配置改了但历史不追"的静默失效）。
    # 线程只读文件；session / ORM / ScanResult 仍由事件循环持有。
    sha = await asyncio.to_thread(sha256_of, full)
    if sha is None:
        # 扫描期间文件消失/被锁：本轮跳过它（不计 new/updated，也不算失败）
        return False
    entry = (await session.execute(
        select(FileEntry).where(FileEntry.sha256 == sha)
    )).scalar_one_or_none()
    if entry is None:
        _is_text = await asyncio.to_thread(is_text_file, full)
        text, orig_size, truncated = (await asyncio.to_thread(read_text_excerpt, full, size)
                                       if _is_text else (None, size, False))
        entry = FileEntry(
            sha256=sha, size=size, ext=ext, category=category,
            content_text=text, content_bytes=orig_size, truncated=truncated, is_text=_is_text,
        )
        session.add(entry)
        await session.flush()
    elif entry.content_text is None and entry.is_text is not False:
        # 存量 entry 当时被判为"无正文"，但现在判定方式变了（扩展名 -> 字节）。
        # is_text is not False 排除「已经确认过是二进制」的，避免每轮重试。
        # ⚠️ 不补抽的话，改 config 对老数据**完全无效** —— 实测：扩容后 .tsx 的
        #    content_text 仍是 null，needs_human 反而变多（2026-11-04 踩过）。
        _is_text = await asyncio.to_thread(is_text_file, full)
        entry.is_text = _is_text
        if _is_text:
            text, orig_size, truncated = await asyncio.to_thread(read_text_excerpt, full, size)
            if text is not None:
                entry.content_text = text
                entry.content_bytes = orig_size
                entry.truncated = truncated
                entry.ext = ext

    if existing is None:
        _origin = compute_origin_kind(rel, ext)
        _rule = match_path_rule(rel, rules)
        loc = FileLocation(
            root_id=root.id,
            origin_kind=_origin,
            matched_rule_id=_rule.id if _rule else None,
            file_entry_id=entry.id, host_path=host_path, rel_path=rel,
            size=size, mtime=st.st_mtime, ctime=st.st_ctime, st_dev=str(st.st_dev), st_ino=str(st.st_ino),
            hardlink_group=f"{st.st_dev}:{st.st_ino}",
            first_seen=now, last_seen=now,
            status="indexed",
        )
        session.add(loc)
        result.new += 1
    else:
        existing.file_entry_id = entry.id
        existing.root_id = root.id
        existing.origin_kind = compute_origin_kind(rel, ext)
        _rule2 = match_path_rule(rel, rules)
        existing.matched_rule_id = _rule2.id if _rule2 else None
        existing.size = size
        existing.mtime = st.st_mtime
        existing.ctime = st.st_ctime
        existing.last_seen = now
        result.updated += 1
    return True


# ---------------------------------------------------------------------------
# FTS5 external-content 增量同步（卡 task-5，2026-11-22）
#
# 事故形态（2026-11-22 05:00 实测）：旧实现只要本轮有 ≥1 个文件变更，就在收尾执行
# `INSERT INTO file_fts(file_fts) VALUES('rebuild')` —— 7.7 万文档全量重建期间持有
# SQLite 单写锁数分钟，调度器 / 文件执行器 / job worker 全部 `database is locked`，
# 写请求 503（读正常）。这不是事务泄漏，就是 rebuild 的写锁窗。
#
# 拆法：src 变更清单 → 逐行 FTS5 协议同步，每 batch 行 commit 一次让出写锁。
# 全量 rebuild 只保留为「增量失败 / 校验失败」的兜底（SQL 在 api/files.py）。
# ---------------------------------------------------------------------------

#: FTS 增量同步每批提交行数（让出 SQLite 写锁；禁止整轮一个事务）。
DEFAULT_FTS_SYNC_BATCH = 500
# 行数之外限制单批正文体积与耗时；一个 change 的 delete/insert 始终同事务。
FTS_SYNC_MAX_BYTES = 1024 * 1024
FTS_SYNC_MAX_SECONDS = 0.05
# sleep(0) 后立即再写会让 SQLite busy 退避的其它连接错过提交缝隙。
FTS_SYNC_YIELD_SECONDS = 0.001

#: `rebuild_search_src` 把**精确变更清单**发布到 `session.info` 的这个键。
#: 为什么走旁路而不是塞进返回 dict：返回 dict 的键集是冻结契约
#: （test_file_scan_incremental.py 断言恰好 `added/updated/removed/unchanged` 4 键，
#: 多一个键就红），而旧调用方（caption_worker / backfill 脚本）也不该被迫改签名。
FTS_CHANGES_INFO_KEY = "tridea.file_scan.fts_changes"

#: FTS5 external-content 协议的两条 DML（别改写）。
#: ⚠️ delete 必须传**旧值**（与当初写进索引的值逐字节一致），否则索引静默损坏：
#: 实测 SQLite 不报错、`count()` 不报错、裸 `integrity-check` 也不报错
#: （external content 表只有 rank=1 形态才与内容表比对，见 api/files.py 校验注释）。
_FTS_DELETE_SQL = (
    "INSERT INTO file_fts(file_fts, rowid, filename, content_text) "
    "VALUES('delete', :rid, :fn, :txt)"
)
_FTS_INSERT_SQL = (
    "INSERT INTO file_fts(rowid, filename, content_text) VALUES(:rid, :fn, :txt)"
)


def take_fts_changes(session: AsyncSession) -> list[dict]:
    """取出并清空 `rebuild_search_src` 最近一次发布的精确变更清单。

    旁路（session.info）而不是返回值的理由见 `FTS_CHANGES_INFO_KEY`。取走即清空：
    同一 session 里连续两次 src 同步时，清单不会互相污染。
    """
    return list(session.info.pop(FTS_CHANGES_INFO_KEY, []) or [])


async def sync_file_fts_incremental(
    session: AsyncSession,
    changes: list[dict],
    batch_size: int = DEFAULT_FTS_SYNC_BATCH,
) -> dict:
    """把 src 的精确变更清单逐行同步进 `file_fts` 索引（卡 task-5）。

    ## 为什么需要它

    external content 表**不会**自动同步索引：正文 UPDATE 后不同步索引，搜旧词仍
    命中、搜新词返回空，而 `count(file_fts)` 与裸 integrity-check 都不报错
    （静默陈旧）。旧实现用全量 `rebuild` 兜住这一点，代价是数分钟的写锁窗；
    本函数按 FTS5 external-content 协议**逐行**改索引，把锁窗压到毫秒级。

    ## 每类变更的协议（照 FTS5 文档 §6.3）

    - `added`  ：`INSERT INTO file_fts(rowid, filename, content_text) VALUES(...)`
    - `updated`：先按**旧值**执行 delete 命令，再插新值
    - `removed`：按**旧值**执行 delete 命令

    `changes` 每项：`{rid, kind, old_filename, old_content_text, filename,
    content_text}`（新值对 removed 为 None；旧值对 added 为 None）。
    这个结构由 `rebuild_search_src` 产出 —— 调用方别自己拼，尤其别拿「当前值」
    当成 delete 的旧值（那会把索引改坏，见上面 ⚠️）。

    ## 分批提交

    `batch_size` 仍是行数上限，另在一整条变更完成后检查 1 MiB UTF-8 载荷
    或 50ms 耗时边界，任一到达即 commit 并让出事件循环。更新的旧值 delete
    与新值 insert 不跨提交；单条变更可以超过体积/耗时边界。禁止整轮一个事务，
    调用方应传专属 session：本函数会提交该 session 里所有未决改动。

    返回 `{"added","updated","removed","synced","batches"}`。
    """
    if batch_size <= 0:
        logger.warning("fts sync batch_size=%r 非法（必须 > 0），回退默认 %d",
                       batch_size, DEFAULT_FTS_SYNC_BATCH)
        batch_size = DEFAULT_FTS_SYNC_BATCH
    stats = {"added": 0, "updated": 0, "removed": 0, "synced": 0, "batches": 0}
    if not changes:
        return stats

    batch_started = time.monotonic()
    batch_bytes = 0
    batch_rows = 0

    async def finish_batch() -> None:
        nonlocal batch_started, batch_bytes, batch_rows
        await session.commit()
        stats["batches"] += 1
        batch_started = time.monotonic()
        batch_bytes = 0
        batch_rows = 0
        await asyncio.sleep(FTS_SYNC_YIELD_SECONDS)
        batch_started = time.monotonic()

    for ch in changes:
        kind = ch.get("kind")
        rid = ch.get("rid")
        if kind not in ("added", "updated", "removed"):
            raise ValueError(f"unknown fts change kind: {kind!r} ({ch!r})")
        if rid is None:
            raise ValueError(f"fts change without rid: {ch!r}")
        if kind in ("updated", "removed"):
            await session.execute(text(_FTS_DELETE_SQL), {
                "rid": int(rid),
                "fn": ch.get("old_filename"),
                "txt": ch.get("old_content_text"),
            })
        if kind in ("added", "updated"):
            await session.execute(text(_FTS_INSERT_SQL), {
                "rid": int(rid),
                "fn": ch.get("filename"),
                "txt": ch.get("content_text"),
            })
        stats[kind] += 1
        stats["synced"] += 1
        batch_rows += 1
        batch_bytes += sum(len((ch.get(key) or "").encode("utf-8")) for key in (
            "old_filename", "old_content_text", "filename", "content_text"))
        if (batch_rows >= batch_size or batch_bytes >= FTS_SYNC_MAX_BYTES
                or time.monotonic() - batch_started >= FTS_SYNC_MAX_SECONDS):
            await finish_batch()
    # 末批不足任一边界时也要提交；空变更仍不执行 DML / commit。
    if batch_rows:
        await finish_batch()
    return stats


async def rebuild_search_src(
    session: AsyncSession,
    changed_only: bool = True,
    *,
    scope_prefix: str | None = None,
    scope_root_ids: list[str] | tuple[str, ...] | None = None,
    scope_root_hosts: list[str] | tuple[str, ...] | None = None,
    purged_location_ids: list[str] | tuple[str, ...] = (),
) -> dict:
    """同步 FTS 的 external content 源表（每轮扫描后调用）。

    ## 为什么默认增量（P2，卡 ac983f37）

    全表 delete+insert 在 950 文件时约 17s（p1-reviewer 实测），万级无法接受。
    增量策略：只为「新出现 / 正文或文件名变了」的 location 更新 src 行；
    为「location 已不存在」的 src 行删除；没变的一律不动。

    ## 为什么「改了 src 就必须同步索引」

    external content 表不会自动同步索引。实测：正文 UPDATE 后不重建索引，
    搜旧词仍命中、搜新词返回空，而 count 与**裸** integrity-check 都不报错 ⇒ 静默陈旧。
    所以本函数只负责 src，调用方必须接着同步索引：**优先**
    `sync_file_fts_incremental`（卡 task-5，逐行增量），全量 `rebuild` 只作兜底。

    ## root 范围过滤（R-20261122-03）

    `scope_prefix` / `scope_root_id` / `scope_root_host` 三者任一非空 ⇒ **只处理
    本 root 的 location**（不再全表载入 46k 行）。范围取三者之"或"：

      · `scope_prefix`：本 root 实际扫描用的 host_path 前缀（测试缝生效时是 scan_base）；
      · `scope_root_ids`：归属"本次扫描同一解析基地址"的 root 集合
        （`file_locations.root_id ∈ 集合`；多根/缝下最准的归属）；
      · `scope_root_hosts`：这些 root 的 host_root 前缀集合（root_id 列是后加+回填的
        既有形态，NULL root_id 的老行只能靠路径认领；r20 的冻结夹具就是这种行）。

    三者都空 ⇒ 行为与旧实现逐字一致（caption_worker / 回填脚本等既有调用方不受影响）。

    `purged_location_ids`：本 root 待 purge 的 location。读阶段跳过这些行，
    写阶段将 location 与 src 同批删除；旧调用方传已删 location 的 id 仍可清理 src。

    ## 卡 task-10：不能再一次性物化 10 万行（2026-11-22）

    原实现 `select(FileLocation, FileEntry).all()` 一次建出 ~20 万 ORM 对象
    （合成 10 万行实测单段连续占用 **3.3s**；生产 10 万文件稳态 ready 最长 6982ms）。
    现在三处大读都用主键游标分页（`_paginate`），每页之间 `await asyncio.sleep(0)`，
    且**只取需要的列**、不实例化 ORM 对象：

      · src：`rid / location_id / filename / content_text`；
      · location×entry：`loc.id / loc.host_path / entry.content_text`；
      · 图注：`id / file_location_id / caption / vision_status`。

    ## 卡 task-13：读与写必须错开（2026-11-22）

    task-10 把「一次读 10 万行」改成分页读，但**写也随手逐页发生**（旧
    `flush_page_writes`）：写事务从第一个有变更的页打开、一直持到调用方 commit
    ⇒ 新增写锁窗 ≈ 该页之后剩余的分页读时长（生产实测另一连接写 max 4505ms）。

    现在三个阶段严格分开：

      1. **只读**：src / 图注 / location×entry 三处分页；变更只累积在内存
         （需要新增的 src 行、需要更新的行、需要删除的行与其**旧值**）。
      2. **写**：全部页读完之后才进入。三类变更各按 `write_batch_size()`
         （env `TRIDEA_FILE_SCAN_WRITE_BATCH`，默认 1000）分批 executemany；
         非 SAVEPOINT 路径**每批 commit**（单次写锁窗 = 一批）、SAVEPOINT 路径
         只 flush（commit 会提前释放外层事务，R20 语义不许动）。
      3. 写完后发布 FTS 变更清单（`session.info`，格式未变）。

    单段事件循环占用上界仍是一页 SQL + 一批写（合成 10 万行实测 ~10–30ms）。
    **0 变更仍是零写**：写阶段没有待写行 ⇒ 不执行任何 DML / commit。
    内存只累积**变更行**（不是全部 21 万行）；峰值相对旧实现多的是每变更行
    1–2 个 dict（~200–400B/行），正文对象与 changes 清单共享引用、不复制。

    ## 返回与旁路

    返回 `{"added","updated","removed","unchanged"}` —— 恰好 4 键（冻结契约，
    既有 run 记账 / 测试全等断言依赖它，**不许加键**）。

    精确变更清单**走旁路**：每次调用把清单发布到 `session.info[FTS_CHANGES_INFO_KEY]`，
    调用方用 `take_fts_changes(session)` 取走。每项：
    `{rid, kind, old_filename, old_content_text, filename, content_text}`
    （kind ∈ added/updated/removed；旧值对 added 为 None，新值对 removed 为 None）。
    这份清单是 `sync_file_fts_incremental` 的唯一合法输入 —— 尤其 old_* 必须是
    **旧值**（FTS5 delete 命令的硬要求）。
    """
    stats = {"added": 0, "updated": 0, "removed": 0, "unchanged": 0}
    changes: list[dict] = []
    page_size = read_batch_size()
    src_tbl = FileSearchSrc.__table__

    scope_conds = []
    if scope_prefix:
        scope_conds.append(FileLocation.host_path.like(_like_prefix(scope_prefix), escape="\\"))
    if scope_root_hosts:
        for hr in scope_root_hosts:
            hr = (hr or "").rstrip("/\\")
            if hr:
                scope_conds.append(FileLocation.host_path.like(
                    _like_prefix(hr + "/"), escape="\\"))
    if scope_root_ids:
        scope_conds.append(FileLocation.root_id.in_(list(scope_root_ids)))

    if scope_conds:
        scope_where = or_(*scope_conds)      # 三个判据是"任一命中"（or），不是 AND
        # ⚠️ 分页版本**不能用** `location_id.in_(select(FileLocation.id).where(...))`：
        #    子查询会**每页重算一遍**（100 页 × 10 万行范围扫描），10 万行合成库实测
        #    src 读 42s；改成 INNER JOIN（按 PK 逐行点查）后 0.86s，语义完全相同
        #    （src 行的 location 存在于本 root 范围）。见卡 task-10 的 100k 实测。
        src_stmt = (
            select(FileSearchSrc.rid, FileSearchSrc.location_id,
                   FileSearchSrc.filename, FileSearchSrc.content_text)
            .join(FileLocation, FileLocation.id == FileSearchSrc.location_id)
            .where(scope_where)
        )
        note_stmt = (
            select(FileNote.id, FileNote.file_location_id,
                   FileNote.caption, FileNote.vision_status)
            .join(FileLocation, FileLocation.id == FileNote.file_location_id)
            .where(FileNote.caption.is_not(None), scope_where)
        )
        row_stmt = (
            select(FileLocation.id, FileLocation.host_path, FileEntry.content_text)
            .join(FileEntry, FileEntry.id == FileLocation.file_entry_id)
            .where(scope_where)
        )
    else:
        src_stmt = select(
            FileSearchSrc.rid, FileSearchSrc.location_id,
            FileSearchSrc.filename, FileSearchSrc.content_text,
        )
        note_stmt = select(
            FileNote.id, FileNote.file_location_id,
            FileNote.caption, FileNote.vision_status,
        ).where(FileNote.caption.is_not(None))
        row_stmt = (
            select(FileLocation.id, FileLocation.host_path, FileEntry.content_text)
            .join(FileEntry, FileEntry.id == FileLocation.file_entry_id)
        )

    # ── 1) 既有 src 行：列式分页载入（每页让出事件循环）──────────────────
    purged_set = set(purged_location_ids)
    existing: dict[str, tuple[int, str, str | None]] = {}
    async for page in _paginate(session, src_stmt, FileSearchSrc.rid, page_size):
        for rid, location_id, filename, content_text in page:
            if location_id in purged_set:
                continue
            existing[location_id] = (rid, filename, content_text)

    # ── 2) 图注：同样列式分页 ─────────────────────────────────────────
    # ⚠️ 图注必须拼进 FTS 的 content_text，否则**生成了也搜不到** ——
    #    而「让 AI 通过图注搜到图片」正是图注存在的唯一理由（2026-11-05 实测漏掉）。
    #    注意只拼 vision_status='ok' 的：redacted_no_fts 的刻意不进索引。
    caption_by_loc: dict[str, str] = {}
    async for page in _paginate(session, note_stmt, FileNote.id, page_size):
        for _note_id, location_id, caption, vision_status in page:
            if location_id not in purged_set and (vision_status or "ok") in ("ok", "redacted"):
                caption_by_loc[location_id] = caption

    # ── 3) location×entry：只读比较，变更**累积在内存**（卡 task-13）──────────
    #
    # ⚠️ 这一段一个字都不写库。旧实现每页末尾 flush_page_writes() 落库、不 commit，
    #    写事务于是从「第一个有变更的页」一直持到调用方 commit（生产实测另一连接
    #    写 max 4505ms）。现在读完全部页、变更全在内存，写阶段见本函数末尾。
    live_ids: set[str] = set()
    pending_adds: list[dict] = []
    pending_updates: list[dict] = []

    async for page in _paginate(session, row_stmt, FileLocation.id, page_size):
        for loc_id, host_path, entry_text in page:
            if loc_id in purged_set:
                continue
            live_ids.add(loc_id)
            filename = os.path.basename(host_path)
            # 正文 + 图注（图注让「搜文字命中图片」成立）
            _cap = caption_by_loc.get(loc_id)
            text = entry_text
            if _cap:
                text = ((text or "") + "\n\n[图注] " + _cap).strip()
            cur = existing.get(loc_id)
            if cur is None:
                pending_adds.append({
                    "location_id": loc_id, "filename": filename, "content_text": text,
                })
                stats["added"] += 1
            else:
                rid, old_filename, old_content_text = cur
                if old_filename != filename or old_content_text != text:
                    # 先记旧值再改：FTS5 的 delete 命令必须拿到当初写进索引的值。
                    changes.append({
                        "rid": rid, "kind": "updated",
                        "old_filename": old_filename, "old_content_text": old_content_text,
                        "filename": filename, "content_text": text,
                    })
                    pending_updates.append({
                        "b_rid": rid, "b_filename": filename, "b_content_text": text,
                    })
                    stats["updated"] += 1
                else:
                    stats["unchanged"] += 1

    # ── 4) location 已不存在的 src 行 ⇒ removed（先只算；删除留到写阶段）────
    removed = [(rid, filename, content_text)
               for location_id, (rid, filename, content_text) in existing.items()
               if location_id not in live_ids]
    for rid, old_filename, old_content_text in removed:
        changes.append({
            "rid": rid, "kind": "removed",
            "old_filename": old_filename, "old_content_text": old_content_text,
            "filename": None, "content_text": None,
        })
    stats["removed"] = len(removed)

    # 本 root 待 purge 的行：读阶段已跳过，仍用显式 id 读取 src 旧值。
    # location 保留到写阶段和 src 同批删除，读取失败后下一轮仍能按范围重枚举。
    # ⚠️ 必须先读旧值再删：FTS5 delete 命令要旧值，不读就只能拿空值去删索引 ⇒ 静默损坏。
    # 这里同样**只读**：旧值先取回来、rid 攒进 pending_purged_rids，删除留到写阶段。
    pending_purged_rids: list[int] = []
    pending_purged_locations = list(dict.fromkeys(purged_location_ids))
    purged_rids_by_location: dict[str, list[int]] = {}
    if pending_purged_locations:
        # 去重（保持顺序）。location 暂留到此处读完旧 src，失败可在下轮重试。
        for chunk in _chunks(pending_purged_locations):
            going = (await session.execute(
                select(FileSearchSrc.rid, FileSearchSrc.location_id,
                       FileSearchSrc.filename, FileSearchSrc.content_text)
                .where(FileSearchSrc.location_id.in_(chunk))
            )).all()
            for rid, location_id, filename, content_text in going:
                changes.append({
                    "rid": rid, "kind": "removed",
                    "old_filename": filename, "old_content_text": content_text,
                    "filename": None, "content_text": None,
                })
                pending_purged_rids.append(rid)
                purged_rids_by_location.setdefault(location_id, []).append(rid)
            await asyncio.sleep(0)
        stats["removed"] += len(pending_purged_rids)

    # ── 5) 写阶段：**全部页读完之后**才写（卡 task-13）──────────────────────
    #
    # 三类变更各按 write_batch_size() 分批 executemany；批间 commit + 让出事件循环。
    #   · 非 SAVEPOINT 路径（scan_root / caption_worker）：每批 commit ⇒ 单次写锁
    #     窗 = 一批，不再「从第一个变更页横跨到调用方 commit」；
    #   · SAVEPOINT 路径（api/files.py 的 caption 补调，R20）：**不许 commit** ——
    #     实测 SQLAlchemy 2.0 里在 begin_nested() 内 commit 会（不报错地）提交整个
    #     外层事务，SAVEPOINT 从此失去回滚能力 ⇒ 只 flush。此时写锁窗 = 写阶段
    #     本身（读已全部结束，不再跨页）。
    # 两条不变式：
    #   · 0 变更 ⇒ 一次 DML / 一次 commit 都不发（0 变更零写，判据在
    #     test_file_scan_incremental / test_file_fts_incremental）；
    #   · added 行的 rid 是 AUTOINCREMENT ⇒ 插入后按 location_id 点查回来填 changes
    #     （FTS5 逐行 delete/insert 清单要 rid）。
    write_size = write_batch_size()
    commit_per_batch = not session.in_nested_transaction()

    async def finish_write_batch() -> None:
        """结束一批写：非 SAVEPOINT 路径 commit（让出写锁）；SAVEPOINT 路径只 flush。"""
        if commit_per_batch:
            await session.commit()
        else:
            await session.flush()
        await asyncio.sleep(0)

    for start in range(0, len(pending_updates), write_size):
        await session.execute(
            src_tbl.update()
            .where(src_tbl.c.rid == bindparam("b_rid"))
            .values(filename=bindparam("b_filename"),
                    content_text=bindparam("b_content_text")),
            pending_updates[start:start + write_size],
        )
        await finish_write_batch()
    pending_updates.clear()     # 放掉已落库的累积 dict（changes 里已有旧/新值引用）

    for start in range(0, len(pending_adds), write_size):
        batch = pending_adds[start:start + write_size]
        await session.execute(src_tbl.insert(), batch)
        rid_by_loc: dict[str, int] = {}
        for chunk in _chunks([p["location_id"] for p in batch]):
            rows = (await session.execute(
                select(FileSearchSrc.rid, FileSearchSrc.location_id)
                .where(FileSearchSrc.location_id.in_(chunk))
            )).all()
            rid_by_loc.update({location_id: rid for rid, location_id in rows})
        changes.extend({
            "rid": rid_by_loc[row["location_id"]], "kind": "added",
            "old_filename": None, "old_content_text": None,
            "filename": row["filename"], "content_text": row["content_text"],
        } for row in batch)
        await finish_write_batch()
    pending_adds.clear()        # 累积的 dict 可以放掉（正文对象仍被 changes 引用）

    for start in range(0, len(removed), write_size):
        batch_rids = [rid for rid, _fn, _txt in removed[start:start + write_size]]
        for chunk in _chunks(batch_rids):
            await session.execute(delete(FileSearchSrc).where(FileSearchSrc.rid.in_(chunk)))
        await finish_write_batch()

    # location + 已读出的 src 同批删除；没有 src 的 purge location 也必须删掉。
    for start in range(0, len(pending_purged_locations), write_size):
        location_batch = pending_purged_locations[start:start + write_size]
        batch_rids = [rid for location_id in location_batch
                      for rid in purged_rids_by_location.get(location_id, ())]
        for chunk in _chunks(batch_rids):
            await session.execute(delete(FileSearchSrc).where(FileSearchSrc.rid.in_(chunk)))
        for chunk in _chunks(location_batch):
            await session.execute(delete(FileLocation).where(FileLocation.id.in_(chunk)))
        await finish_write_batch()

    await session.flush()
    session.info[FTS_CHANGES_INFO_KEY] = changes
    return stats

def make_note(loc: FileLocation, entry: FileEntry) -> FileNote | None:
    """P1 内容层：确定性摘要 + 片段。无正文 ⇒ 不建 note（进 needs_human）。"""
    if not entry.content_text:
        return None
    summary = deterministic_summary(entry.content_text)
    snippet = entry.content_text[:280].replace("\n", " ").strip()
    return FileNote(
        file_location_id=loc.id,
        summary=summary,
        summary_model="deterministic",
        summary_input_sha256=hashlib.sha256(entry.content_text.encode("utf-8")).hexdigest(),
        snippet=snippet,
        tree_path=f"{entry.category}/{datetime.utcnow():%Y-%m}/" + os.path.basename(loc.host_path),
        tags=[entry.category, entry.ext.lstrip(".") or "noext"],
    )


# ---------------------------------------------------------------------------
# 扫描编排（批次 2，2026-11-14）：单飞闸 + 执行体。
# API 端点（手动 /scan）与定时 job（file_scan）共用同一实现，杜绝两条路径各写各的。
# ---------------------------------------------------------------------------

#: 内存里的"正在跑"标记。多进程部署不适用，但本仓单 worker ⇒ 够用且零依赖。
_scan_lock = asyncio.Lock()

#: 卡死判据：running 超过这个秒数视为上次进程崩溃遗留（重启后没人收尾）。
#: files.py 从这里 import 同一常量（normalize_run_view 的默认参数用），单一事实源。
STALE_RUN_SECONDS = 1800

#: P1 唯一的扫描根（用户 2026-11-04 拍板：首批只 X:/Workspace/temp）。
from app.config import default_data_dir
DEFAULT_ROOT = os.environ.get("TRIDEA_SCAN_ROOT") or str(default_data_dir() / "inbox")

async def ensure_default_root(db: AsyncSession) -> ScanRoot:
    """取（或建）唯一的默认扫描根。原 api/files.py:_ensure_default_root 上移。"""
    root = (await db.execute(select(ScanRoot).where(ScanRoot.host_root == DEFAULT_ROOT))).scalar_one_or_none()
    if root is None:
        root = ScanRoot(host_root=DEFAULT_ROOT, include_glob="**/*", enabled=True)
        db.add(root)
        await db.commit()
        await db.refresh(root)
    return root


async def begin_scan_run(db: AsyncSession) -> dict:
    """单飞闸 + stale 恢复 + 建 run。

    返回 {'ok': True, 'run_id': int} 或
         {'ok': False, 'reason': 'scan_in_progress', 'run_id': ...|None, 'started_at': ...}。
    从 api/files.py trigger_scan 原样上移（含重启后 stale run 恢复，防单飞锁永久锁死）。
    """
    running = (await db.execute(
        select(FileScanRun).where(FileScanRun.status == "running").limit(1)
    )).scalar_one_or_none()
    if running is not None and running.started_at is not None:
        age = (datetime.utcnow() - running.started_at).total_seconds()
        if age > STALE_RUN_SECONDS:
            running.status = "failed"
            running.error_message = f"stale: running > {STALE_RUN_SECONDS}s (process restart?)"
            running.finished_at = datetime.utcnow()
            await db.commit()
            running = None
    if running is not None:
        return {"ok": False, "reason": "scan_in_progress", "run_id": running.id,
                "started_at": running.started_at.isoformat() if running.started_at else None}
    if _scan_lock.locked():
        return {"ok": False, "reason": "scan_in_progress", "run_id": None, "started_at": None}
    root = await ensure_default_root(db)
    run = FileScanRun(root_id=root.id, status="running")
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return {"ok": True, "run_id": run.id}
