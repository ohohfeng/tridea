"""
角色系统加载器。

每个角色是一个独立的 .md 文件，包含完整的人格预设、质量标尺、输出模板、搜索策略。
新增角色只需在 roles/ 目录下新建 .md 文件，无需改 coder.py。
"""

import os
import logging

logger = logging.getLogger("tridea.roles")

_ROLES_DIR = os.path.dirname(os.path.abspath(__file__))
# 当前支持的 4 个角色，顺序决定前端展示顺序
ROLE_IDS = ["architect", "skill-creator", "creative", "tech-writer"]

_ROLE_CACHE: dict[str, dict] = {}


def load_role(role_id: str) -> dict:
    """从 .md 文件加载单个角色定义"""
    if role_id in _ROLE_CACHE:
        return _ROLE_CACHE[role_id]

    filepath = os.path.join(_ROLES_DIR, f"{role_id}.md")
    if not os.path.exists(filepath):
        logger.warning("角色文件不存在: %s, 回退到 architect", filepath)
        return load_role("architect")

    with open(filepath, encoding="utf-8") as f:
        content = f.read()

    role_def = _parse_role_md(content, role_id)
    _ROLE_CACHE[role_id] = role_def
    return role_def


def load_all_roles() -> dict[str, dict]:
    """加载所有角色"""
    return {rid: load_role(rid) for rid in ROLE_IDS}


def get_role_prompt(role_id: str, field: str = "generate_prompt", default: str = "") -> str:
    """获取角色某个字段的 Prompt，带默认回退"""
    role = load_role(role_id)
    return role.get(field, default)


def reload_role(role_id: str):
    """清缓存强制重载（开发时用，生产不需要）"""
    _ROLE_CACHE.pop(role_id, None)
    return load_role(role_id)


def _parse_role_md(content: str, role_id: str) -> dict:
    """将 .md 文件解析为结构化 dict。

    .md 格式约定（严格）：
    ---
    label: 中文名
    description: 简短描述
    system_prompt: ...
    generate_prompt: ...
    quality_standards: ...
    output_template: ...
    search_strategy: ...
    ---

    Section heads 用 ## 标记，紧接内容。
    """
    lines = content.split("\n")
    role = {
        "id": role_id,
        "label": role_id,
        "description": "",
        "system_prompt": "",
        "generate_prompt": "",
        "open_fusion_prompt": "",
        "quality_standards": "",
        "output_template": "",
        "search_strategy": "",
    }

    current_section = None
    section_content = []
    in_code_block = False  # ``` 代码块内不切段，避免样例的 ## 被误判为新段

    for line in lines:
        # 检测 ``` 代码块边界（行首起算，容许缩进为 0）
        if line.lstrip().startswith("```"):
            in_code_block = not in_code_block
            section_content.append(line)
            continue
        # 匹配 ## Section Name——但代码块内的 ## 是样例内容，不能切段
        if not in_code_block and line.startswith("## "):
            # 保存上一段
            if current_section and current_section in role:
                role[current_section] = "\n".join(section_content).strip()
            # 新段落
            current_section = line[3:].strip().lower().replace(" ", "_")
            section_content = []
        elif not in_code_block and line.startswith("---"):
            continue
        else:
            section_content.append(line)

    # 保存最后一段
    if current_section and current_section in role:
        role[current_section] = "\n".join(section_content).strip()

    # 从 md 文件名反向推断 role_id 不包含的字段，尝试从 content 中提取
    # label 和 description 可能在顶部以 yaml 形式存在，但为了简单，直接从 content 提取
    if not role["system_prompt"]:
        logger.warning("角色 %s 缺少 system_prompt", role_id)

    return role
