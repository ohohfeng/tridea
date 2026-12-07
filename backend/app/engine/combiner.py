import json
from typing import Optional
from pydantic import BaseModel, Field, model_validator
from app.ai.llm import create_llm
from app.config import settings


class ComboScoreBreakdown(BaseModel):
    novelty: float = Field(ge=0.0, le=0.25)
    fusion_depth: float = Field(ge=0.0, le=0.25)
    specificity: float = Field(ge=0.0, le=0.25)
    extensibility: float = Field(ge=0.0, le=0.25)


class ComboGenerationResult(BaseModel):
    content: str = Field(min_length=1, max_length=1000)
    content_en: str = ""
    value_score: float = 0.0
    score_breakdown: ComboScoreBreakdown
    source: str = "synergy"
    rationale: str = ""
    category: str = "practical"
    practicality_score: float = Field(default=0.5, ge=0.0, le=1.0)
    tags: list[str] = Field(default_factory=list)

    # ---- combo A (2026-09-26): suggestion-shape fields ----
    # Only meaningful when the project block was injected; without it the model
    # emits none of these (all stay None).
    #   suggestion_type     : "project_optimization" | "new_idea"
    #   target_project_slug : which EXISTING project (blank when new_idea)
    #   match_confidence    : model self-reported match 0-1
    #
    # Deliberately NOT stored on the Combo table: this card adds no migration
    # (adding a column == authorized action). These values are consumed by
    # services/combo_suggestions.py and land in insights instead:
    #   suggestion_type gates WHETHER to write, match_confidence the threshold,
    #   and slug resolves to insights.target_project_id.
    # Typed as str/float rather than Literal on purpose: a weird model value must
    # not fail the whole fusion (the suggestion is a bonus, not the main output);
    # verdict() rejects conservatively instead.
    suggestion_type: str | None = None
    target_project_slug: str | None = None
    match_confidence: float | None = None
    suggestion_title: str | None = None
    suggestion_rationale: str | None = None

    @model_validator(mode="after")
    def normalize_score(self):
        self.value_score = round(sum(self.score_breakdown.model_dump().values()), 3)
        self.tags = [str(tag)[:50] for tag in self.tags[:10]]
        if self.category not in {"practical", "technical", "creative", "literary"}:
            self.category = "creative"
        if self.source not in {"synergy", "contrast", "extension", "transformation"}:
            self.source = "synergy"
        return self


COMBINE_PROMPT = """You are Tridea's idea fusion engine. Fuse the given notes into richer concepts.

Notes to fuse:
{notes_text}

{fusion_context}

FUSION MODE: {fusion_mode}

OUTPUT RULES:
- Always respond in Chinese (except technical terms)
- Content must be under 800 characters
- Be specific, not vague

SCORING RULES (STRICTLY CALIBRATED):

value_score = novelty + fusion_depth + specificity + extensibility (each 0.0-0.25, total 0.0-1.0)

CALIBRATION EXAMPLES:
- novelty 0.05: 把番茄钟和待办清单放在同一页面（常见组合）
- novelty 0.12: 番茄钟根据任务标签切换白噪音（小幅变化）
- novelty 0.18: 番茄钟根据心率自动调节时长（跨领域且有新机制）
- novelty 0.23: 工作片段实时转成 Lo-fi 音乐节奏（真正意外的跨域融合）

- fusion_depth 0.05: A 和 B 只是并排展示
- fusion_depth 0.12: A 的部分数据可在 B 中查看
- fusion_depth 0.18: A 的输出成为 B 的输入并形成工作流
- fusion_depth 0.23: A 与 B 共享底层状态并产生原本没有的新行为

- specificity 0.05: 做一个效率工具
- specificity 0.12: 支持标签和搜索的笔记应用
- specificity 0.18: 使用向量嵌入做语义搜索并支持双向链接
- specificity 0.23: 使用 BGE-M3 + SQLite FTS5 混合检索，双链采用明确语法

- extensibility 0.05: 只解决一个固定场景
- extensibility 0.12: 可扩展到少量相似场景
- extensibility 0.18: 核心机制可形成平台或插件生态
- extensibility 0.23: 形成可迁移到多个领域的新交互范式

DISTRIBUTION REQUIREMENT:
- 普通组合每个维度应在 0.10-0.14。
- 只有真正优秀的维度才可达到 0.18。
- 只有极少数突破性组合可超过 0.20。
- 如果四个维度全部 >= 0.18，你必须重新检查是否评分过于宽松。

practicality_score: rate 0.0-1.0 based on implementation feasibility
- 0.8-1.0: Can start building immediately with existing tech
- 0.5-0.7: Needs some technical validation
- 0.2-0.4: Concept stage, significant challenges
- 0.0-0.1: Pure art/philosophy/literary expression

Output JSON:
{{
  "content": "融合后的内容 (1-3段)",
  "content_en": "English version",
  "value_score": 0.0-1.0,
  "score_breakdown": {{"novelty": 0.0-0.25, "fusion_depth": 0.0-0.25, "specificity": 0.0-0.25, "extensibility": 0.0-0.25}},
  "source": "synergy" | "contrast" | "extension" | "transformation",
  "category": "practical" | "creative" | "literary" | "technical",
  "practicality_score": 0.0-1.0,
  "tags": ["tag1", "tag2"],
  "rationale": "融合理由",
  "suggestion_type": "project_optimization" | "new_idea" | null,
  "target_project_slug": "existing-project-slug" | "",
  "match_confidence": 0.0-1.0,
  "suggestion_title": "一句话建议标题（<=40字）",
  "suggestion_rationale": "为什么这条素材适合这个项目（2-4句，要具体到可执行）"
}}

SUGGESTION RULES (ONLY when a project list was provided above; otherwise omit these keys):
- Default to PROJECT OPTIMIZATION: turn the fused idea into a concrete improvement for ONE
  existing project from the list, not a brand-new product.
  The output must be actionable against that project as it exists today.
- target_project_slug MUST be copied verbatim from the list. Never invent a project name.
- match_confidence is YOUR honest estimate 0.0-1.0 that these materials genuinely fit that project.
- HARD ANTI-FORCE RULE: if the materials do not genuinely fit ANY project, you MUST set
  suggestion_type = "new_idea" and leave target_project_slug empty.
  This is a fully valid, expected answer - it is NOT a failure and will not be discarded.
  NEVER force-fit unrelated material onto a project: a forced-fit suggestion is WORSE than
  an honest "new_idea", because it looks like a real recommendation and misleads the reader.
- If the materials are only loosely related, report a LOW match_confidence (e.g. 0.2-0.35)
  rather than picking the least-bad project with a high score.
- MANDATORY SELF-CHECK before you answer (do it silently, then commit):
  (1) Name the ONE concrete capability of that project, as described by its 方向, that these
      materials make better. If you cannot name it in one sentence, the match does NOT exist.
  (2) Ask: would a maintainer of that project recognise this as THEIR problem? If the only
      connection is "it is also software" / "we could bolt it on", the match does NOT exist.
  (3) Ask: am I attaching the material merely because I was shown this project? If yes,
      the match does NOT exist.
  If ANY check fails -> suggestion_type = "new_idea", target_project_slug = "",
  and match_confidence MUST be <= 0.2. Do not soften this by inventing a tangential feature.
  A wrong "project_optimization" costs far more than an honest "new_idea"."""


PRACTICAL_FUSION_CONTEXT = """FUSION DIRECTION: PRACTICAL
Focus on ideas that can become real software, tools, products, or services.
- Identify actionable features, user scenarios, technical approaches
- Prefer ideas with clear implementation paths
- Score practicality based on: existing tech availability, market demand, implementation complexity
- Tags should include technical categories like "SaaS", "API", "移动App", "CLI工具", "效率工具" """


CREATIVE_FUSION_CONTEXT = """FUSION DIRECTION: CREATIVE
Focus on novel, surprising, cross-domain connections.
- Embrace unexpected combinations and metaphorical thinking.
- Score practicality lower if the idea is more artistic/philosophical
- Tags should include creative categories like "叙事", "世界观", "隐喻", "艺术装置" """


class LLMNotConfiguredError(ValueError):
    """LLM 客户端未配置（chat_api_key 为空 → no_client 哨兵）。

    继承 ValueError：auto 组合路径（auto_combiner）按 ValueError 统一拒绝候选，
    行为不变；manual 组合路径（api/combos.py）借此把它与「LLM 返回评分无效」
    区分开，映射为 400 + 配置指引，而不是误导性的 422「评分无效」。
    """


async def combine_with_llm(
    notes: list,
    manual_prompt: Optional[str] = None,
    fusion_mode: str = "auto",
    chat_base_url: Optional[str] = None,
    chat_api_key: Optional[str] = None,
    chat_model: Optional[str] = None,
    context_combos: Optional[list] = None,
    project_block: Optional[str] = None,
) -> dict:
    llm = create_llm(
        chat_base_url=chat_base_url,
        chat_api_key=chat_api_key,
        chat_model=chat_model,
    )

    # Auto mode: detect direction from source notes
    if fusion_mode == "auto":
        practical_count = sum(
            1 for n in notes
            if getattr(n, "category", "practical") in ("practical", "technical")
        )
        fusion_mode = "practical" if practical_count >= len(notes) * 0.5 else "creative"

    max_parent_len = 500
    notes_text = "\n---\n".join(
        [
            f"[level={getattr(n, 'combo_level', 0)}] {n.content[:max_parent_len]}"
            + ("" if len(n.content) <= max_parent_len else "\n... (truncated)")
            for n in notes
        ]
    )

    fusion_context = ""
    if context_combos:
        context_text = "\n---\n".join(
            [
                f"[value={c.value_score:.2f}][category={getattr(c, 'category', 'practical')}] {c.content[:300]}"
                for c in context_combos
            ]
        )
        fusion_context = f"Existing related combinations (for inspiration, DO NOT duplicate):\n{context_text}"

    # Select direction context based on fusion_mode
    direction_context = PRACTICAL_FUSION_CONTEXT if fusion_mode == "practical" else CREATIVE_FUSION_CONTEXT
    if fusion_context:
        fusion_context = f"{direction_context}\n\n{fusion_context}"
    else:
        fusion_context = direction_context

    # combo A (2026-09-26): append the existing-project list LAST, so the model reads the
    # task instruction immediately before generating. Rendered (and wrapped as untrusted
    # input) by engine/project_context.render_project_block().
    # Empty block => byte-for-byte the old path (no injection, no suggestion fields) --
    # that is what makes this change additive rather than a behaviour change.
    if project_block:
        fusion_context = f"{fusion_context}\n\n{project_block}"

    system = "You fuse ideas into creative concepts. Always output in JSON. Keep content concise, under 800 characters."
    if manual_prompt:
        system += f"\n\nUser's direction: {manual_prompt}"

    response = await llm.ask_json(
        system=system,
        user=COMBINE_PROMPT.format(
            notes_text=notes_text,
            fusion_context=fusion_context,
            fusion_mode=fusion_mode,
        ),
        model=chat_model,
    )

    try:
        if isinstance(response, str):
            result = json.loads(response)
        else:
            result = response
    except (json.JSONDecodeError, TypeError):
        result = {
            "content": f"融合了 {len(notes)} 条素材的新概念",
            "content_en": f"Fusion of {len(notes)} materials",
            "value_score": 0.3,
            "score_breakdown": {"novelty": 0.08, "fusion_depth": 0.08, "specificity": 0.07, "extensibility": 0.07},
            "source": "synergy",
            "rationale": "自动生成的后备方案",
            "category": "creative",
            "practicality_score": 0.1,
            "tags": [],
        }

    if "content_en" not in result:
        result["content_en"] = result.get("content", "")
    if "rationale" not in result:
        result["rationale"] = ""

    result.setdefault("category", "practical" if fusion_mode == "practical" else "creative")
    result.setdefault("practicality_score", 0.5)
    result.setdefault("tags", [])

    # 哨兵 dict 防护：llm.ask_json 在无 client（chat_api_key 为空）时返回
    # {"_empty_reason": "no_client", ...}，缺 content / score_breakdown；直接 model_validate
    # 会抛 ValidationError 并泄漏成 "N validation errors for ComboGenerationResult"（422 但 detail 不可读）。
    # 这里转为可读业务错误 —— no_client 单独抛 LLMNotConfiguredError（API 侧映射 400 未配置），
    # 其余（如 empty_content）仍按 ValueError 走「评分无效」。
    #
    # ⚠️ **2026-09-26 修的坑**：这里的 `_empty_reason` 判据曾经**误伤所有成功的融合结果**。
    # 根因不在本文件而在 `llm.ask_json`：它当时**无条件**检查 `spec_markdown`（那是 **spec 链路**的
    # 字段，本链路的契约是 `{content, score_breakdown, ...}`，压根没这个字段）⇒ 每个正常回复
    # 都被贴上 `_empty_reason=no_spec_markdown_field` ⇒ 走到本分支被当"LLM 未配置"丢掉。
    # 生产吻合：combos 表在 2026-09-10 之后再无新增，容器日志 74 行
    # `Auto-combo rejected ... (no_spec_markdown_field)`。
    # 修法：`ask_json` 的该检查改为**由调用方显式声明**（默认关），本文件不再收到伪哨兵；
    # 下方判据**保留不动** —— 它对外来/真哨兵仍是对的。
    if "_empty_reason" in result or "content" not in result or "score_breakdown" not in result:
        reason = result.get("_empty_reason", "empty_content")
        if reason == "no_client":
            raise LLMNotConfiguredError("LLM 客户端未配置，请先在设置页填写 Chat API Key（no_client）")
        raise ValueError(f"LLM 客户端未配置或返回为空，请检查 Chat API Key（{reason}）")

    validated = ComboGenerationResult.model_validate(result)
    return validated.model_dump()
