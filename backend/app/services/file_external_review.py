"""版本化外置复核声明；不调模型、不读文件、不把声明当模型真实性认证。"""

import hashlib
import json
import re
import uuid

from fastapi import HTTPException
from sqlalchemy import select

from app.models.file_scan import DisposeApprovalBatchItem, FileEntry, FileLocation, FileNote
from app.schemas.insight import is_valid_actor

SCHEMA = "tridea.file-external-review.v1"
ITEM_KEYS = {"location_id", "host_path", "sha256", "size", "action", "reason", "evidence",
             "source_evidence", "internal_analysis"}


def _reject(error="invalid_external_review"):
    raise HTTPException(422, detail={"error": error})


def _object(value, required, optional=()):
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - set(optional):
        _reject()


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4000:
        _reject()


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def manifest_id(sha256):
    # 固定 batch.id 锚定 manifest；只同时重写 note/payload 并重算摘要不能自洽。
    return str(uuid.uuid5(uuid.NAMESPACE_URL, SCHEMA + ":" + sha256))


def screening_basis(entry, note):
    """只报告当前实际可用的初筛；empty/stale/deterministic 不能冒 LLM 通过。"""
    from app.services.file_caption import VISION_EXTS

    if entry.ext.lower() in VISION_EXTS:
        if (note and (note.caption or "").strip() and (note.caption_model or "").strip()
                and note.caption_model not in {"deterministic", "deterministic-fallback", "fallback"}
                and note.caption_input_sha256 == entry.sha256
                and note.vision_status in {"ok", "redacted", "redacted_no_fts"}):
            fields = [note.id, note.caption, note.caption_model, note.caption_input_sha256,
                      note.vision_status, note.caption_at.isoformat() if note.caption_at else None]
            return {"basis": "caption", "snapshot_sha256": digest(fields)}
    elif entry.content_text and note:
        text_sha = hashlib.sha256(entry.content_text.encode("utf-8")).hexdigest()
        if ((note.summary or "").strip() and (note.summary_model or "").strip()
                and note.summary_model not in {"deterministic", "deterministic-fallback", "fallback"}
                and note.summary_input_sha256 == text_sha):
            return {"basis": "summary", "snapshot_sha256": digest(
                [note.id, note.summary, note.summary_model, note.summary_input_sha256])}
    return {"basis": "unavailable"}


def _check_item(item, loc, entry, note, *, pending):
    from app.services.file_dispose import BATCH_SETTLED_STATUSES, OVERDUE_DAYS, content_age_days
    from app.services.file_index_paths import canonical_path

    _object(item, ITEM_KEYS)
    for key in ("location_id", "host_path", "sha256", "reason", "source_evidence"):
        _text(item[key])
    if (not loc or not entry or item["location_id"] != loc.id
            or item["host_path"] != canonical_path(item["host_path"])
            or item["host_path"] != canonical_path(loc.host_path)
            or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
            or type(item["size"]) is not int or item["size"] < 0
            or item["sha256"] != entry.sha256 or item["size"] != entry.size
            or item["size"] != loc.size or item["action"] != "delete"):
        _reject("external_review_version_mismatch")
    age = content_age_days(loc.mtime)
    if age is None or age <= OVERDUE_DAYS:
        _reject("external_review_not_overdue")
    if pending and (loc.status not in {"indexed", "proposed", "awaiting_human"}
                    or loc.status in BATCH_SETTLED_STATUSES or loc.decision is not None):
        _reject("external_review_not_pending")
    evidence = item["evidence"]
    if not isinstance(evidence, list) or not 2 <= len(evidence) <= 20:
        _reject()
    for ref in evidence:
        _text(ref)
    expected = f"file:{loc.id}@{entry.sha256}"
    if (len(set(evidence)) != len(evidence) or expected not in evidence
            or any(ref.startswith("file:") and ref != expected for ref in evidence)
            or not any(not ref.startswith("file:") for ref in evidence)):
        _reject("external_review_evidence_mismatch")
    analysis = item["internal_analysis"]
    if not isinstance(analysis, dict):
        _reject()
    if analysis.get("basis") == "not_applicable_binary":
        _object(analysis, {"basis", "reason", "observed_evidence", "type_evidence"})
        _text(analysis["reason"])
        _text(analysis["observed_evidence"])
        _text(analysis["type_evidence"])
        # 元数据登记的 is_text=None 并非已检测二进制。仅明确 exe 类型可由外部
        # 现场证据声明补足；服务端不解析 PE 头、不验证文件类型，只验证绑定与
        # 外部声明形态。不能把文本/图片解析或初筛缺失伪装成不适用。
        if (entry.ext.lower() != ".exe" or not loc.host_path.lower().endswith(".exe")
                or entry.is_text is True or entry.content_text is not None
                or (note and (note.summary or note.caption))
                or "外置静态复核" not in analysis["reason"]
                or not any(marker in analysis["type_evidence"]
                           for marker in ("MZ+PE头", "Windows VersionInfo"))):
            _reject("external_review_screening_required")
    else:
        _object(analysis, {"basis", "snapshot_sha256"})
        if analysis.get("basis") not in {"summary", "caption"} or analysis != screening_basis(entry, note):
            _reject("external_review_screening_required")


async def create_manifest(db, review, ids, found, actor, note):
    _object(review, {"version", "items"}, {"user_authorization_ref"})
    if type(review["version"]) is not int or review["version"] != 1:
        _reject()
    if not is_valid_actor(actor) or not actor.startswith("agent:") or actor != actor.strip():
        _reject()
    if not isinstance(note, str) or len(note) > 4000:
        _reject()
    if "user_authorization_ref" in review:
        _text(review["user_authorization_ref"])  # 审计引用，不查询任意 req 充当语义授权。
    items = review["items"]
    if not isinstance(items, list) or len(items) != len(ids):
        _reject("external_review_members_mismatch")
    lids = [item.get("location_id") for item in items if isinstance(item, dict)]
    if len(lids) != len(items) or not all(isinstance(lid, str) for lid in lids) or set(lids) != set(ids) or len(set(lids)) != len(lids):
        _reject("external_review_members_mismatch")
    stored = []
    for item in items:
        loc = found[item["location_id"]]
        entry = await db.get(FileEntry, loc.file_entry_id)
        file_note = await db.scalar(select(FileNote).where(FileNote.file_location_id == loc.id))
        _check_item(item, loc, entry, file_note, pending=True)
        stored.append({**item, "file_entry_id": loc.file_entry_id, "mtime": loc.mtime})
    manifest = {"version": 1, "reviewer": actor, "nonce": uuid.uuid4().hex, "note": note,
                "user_authorization_ref": review.get("user_authorization_ref"),
                "items": sorted(stored, key=lambda item: item["location_id"])}
    sha = digest(manifest)
    return manifest_id(sha), canonical_json({"schema": SCHEMA, "manifest": manifest, "sha256": sha})


async def binding(db, batch, location_id, *, pending):
    """人工 legacy 不解释 note；agent 建批必须有完整且固定身份的 manifest。"""
    if not (batch.created_by or "").startswith("agent:"):
        return None
    try:
        envelope = json.loads(batch.note)
        _object(envelope, {"schema", "manifest", "sha256"})
        manifest = envelope["manifest"]
        _object(manifest, {"version", "reviewer", "nonce", "note", "user_authorization_ref", "items"})
        if (envelope["schema"] != SCHEMA or manifest["version"] != 1
                or manifest["reviewer"] != batch.created_by or not is_valid_actor(batch.created_by)
                or digest(manifest) != envelope["sha256"] or manifest_id(envelope["sha256"]) != batch.id):
            _reject()
        items = manifest["items"]
        members = (await db.execute(select(DisposeApprovalBatchItem.location_id).where(
            DisposeApprovalBatchItem.batch_id == batch.id))).scalars().all()
        if (not isinstance(items, list) or not 1 <= len(items) <= 200
                or len(items) != len(members) or len(set(members)) != len(members)
                or {item["location_id"] for item in items} != set(members)):
            _reject()
        item = next(item for item in items if item["location_id"] == location_id)
        _object(item, ITEM_KEYS | {"file_entry_id", "mtime"})
        loc = await db.get(FileLocation, location_id)
        if not loc or item["file_entry_id"] != loc.file_entry_id or item["mtime"] != loc.mtime:
            _reject("external_review_version_mismatch")
        entry = await db.get(FileEntry, loc.file_entry_id)
        file_note = await db.scalar(select(FileNote).where(FileNote.file_location_id == loc.id))
        _check_item({key: item[key] for key in ITEM_KEYS}, loc, entry, file_note, pending=pending)
        return {"manifest_sha256": envelope["sha256"], "file_entry_id": loc.file_entry_id,
                "location_id": loc.id, "host_path": item["host_path"],
                "sha256": entry.sha256, "size": entry.size, "reviewer": manifest["reviewer"]}
    except (ValueError, TypeError, KeyError, StopIteration, AttributeError):
        _reject()
