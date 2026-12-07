"""文件巡检：file_entry / file_location / file_search_src（P1，只读扫描）。

## 为什么数据结构长这样（设计稿 docs/plans/file-scan-archive-design.md §2）

- **sha256 是内容身份，path 只是位置** ⇒ 同一份内容出现在两个项目里时，
  `file_entry` 只有 1 行、`file_location` 有 2 行。决策（keep/archive/delete）
  挂在 location 上，不挂 sha 上 —— 否则处置了 A 项目那份，B 项目那份会静默"消失"。
- **first_seen / last_seen 在 location 上**（不是 entry）：它们描述"这条路径何时出现"，
  同一 sha 的两条路径出现时间可以不同；放 entry 会让 path_age 算错。
- **P1 一次性把 P2/P3 的列建好**（decision / status / hardlink_group / executed_at …），
  避免以后对大表做 ALTER（用户 2026-11-04 拍板）。

## 状态机（单向，见设计稿 §3）

    writing → indexed → proposed → approved → executed
                      → kept
                      → awaiting_human（≤7d，必须人工）
                      → needs_human（无正文/缺解析器）
    任意 → missing（本轮扫描未见；不删行）
    approved → drifted（执行前校验失败）

## 新表惯例

由 `Base.metadata.create_all` 建表，**不进 run_migrations**（本仓惯例，见 models/requirement.py）。
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.types import JsonValue


def utcnow() -> datetime:
    return datetime.utcnow()


class ScanRoot(Base):
    """扫描根：一条 = 一个要巡检的目录树。

    P1 只有 1 行（X:/Workspace/temp）。多根是**加数据**，不是改代码 —— 这是"以后扩到别的项目"
    不用重写的关键。

    `first_scan_at` 是**唯一的 baseline 标记**：首扫时写一次，
    此后新增文件一律按正常规则判逾期（不能用"行级 first_seen IS NULL"当 baseline，
    那会让后来出现的老 mtime 文件被永久免检）。
    """

    __tablename__ = "file_scan_roots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    host_root: Mapped[str] = mapped_column(Text, nullable=False)          # X:/Workspace/temp
    include_glob: Mapped[str] = mapped_column(Text, default="**/*")
    exclude_glob: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(default=True)
    first_scan_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class FileEntry(Base):
    """内容身份（sha256 级）。一个 sha256 一行。

    不含 summary：摘要是「这段文本的可读版本」，同 sha 多路径应各自可读 ⇒ 在 FileNote。
    不含时间戳：首次/最后出现是"路径级"事实 ⇒ 在 FileLocation。
    """

    __tablename__ = "file_entries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True, unique=True)
    size: Mapped[int] = mapped_column(Integer, default=0)
    ext: Mapped[str] = mapped_column(String(32), default="")             # .py / .md / ""
    category: Mapped[str] = mapped_column(String(32), default="其他")     # 文档/图片/数据/代码/压缩包/音视频/构建产物/其他
    content_text: Mapped[str | None] = mapped_column(Text, nullable=True)  # 抽取的前 64KB
    # 是否是文本（已判定）。
    # ⚠️ 必须有这一列：只看 content_text is None 无法区分「还没试过」和「试过了是二进制」，
    #    结果是每个二进制文件每轮都重新判一次（.pack 17MB × 3 每轮重算 sha256）。
    #    None = 未判定；True = 文本；False = 二进制。
    is_text: Mapped[bool | None] = mapped_column(nullable=True, index=True)
    content_bytes: Mapped[int] = mapped_column(Integer, default=0)         # 原大小（截断前）
    truncated: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class FileLocation(Base):
    """一条路径 = 一行（含状态与决策）。

    `hardlink_group`：同 inode 的多条路径共享一个组名。**不折叠成一行** ——
    折叠会让真实路径从索引里消失，reaper 随后把"磁盘还在"的文件判成 missing。
    处置前要求"组内只剩本行"，否则拒绝执行。
    """

    __tablename__ = "file_locations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    file_entry_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    # ⚠️ root_id 必须在有数据之前就加（2026-11-05 多角色 3/3 判定 P1 必修）：
    #    scope 规则、执行器路径上界、missing reaper 三处都靠「这行属于哪个 scan_root」。
    #    只靠 host_path 前缀猜，多根目录时必错且**静默**。
    #    现在只有 1 个 root、数据可重扫再生 ⇒ 加列 + 回填成本为零。
    root_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    host_path: Mapped[str] = mapped_column(Text, nullable=False)          # X:/Workspace/temp/x/a.log
    # origin_kind：来源判定（纯规则），决定「能不能让 AI 处置」
    #   repo_internal | build_artifact | vendored | user_file | unknown
    # unknown + 无命中 path_rule ⇒ POST /decide 一律 422（见 api/files.py）
    origin_kind: Mapped[str] = mapped_column(String(24), default="unknown", index=True)
    matched_rule_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    rel_path: Mapped[str] = mapped_column(Text, default="")               # 相对 scan_root
    size: Mapped[int] = mapped_column(Integer, default=0)   # 本路径当前大小（配 mtime 做廉价变更检测）
    mtime: Mapped[float] = mapped_column(default=0.0)
    ctime: Mapped[float] = mapped_column(default=0.0)                     # 仅记录，不用于判据
    # ⚠️ Windows 上 st_dev/st_ino 可能是 128 位整数（实测 OverflowError: Python int too large
    #    to convert to SQLite INTEGER）⇒ 一律存字符串，别用 Integer。
    st_dev: Mapped[str] = mapped_column(String(64), default="")
    st_ino: Mapped[str] = mapped_column(String(64), default="")
    hardlink_group: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    first_seen: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    status: Mapped[str] = mapped_column(String(24), default="indexed", index=True)
    decision: Mapped[str | None] = mapped_column(String(16), nullable=True)  # keep/archive/delete
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decided_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    archived_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    executor_id: Mapped[str | None] = mapped_column(String(100), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class FileSearchSrc(Base):
    """FTS 的 external content 源（**按 location 维护**，不是按 entry）。

    为什么单独一张表：FTS5 的 external content 只能指向一张表，而我们希望
    「文件名」（location 级，同 sha 不同名）+「正文」（entry 级）出现在同一条 FTS 行里。
    扫描器每轮把这里重建一遍，再 `INSERT INTO file_fts VALUES('rebuild')`。

    ⚠️ 实测教训：external content 表的 `count(file_fts)` **恒等于本表行数**，
    哪怕索引是空的 ⇒ 行数比对不构成新鲜度判据，必须用 token 往返。
    """

    __tablename__ = "file_search_src"

    # ⚠️ FTS5 的 content_rowid **必须是整数**（rowid 语义）。原先直接拿 UUID 当 rowid，
    #    插入不报错但 rowid 被自动编号 ⇒ 搜索返回的 rowid 与 location_id 对不上，
    #    API 拿整数去 where id IN (uuid 列) 恒空 —— 表现为"搜得到但结果 0 条"的静默失败。
    #    ⇒ 加一个整数 rid 作 FTS 的 content_rowid，location_id 只作业务外键。
    rid: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    location_id: Mapped[str] = mapped_column(String(36), index=True)
    filename: Mapped[str] = mapped_column(Text, default="")
    content_text: Mapped[str | None] = mapped_column(Text, nullable=True)


class FileNote(Base):
    """可读的内容层条目（P1 只有确定性抽取，P2 再接 LLM 摘要）。

    `summary_input_sha256` = sha256(对应 file_entry.content_text) —— 口径固定为
    "摘要所依据的那段文本"，不是全文件（截断时它就是前 64KB）。正文变了 ⇒ 摘要标 stale。
    """

    __tablename__ = "file_notes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    file_location_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_model: Mapped[str | None] = mapped_column(String(100), nullable=True)  # P1 = "deterministic"
    summary_input_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # ── P2 图注（2026-11-05）────────────────────────────────────────
    # 与 summary **分列**：一个是读字得出的，一个是看图得出的。
    # 合成一列后无法判断可信度 —— 而这正是用户「不能成为唯一真源」的诉求。
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    caption_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    caption_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # caption_input_sha256 = 图片**字节**的 sha256（不是文件内容文本的）
    # 与当前 entry.sha256 不等 ⇒ caption 标 stale，不参与排序，强制重生成
    caption_input_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # ok | redacted | redacted_no_fts | denied_path | too_large | failed | empty | stale
    vision_status: Mapped[str | None] = mapped_column(String(24), nullable=True, index=True)
    snippet: Mapped[str | None] = mapped_column(Text, nullable=True)
    tree_path: Mapped[str | None] = mapped_column(Text, nullable=True)   # 文档/2026-11/a.md
    tags: Mapped[list[str]] = mapped_column(JsonValue, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class FileScanRun(Base):
    """一次扫描的账本。status 区分 complete / incomplete（超时或异常）。"""

    __tablename__ = "file_scan_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    root_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), default="running", index=True)
    scanned_count: Mapped[int] = mapped_column(Integer, default=0)
    new_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_count: Mapped[int] = mapped_column(Integer, default=0)
    skipped_links: Mapped[int] = mapped_column(Integer, default=0)
    skipped_size: Mapped[int] = mapped_column(Integer, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

class GitRepo(Base):
    """一个 git 仓库的聚合行（P1，2026-11-05）。

    ## 为什么它单独一张表，而不是在 file_location 上打标记

    需求是「.git/** 不进决策队列」但「要有来源记录」。如果给那 190 多个
    .git/objects/... 每个都建一行 location 再打 owned_by_git 标记，
    结果是 1142 行里有几百行是**永远不处置的噪声**，队列、统计、覆盖率全被污染。
    ⇒ 文件不建 location；每个仓库登记一行聚合。

    ## remote_kind 的纪律（实测反例）

    只标「声明」，**不标「可达」**。github.com/foo/bar 实测返回 404 ——
    离线无法证明远端存在，所以 https_public 只表示「有个公网形态的 remote 声明」，
    不是「可以从远端重建」。来源记录是**证据**，不是**删除授权**。
    """

    __tablename__ = "git_repos"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    root_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    repo_root: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    remote_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    remote_kind: Mapped[str] = mapped_column(String(16), default="none")
    last_commit_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    worktree_clean: Mapped[bool | None] = mapped_column(nullable=True)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    pack_bytes: Mapped[int] = mapped_column(Integer, default=0)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    scanned_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PathRule(Base):
    """目录级处置规则（P1）：**判一次，同类全部继承**。

    ## 为什么这张表存在

    用户原话：「这些文件在被创造的时候 和被遗留的时候，都没有人去记录，导致现在
    不知道要不要删，不删就越积越多。」能止住堆积的只有一条 ——
    **同一目录第二次出现时不重问**。

    ## 为什么 scope 不是通配符（多角色 2026-11-05 裁决）

    自由 glob 一条写错就命中全库（X:/Workspace/temp/*）。改成三段式：
      root_id        —— NULL = 所有根；非 NULL = 只在该根生效
      rel_dir_prefix —— 相对 scan_root 的目录前缀，longest-prefix 匹配
      name_pattern   —— **只匹配最后一段**，禁 / 和 **
    「所有 node_modules」的正解 = name_pattern=node_modules + 空 prefix。

    ## 防误伤（API 层强制）：dry-run / >20% 只能存 ask / 0 命中拒绝
    """

    __tablename__ = "path_rules"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    root_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    rel_dir_prefix: Mapped[str] = mapped_column(Text, default="")
    name_pattern: Mapped[str | None] = mapped_column(String(128), nullable=True)
    origin_kind: Mapped[str] = mapped_column(String(24), default="unknown")
    verdict: Mapped[str] = mapped_column(String(16), default="ask")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decided_by: Mapped[str] = mapped_column(String(100), default="human")
    decided_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class DisposeApprovalBatch(Base):
    """处置预批准批次（政策 A · 老板 2026-11-14 拍板，req 台账 581；卡 08bf3206）。

    ## 语义（闸 1 新形态的唯一授权面）

    批次由**人工**创建（created_by 记批准人、created_at 记批准时间、成员表记文件集）；
    open 批次的成员文件允许 agent actor 的 delete —— 依据是**人工预批准**
    （人建批时已逐个见过），不是 AI 自主。耗尽（成员全部处理完）或人工关闭后，
    批内剩余文件的 AI delete 立即回到 422。

    status 三态：open（授权中）→ exhausted（remaining=0，decide 时惰性翻转）
    或 → closed（人工关闭）。关闭只拦**新决策**；已批准在途的 work_item
    照常执行（与「approved = enqueue_dispose 写的已批准等执行」同一口径）。

    ## 为什么是成员表而不是 location 上加批次引用列

    历史批次要可追溯（批了什么、谁批的、何时批的）；引用列只存「当前批次」，
    关闭后引用清不清都别扭（清了丢审计、不清要靠 status 区分）。
    成员表让「同一 location 只能在一个开放批次」的判定变成一条
    items ⋈ batches(status='open') 的查询，批量创建校验也顺路。

    ## 新表惯例

    由 `Base.metadata.create_all` 建表，不进 run_migrations（本仓惯例）；
    迁移 342 只做版本号落地（333/337 同例）。
    """

    __tablename__ = "dispose_approval_batches"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    created_by: Mapped[str] = mapped_column(String(100), default="human")   # 人工批准人
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    note: Mapped[str] = mapped_column(Text, default="")
    # open | exhausted | closed（与 services/file_dispose 的常量同源）
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_by: Mapped[str | None] = mapped_column(String(100), nullable=True)


class DisposeApprovalBatchItem(Base):
    """批内成员：一行 = 批次里的一条 file_location。"""

    __tablename__ = "dispose_approval_batch_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    batch_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    location_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
