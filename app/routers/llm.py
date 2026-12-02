import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import audit
from app.db import get_db
from app.llm import (
    LlmError, build_context, get_provider, period_bounds, unique_profile_name, validate_proposal,
)
from app.models import BrightnessProfile, Deviation, LlmDraft, LuminaireGroup, ScheduleRule, User
from app.schemas import LlmApprove, LlmApproveOut, LlmDraftCreate, LlmDraftOut
from app.security import require_roles

router = APIRouter(prefix="/llm/drafts", tags=["llm"])
dispatcher = require_roles("admin", "dispatcher")


def _group(db: Session, group_id: uuid.UUID) -> LuminaireGroup:
    group = db.get(LuminaireGroup, group_id)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Групу не знайдено")
    return group


def _draft(db: Session, draft_id: uuid.UUID) -> LlmDraft:
    draft = db.get(LlmDraft, draft_id)
    if draft is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Чернетку не знайдено")
    return draft


@router.post("", response_model=LlmDraftOut, status_code=status.HTTP_201_CREATED)
def create_draft(data: LlmDraftCreate, db: Session = Depends(get_db), user: User = Depends(dispatcher)):
    """Підсумок відхилень і чернетка профілю групи за останні period_hours годин."""
    group = _group(db, data.group_id)
    start, end = period_bounds(datetime.now(timezone.utc), data.period_hours)
    context = build_context(db, group, start, end)
    provider = get_provider()
    try:
        raw = provider.generate(context)
    except LlmError as exc:
        audit(db, user.id, "LLM_FAILED", "luminaire_group", group.id, {"error": str(exc)})
        db.commit()
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))

    proposal, profile, errors = validate_proposal(db, group, raw)
    draft = LlmDraft(
        requested_by=user.id, group_id=group.id, model_name=provider.name, context_json=context,
        response_json=raw, summary=proposal.summary if proposal else None, proposed_profile=profile,
        validation_status="invalid" if errors else "valid",
        validation_errors={"errors": errors} if errors else None)
    db.add(draft)
    db.flush()
    dev_ids = [uuid.UUID(d["id"]) for d in context["deviations"]]
    for dev in db.scalars(select(Deviation).where(Deviation.id.in_(dev_ids))):
        dev.llm_draft_id = draft.id  # підсумок пояснює ці відхилення
    audit(db, user.id, "LLM_DRAFT_CREATED", "llm_draft", draft.id,
          {"group_id": str(group.id), "valid": not errors})
    db.commit()
    return draft


@router.get("", response_model=list[LlmDraftOut])
def list_drafts(group_id: uuid.UUID | None = None, status_filter: str | None = None,
                limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db),
                _: User = Depends(dispatcher)):
    query = select(LlmDraft).order_by(LlmDraft.created_at.desc()).limit(limit)
    if group_id:
        query = query.where(LlmDraft.group_id == group_id)
    if status_filter:
        query = query.where(LlmDraft.status == status_filter)
    return db.scalars(query).all()


@router.get("/{draft_id}", response_model=LlmDraftOut)
def get_draft(draft_id: uuid.UUID, db: Session = Depends(get_db), _: User = Depends(dispatcher)):
    return _draft(db, draft_id)


@router.post("/{draft_id}/approve", response_model=LlmApproveOut)
def approve_draft(draft_id: uuid.UUID, data: LlmApprove, db: Session = Depends(get_db),
                  user: User = Depends(dispatcher)):
    """Застосування чернетки: створюється профіль; дія для всієї групи – лише з підтвердженням (LF-9)."""
    draft = _draft(db, draft_id)
    if draft.status != "draft":
        raise HTTPException(status.HTTP_409_CONFLICT, "Чернетку вже розглянуто")
    if draft.validation_status != "valid" or draft.proposed_profile is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Чернетка не пройшла перевірку правилами")
    if data.apply_to_group and not data.confirm_group:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Дія стосується всієї групи: потрібне confirm_group = true")
    group = _group(db, draft.group_id)
    _, profile_data, errors = validate_proposal(db, group, draft.response_json)
    if errors:  # умови могли змінитися після створення чернетки
        raise HTTPException(status.HTTP_409_CONFLICT, "Повторна перевірка не пройдена: " + "; ".join(errors))

    profile = BrightnessProfile(
        name=unique_profile_name(db, profile_data["name"]),
        base_brightness_pct=profile_data["base_brightness_pct"],
        motion_brightness_pct=profile_data["motion_brightness_pct"],
        min_lux_threshold=profile_data["min_lux_threshold"],
        expected_base_current_ma=profile_data["expected_base_current_ma"],
        expected_motion_current_ma=profile_data["expected_motion_current_ma"],
        llm_draft_id=draft.id, created_by=user.id)
    db.add(profile)
    db.flush()
    if data.apply_to_group:
        start, end = profile_data["active_from"], profile_data["active_to"]
        if start is None:
            group.default_profile_id = profile.id
        else:  # чернетка з інтервалом – щоденні правила розкладу
            for day in range(7):
                db.add(ScheduleRule(group_id=group.id, profile_id=profile.id, day_of_week=day,
                                    start_time=start, end_time=end, priority=0))
    draft.status, draft.reviewed_by, draft.reviewed_at = "approved", user.id, datetime.now(timezone.utc)
    audit(db, user.id, "LLM_DRAFT_APPROVED", "llm_draft", draft.id,
          {"profile_id": str(profile.id), "applied_to_group": data.apply_to_group})
    db.commit()
    return {"draft": draft, "profile": profile}


@router.post("/{draft_id}/reject", response_model=LlmDraftOut)
def reject_draft(draft_id: uuid.UUID, db: Session = Depends(get_db), user: User = Depends(dispatcher)):
    draft = _draft(db, draft_id)
    if draft.status != "draft":
        raise HTTPException(status.HTTP_409_CONFLICT, "Чернетку вже розглянуто")
    draft.status, draft.reviewed_by, draft.reviewed_at = "rejected", user.id, datetime.now(timezone.utc)
    audit(db, user.id, "LLM_DRAFT_REJECTED", "llm_draft", draft.id)
    db.commit()
    return draft
