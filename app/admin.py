"""
Налаштування з перевіркою значень, стан системи, резервне копіювання та відновлення,
обслуговування даних телеметрії.
"""

import re
import uuid
from datetime import date, datetime, time, timedelta, timezone

from fastapi.encoders import jsonable_encoder
from sqlalchemy import Date, DateTime, Time, delete, func, inspect, select, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Session

from app.analytics import recompute_energy
from app.config import settings
from app.db import Base
from app.models import Command, Deviation, Luminaire, ManualOverride, Telemetry

BACKUP_FORMAT = "lumigrid-backup"
BACKUP_VERSION = 1
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# ключ
SETTINGS_SPEC = {
    "deviation_window": (int, 2, 20, "кількість послідовних розбіжних вимірювань для події відхилення"),
    "brightness_tolerance_pct": (int, 1, 50, "допуск яскравості, пункти відсотка"),
    "current_tolerance_ratio": (float, 0.01, 1.0, "допуск струму, частка від очікуваного"),
    "current_tolerance_floor_ma": (float, 0, 1000, "мінімальний допуск струму, мА"),
    "command_timeout_seconds": (int, 10, 3600, "час очікування підтвердження команди, с"),
    "offline_after_seconds": (int, 30, 86400, "час без зв'язку до стану offline, с"),
    "supply_voltage_v": (float, 1, 24, "напруга живлення світильника, В (LIM-1: до 24 В)"),
    "telemetry_gap_seconds": (int, 30, 3600, "найбільший проміжок між вимірюваннями для інтегрування, с"),
    "baseline_night_start": (str, None, None, "початок фіксованого нічного графіка, ГГ:ХХ (BO-2)"),
    "baseline_night_end": (str, None, None, "кінець фіксованого нічного графіка, ГГ:ХХ (BO-2)"),
    "override_max_hours": (int, 1, 168, "найбільший строк ручного перевизначення, год (LF-4)"),
}


class SettingError(ValueError):
    pass


def validate_setting(key: str, value):
    if key not in SETTINGS_SPEC:
        raise SettingError("Невідомий параметр")
    kind, low, high, _ = SETTINGS_SPEC[key]
    if kind is str:
        if not isinstance(value, str) or not HHMM.match(value):
            raise SettingError("Очікується час у форматі ГГ:ХХ")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SettingError("Очікується число")
    if kind is int and value != int(value):
        raise SettingError("Очікується ціле число")
    value = kind(value)
    if not low <= value <= high:
        raise SettingError(f"Допустимий діапазон: {low}–{high}")
    return value


# стан системи
def table_counts(db: Session) -> dict[str, int]:
    return {t.name: db.scalar(select(func.count()).select_from(t)) for t in Base.metadata.sorted_tables}


def alembic_revision(db: Session) -> str | None:
    if not inspect(db.get_bind()).has_table("alembic_version"):
        return None
    return db.scalar(text("SELECT version_num FROM alembic_version"))


def system_status(db: Session, worker_state: dict, version: str) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "version": version,
        "server_time": now,
        "timezone": settings.timezone,
        "llm_provider": settings.llm_provider,
        "database": {"size_bytes": db.scalar(text("SELECT pg_database_size(current_database())")),
                     "revision": alembic_revision(db)},
        "worker": dict(worker_state),
        "operations": {
            "active_overrides": db.scalar(select(func.count()).select_from(ManualOverride)
                                          .where(ManualOverride.status == "active")),
            "pending_commands": db.scalar(select(func.count()).select_from(Command)
                                          .where(Command.status.in_(("pending", "sent")))),
            "open_deviations": db.scalar(select(func.count()).select_from(Deviation)
                                         .where(Deviation.status.in_(("open", "in_inspection")))),
            "offline_luminaires": db.scalar(select(func.count()).select_from(Luminaire).where(
                Luminaire.status == "offline", Luminaire.is_archived.is_(False))),
        },
        "tables": table_counts(db),
    }


# резервне копіювання
def make_backup(db: Session, include_telemetry: bool = True) -> dict:
    tables = {}
    for table in Base.metadata.sorted_tables:
        if table.name in ("telemetry", "energy_hourly") and not include_telemetry:
            continue
        rows = db.execute(select(table).order_by(*table.primary_key.columns)).mappings().all()
        tables[table.name] = jsonable_encoder([dict(r) for r in rows])
    return {"format": BACKUP_FORMAT, "version": BACKUP_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "revision": alembic_revision(db), "tables": tables}


def _converter(column):
    if isinstance(column.type, UUID):
        return uuid.UUID
    if isinstance(column.type, DateTime):
        return datetime.fromisoformat
    if isinstance(column.type, Date):
        return date.fromisoformat
    if isinstance(column.type, Time):
        return time.fromisoformat
    return None


def _decode_row(table, row: dict) -> dict:
    result = {}
    for column in table.columns:
        if column.name not in row:
            continue
        value, conv = row[column.name], _converter(column)
        result[column.name] = conv(value) if (conv and value is not None) else value
    return result


def restore_backup(db: Session, data: dict) -> dict[str, int]:
    """Відновлення з копії в одній транзакції: або все, або нічого.

    Зовнішні ключі з use_alter (цикл профілі – групи – чернетки) спочатку записуються як NULL,
    а після вставлення всіх таблиць оновлюються.
    """
    if data.get("format") != BACKUP_FORMAT or data.get("version") != BACKUP_VERSION:
        raise ValueError("Файл не є резервною копією LumiGrid")
    current = alembic_revision(db)
    if data.get("revision") and current and data["revision"] != current:
        raise ValueError(f"Копія створена для схеми {data['revision']}, поточна схема {current}")
    tables = data.get("tables")
    if not isinstance(tables, dict):
        raise ValueError("У копії немає таблиць")

    names = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    db.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    deferred, counts = [], {}
    for table in Base.metadata.sorted_tables:
        late = [fk.parent.name for fk in table.foreign_keys if fk.use_alter]
        rows = [_decode_row(table, r) for r in tables.get(table.name, [])]
        for row in rows:
            postponed = {c: row.pop(c) for c in late if row.get(c) is not None}
            for c in late:
                row.setdefault(c, None)
            if postponed:
                deferred.append((table, row, postponed))
        if rows:
            db.execute(table.insert(), rows)
        counts[table.name] = len(rows)
    for table, row, values in deferred:
        pk = list(table.primary_key.columns)[0]
        db.execute(table.update().where(pk == row[pk.name]).values(**values))
    for table in Base.metadata.sorted_tables:  # лічильники BIGSERIAL після вставлення
        pk = list(table.primary_key.columns)[0]
        if pk.autoincrement is True:
            db.execute(text(
                f"SELECT setval(pg_get_serial_sequence('{table.name}', '{pk.name}'), "
                f"COALESCE(MAX({pk.name}), 1), MAX({pk.name}) IS NOT NULL) FROM {table.name}"))
    return counts


# обслуговування даних
def recompute_period(db: Session, start: datetime, end: datetime, luminaire_id=None) -> int:
    query = select(Luminaire)
    if luminaire_id:
        query = query.where(Luminaire.id == luminaire_id)
    done = 0
    for lum in db.scalars(query):
        first = db.scalar(select(func.min(Telemetry.recorded_at)).where(
            Telemetry.luminaire_id == lum.id, Telemetry.recorded_at >= start, Telemetry.recorded_at < end))
        if first is None:
            continue
        recompute_energy(db, lum, first, end - timedelta(microseconds=1))
        done += 1
    return done


def cleanup_telemetry(db: Session, older_than_days: int) -> int:
    limit = datetime.now(timezone.utc) - timedelta(days=older_than_days)
    result = db.execute(delete(Telemetry).where(Telemetry.recorded_at < limit))
    return result.rowcount
