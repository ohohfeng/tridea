"""activity_log 写入服务 —— §5.3.6 双向留痕地基 + §11 #9 轨迹采集。

三条护栏（§11 #9 定案）：
1. 脱敏：token / key / password / secret / authorization 等凭据字段值绝不入痕
   （**字段名按词边界判定，不做子串匹配** —— E8/task-18 修复，见下方 _SENSITIVE_KEY_WORDS）；
2. 截断：detail 单条体积封顶（JSON 序列化后 ACTIVITY_DETAIL_MAX_BYTES 字节），
   note 超长截断 —— activity_log 只增不减，膨胀防护收敛在内容层；
3. 尽力留痕：非锁类失败只记 warning；SQLite BUSY/LOCKED 向上抛，避免吞掉已失败的业务事务
"""

import json
import logging
import re
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.database import is_sqlite_busy_error
from app.models.activity import ActivityLog

logger = logging.getLogger("tridea.activity")

# detail JSON 序列化后的体积上限（字节）。超限整体降级为摘要，不截半截 JSON。
ACTIVITY_DETAIL_MAX_BYTES = 16 * 1024

# note 文本上限（字符）。CLI --note / API note 的防膨胀线。
ACTIVITY_NOTE_MAX_CHARS = 2000

# ---------------------------------------------------------------------------
# 凭据脱敏（护栏 1）：**词边界判定**，不是子串匹配
# ---------------------------------------------------------------------------
# E8/task-18 修复（原实现见 git 历史的 _SENSITIVE_KEY_PATTERN）：
#   旧规则 `re.search("token|key|secret|password|...")` 命中**字段名的任意子串**，
#   于是 PATCH 留痕的 `changed_keys`（本次改了哪几列）整个数组被打成 "[REDACTED]"，
#   落库即不可读 —— 审计线索直接消失（卡 bf0d2faf；实测见 docs/taskboard）。子串匹配
#   天然误伤所有普通词（changed_keys / monkey / keyword / tokens_used），而真正的凭据
#   字段名本来就带分隔符或独立成词。
#
# 现规则（键名 → 是否脱敏）：
#   ① 名字按 camelCase 边界 + 非字母数字切成**词**，任一词命中 _SENSITIVE_KEY_WORDS → 脱敏
#      （key / token / secret / password / passwd / pwd / credential(s) / authorization / auth / apikey）
#   ② 连写无分隔的凭据名（accesstoken / authtoken / privatetoken …）→
#      前缀∈凭据词 且 后缀∈凭据词 才算命中（_GLUED_CREDENTIAL_WORDS）
#   ③ 其余一律**保留**，含 `keys` 与 `tokens_used` 这类「复数 / 计数」名：
#      `keys` 在本仓一律是「列名清单」语义（changed_keys），复数不等于是凭据；
#      而 `tokens_used` 是自报用量计数。把它们打码 = 重演本卡的缺陷（拿审计可见性换假安全）。
#      残余风险已被两层兜住：字典**递归**逐层判定（`{"keys": {"api_key": …}}` 内层照样命中），
#      值级内联扫描（Bearer / key= / token: ）对任何字段名的字符串值仍然生效。
_SENSITIVE_KEY_WORDS = frozenset({
    "key", "apikey", "token", "secret", "password", "passwd", "pwd",
    "credential", "credentials", "authorization", "auth",
})

# 连写凭据名的前缀/后缀白名单（两边都是凭据词才命中，避免 "monkey" 这种偶然后缀）
_GLUED_CREDENTIAL_WORDS = frozenset({
    "api", "access", "refresh", "auth", "id", "private", "secret", "session",
    "bearer", "csrf", "signing", "personal", "client", "service",
})
_GLUED_CREDENTIAL_RE = re.compile(
    r"^(" + "|".join(sorted(_GLUED_CREDENTIAL_WORDS)) + r")"
    r"[_-]?(" + "|".join(sorted(_SENSITIVE_KEY_WORDS - {"apikey"})) + r")$"
)

# 词切分：先按 camelCase 边界插空格，再按非字母数字切
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORD_SPLIT_RE = re.compile(r"[^0-9a-z]+")


def _is_sensitive_key(key) -> bool:
    """字段名是否属于凭据字段（词边界判定；见上方规则 ①②③）。"""
    name = str(key).strip()
    if not name:
        return False
    low = name.lower()
    if _GLUED_CREDENTIAL_RE.match(low):
        return True
    words = {w for w in _WORD_SPLIT_RE.split(_CAMEL_BOUNDARY_RE.sub(" ", name).lower()) if w}
    return bool(words & _SENSITIVE_KEY_WORDS)


# 脱敏占位符
_REDACTED = "[REDACTED]"

# 字符串值内联脱敏的最小长度（太短的字符串不可能是凭据，避免误伤普通词）
_MIN_SENSITIVE_VALUE_LEN = 12


def _redact_value(value):
    """递归脱敏：dict 按**字段名**命中脱敏；str 按值模式内联替换。"""
    if isinstance(value, dict):
        return {
            k: (_REDACTED if _is_sensitive_key(k) else _redact_value(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, str):
        # 值级兜底：形如 token 的长随机串（Bearer 头、key=... 形式）内联替换
        if len(value) >= _MIN_SENSITIVE_VALUE_LEN:
            value = re.sub(
                r"(Bearer\s+)\S+",
                lambda m: m.group(1) + _REDACTED,
                value,
            )
            value = re.sub(
                r"((?:api[_-]?key|token|secret)[=:]\s*)\S+",
                lambda m: m.group(1) + _REDACTED,
                value,
                flags=re.IGNORECASE,
            )
        return value
    return value


def redact_detail(detail) -> dict | None:
    """对外入口：脱敏 + 体积封顶。超限降级为带原因的摘要 dict。"""
    if detail is None:
        return None
    redacted = _redact_value(detail)
    try:
        encoded = json.dumps(redacted, ensure_ascii=False)
    except (TypeError, ValueError):
        return {"redacted": True, "reason": "detail_not_json_serializable"}
    if len(encoded.encode("utf-8")) > ACTIVITY_DETAIL_MAX_BYTES:
        return {
            "redacted": True,
            "reason": "detail_too_large",
            "original_bytes": len(encoded.encode("utf-8")),
        }
    return redacted


# 截断标记（#10 / 挂账卡 892e2361）：**静默截断 = "我写了却没生效"的无声失败**，
# 本仓最忌这种（与 E19「静默退化要变成看得见的信号」同一条纪律）。
# 口径（挂账卡已定，勿自行改）：**只对新写入加标记，存量 2000 字符行不动**（不伪造历史）。
# 标记本身计入上限 ⇒ 总长仍 ≤ ACTIVITY_NOTE_MAX_CHARS（不因为加标记而撑破防膨胀线）。
_TRUNC_SUFFIX = "…[已截断，原文 {orig} 字符]"


def _truncate_with_mark(text: str) -> str:
    """超长则截断并**加可见标记**；未超长原样返回（零改动）。"""
    limit = ACTIVITY_NOTE_MAX_CHARS
    if len(text) <= limit:
        return text
    mark = _TRUNC_SUFFIX.format(orig=len(text))
    keep = max(0, limit - len(mark))
    return text[:keep] + mark


def clip_note(note: str | None) -> str:
    if not note:
        return ""
    return _truncate_with_mark(note)


def sanitize_note(note: str | None) -> str:
    """note 走同样的脱敏管道（人把 token 贴进备注是真实场景）+ 截断（**带标记**，见 #10）。"""
    if not note:
        return ""
    redacted = _redact_value(note)
    return _truncate_with_mark(redacted)


async def record_activity(
    db: AsyncSession,
    *,
    actor: str,
    action: str,
    task_id: str | None = None,
    from_status: str | None = None,
    to_status: str | None = None,
    note: str | None = None,
    detail: dict | None = None,
) -> None:
    """写一条 activity_log。非锁类失败只 warning；BUSY/LOCKED 保留给调用方处理。

    调用约定：在业务事务内调用（与业务写入同事务提交）；本函数自己不 commit，
    由调用方统一 commit —— 留痕与业务变更原子一致，不存在"任务改了、账没记上"。
    """
    try:
        entry = ActivityLog(
            task_id=task_id,
            actor=actor,
            action=action,
            from_status=from_status,
            to_status=to_status,
            note=sanitize_note(note),
            detail=redact_detail(detail),
            created_at=datetime.now(timezone.utc),
        )
        db.add(entry)
        await db.flush()
    except Exception as exc:  # noqa: BLE001 —— 非锁类错误仍维持尽力留痕
        if is_sqlite_busy_error(exc):
            raise
        logger.warning("activity_log write failed (silently degraded)", exc_info=True)
