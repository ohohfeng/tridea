import os
import asyncio
import json
import re
from collections.abc import Awaitable, Callable
import logging
from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from app.ai.llm import LLMClient
from app.ai.searcher import verify_feasibility, verify_tech_stack
from app.config import settings

logger = logging.getLogger("tridea.coder")

# ============================================================
# v2.6: 角色系统 — 从 roles/ 目录动态加载
# ============================================================

from app.ai.roles import load_role, get_role_prompt, ROLE_IDS


# 文件名白名单净化（coder.py 路径穿越修复，L2）。name 来自 LLM 返回的 JSON，不可信：
# 仅保留 0-9/A-Za-z/_/-/中文，其余字符——含 ../、反斜杠（UNC 分隔）、冒号（盘符/ADS）
# 等一切绕过变体——一律折叠为 _。文件名另有时间戳前缀，不会产出裸 Windows 保留名。
_DOC_NAME_UNSAFE = re.compile(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+")


def sanitize_doc_name(raw) -> str:
    """LLM 输出的 name → 安全文件名词干（空/全非法 → 'app'）。

    :param raw: LLM 返回的 name，任意类型（None/空串/含路径分隔符均安全）。
    :returns: 只含白名单字符的词干，最长 30 字符，永不含路径分隔符。
    """
    stem = _DOC_NAME_UNSAFE.sub("_", raw if isinstance(raw, str) else "").strip("_")
    return stem[:30] or "app"


def detect_role_from_prompt(
    user_prompt: str = "", combos_text: str = "", default_role: str = "architect",
) -> str:
    """根据用户输入和 combo 内容自动检测最合适的角色"""
    prompt = str(user_prompt or "").strip().lower()
    combined = prompt or str(combos_text or "").lower()
    skill_exclusions = [
        r"(?:不是|并非|不要|无需|不需要|不属于|别按|不要按|不能按).{0,8}(?:skill|技能)",
        r"(?:skill|技能).{0,8}(?:不是|并非|不要|无需|不需要|不属于)",
        r"not\s+(?:a\s+)?skill",
    ]
    skill_intents = [
        r"skill\.md", r"(?:创建|生成|编写|写|设计|制作|开发|优化).{0,10}(?:skill|技能)",
        r"(?:skill|技能).{0,10}(?:创建|生成|编写|设计|工作流)",
        r"(?:atomcode|cursor|windsurf).{0,10}(?:skill|技能)",
        r"(?:提示词|prompt).{0,8}(?:模板|工作流|编排)",
    ]
    skill_denied = any(re.search(pattern, combined) for pattern in skill_exclusions)
    if not skill_denied and any(re.search(pattern, combined) for pattern in skill_intents):
        return "skill-creator"
    doc_intents = [
        r"(?:编写|撰写|生成|整理|输出|制作).{0,10}(?:文档|教程|指南|手册|说明书)",
        r"(?:documentation|tutorial|guide|how[- ]to)",
        r"(?:api|接口).{0,5}文档",
    ]
    if any(re.search(pattern, combined) for pattern in doc_intents):
        return "tech-writer"
    creative_intents = [
        r"(?:创作|构思|编写|设计).{0,10}(?:故事|小说|世界观|叙事|角色|艺术作品)",
        r"(?:故事|小说|世界观|叙事|文学创作|艺术创作)",
        r"(?:creative writing|story|novel|worldbuilding)",
    ]
    if any(re.search(pattern, combined) for pattern in creative_intents):
        return "creative"
    architect_intents = [
        r"(?:创建|生成|开发|设计|制作|构建|实现).{0,12}(?:应用|软件|系统|平台|网站|小程序|桌面工具)",
        r"(?:应用|软件|系统|平台|网站|小程序|桌面工具).{0,12}(?:方案|架构|功能|产品)",
        r"(?:app|application|software|website|platform).{0,12}(?:design|architecture|product)",
    ]
    if skill_denied or any(re.search(pattern, combined) for pattern in architect_intents):
        return "architect"
    return default_role if default_role in ROLE_IDS else "architect"


# ============================================================
# v2.0: App Spec 生成 Prompt（architect 角色）
# 其他角色的 generate_prompt 从 roles/*.md 动态加载
# ============================================================

GENERATE_SPEC_PROMPT = """You are Tridea's AI Architect. Given these high-value idea combinations, design a complete, innovative software application by fusing them together.

Available Ideas (from combos):
{combos_text}

User request: {user_prompt}

You MUST:
1. Find the strongest connections between these ideas
2. Design a software product that fuses them in a novel way
3. Verify feasibility - each major feature must be implementable with existing technology
4. Output a complete markdown document with all sections in Chinese (中文):

## 执行摘要 (Executive Summary)
## 核心理念 (Core Concept - how ideas are fused)
## 功能特性 (Features, detailed, with priority)
## 技术栈 (Tech Stack, with rationale)
## 架构设计 (Architecture, components, data flow)
## 实施计划 (Implementation Plan, phases, timeline)
## 可行性分析 (Feasibility Analysis, 80%+ confidence required)
## 代码示例 (Code Examples, key logic only, not full app)
## 风险与对策 (Risks & Mitigations)

CRITICAL: 
- Every feature must reference which original ideas inspired it
- Feasibility must be >80% - state your confidence and evidence
- Logic must be closed-loop with no dangling references
- If you reference a library/tool, it must be real and publicly available
- ALL content must be in Chinese (except code and technical terms)
- tech_stack 必须列出每个具体依赖包名（不能只说"Python"或"React"，要列出 fastapi、sqlalchemy 等具体包）
- 每个包必须标注 registry，可选值: "npm"、"pypi"、"crates"(Rust/Cargo)、"hf"(HuggingFace 模型)、"go"(Go module)、"maven"(Java)、"rubygems"(Ruby)、"builtin"(内置/系统库，如 sqlite)

⚠️ Agentic 搜索规划（重要）：
你不直接联网，但你要规划"需要搜什么来验证你的方案"。针对方案中最关键、最不确定的技术点，列出 search_queries。Python 会用这些 query 去真实搜索引擎（Baidu/Bing/GitHub/Wikipedia）搜，结果回灌给你修正方案。
- 每个 query 要针对一个具体的技术实现点（不要泛泛搜产品名）
- 中英双语各一个：query_zh 用纯中文关键词、query_en 用纯英文关键词
- 只描述功能语义，不要指定具体包名（包名由独立验证）
- 最多 3 个搜索点（精选最关键的）

Respond as JSON:
{{
  "name": "app name in Chinese",
  "spec_markdown": "full markdown content in Chinese",
  "feasibility_score": 0.0-1.0,
  "summary": "one-line summary in Chinese",
  "tech_stack": [
    {{"name": "fastapi", "version": "0.104.0", "registry": "pypi", "purpose": "Web框架"}},
    {{"name": "react", "version": "18.2.0", "registry": "npm", "purpose": "前端UI"}}
  ],
  "key_features": ["feature1", "feature2"],
  "search_queries": [
    {{"purpose": "验证实时语音转写能否用 Python 实现", "query_zh": "Python 实时语音转写 开源库", "query_en": "Python real-time speech-to-text library"}},
    {{"purpose": "验证 fastapi websocket 高并发性能", "query_zh": "fastapi websocket 并发 性能", "query_en": "fastapi websocket concurrency performance"}}
  ]
}}"""


REGENERATE_PROMPT = """You are Tridea's AI Architect. You previously generated a spec that scored low on feasibility.

Previous issues to fix:
{feedback}

Original ideas:
{combos_text}

User request: {user_prompt}

IMPORTANT:
- Address ALL issues listed above
- Use only well-known, publicly available packages
- If a package doesn't exist, find a real alternative
- Simplify features that are hard to verify
- Target feasibility > 70%
- tech_stack 必须列出每个具体依赖包名（不能只说"Python"或"React"）
- 每个包必须标注 registry，可选值: "npm"、"pypi"、"crates"(Rust/Cargo)、"hf"(HuggingFace 模型)、"go"(Go module)、"maven"(Java)、"rubygems"(Ruby)、"builtin"(内置/系统库，如 sqlite)
- 针对 fix 后最不确定的点,规划新的 search_queries（中英双语,最多 3 个）

Respond with the same JSON format as before (含 search_queries 字段)。"""


REVISE_PROMPT = """You are Tridea's role-specific generator. The user has revised their request, and you should produce new role-appropriate content that reflects the revision while carrying over the strengths of the previous version.

Previous version (for reference, do NOT copy verbatim — improve where the user changed direction):
- Previous feasibility: {prev_score:.0%}
- Previous spec markdown:
{prev_markdown}

Available ideas (from combos):
{combos_text}

User's revised request: {user_prompt}

Role-specific revision rules:
{role_rules}

Rules:
- Treat the user's revision as the new source of truth; the previous spec is only inspiration
- If the revision narrows scope, simplify; if it broadens, extend
- Keep features that worked in the previous version unless the revision contradicts them
- Preserve the selected role and content type unless the user's revision explicitly changes it
- Only include dependencies that the content actually needs; tech_stack may be an empty array
- Any listed package must be real and use registry "npm" or "pypi"
- Target feasibility >= 80%; if genuinely lower, state honestly
- 针对修订后最不确定的技术点,规划 search_queries（中英双语,最多 3 个）

Respond with the same JSON format as the initial generation (含 search_queries 字段):
{{
  "name": "role-appropriate content name in Chinese",
  "spec_markdown": "full role-appropriate markdown content in Chinese",
  "feasibility_score": 0.0-1.0,
  "summary": "one-line summary in Chinese",
  "tech_stack": [],
  "key_features": ["feature1", "feature2"],
  "search_queries": [
    {{"purpose": "...", "query_zh": "...", "query_en": "..."}}
  ]
}}"""


# 修订轮反馈注入 prompt（agentic 循环中,把搜索结果喂回 LLM 让它修正方案）
REFINE_WITH_SEARCH_PROMPT = """You are Tridea's role-specific generator. You previously generated content, and we ran real web searches to verify it. Based on the search results below, refine the content without changing its content type.

Current spec (your previous output):
{prev_spec_markdown}

Search results (real, from web):
{search_evidence}

Known verification issues (fix them in this revision):
{known_issues}

Original ideas:
{combos_text}

User request: {user_prompt}

Role-specific rules:
{role_rules}

Your tasks:
1. Read the search evidence carefully. It shows whether your assumed libraries/tutorials actually exist.
2. If evidence confirms your choices → keep them, can raise feasibility_score.
3. If evidence contradicts (library not found, no tutorial) → replace with verified alternatives, lower score honestly.
4. If evidence reveals a better approach → adopt it, even if it changes the design.
5. If a feature has no evidence either way → mark it as "未验证" in the spec, don't pretend it's solid.
6. 针对仍然不确定的点,规划新的 search_queries（中英双语,最多 3 个）。如果方案已充分验证,返回空数组 []。
7. 必须逐条处理 known_issues：不存在的包换成真实存在的替代；未验证的技术项要么规划针对性搜索、要么替换为已验证的方案；确实无法验证的在正文明确标注"未验证"。

Output the FULL refined spec in the same JSON format (含 search_queries)。"""


OPEN_FUSION_PROMPT = """The combo-constrained attempt scored {prev_score:.0%} and did not fully satisfy the user.

Previous structured summary:
{previous_summary}

Available combos:
{combos_text}

User request:
{user_prompt}

Role-specific open fusion rules:
{role_rules}

Strategy: {strategy}

Return the complete role-appropriate JSON output with EXACTLY this structure (field names MUST be verbatim, spec_markdown is REQUIRED and must contain the full markdown document):

{{
  "name": "app name in Chinese",
  "spec_markdown": "full markdown content in Chinese with all sections (执行摘要/核心理念/功能特性/技术栈/架构设计/实施计划/可行性分析/代码示例/风险与对策), 2000-8000 chars",
  "feasibility_score": 0.0-1.0,
  "summary": "one-line summary in Chinese",
  "tech_stack": [
    {{"name": "fastapi", "version": "0.104.0", "registry": "pypi", "purpose": "Web框架"}}
  ],
  "key_features": ["feature1 in Chinese"],
  "search_queries": [
    {{"purpose": "验证某技术点", "query_zh": "中文关键词", "query_en": "English keywords"}}
  ],
  "external_concepts": [
    {{"name":"...","kind":"library|package|project|standard|protocol|pattern|method|medium","purpose":"...","registry":"npm|pypi|","verification_query":"..."}}
  ]
}}

You may introduce at most 2 external concepts. Every external concept MUST also appear in the external_concepts field above.
Use text labels `[来自 Combo]`, `[外部补充]`, and `[未验证]`; do not use emoji labels.
"""


# ============================================================
# v2.4: 辅助函数
# ============================================================

_PYPI_COMMON = {
    "fastapi", "flask", "django", "sqlalchemy", "pydantic", "celery", "uvicorn",
    "gunicorn", "requests", "numpy", "pandas", "scrapy", "aiohttp", "httpx",
    "pytest", "pillow", "torch", "transformers", "langchain", "openai",
}


def _guess_registry(name: str) -> str:
    return "pypi" if name.lower() in _PYPI_COMMON else "npm"


def _normalize_tech_stack(tech_stack: list) -> list[dict]:
    """将 LLM 输出的技术栈统一为 [{name, registry}] 格式"""
    normalized = []
    for item in (tech_stack or []):
        if isinstance(item, str):
            normalized.append({"name": item, "registry": _guess_registry(item)})
        elif isinstance(item, dict):
            name = str(item.get("name", "")).strip()
            if not name:
                continue
            registry = item.get("registry") or _guess_registry(name)
            normalized.append({**item, "name": name, "registry": registry})
    return normalized


def _format_combos(combos: list) -> str:
    """将 combo 列表格式化为 LLM prompt 用的文本"""
    return "\n---\n".join(
        f"[score={c.value_score:.2f}]"
        f"[practicality={getattr(c, 'practicality_score', 0.5):.2f}]"
        f"[category={getattr(c, 'category', 'practical')}]"
        f"[tags={','.join(getattr(c, 'tags', [])[:3])}] "
        f"{c.content[:500]}"
        for c in combos
    )


def _build_feasibility_note(
    ai_score: float, final_score: float,
    search_status: str, all_sources: list, stack_result: dict,
) -> str:
    """生成验证报告 markdown"""
    web_note = {
        "not_run": "\n- **本轮未执行网络搜索，按中性证据评分**",
        "unavailable": "\n- **网络搜索暂不可用，按中性证据评分，不影响方案生成**",
        "no_results": "\n- **网络搜索已执行但没有命中结果，按中性证据评分**",
    }.get(search_status, "")
    if all_sources:
        web_note = f"\n- **验证来源**: {', '.join(all_sources[:5])}"

    stack_note = ""
    if stack_result["total"] > 0:
        items = "\n".join(
            f"  - {d['name']}: {'存在' if d['exists'] is True else '未找到' if d['exists'] is False else '未验证'}"
            for d in stack_result["details"]
        )
        stack_note = f"\n- **技术栈验证** ({stack_result['verified']}/{stack_result['total']} 通过):\n{items}"

    return f"""

---

## 自动化可行性验证（agentic 多轮搜索）
- **AI 信心评分**: {ai_score:.1%}
- **综合评分**: {final_score:.1%}
- **状态**: {'通过 (>=70%)' if final_score >= 0.7 else '未达标'}{web_note}{stack_note}
"""


SPEC_RESCUE_MAX_TOKENS = 4096

# LLM 偏离约定 schema 时,扁平化重构正文要排除的纯元数据字段。
# 注意: tech_stack / key_features / external_concepts 这类"规范字段"在偏离场景下
# 恰恰是模型唯一输出的内容,必须参与重构,不能排除。
_SPEC_META_KEYS = {
    "name", "summary", "spec_markdown", "feasibility_score",
    "search_queries", "improvement_notes",
    "attempt_count", "attempt_history", "version", "error",
}


def _flatten_value(value) -> str:
    """把任意 JSON 值格式化为可读文本(单行/多行)。"""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        lines = []
        for key, val in value.items():
            if isinstance(val, (dict, list)):
                lines.append(f"- **{key}**: {json.dumps(val, ensure_ascii=False)}")
            else:
                lines.append(f"- **{key}**: {val}")
        return "\n".join(lines)
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, (dict, list)):
                lines.append(f"- {json.dumps(item, ensure_ascii=False)}")
            else:
                lines.append(f"- {item}")
        return "\n".join(lines)
    return str(value)


def _flatten_to_spec_markdown(parsed: dict) -> str:
    """把模型偏离约定 schema 的 JSON 扁平化为 Markdown 正文(降级方案)。

    部分 OpenAI 兼容模型面对长 prompt 时可能输出自定义结构的 JSON
    (如 {executive_summary, core_features, architecture, ...}),
    正文内容其实都在,只是字段名不同。此时按字段扁平化重构 spec_markdown,
    避免整个生成被判空失败。
    """
    lines = ["\n> ⚠️ **模型未按约定 JSON 结构输出，已自动重构为 Markdown**\n"]
    for key, value in parsed.items():
        if key in _SPEC_META_KEYS or key.startswith("_"):
            continue
        if value in (None, "", [], {}):
            continue
        lines.append(f"## {key}")
        lines.append(_flatten_value(value))
    return "\n\n".join(lines)


async def _ask_json_rescue(
    llm: LLMClient,
    *,
    system: str,
    user: str,
    model: str,
    temperature: float,
    max_tokens: int,
) -> dict:
    """调用 ask_json 并兜住三类输出问题:

    1. schema 偏离: 有效 JSON 但没有 spec_markdown,而其他字段有内容
       → 扁平化重构为 spec_markdown,直接可用,不额外调用 LLM;
    2. 服务端丢弃长正文: 有效 JSON 但 spec_markdown 为空且 finish_reason=stop
       (部分服务对超长输出会清空未写完的字段,伪装成正常响应)
       → 用更小的 max_tokens 重试;
    3. provider 错误对象: 返回 {"status": "error", ...} (如瞬时 40400 input too long)
       → 原参数重试一次,错误多为瞬时,重试后通常成功。
    """
    def _maybe_flatten(result: dict) -> dict:
        if str(result.get("spec_markdown", "")).strip():
            return result
        if not isinstance(result, dict):
            return result
        flattened = _flatten_to_spec_markdown(result)
        if len(flattened.strip()) >= 200:
            logger.warning(
                "LLM 偏离约定 JSON schema(spec_markdown 缺失但含其他内容字段),"
                "已扁平化重构 spec_markdown(%s chars)",
                len(flattened),
            )
            result.pop("_empty_reason", None)
            result.pop("_finish_reason", None)
            result.pop("_provider_error", None)
            result["spec_markdown"] = flattened
            result["_schema_deviated"] = True
        return result

    result = await llm.ask_json(
        system=system,
        user=user,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        # 本链路**契约就是 spec_markdown**（下面的 _maybe_flatten 与 rescue 都依赖这个哨兵）
        # ⇒ 显式声明，行为与修前逐字一致。
        expect_spec_markdown=True,
    )
    result = _maybe_flatten(result)
    if (
        result.get("_empty_reason") in {"no_spec_markdown_field", "error_object"}
        and max_tokens > SPEC_RESCUE_MAX_TOKENS
    ):
        reason = result.get("_empty_reason")
        # error_object 多为瞬时故障,用原参数重试;空正文截断特征才降 max_tokens
        retry_tokens = max_tokens if reason == "error_object" else SPEC_RESCUE_MAX_TOKENS
        logger.warning(
            "LLM 响应异常(%s, finish_reason=%s),改用 max_tokens=%s 重试一次",
            reason, result.get("_finish_reason"), retry_tokens,
        )
        rescued = await llm.ask_json(
            system=system,
            user=user,
            model=model,
            temperature=temperature,
            max_tokens=retry_tokens,
            expect_spec_markdown=True,
        )
        rescued = _maybe_flatten(rescued)
        if str(rescued.get("spec_markdown", "")).strip():
            return rescued
        result["_rescue_failed"] = True
    return result


async def _call_llm_for_spec(
    llm: LLMClient, model: str, combos_text: str, user_prompt: str,
    previous_spec: dict = None, role: str = "architect",
) -> dict:
    """首轮生成方案（支持角色系统）。
    - role: architect / skill-creator / creative / tech-writer
    - previous_spec 非空: 用户改写场景
    """
    # 角色到 Prompt 的映射
    role_def = load_role(role)

    if previous_spec:
        previous_context = json.dumps({
            "name": previous_spec.get("name", ""),
            "summary": previous_spec.get("summary", ""),
            "spec_markdown": previous_spec.get("spec_markdown", "")[:6000],
            "key_features": previous_spec.get("key_features", []),
            "tech_stack": previous_spec.get("tech_stack", []),
        }, ensure_ascii=False)
        role_rules = "\n\n".join(filter(None, [
            get_role_prompt(role, "quality_standards", ""),
            get_role_prompt(role, "output_template", ""),
        ]))
        prompt = REVISE_PROMPT.format(
            prev_score=previous_spec.get("feasibility_score", 0.0),
            prev_markdown=previous_context,
            combos_text=combos_text,
            user_prompt=user_prompt,
            role_rules=role_rules,
        )
    else:
        gen_prompt_text = get_role_prompt(role, "generate_prompt", GENERATE_SPEC_PROMPT)
        gen_prompt = gen_prompt_text
        prompt = gen_prompt.format(
            combos_text=combos_text,
            user_prompt=user_prompt,
        )

    response = await _ask_json_rescue(
        llm,
        system=role_def.get("system_prompt", "You are Tridea AI Architect."),
        user=prompt,
        model=model,
        temperature=0.5,
        max_tokens=12000,
    )

    if isinstance(response, str):
        try:
            return json.loads(response)
        except json.JSONDecodeError:
            logger.error("Failed to parse LLM response as JSON")
            return {"feasibility_score": 0.0, "spec_markdown": "", "tech_stack": [], "key_features": [], "search_queries": []}
    if not isinstance(response, dict):
        logger.error("LLM spec response is not a dict: %s", type(response).__name__)
        return {
            "feasibility_score": 0.0,
            "spec_markdown": "",
            "tech_stack": [],
            "key_features": [],
            "search_queries": [],
            "_empty_reason": "non_dict_response",
            "_raw_snippet": str(response)[:300],
        }
    return response


async def _refine_with_search(
    llm: LLMClient, model: str, combos_text: str, user_prompt: str,
    prev_result: dict, search_evidence: str, role: str = "architect",
    issues: list[str] | None = None,
) -> dict:
    """agentic 循环:把搜索结果 + 验证问题清单喂回 LLM,让它修正方案。"""
    role_def = load_role(role)
    role_rules = "\n\n".join(filter(None, [
        get_role_prompt(role, "quality_standards", ""),
        get_role_prompt(role, "output_template", ""),
    ]))
    prompt = REFINE_WITH_SEARCH_PROMPT.format(
        prev_spec_markdown=prev_result.get("spec_markdown", "")[:4000],
        search_evidence=search_evidence,
        known_issues="\n".join(f"- {i}" for i in issues) if issues else "(无)",
        combos_text=combos_text,
        user_prompt=user_prompt,
        role_rules=role_rules,
    )
    response = await _ask_json_rescue(
        llm,
        system=role_def.get("system_prompt", "You are Tridea AI Architect."),
        user=prompt,
        model=model,
        temperature=0.4,
        max_tokens=12000,
    )
    if isinstance(response, str):
        try:
            return json.loads(response)
        except json.JSONDecodeError:
            logger.error("Failed to parse refine response as JSON")
            return prev_result  # 解析失败则保留原方案
    return response


def _has_spec_content(result: dict | None) -> bool:
    return bool(isinstance(result, dict) and str(result.get("spec_markdown", "")).strip())


def empty_spec_diagnostics(result: dict | None) -> str:
    """把 LLM 空响应的诊断信息格式化为可读文本,随错误一起落库便于定位。

    字段来源: llm.ask_json 在内容为空/缺失 spec_markdown/返回错误对象时注入的
    `_empty_reason` / `_finish_reason` / `_provider_error` / `_raw_snippet`。
    """
    if not isinstance(result, dict):
        return "no LLM result dict"
    parts = [f"reason={result.get('_empty_reason') or 'no_spec_markdown_field'}"]
    finish_reason = result.get("_finish_reason")
    if finish_reason:
        parts.append(f"finish_reason={finish_reason}")
    provider_error = result.get("_provider_error")
    if provider_error:
        parts.append(f"provider_error={str(provider_error)[:200]}")
    snippet = str(result.get("_raw_snippet", "")).strip()
    if snippet:
        parts.append(f"raw={snippet[:200]}")
    tail = str(result.get("_raw_tail", "")).strip()
    if tail:
        parts.append(f"raw_tail={tail[-150:]}")
    return "; ".join(parts)


def _format_search_evidence(search_results_list: list) -> str:
    """把多组搜索结果格式化为喂给 LLM 的证据文本"""
    if not search_results_list:
        return "(本轮无有效搜索结果)"
    lines = []
    for i, group in enumerate(search_results_list, 1):
        lines.append(f"\n--- 搜索点 {i}: {group.get('purpose', '?')} ---")
        lines.append(f"query_zh: {group.get('query_zh', '')}")
        lines.append(f"query_en: {group.get('query_en', '')}")
        hits = group.get("results", [])
        if not hits:
            lines.append("(未搜到结果)")
        else:
            for h in hits[:3]:
                lines.append(f"- [{h.get('title', '')[:60]}] {h.get('snippet', '')[:120]}")
    return "\n".join(lines)


async def _run_searches_for_queries(search_queries: list) -> list:
    """并行执行 LLM 规划的搜索查询。
    每个 query_zh 走中文友好引擎,query_en 走英文友好引擎,各取前 3 结果合并。

    兼容 search_queries 的两种格式:
      - dict:  {"purpose": "...", "query_zh": "...", "query_en": "..."}
      - str:   "单一搜索词"（自动作为 query_zh 和 query_en 使用）"""
    if not search_queries:
        return []
    tasks = []
    for sq in search_queries:
        # 容错: str 格式 → 转为 dict
        if isinstance(sq, str):
            sq_text = sq.strip()
            if not sq_text:
                continue
            sq = {"purpose": sq_text, "query_zh": sq_text, "query_en": sq_text}
        elif not isinstance(sq, dict):
            continue

        q_zh = sq.get("query_zh", "").strip()
        q_en = sq.get("query_en", "").strip()
        purpose = sq.get("purpose", "")
        # 中文 query 和英文 query 并行搜
        if q_zh:
            tasks.append(("zh", purpose, q_zh, verify_feasibility(q_zh)))
        if q_en:
            tasks.append(("en", purpose, q_en, verify_feasibility(q_en)))
    results = await asyncio.gather(*[t[3] for t in tasks], return_exceptions=True)

    # 按 purpose 合并中英结果
    merged: dict[str, dict] = {}
    for (lang, purpose, query, _), res in zip(tasks, results):
        if isinstance(res, Exception):
            continue
        key = purpose
        if key not in merged:
            merged[key] = {
                "purpose": purpose,
                "query_zh": "",
                "query_en": "",
                "results": [],
                "engines": [],
                "search_status": "no_results",
            }
        if lang == "zh":
            merged[key]["query_zh"] = query
        else:
            merged[key]["query_en"] = query
        # 合并搜索结果条目(去重 by url)
        existing_urls = {r.get("url") for r in merged[key]["results"]}
        for r in res.get("search_results", [])[:3]:
            if r.get("url") not in existing_urls:
                merged[key]["results"].append(r)
        engine = res.get("search_engine")
        if engine and engine != "none" and engine not in merged[key]["engines"]:
            merged[key]["engines"].append(engine)
        result_status = res.get("search_status", "verified" if res.get("search_results") else "no_results")
        if result_status == "verified":
            merged[key]["search_status"] = "verified"
        elif result_status == "unavailable" and merged[key]["search_status"] != "verified":
            merged[key]["search_status"] = "unavailable"
    return list(merged.values())


# 证据质量关键词(与 searcher.py 关键词命中表对齐,双语)
_EVIDENCE_TECH_KWS = ["library", "package", "npm", "pip", "install", "github",
                      "库", "包", "安装", "开源", "框架", "sdk",
                      "tutorial", "guide", "how to", "example", "docs", "documentation",
                      "教程", "指南", "示例", "文档", "用法", "实战"]


def _search_evidence_match(name: str, urls: list[str]) -> str:
    """在搜索结果 URL 中找技术栈项的证据。

    保守匹配(避免常见词误报):
    - URL 的 hostname 或路径段与名称完全相等
    - 或路径段以名称开头且名称长度 >= 6(如 docs.rs/libsodium-rs 命中 libsodium)
    返回命中的 URL,无则返回空串。
    """
    needle = name.strip().lower()
    if not needle or not urls:
        return ""
    for url in urls:
        for seg in url.lower().replace("://", "/").split("/"):
            seg = seg.strip().rstrip(".")
            if not seg:
                continue
            if seg == needle:
                return url
            if len(needle) >= 6 and seg.startswith(needle):
                return url
    return ""


def _merge_search_evidence(stack_result: dict, sources: list) -> dict:
    """把 agentic 搜索结果的 URL 合并为逐项技术栈证据。

    只补 registry 探测失败的项(exists is None),已确认存在/不存在的项不覆盖。
    """
    if not stack_result.get("details") or not sources:
        return stack_result
    for d in stack_result["details"]:
        if d.get("exists") is not None:
            continue
        hit = _search_evidence_match(d.get("name", ""), list(sources))
        if hit:
            d["exists"] = True
            d["evidence"] = hit
    verifiable = [r for r in stack_result["details"] if r["exists"] is not None]
    stack_result["verified"] = sum(1 for r in verifiable if r["exists"])
    stack_result["ratio"] = stack_result["verified"] / max(len(verifiable), 1)
    return stack_result


def _stack_policy(role: str) -> dict:
    """技术栈验证严格度。credit=未验证项的分数折算系数(越低越严格);
    report_unverified=未验证项是否计入 issues 注入下一轮驱动修订。
    实用类(architect)最严,创作/写作类放松——概念类内容不强行要求包级验证。"""
    return _STACK_VERIFICATION_POLICY.get(role, _STACK_VERIFICATION_POLICY["architect"])


_STACK_VERIFICATION_POLICY: dict[str, dict] = {
    "architect": {"credit": 0.2, "report_unverified": True, "empty_credit": 0.0},
    "skill-creator": {"credit": 0.5, "report_unverified": True, "empty_credit": 0.4},
    "tech-writer": {"credit": 0.7, "report_unverified": False, "empty_credit": 0.8},
    "creative": {"credit": 0.85, "report_unverified": False, "empty_credit": 1.0},
}


def _stack_weighted_ratio(stack_result: dict, role: str) -> float:
    """技术栈存在率加权分(0.0-1.0)。

    所有技术项为分母,不再跳过未验证项:
    - 存在 → 1.0
    - 不存在 → 0.0
    - registry 探测失败(网络原因,method=registry)→ 0.5 中性
    - 未验证(registry 未知/无证据)→ 按角色 credit 折算
    无技术栈项时按角色 empty_credit:实用类(architect)必须列出依赖,
    空栈视为未完成验证;创作/写作类纯概念内容不惩罚。
    """
    details = stack_result.get("details") or []
    if not details:
        return _stack_policy(role)["empty_credit"]
    credit = _stack_policy(role)["credit"]
    weighted = 0.0
    for d in details:
        if d["exists"] is True:
            weighted += 1.0
        elif d["exists"] is False:
            weighted += 0.0
        elif d.get("method") == "registry":
            weighted += 0.5
        else:
            weighted += credit
    return weighted / len(details)


def _build_round_issues(stack_result: dict, current_result: dict, search_groups: list, role: str) -> list[str]:
    """生成本轮验证问题清单,注入下一轮修订 prompt。

    按角色策略:report_unverified=True 的角色(实用类)把"未验证"项也列为问题,
    迫使 LLM 下一轮换用已验证技术或为其规划针对性搜索。
    """
    policy = _stack_policy(role)
    issues = [
        f"包 {d['name']} 不存在" for d in stack_result.get("details", []) if d["exists"] is False
    ]
    if policy.get("report_unverified"):
        issues.extend(
            f"技术项 {d['name']} 未验证,请换用已验证的技术或为其规划针对性搜索"
            for d in stack_result.get("details", [])
            if d["exists"] is None and d.get("method") != "registry"
        )
    if current_result.get("search_queries") and not search_groups:
        issues.append("搜索无结果")
    return issues


def _compute_evidence_score(search_groups: list) -> float:
    """计算证据强度分(0.0-1.0)。

    每个搜索组(一个搜索点)独立打分,最后取平均:
    - 有结果 → +0.5(命中)
    - 结果 snippet/title 含技术性关键词 → +0.3(是技术证据,不是新闻/广告)
    - 结果数 ≥ 3 → +0.2(多源佐证)
    无搜索组时返回中性 0.5(不惩罚,可能 LLM 判断方案已成熟无需搜)。
    """
    if not search_groups:
        return 0.5
    group_scores = []
    for g in search_groups:
        results = g.get("results", [])
        if not results:
            group_scores.append(0.5)
            continue
        s = 0.5  # 命中基础分
        # 技术性判定:任一结果含技术关键词
        has_tech_kw = False
        for r in results:
            blob = (r.get("snippet", "") + " " + r.get("title", "")).lower()
            if any(kw in blob for kw in _EVIDENCE_TECH_KWS):
                has_tech_kw = True
                break
        if has_tech_kw:
            s += 0.3
        if len(results) >= 3:
            s += 0.2
        group_scores.append(min(s, 1.0))
    return sum(group_scores) / len(group_scores)


def _pop_usage(result: dict) -> tuple[int, int]:
    usage = result.pop("_usage", {}) or {}
    return int(usage.get("input_tokens", 0) or 0), int(usage.get("output_tokens", 0) or 0)


async def _verify_external_concepts(concepts: list[dict]) -> tuple[list[dict], list[str]]:
    """Verify structured external concepts and return enriched rows plus source URLs."""
    from app.ai.searcher import search_web, verify_package_exists

    verified_rows = []
    sources = []
    for raw in (concepts or [])[:2]:
        concept = dict(raw) if isinstance(raw, dict) else {"name": str(raw)}
        name = str(concept.get("name", "")).strip()
        kind = str(concept.get("kind", "")).lower()
        registry = str(concept.get("registry", "")).lower()
        verified = False
        evidence_url = ""

        if name and kind in {"library", "package"} and registry in {"npm", "pypi"}:
            verified = await verify_package_exists(name, registry)
        elif name:
            query = str(concept.get("verification_query") or name)
            response = await search_web(query, num_results=5)
            needle = name.lower().replace("-", " ")
            for item in response.get("results", []):
                blob = " ".join([
                    str(item.get("title", "")), str(item.get("snippet", "")),
                    str(item.get("url", "")).replace("-", " "),
                ]).lower()
                if needle in blob:
                    verified = True
                    evidence_url = str(item.get("url", ""))
                    break

        concept["verified"] = verified
        if evidence_url:
            concept["evidence_url"] = evidence_url
            sources.append(evidence_url)
        verified_rows.append(concept)
    return verified_rows, sources


async def _call_llm_for_open_fusion(
    llm: LLMClient, model: str, combos_text: str, user_prompt: str,
    previous_result: dict, previous_score: float, role: str,
) -> dict:
    role_def = load_role(role)
    role_rules = get_role_prompt(role, "open_fusion_prompt", "")
    strategy = (
        "Preserve the previous direction and make local supplements only."
        if previous_score >= 0.3
        else "You may reframe the fusion, but retain the user request and at least one combo contribution."
    )
    previous_summary = json.dumps({
        "name": previous_result.get("name", ""),
        "summary": previous_result.get("summary", ""),
        "key_features": previous_result.get("key_features", []),
        "tech_stack": previous_result.get("tech_stack", []),
    }, ensure_ascii=False)
    prompt = OPEN_FUSION_PROMPT.format(
        prev_score=previous_score,
        previous_summary=previous_summary,
        combos_text=combos_text,
        user_prompt=user_prompt,
        role_rules=role_rules,
        strategy=strategy,
    )
    return await _ask_json_rescue(
        llm,
        system=role_def.get("system_prompt", "You are Tridea's idea fusion specialist."),
        user=prompt,
        model=model,
        temperature=0.6,
        max_tokens=12000,
    )


def _finalize_spec(
    result: dict,
    final_score: float,
    stack_result: dict,
    attempt_history: list,
    search_engine: str,
    all_sources: list = None,
    search_status: str = "not_run",
) -> dict:
    """将最佳结果 + 验证数据组装为 generate_app_spec 的返回值。
    v2.6: agentic 模式下验证已融入循环,不再用独立的 verification_results。"""
    all_sources = all_sources or []
    ai_score = result.get("feasibility_score", 0.5)
    is_truncated = bool(result.get("_truncated", False))

    # 构建验证报告 markdown
    feasibility_note = _build_feasibility_note(
        ai_score, final_score, search_status, all_sources, stack_result,
    )
    final_markdown = result.get("spec_markdown", "") + feasibility_note

    # 截断警告横幅(放在验证报告之后,用户能看到)
    if is_truncated:
        final_markdown += (
            "\n\n> ⚠️ **内容截断提示**: 本方案因 LLM 输出长度上限被截断,"
            "代码示例/部分章节可能不完整。建议点击「重新分析」生成完整版本,"
            "或在设置页换用支持更长输出的模型。\n"
        )

    # 写入文件。name 是不可信的 LLM 数据，先经白名单净化为纯词干，
    # 落到 open() 的路径表达式里已不含任何模型输入。
    _stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    _stem = sanitize_doc_name(result.get("name", "app"))
    doc_path = os.path.join(settings.DOCS_OUTPUT_DIR, f"{_stamp}_{_stem}.md")
    os.makedirs(settings.DOCS_OUTPUT_DIR, exist_ok=True)
    with open(doc_path, "w", encoding="utf-8") as f:
        f.write(final_markdown)

    # 构建改进说明
    improvement_notes = ""
    if len(attempt_history) > 1:
        first_score = attempt_history[0]["score"]
        last_score = attempt_history[-1]["score"]
        improvement_notes = f"从 {first_score:.0%} 优化到 {last_score:.0%}"
    if is_truncated:
        improvement_notes = (improvement_notes + " | " if improvement_notes else "") + "⚠️ 内容被截断"

    return {
        "name": result.get("name", "未命名应用"),
        "spec_markdown": final_markdown,
        "doc_path": doc_path,
        "feasibility_score": round(final_score, 3),
        "verified_sources": all_sources[:10],
        "summary": result.get("summary", ""),
        "attempt_count": len(attempt_history),
        "attempt_history": attempt_history,
        "search_engine_used": search_engine,
        "improvement_notes": improvement_notes,
        "truncated": is_truncated,
    }


# ============================================================
# 主入口（v2.6 agentic 多轮搜索循环）
# ============================================================

async def generate_app_spec(
    combos: list,
    db: AsyncSession,
    user_prompt: str = "",
    llm: LLMClient = None,
    model: str = None,
    previous_spec: dict = None,
    role: str = "architect",
    enable_open_fusion: bool = True,
    progress_callback: Callable[[float, str], Awaitable[None]] | None = None,
    cancel_callback: Callable[[], Awaitable[None]] | None = None,
) -> dict:
    """Generate a role-aware spec with combo-constrained and open-fusion stages."""
    from app.ai.llm import create_llm
    if llm is None:
        llm = create_llm()

    async def report(progress: float, stage: str) -> None:
        if cancel_callback:
            await cancel_callback()
        if progress_callback:
            await progress_callback(progress, stage)

    combos_text = _format_combos(combos)
    actual_search_engines: list[str] = []
    await report(0.18, "generating_initial_draft")
    current_result = await _call_llm_for_spec(
        llm, model, combos_text, user_prompt, previous_spec=previous_spec, role=role,
    )

    attempt_history: list[dict] = []
    best_sources: list[str] = []
    best_result: dict = {}
    best_score = -1.0
    best_stack_result = {"total": 0, "verified": 0, "ratio": 0.0, "details": []}
    total_input_tokens = 0
    total_output_tokens = 0
    best_truncated_result: dict = {}
    best_truncated_score = 0.0
    search_status = "not_run"

    for round_num in range(1, settings.SPEC_MAX_ROUNDS + 1):
        await report(
            0.25 + (round_num - 1) * 0.15,
            f"verifying_round_{round_num}",
        )
        input_tokens, output_tokens = _pop_usage(current_result)
        total_input_tokens += input_tokens
        total_output_tokens += output_tokens

        if not _has_spec_content(current_result):
            attempt_history.append({
                "round": round_num,
                "stage": "combo",
                "score": 0.0,
                "issues": [f"LLM 未返回 spec_markdown ({empty_spec_diagnostics(current_result)})"],
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            })
            break

        normalized_stack = _normalize_tech_stack(current_result.get("tech_stack", []))
        stack_result, search_groups = await asyncio.gather(
            verify_tech_stack(normalized_stack),
            _run_searches_for_queries(current_result.get("search_queries", []) or []),
        )
        for engine in (engine for group in search_groups for engine in group.get("engines", [])):
            if engine not in actual_search_engines:
                actual_search_engines.append(engine)
        candidate_sources = [
            r["url"]
            for group in search_groups
            for r in group.get("results", [])
            if r.get("url")
        ]
        _merge_search_evidence(stack_result, candidate_sources)
        if current_result.get("search_queries"):
            round_statuses = [group.get("search_status", "no_results") for group in search_groups]
            if "verified" in round_statuses:
                search_status = "verified"
            elif search_status != "verified" and "unavailable" in round_statuses:
                search_status = "unavailable"
            elif search_status == "not_run":
                search_status = "no_results"

        ai_score = float(current_result.get("feasibility_score", 0.5) or 0.5)
        evidence_score = _compute_evidence_score(search_groups)
        round_score = min(
            ai_score * settings.SPEC_WEIGHT_AI
            + evidence_score * settings.SPEC_WEIGHT_EVIDENCE
            + _stack_weighted_ratio(stack_result, role) * settings.SPEC_WEIGHT_STACK,
            1.0,
        )
        round_score = max(round_score, 0.0)
        issues = _build_round_issues(stack_result, current_result, search_groups, role)
        attempt_history.append({
            "round": round_num,
            "stage": "combo",
            "score": round(round_score, 3),
            "issues": issues,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        })

        if _has_spec_content(current_result) and not current_result.get("_truncated", False) and round_score > best_score:
            best_score = round_score
            best_result = dict(current_result)
            best_stack_result = stack_result
            best_sources = candidate_sources
        elif _has_spec_content(current_result) and round_score >= best_truncated_score:
            best_truncated_result = dict(current_result)
            best_truncated_score = round_score

        if round_score >= settings.SPEC_PASS_THRESHOLD or round_num == settings.SPEC_MAX_ROUNDS:
            break
        await report(
            0.32 + (round_num - 1) * 0.15,
            f"refining_round_{round_num}",
        )
        current_result = await _refine_with_search(
            llm, model, combos_text, user_prompt,
            prev_result=current_result,
            search_evidence=_format_search_evidence(search_groups),
            role=role,
            issues=issues,
        )

    open_fusion_used = False
    open_result: dict = {}
    open_threshold = getattr(settings, "SPEC_OPEN_FUSION_THRESHOLD", 0.4)
    if enable_open_fusion and best_score < open_threshold:
        await report(0.78, "open_fusion")
        open_result = await _call_llm_for_open_fusion(
            llm, model, combos_text, user_prompt, best_result, best_score, role,
        )
        input_tokens, output_tokens = _pop_usage(open_result)
        total_input_tokens += input_tokens
        total_output_tokens += output_tokens

        external_concepts, external_sources = await _verify_external_concepts(
            open_result.get("external_concepts", [])
        )
        open_result["external_concepts"] = external_concepts
        candidate_sources = list(external_sources)
        normalized_stack = _normalize_tech_stack(open_result.get("tech_stack", []))
        stack_result, search_groups = await asyncio.gather(
            verify_tech_stack(normalized_stack),
            _run_searches_for_queries(open_result.get("search_queries", []) or []),
        )
        for engine in (engine for group in search_groups for engine in group.get("engines", [])):
            if engine not in actual_search_engines:
                actual_search_engines.append(engine)
        candidate_sources.extend(
            r["url"]
            for group in search_groups
            for r in group.get("results", [])
            if r.get("url")
        )
        _merge_search_evidence(stack_result, candidate_sources)
        external_ratio = (
            sum(1 for item in external_concepts if item.get("verified")) / len(external_concepts)
            if external_concepts else 0.0
        )
        stack_ratio = _stack_weighted_ratio(stack_result, role)
        verification_ratio = (stack_ratio + external_ratio) / 2 if external_concepts else stack_ratio
        open_score = min(
            float(open_result.get("feasibility_score", 0.5) or 0.5) * settings.SPEC_WEIGHT_AI
            + _compute_evidence_score(search_groups) * settings.SPEC_WEIGHT_EVIDENCE
            + verification_ratio * settings.SPEC_WEIGHT_STACK,
            1.0,
        )
        open_issues = [
            f"外部概念 {item.get('name', '')} 未验证"
            for item in external_concepts if not item.get("verified")
        ]
        attempt_history.append({
            "round": len(attempt_history) + 1,
            "stage": "open_fusion",
            "score": round(open_score, 3),
            "issues": open_issues,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        })

        if _has_spec_content(open_result) and not open_result.get("_truncated", False) and open_score > best_score:
            best_score = open_score
            best_result = dict(open_result)
            best_stack_result = stack_result
            best_sources = candidate_sources
            open_fusion_used = True
        else:
            if best_result:
                best_result["_open_fusion_not_improved"] = True

    if not best_result:
        if _has_spec_content(best_truncated_result):
            best_result = best_truncated_result
            best_score = best_truncated_score
        elif not _has_spec_content(current_result):
            diag_source = current_result
            if isinstance(open_result, dict) and open_result.get("_empty_reason"):
                diag_source = open_result
            raise ValueError(f"LLM returned an empty spec_markdown ({empty_spec_diagnostics(diag_source)})")
        else:
            best_result = current_result
            best_score = max(
                (item.get("score", 0.0) for item in attempt_history),
                default=0.0,
            )

    best_score = max(0.0, min(float(best_score), 1.0))

    await report(0.92, "finalizing_spec")
    finalized = _finalize_spec(
        result=best_result,
        final_score=best_score,
        stack_result=best_stack_result,
        attempt_history=attempt_history,
        search_engine=",".join(actual_search_engines) or "none",
        all_sources=list(dict.fromkeys(best_sources)),
        search_status=search_status,
    )
    finalized.update({
        "open_fusion_used": open_fusion_used,
        "external_concepts": best_result.get("external_concepts", []),
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "estimated_cost_usd": None,
    })
    if best_result.get("_open_fusion_not_improved"):
        note = "开放融合未提升评分，已保留 Combo 阶段最佳方案"
        finalized["improvement_notes"] = " | ".join(filter(None, [finalized.get("improvement_notes"), note]))
    return finalized
