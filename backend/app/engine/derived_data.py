import hashlib
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.combo import Combo

logger = logging.getLogger("tridea.derived_data")


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


async def invalidate_combos_for_parent(
    db: AsyncSession,
    parent_id: str,
    reason: str,
) -> list[str]:
    """Soft-invalidate every active Combo transitively derived from parent_id."""
    result = await db.execute(select(Combo))
    all_combos = list(result.scalars().all())
    invalidated: list[str] = []
    stale_parent_ids = {parent_id}

    while True:
        changed = False
        for combo in all_combos:
            if combo.id in stale_parent_ids:
                continue
            if any(pid in stale_parent_ids for pid in (combo.parent_ids or [])):
                stale_parent_ids.add(combo.id)
                if combo.is_active:
                    combo.is_active = False
                    combo.stale_reason = reason
                    invalidated.append(combo.id)
                changed = True
        if not changed:
            break

    if invalidated:
        logger.info(
            "Invalidated %s derived combos for parent %s (%s)",
            len(invalidated),
            parent_id[:8],
            reason,
        )
    return invalidated
