import json
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.admin import (
    SETTINGS_SPEC, SettingError, cleanup_telemetry, make_backup, recompute_period, restore_backup,
    system_status, validate_setting,
)
from app.audit import audit
from app.db import get_db
from app.logic import DEFAULT
from app.models import AppSetting, AuditLog, User
from app.schemas import (
    AuditOut, CleanupIn, RecomputeIn, SettingOut, SettingUpdate,
)
from app.security import require_roles
from app.worker import STATE as WORKER_STATE

router = APIRouter(prefix="/admin", tags=["admin"])
admin_only = require_roles("admin")
MAX_RECOMPUTE = timedelta(days=31)


def _setting_out(key: str, row: AppSetting | None) -> dict:
    return {"key": key, "value": row.value if row else DEFAULT[key], "default": DEFAULT[key],
            "is_default": row is None, "description": SETTINGS_SPEC[key][3],
            "updated_by": row.updated_by if row else None, "updated_at": row.updated_at if row else None}


@router.get("/settings", response_model=list[SettingOut])
def list_settings(db: Session = Depends(get_db), _: User = Depends(admin_only)):
    rows = {r.key: r for r in db.scalars(select(AppSetting))}
    return [_setting_out(key, rows.get(key)) for key in SETTINGS_SPEC]


@router.put("/settings/{key}", response_model=SettingOut)
def update_setting(key: str, data: SettingUpdate, db: Session = Depends(get_db),
                   admin: User = Depends(admin_only)):
    if key not in SETTINGS_SPEC:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Невідомий параметр")
    try:
        value = validate_setting(key, data.value)
    except SettingError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc))
    row = db.get(AppSetting, key)
    old = row.value if row else DEFAULT[key]
    if row is None:
        row = AppSetting(key=key, value=value)
        db.add(row)
    row.value, row.updated_by, row.updated_at = value, admin.id, datetime.now(timezone.utc)
    audit(db, admin.id, "SETTING_UPDATED", "app_setting", key, {"old": old, "new": value})
    db.commit()
    return _setting_out(key, row)


@router.delete("/settings/{key}", response_model=SettingOut)
def reset_setting(key: str, db: Session = Depends(get_db), admin: User = Depends(admin_only)):
    if key not in SETTINGS_SPEC:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Невідомий параметр")
    row = db.get(AppSetting, key)
    if row is not None:
        audit(db, admin.id, "SETTING_RESET", "app_setting", key, {"old": row.value})
        db.delete(row)
        db.commit()
    return _setting_out(key, None)


@router.get("/audit", response_model=list[AuditOut])
def list_audit(user_id: uuid.UUID | None = None, action: str | None = None,
               entity_type: str | None = None, entity_id: str | None = None,
               date_from: datetime | None = None, date_to: datetime | None = None,
               limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
               db: Session = Depends(get_db), _: User = Depends(admin_only)):
    query = (select(AuditLog, User.email).outerjoin(User, User.id == AuditLog.user_id)
             .order_by(AuditLog.id.desc()).limit(limit).offset(offset))
    filters = {AuditLog.user_id: user_id, AuditLog.action: action,
               AuditLog.entity_type: entity_type, AuditLog.entity_id: entity_id}
    for column, value in filters.items():
        if value is not None:
            query = query.where(column == value)
    if date_from:
        query = query.where(AuditLog.created_at >= date_from)
    if date_to:
        query = query.where(AuditLog.created_at < date_to)
    return [{**AuditOut.model_validate(log).model_dump(), "user_email": email}
            for log, email in db.execute(query)]


@router.get("/system")
def get_system_status(request: Request, db: Session = Depends(get_db), _: User = Depends(admin_only)):
    """Версія, розмір БД і ревізія схеми, стан фонового процесу, оперативні лічильники."""
    return system_status(db, WORKER_STATE, request.app.version)


@router.get("/backup")
def download_backup(include_telemetry: bool = True, db: Session = Depends(get_db),
                    admin: User = Depends(admin_only)):
    """Логічна резервна копія БД у JSON. Містить хеші паролів – зберігати в захищеному місці."""
    backup = make_backup(db, include_telemetry)
    audit(db, admin.id, "BACKUP_CREATED", "system", None,
          {"tables": {k: len(v) for k, v in backup["tables"].items()}})
    db.commit()
    name = f"lumigrid-backup-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.json"
    return JSONResponse(backup, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/restore")
def restore(file: UploadFile, confirm: bool = False, db: Session = Depends(get_db),
            admin: User = Depends(admin_only)):
    """Відновлення з копії. Замінює всі дані, тому потрібен параметр confirm=true."""
    if not confirm:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Відновлення замінює всі дані: передайте confirm=true")
    try:
        data = json.loads(file.file.read())
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Файл не є JSON")
    admin_id = admin.id
    try:
        counts = restore_backup(db, data)
    except (ValueError, KeyError, TypeError) as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Копія не прийнята: {exc}")
    actor = admin_id if db.get(User, admin_id) else None  # адміністратора може не бути в копії
    audit(db, actor, "BACKUP_RESTORED", "system", None, {"tables": counts})
    db.commit()
    return {"restored": counts}


@router.post("/energy/recompute")
def recompute_energy_aggregates(data: RecomputeIn, db: Session = Depends(get_db),
                                admin: User = Depends(admin_only)):
    """Перерахунок погодинних агрегатів (після зміни напруги, нічного графіка чи відновлення копії)."""
    if data.date_from >= data.date_to or data.date_to - data.date_from > MAX_RECOMPUTE:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Період має бути додатним і не довшим за 31 добу")
    done = recompute_period(db, data.date_from, data.date_to, data.luminaire_id)
    audit(db, admin.id, "ENERGY_RECOMPUTED", "system", None,
          {"from": data.date_from.isoformat(), "to": data.date_to.isoformat(), "luminaires": done})
    db.commit()
    return {"luminaires": done}


@router.post("/telemetry/cleanup")
def cleanup(data: CleanupIn, db: Session = Depends(get_db), admin: User = Depends(admin_only)):
    deleted = cleanup_telemetry(db, data.older_than_days)
    audit(db, admin.id, "TELEMETRY_CLEANUP", "telemetry", None,
          {"older_than_days": data.older_than_days, "deleted": deleted})
    db.commit()
    return {"deleted": deleted}
