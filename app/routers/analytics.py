import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.analytics import group_stats, luminaire_stats, plan_fact, profile_comparison, review_list
from app.db import get_db
from app.models import Luminaire, LuminaireGroup, User
from app.schemas import GroupStats, LuminaireStats, PlanFactPoint, ProfileComparison, ReviewItem
from app.security import get_current_user, require_roles

router = APIRouter(prefix="/analytics", tags=["analytics"])
analyst = require_roles("admin", "dispatcher")
MAX_PERIOD = timedelta(days=31)


def period(date_from: datetime | None = None, date_to: datetime | None = None) -> tuple[datetime, datetime]:
    """Період звіту; за замовчуванням – останні 24 години. Час без поясу вважається UTC."""
    end = date_to or datetime.now(timezone.utc)
    start = date_from or end - timedelta(hours=24)
    start, end = (t if t.tzinfo else t.replace(tzinfo=timezone.utc) for t in (start, end))
    if start >= end:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Початок періоду має бути раніше за кінець")
    if end - start > MAX_PERIOD:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Період не може перевищувати 31 добу")
    return start, end


def _luminaire(db: Session, luminaire_id: uuid.UUID) -> Luminaire:
    lum = db.get(Luminaire, luminaire_id)
    if lum is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Світильник не знайдено")
    return lum


def _group(db: Session, group_id: uuid.UUID) -> LuminaireGroup:
    group = db.get(LuminaireGroup, group_id)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Групу не знайдено")
    return group


@router.get("/luminaires/{luminaire_id}/stats", response_model=LuminaireStats)
def get_luminaire_stats(luminaire_id: uuid.UUID, span: tuple = Depends(period),
                        db: Session = Depends(get_db), _: User = Depends(analyst)):
    """Енергія, час роботи, економія відносно нічного графіка, відхилення та відмови вузла."""
    return luminaire_stats(db, _luminaire(db, luminaire_id), *span)


@router.get("/groups/{group_id}/stats", response_model=GroupStats)
def get_group_stats(group_id: uuid.UUID, span: tuple = Depends(period),
                    db: Session = Depends(get_db), _: User = Depends(analyst)):
    return group_stats(db, _group(db, group_id), *span)


@router.get("/groups/{group_id}/profiles", response_model=list[ProfileComparison])
def compare_profiles(group_id: uuid.UUID, span: tuple = Depends(period),
                     db: Session = Depends(get_db), _: User = Depends(analyst)):
    """Порівняння профілів групи за енергоспоживанням (від найекономнішого)."""
    return profile_comparison(db, _group(db, group_id), *span)


@router.get("/luminaires/{luminaire_id}/plan-fact", response_model=list[PlanFactPoint])
def get_plan_fact(luminaire_id: uuid.UUID, span: tuple = Depends(period),
                  limit: int = Query(500, ge=1, le=2000),
                  db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    """Запланована та фактична яскравість і струм для графіка у вебклієнті."""
    return plan_fact(db, _luminaire(db, luminaire_id), *span, limit)


@router.get("/review", response_model=list[ReviewItem])
def get_review_list(db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    """Список вузлів для огляду, впорядкований за пріоритетом."""
    return review_list(db, datetime.now(timezone.utc))
