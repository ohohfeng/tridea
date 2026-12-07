import os
import sys
from pathlib import Path
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings


APP_DATA_DIR_NAME = "Tridea"


def default_data_dir() -> Path:
    """Return the stable per-user data directory used by dev and packaged runs."""
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        local_root = Path(local_app_data).expanduser() if local_app_data else Path.home() / "AppData" / "Local"
        return local_root / APP_DATA_DIR_NAME
    return Path.home() / ".tridea"


def default_docs_output_dir() -> Path:
    return default_data_dir() / "generated"


class Settings(BaseSettings):
    APP_NAME: str = "Tridea"
    DEBUG: bool = True

    # ── 宿主路径映射前缀（2026-11-05 独立软件化）────────────────────
    #
    # Docker 模式：宿主 X:/Workspace 挂到容器 /host-ai（只读）⇒ 前缀 "/host-ai"
    # 原生模式：后端直接跑在宿主，X:/Workspace 就是 X:/Workspace ⇒ 前缀 ""
    #
    # 判据来自 upstream_jobs.py:469 的既有契约：
    #   「未设 TRIDEA_HOST_MOUNTS ⇒ 原样返回 + note=None，宿主机运行零行为变化」
    # 这里沿用同一条思路：**空前缀 = 原样返回**，不做任何字符串替换。
    #
    # ⚠️ 不许在代码里再写死 "/host-ai" —— 那样原生模式下所有路径都会变成
    #    不存在的路径，扫描/预览全 404，而且不报错。
    # ⚠️ 默认值不能简单写 "/host-ai"：原生模式下没人设这个环境变量，
    #    而 cmd 的 `set "VAR="` 语义是**删除变量**（不是设空），所以 bat 里
    #    设空根本传不进来（实测 WINERROR 3: /host-ai/... 不存在）。
    #
    #    改成**自动探测**：容器里 /host-ai 存在（compose 挂载），原生模式下不存在。
    #    仍可用 TRIDEA_HOST_PREFIX 显式覆盖（测试就靠它）。
    HOST_PREFIX: str = os.environ.get("TRIDEA_HOST_PREFIX", "")
    HOST_ROOT: str = os.environ.get("TRIDEA_HOST_ROOT", "")

    OPENAI_API_KEY: Optional[str] = None
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    OPENAI_MODEL: str = "gpt-4o"
    EMBEDDING_MODEL: str = "text-embedding-3-small"

    COMBO_SIMILARITY_THRESHOLD: float = 0.60
    # MERGE_SIMILARITY_THRESHOLD 已随 R-20261001-14 ① 零流量下车（merger.py 删除）一并移除 ——
    # 它当时**只被 engine/merger.py 引用**，删模块后即无引用（判据：grep 命中 0）。
    # 若 .env 里仍写着它，pydantic-settings 会忽略未声明字段，不影响启动。
    AUTO_COMBO_TOP_K: int = 5
    AUTO_COMBO_SIMILARITY_THRESHOLD: float = 0.5

    # ── 阈值：按产出类型分（task-8 B / 2026-09-26 老板拍板「控量控质」）──────────
    # 为什么必须分线：两种产出的「新颖度天花板」不同。**凭空造新产品**（synergy/transformation）
    # 天然 novelty 高；**对现有项目提优化建议**（task-9 的 suggestion）是把已有素材往既有项目上
    # 收，实测同一组输入 value 从 **0.62 掉到 0.51**（task-9 真机 A/B）。用一条线判两类，
    # 结果必然是「建议类被系统性筛光、新产品类继续通过」—— 正是要修的分布。
    #
    # 数值依据（不是拍的）：
    #   · 生产 596 条存量 value 分布（live-now.db 直读）：0.31~0.88；0.35 这条线本来就几乎不拦
    #     （低于它的存量极少），改不动分布 —— 真正在拦的是下面的配额闸。
    #   · 0.51 是实测「建议类」的真实得分；线必须显著低于它，否则实测样本自己就被拒。
    #     **不由此处钉死最优值**：task-9 负责在建议类产出上实测并回填，这里给的是「不误伤」的上界。
    AUTO_COMBO_VALUE_THRESHOLD: float = 0.35          # new_product 类（存量语义，不动）
    AUTO_COMBO_VALUE_THRESHOLD_SUGGESTION: float = 0.30  # suggestion 类（见上）

    # 字面去重（字符 3-gram Jaccard）：**保留但不再是主力**。
    # 实测 568 条 active 两两算，>0.85 的 **0 对**、>0.5 的 1 对 ⇒ 这条闸拦截力 0%。
    # 真症状是「同质」不是「字面重复」（LLM 每次换说法），故另加语义闸（见下）。
    AUTO_COMBO_DEDUP_THRESHOLD: float = 0.85

    # ── 语义去重（task-8 B 新增）────────────────────────────────────────────
    # 判据不是「文本像不像」（那样会连真正不同的一组也杀掉），而是：
    #   **同一个 note 已经被拿去产出过、而两次融合的「另一个 parent」在语义上几乎等价**
    #   ⇒ 这正是重复劳动，拦掉。判据全部落在既有数据上（note embedding 余弦），
    #   **不需要给 combos 加 embedding 列、不需要迁移**（老板/Lead 硬约束）。
    #
    # 数值依据（live-now.db 全量 596 条 retro 模拟 + 5774 对「共享 parent」对照实验）：
    #   · 只按「另一个 parent」的相似度拦：需要 ≥0.90 才有效，而 0.90 时**连真不同的对也拦**
    #     （0.90 档下 14 对里混着「截图工具 vs 密钥管理」这种毫不相干的组合）—— 会误伤。
    #   · 加上「整组素材质心也相似」的**与闸**后，0.97 档**零误伤**：5774 对共享 parent 的
    #     组合里，质心 ≥0.97 的共 15 对，「另一个 parent」余弦 **最低 0.653**（中位 0.902）
    #     ⇒ 没有一对是真不同的。
    AUTO_COMBO_SEMANTIC_DEDUP_THRESHOLD: float = 0.97
    AUTO_COMBO_DIVERSITY_THRESHOLD: float = 0.97     # 「另一个 parent」那道闸（与闸的另一半）

    # ── 配额：真上限（原来 9999 / 99999 等于没有上限）─────────────────────────
    # 「人能读完」的量级依据：组合页 CombosPage.tsx:8 是 **50 条/页**（服务端 size 默认也是 50）。
    #   · 全库 **300** 条 ≈ **6 页** —— 一个「翻得完、能一条条读」的量级；
    #     现状 578 活跃 ≈ 12 页，且还在长（Lead 实测 09-26 16:52 仍在涨）。
    #   · 每 note **8** 条的理由是**多样性**：存量实测 **25 个 note 撑起 568 条**，
    #     中位每个 note 产出 33 条、最高 66 条 —— 「同一个念头反复产出」正是老板说的
    #     「几百个、质量没控制好」。8 条把「一个念头」的表达空间收到 1/4 页以内，
    #     同时保证每个 note 仍能产出（不会把某个 note 一棍子打死）。
    AUTO_COMBO_MAX_PER_NOTE: int = 8
    AUTO_COMBO_MAX_POPULATION: int = 300

    # ── 每轮 / 每日闸（防「建议堆积」：老板痛点是从「任务堆积」变成「建议堆积」）────
    # 现状每一轮刚好产 5 条（MAX_COMBOS_PER_TRIGGER=5），**每 4 小时一轮 ⇒ 30 条/天**，
    # 无人阅读也照跑 ⇒ 14 天就是 420 条。retro 模拟：R=5/D=20 相对现状能降 72.3%。
    # 每天 20 条 = 不足半页，是「一天读得完」的量；配合每轮 5 条，一天最多触发 4 轮。
    # 每日闸是**跨轮次**的（直接数今天的产出，不依赖 schedule_config 表结构）。
    AUTO_COMBO_MAX_PER_ROUND: int = 5
    AUTO_COMBO_MAX_PER_DAY: int = 20

    AUTO_COMBO_MAX_CONTENT_LENGTH: int = 1000

    # v2: Combo×Combo 升级配额——独立配额，优先触发，不挤占新融合配额
    # 2 次升级 × 2 源淘汰 = 4，抵 4 条新融合的净增，持平不膨胀
    # 升级无匹配候选时不花 token，只有库大到有相似可升级对才触发——按需清理成本
    MAX_COMBO_UPGRADE_PER_TRIGGER: int = 2

    FEASIBILITY_THRESHOLD: float = 0.8

    DEFAULT_FUSION_MODE: str = "auto"
    RECOMMEND_WEIGHT_VALUE: float = 0.6
    RECOMMEND_WEIGHT_PRACTICALITY: float = 0.4

    DOCS_OUTPUT_DIR: str = Field(default_factory=lambda: str(default_docs_output_dir()))

    # v2.6: agentic 评分权重 (LLM 自评 / 证据强度 / 技术栈存在率)
    # 证据强度权重最高 —— agentic 架构核心信号,反映搜索是否找到真实技术证据
    SPEC_WEIGHT_AI: float = 0.3
    SPEC_WEIGHT_EVIDENCE: float = 0.4
    SPEC_WEIGHT_STACK: float = 0.3

    # v2.4: 迭代优化参数
    SPEC_MAX_ROUNDS: int = 3
    SPEC_PASS_THRESHOLD: float = 0.7
    SPEC_OPEN_FUSION_THRESHOLD: float = 0.4

    # P2: CLI/API 写操作 token（§7.2）。None/空 = 开放模式（本地单机 UI，写放行）；
    # 配置后所有写操作必须带 X-Tridea-Token。环境变量 TRIDEA_TOKEN 优先。
    TRIDEA_TOKEN: Optional[str] = None

    # T-54：结算二次检测硬开关。**默认关**（安全功能默认关闭 —— 打开即拦完成，
    # 存量 agent 会突然 422）。打开后 done 必须带 checked_by + check_method，
    # 且 checked_by 不得与实现者同源。env TRIDEA_SETTLEMENT_REQUIRE_SECOND_CHECK 优先
    # （解析见 app/api/tasks_ext.py::_second_check_required，与 TRIDEA_TOKEN 同法）。
    settlement_require_second_check: bool = False

    class Config:
        extra = "ignore"


settings = Settings()


# v2.4: 搜索引擎运行时缓存（从 DB schedule_config.search_engines 加载）
_SEARCH_ENGINES_CACHE: list[str] = ["github"]


def get_enabled_search_engines() -> list[str]:
    """获取用户启用的搜索引擎列表"""
    return _SEARCH_ENGINES_CACHE


def set_enabled_search_engines(engines: list[str]):
    """更新搜索引擎缓存（用户修改设置时调用）"""
    global _SEARCH_ENGINES_CACHE
    _SEARCH_ENGINES_CACHE = engines



def to_host_path(host_path: str, prefix: str | None = None) -> str:
    """宿主路径 -> 本进程可读路径。空前缀 = 原样返回。

    ## 为什么集中成一个函数

    原来有 5 处各自写 .replace("X:/Workspace", "/host-ai")。分散写的后果：
    改一处漏四处的表现是**部分功能 404**，而不是报错。收成一个口子，
    以后改挂载点只改这里。

    ## 判据

    prefix 为空串（原生模式）⇒ 逐字返回入参，不碰任何字符。
    """
    p = settings.HOST_PREFIX if prefix is None else prefix
    if not p:
        return host_path
    root = settings.HOST_ROOT.rstrip("/\\")
    if not root:
        return host_path
    normalized = (host_path or "").replace("\\", "/")
    source = root.replace("\\", "/")
    if normalized.casefold() == source.casefold():
        return p
    if normalized.casefold().startswith(source.casefold() + "/"):
        return p.rstrip("/\\") + host_path[len(source):]
    return host_path
