"""App Spec 回灌服务端校验器（§11 #7：P2 必做，校验不过拒收）。

三道闸门：
1. 结构字段：name 非空 + feasibility 范围 + tech_stack 格式（[{name, registry}]，
   registry 必须能被 normalize_registry 归一化为已知白名单）；
2. 章节白名单：8 个必需章节（与内置兜底管线 prompt 模板同源，coder.py:84-92），
   缺章节拒收 —— agent 拿到 reqpack 里的模板就该照着写；
3. tech_stack 核验：在线核验包是否真实存在（复用 verify_tech_stack），
   核验比率低于阈值拒收。builtin/离线（核验器返回 None/unresolved）不计入分母
   —— 网络不可用时降级为「只查结构不查真实性」，不把离线环境一棍子打死。

校验结果：SpecValidationResult(ok, errors, warnings, tech_report)。
errors 非空 → 拒收（422）；warnings 只提示不拦截。
"""

import logging
import re
from dataclasses import dataclass, field

from app.ai.searcher import normalize_registry

logger = logging.getLogger("tridea.spec_validation")

# ---- 结构字段阈值 ----

SPEC_MARKDOWN_MIN_CHARS = 500    # 低于此值不可能是完整方案
SPEC_MARKDOWN_MAX_CHARS = 120_000  # 防膨胀上限（约 6 万汉字）

FEASIBILITY_MIN = 0.0
FEASIBILITY_MAX = 1.0

TECH_STACK_MIN_ITEMS = 1
TECH_STACK_MAX_ITEMS = 50

# 在线核验通过的最低比率（可核验包中真实存在的占比）；不可核验项不计入分母
TECH_VERIFY_MIN_RATIO = 0.5

# ---- 章节白名单（§11 #7；与 coder.py 内置 prompt 模板同源）----
# 必需章节：缺任一 → 拒收。代码示例为可选（agent 未必贴代码）。
REQUIRED_SECTIONS: list[tuple[str, str]] = [
    ("执行摘要", "Executive Summary"),
    ("核心理念", "Core Concept"),
    ("功能特性", "Features"),
    ("技术栈", "Tech Stack"),
    ("架构设计", "Architecture"),
    ("实施计划", "Implementation"),
    ("可行性分析", "Feasibility"),
    ("风险与对策", "Risks"),
]
# 中英任一命中即算该章节存在；可选章节缺失只 warning
OPTIONAL_SECTIONS: list[tuple[str, str]] = [
    ("代码示例", "Code Example"),
]


@dataclass
class SpecValidationResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    tech_report: dict = field(default_factory=dict)


# 已知 registry 白名单（normalize 后）；builtin 永远可信不计入核验分母
_KNOWN_REGISTRIES = {"npm", "pypi", "crates", "hf", "go", "maven", "rubygems", "builtin"}


def _normalize_tech_stack(tech_stack: list) -> list[dict]:
    """宽容归一化：接受 ["fastapi", {"name": "fastapi", "registry": "pypi"}] 混合输入。
    registry 缺失/为空时按包名惯例粗猜（pypi/npm），guess 无法判断时归 pypi 兜底——
    registry 缺失不算结构错误（agent 只写包名是合法输入），真实性问题交给在线核验闸门。
    返回 [{name, registry}]；无法提取 name 的项丢弃并计数。"""
    normalized: list[dict] = []
    dropped = 0
    for item in (tech_stack or []):
        if isinstance(item, str):
            name = item.strip()
            if name:
                normalized.append({"name": name, "registry": _guess_registry_from_name(name)})
            else:
                dropped += 1
        elif isinstance(item, dict):
            name = str(item.get("name", "")).strip()
            if not name:
                dropped += 1
                continue
            raw_reg = item.get("registry")
            registry = normalize_registry(raw_reg) if raw_reg else _guess_registry_from_name(name)
            normalized.append({"name": name, "registry": registry})
        else:
            dropped += 1
    return normalized


def _guess_registry_from_name(name: str) -> str:
    """registry 缺失时按包名惯例粗猜；guess 不出的归 pypi（在线核验会最终裁决）。"""
    n = name.lower()
    if "@" in n or n.startswith("@") or re.search(r"[-/]react|-vue|-node$", n):
        return "npm"
    return "pypi"


def _section_present(markdown: str, zh: str, en: str) -> bool:
    """章节命中：## 级标题含中文关键词或英文关键词（大小写不敏感）。"""
    if zh in markdown:
        return True
    return bool(re.search(re.escape(en), markdown, re.IGNORECASE))


def validate_spec_structure(
    *,
    name: str,
    spec_markdown: str,
    feasibility: float | None = None,
    tech_stack: list | None = None,
) -> SpecValidationResult:
    """闸门 1+2：结构字段 + 章节白名单。纯同步函数，无网络。"""
    errors: list[str] = []
    warnings: list[str] = []

    # -- name --
    if not name or not name.strip():
        errors.append("name 必填且不能为空白")
    elif len(name) > 255:
        errors.append("name 超过 255 字符上限")

    # -- markdown --
    md = spec_markdown or ""
    if len(md) < SPEC_MARKDOWN_MIN_CHARS:
        errors.append(f"spec_markdown 过短（{len(md)} < {SPEC_MARKDOWN_MIN_CHARS} 字符），不像完整方案")
    if len(md) > SPEC_MARKDOWN_MAX_CHARS:
        errors.append(f"spec_markdown 超长（{len(md)} > {SPEC_MARKDOWN_MAX_CHARS} 字符）")

    # -- feasibility --
    if feasibility is not None and not (FEASIBILITY_MIN <= feasibility <= FEASIBILITY_MAX):
        errors.append(f"feasibility 必须在 {FEASIBILITY_MIN}-{FEASIBILITY_MAX}，得到 {feasibility}")

    # -- tech_stack --
    stack = _normalize_tech_stack(tech_stack or [])
    if len(stack) < TECH_STACK_MIN_ITEMS:
        errors.append("tech_stack 至少 1 项：必须列出具体依赖包（如 fastapi/sqlalchemy），不能只写语言名")
    if len(stack) > TECH_STACK_MAX_ITEMS:
        errors.append(f"tech_stack 超过 {TECH_STACK_MAX_ITEMS} 项上限")
    unknown_regs = [
        item["name"] for item in stack if item["registry"] not in _KNOWN_REGISTRIES
    ]
    for pkg in unknown_regs[:5]:
        errors.append(
            f"tech_stack 项 {pkg!r} 的 registry 不在白名单"
            f"（npm/pypi/crates/hf/go/maven/rubygems/builtin）"
        )

    # -- 章节白名单 --
    missing = [zh for zh, en in REQUIRED_SECTIONS if not _section_present(md, zh, en)]
    if missing:
        errors.append(f"缺少必需章节：{'、'.join(missing)}（章节模板见 reqpack.acceptance.template）")
    missing_optional = [zh for zh, en in OPTIONAL_SECTIONS if not _section_present(md, zh, en)]
    if missing_optional:
        warnings.append(f"缺少可选章节：{'、'.join(missing_optional)}")

    return SpecValidationResult(
        ok=not errors,
        errors=errors,
        warnings=warnings,
    )


async def validate_spec_with_online_check(
    *,
    name: str,
    spec_markdown: str,
    feasibility: float | None = None,
    tech_stack: list | None = None,
) -> SpecValidationResult:
    """闸门 1+2+3：结构 + 章节 + tech_stack 在线核验。

    核验语义（离线友好）：
    - builtin 项直接视为通过，不计入分母；
    - registry 无法识别的项 → 已在结构校验报错，此处跳过；
    - 核验器返回 None（网络故障）→ 该项不计入分母（不因断网全盘拒收）；
    - 可核验项中真实存在占比 < TECH_VERIFY_MIN_RATIO → 拒收（幻觉包拦截）。
    """
    result = validate_spec_structure(
        name=name,
        spec_markdown=spec_markdown,
        feasibility=feasibility,
        tech_stack=tech_stack,
    )
    if not result.ok:
        # 结构已不合法，没必要再花网络核验
        return result

    stack = _normalize_tech_stack(tech_stack or [])
    checkable = [
        item for item in stack
        if item["registry"] in {"npm", "pypi", "crates", "hf", "go", "maven", "rubygems"}
    ]
    if not checkable:
        result.tech_report = {"total": len(stack), "checkable": 0, "verified": 0,
                              "ratio": None, "note": "无可在线核验的包（全部 builtin 或跳过）"}
        return result

    try:
        from app.ai.searcher import verify_tech_stack
        report = await verify_tech_stack(checkable)
    except Exception as e:  # noqa: BLE001 —— 核验器自身故障不阻入库，降级为 warning
        logger.warning("verify_tech_stack failed, degrading to structure-only", exc_info=True)
        result.warnings.append(f"tech_stack 在线核验器异常，已降级为结构校验：{e}")
        result.tech_report = {"total": len(stack), "checkable": len(checkable),
                              "verified": None, "ratio": None, "note": "verifier_error"}
        return result

    # 网络故障的包（exists=None）不计入分母
    details = report.get("details", [])
    decisive = [d for d in details if d.get("exists") is not None]
    verified = sum(1 for d in decisive if d.get("exists"))
    ratio = (verified / len(decisive)) if decisive else None

    result.tech_report = {
        "total": len(stack),
        "checkable": len(checkable),
        "verified": verified,
        "decisive": len(decisive),
        "ratio": ratio,
        "details": details,
    }

    if ratio is None:
        result.warnings.append("tech_stack 在线核验全部不可达（可能离线），本次未核验真实性")
    elif ratio < TECH_VERIFY_MIN_RATIO:
        result.ok = False
        result.errors.append(
            f"tech_stack 真实性核验未通过：{verified}/{len(decisive)} "
            f"（比率 {ratio:.2f} < {TECH_VERIFY_MIN_RATIO}），疑似包含不存在的包"
        )
    return result
