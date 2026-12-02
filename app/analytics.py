from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.logic import (
    TZ, expected_current, get_setting, pick_rule, planned_brightness,
)
from app.models import (
    BrightnessProfile, Deviation, EnergyHourly, FailureLog, Luminaire, LuminaireGroup,
    ManualOverride, ScheduleRule, Telemetry,
)

HOUR = timedelta(hours=1)


def hour_floor(t: datetime) -> datetime:
    return t.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def parse_hhmm(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def in_window(t: time, start: time, end: time) -> bool:
    """Чи потрапляє час у вікно; вікно може переходити через північ (start >= end)."""
    if start < end:
        return start <= t < end
    return t >= start or t < end


# математика інтервалу
@dataclass
class Sample:
    t: datetime
    current_ma: float
    brightness: int
    motion: bool


def interval_metrics(a: Sample, b: Sample, voltage: float, baseline_ma: float,
                     gap_seconds: float) -> dict | None:
    """Метрики інтервалу між двома послідовними вимірюваннями.

    Енергія – метод трапецій: E = U · (I1 + I2) / 2 · Δt.
    Інтервал довший за gap_seconds вважається розривом зв'язку й не враховується.
    """
    dt = (b.t - a.t).total_seconds()
    if dt <= 0 or dt > gap_seconds:
        return None
    return {
        "covered": dt,
        "on": dt if a.brightness > 0 else 0.0,
        "bright": a.brightness * dt,
        "energy": voltage * (a.current_ma + b.current_ma) / 2 / 1000 * dt / 3600,
        "baseline": voltage * baseline_ma / 1000 * dt / 3600,
        "motion": 1 if (b.motion and not a.motion) else 0,
    }


# план вузла на проміжок
class PlanContext:
    """Розклад, профілі та перевизначення вузла, завантажені один раз для серії вимірювань."""

    def __init__(self, db: Session, lum: Luminaire, start: datetime, end: datetime):
        self.group = db.get(LuminaireGroup, lum.group_id)
        self.rules = db.scalars(select(ScheduleRule).where(ScheduleRule.group_id == self.group.id)).all()
        ids = {r.profile_id for r in self.rules}
        if self.group.default_profile_id:
            ids.add(self.group.default_profile_id)
        self.profiles = {p.id: p for p in db.scalars(
            select(BrightnessProfile).where(BrightnessProfile.id.in_(ids)))} if ids else {}
        # скасовані перевизначення не мають часу скасування, тому в історії не враховуються
        self.overrides = db.scalars(select(ManualOverride).where(
            ManualOverride.status.in_(("active", "expired")),
            (ManualOverride.luminaire_id == lum.id) | (ManualOverride.group_id == lum.group_id),
            ManualOverride.created_at < end, ManualOverride.expires_at > start)).all()

    def profile_at(self, at: datetime) -> BrightnessProfile | None:
        rule = pick_rule(self.rules, at)
        return self.profiles.get(rule.profile_id if rule else self.group.default_profile_id)

    def override_at(self, at: datetime) -> ManualOverride | None:
        hits = [o for o in self.overrides if o.created_at <= at < o.expires_at]
        return max(hits, key=lambda o: (o.luminaire_id is not None, o.created_at)) if hits else None


# погодинні агрегати
def recompute_energy(db: Session, lum: Luminaire, start: datetime, end: datetime) -> None:
    """Перераховує агрегати вузла для годин, яких стосуються вимірювання з [start, end].

    Інтервал між вимірюваннями належить годині свого початку, тому перераховується
    і попередня година: нове вимірювання може закрити інтервал, що почався в ній.
    """
    gap = float(get_setting(db, "telemetry_gap_seconds"))
    h0 = hour_floor(start - timedelta(seconds=gap))
    h1 = hour_floor(end) + HOUR
    rows = db.scalars(select(Telemetry).where(
        Telemetry.luminaire_id == lum.id, Telemetry.recorded_at >= h0,
        Telemetry.recorded_at < h1 + timedelta(seconds=gap)).order_by(Telemetry.recorded_at)).all()
    db.execute(delete(EnergyHourly).where(
        EnergyHourly.luminaire_id == lum.id, EnergyHourly.hour_start >= h0, EnergyHourly.hour_start < h1))

    voltage = float(get_setting(db, "supply_voltage_v"))
    night = (parse_hhmm(get_setting(db, "baseline_night_start")),
             parse_hhmm(get_setting(db, "baseline_night_end")))
    ctx = PlanContext(db, lum, h0, h1)
    acc: dict[tuple, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for a, b in zip(rows, rows[1:]):
        if a.recorded_at >= h1:
            break
        profile = ctx.profile_at(a.recorded_at)
        night_now = in_window(a.recorded_at.astimezone(TZ).time(), *night)
        baseline_ma = expected_current(profile, 100) if profile and night_now else 0.0
        m = interval_metrics(
            Sample(a.recorded_at, a.current_ma, a.actual_brightness_pct, a.motion_detected),
            Sample(b.recorded_at, b.current_ma, b.actual_brightness_pct, b.motion_detected),
            voltage, baseline_ma, gap)
        if m is None:
            continue
        key = (hour_floor(a.recorded_at), profile.id if profile else None,
               ctx.override_at(a.recorded_at) is not None)
        for name, value in m.items():
            acc[key][name] += value

    for (hour, profile_id, overridden), m in acc.items():
        db.add(EnergyHourly(
            luminaire_id=lum.id, hour_start=hour, profile_id=profile_id, overridden=overridden,
            covered_seconds=m["covered"], on_seconds=m["on"], brightness_seconds=m["bright"],
            energy_wh=m["energy"], baseline_wh=m["baseline"], motion_events=int(m["motion"])))


# звіти за період
SUMS = (
    func.coalesce(func.sum(EnergyHourly.covered_seconds), 0),
    func.coalesce(func.sum(EnergyHourly.on_seconds), 0),
    func.coalesce(func.sum(EnergyHourly.brightness_seconds), 0),
    func.coalesce(func.sum(EnergyHourly.energy_wh), 0),
    func.coalesce(func.sum(EnergyHourly.baseline_wh), 0),
    func.coalesce(func.sum(EnergyHourly.motion_events), 0),
)


def metrics(covered, on, bright, energy, baseline, motion) -> dict:
    """Показники з сум агрегатів; економія – відносно фіксованого нічного графіка."""
    hours = covered / 3600
    return {
        "covered_hours": round(hours, 3),
        "on_hours": round(on / 3600, 3),
        "energy_wh": round(energy, 3),
        "baseline_wh": round(baseline, 3),
        "savings_pct": round((1 - energy / baseline) * 100, 1) if baseline > 0 else None,
        "avg_power_w": round(energy / hours, 3) if hours > 0 else None,
        "avg_brightness_pct": round(bright / covered, 1) if covered > 0 else None,
        "motion_events": int(motion),
    }


def _period_filter(start: datetime, end: datetime):
    return (EnergyHourly.hour_start >= hour_floor(start), EnergyHourly.hour_start < end)


def luminaire_stats(db: Session, lum: Luminaire, start: datetime, end: datetime) -> dict:
    row = db.execute(select(*SUMS).where(
        EnergyHourly.luminaire_id == lum.id, *_period_filter(start, end))).one()
    result = metrics(*row)
    period_s = (end - start).total_seconds()
    result["uptime_pct"] = round(min(row[0] / period_s, 1) * 100, 1) if period_s > 0 else None
    result["deviations"] = db.scalar(select(func.count()).select_from(Deviation).where(
        Deviation.luminaire_id == lum.id, Deviation.detected_at >= start, Deviation.detected_at < end))
    result["failures"] = db.scalar(select(func.count()).select_from(FailureLog).where(
        FailureLog.luminaire_id == lum.id, FailureLog.created_at >= start, FailureLog.created_at < end))
    return {"luminaire_id": lum.id, "serial_number": lum.serial_number, **result}


def group_stats(db: Session, group: LuminaireGroup, start: datetime, end: datetime) -> dict:
    lums = db.scalars(select(Luminaire).where(
        Luminaire.group_id == group.id, Luminaire.is_archived.is_(False))
                      .order_by(Luminaire.serial_number)).all()
    row = db.execute(select(*SUMS).join(Luminaire, Luminaire.id == EnergyHourly.luminaire_id).where(
        Luminaire.group_id == group.id, *_period_filter(start, end))).one()
    return {"group_id": group.id, "name": group.name, **metrics(*row),
            "luminaires": [luminaire_stats(db, lum, start, end) for lum in lums]}


def profile_comparison(db: Session, group: LuminaireGroup, start: datetime, end: datetime) -> list[dict]:
    """Порівняння профілів групи за середньою потужністю (інтервали перевизначень не враховуються)."""
    rows = db.execute(
        select(EnergyHourly.profile_id, BrightnessProfile.name, *SUMS)
        .join(Luminaire, Luminaire.id == EnergyHourly.luminaire_id)
        .join(BrightnessProfile, BrightnessProfile.id == EnergyHourly.profile_id)
        .where(Luminaire.group_id == group.id, EnergyHourly.overridden.is_(False),
               *_period_filter(start, end))
        .group_by(EnergyHourly.profile_id, BrightnessProfile.name)).all()
    items = [{"profile_id": r[0], "name": r[1], **metrics(*r[2:])} for r in rows]
    return sorted(items, key=lambda i: (i["avg_power_w"] is None, i["avg_power_w"] or 0))


# список вузлів для огляду
REVIEW_WEIGHTS = {"fault": 5, "offline": 4, "deviation": 3}


def review_list(db: Session, now: datetime) -> list[dict]:
    """Вузли, що потребують уваги, з поясненням причин; бал визначає порядок огляду."""
    since = now - timedelta(hours=24)
    open_devs = dict(db.execute(select(Deviation.luminaire_id, func.count()).where(
        Deviation.status.in_(("open", "in_inspection"))).group_by(Deviation.luminaire_id)).all())
    failures = dict(db.execute(select(FailureLog.luminaire_id, func.count()).where(
        FailureLog.created_at >= since).group_by(FailureLog.luminaire_id)).all())
    items = []
    for lum in db.scalars(select(Luminaire).where(Luminaire.is_archived.is_(False))):
        reasons, score = [], 0
        if lum.status in REVIEW_WEIGHTS:
            score += REVIEW_WEIGHTS[lum.status]
            reasons.append(f"стан «{lum.status}»")
        if open_devs.get(lum.id):
            score += 2 * open_devs[lum.id]
            reasons.append(f"відкритих відхилень: {open_devs[lum.id]}")
        if failures.get(lum.id):
            score += failures[lum.id]
            reasons.append(f"відмов команд за 24 год: {failures[lum.id]}")
        if score:
            items.append({"luminaire_id": lum.id, "serial_number": lum.serial_number,
                          "pole_label": lum.pole_label, "status": lum.status,
                          "last_seen_at": lum.last_seen_at, "score": score, "reasons": reasons})
    return sorted(items, key=lambda i: -i["score"])


# ряд план/факт
def plan_fact(db: Session, lum: Luminaire, start: datetime, end: datetime, limit: int) -> list[dict]:
    rows = db.scalars(select(Telemetry).where(
        Telemetry.luminaire_id == lum.id, Telemetry.recorded_at >= start, Telemetry.recorded_at < end)
                      .order_by(Telemetry.recorded_at.desc()).limit(limit)).all()[::-1]
    ctx = PlanContext(db, lum, start, end)
    tol_pct = get_setting(db, "brightness_tolerance_pct")
    tol_ratio = get_setting(db, "current_tolerance_ratio")
    tol_floor = get_setting(db, "current_tolerance_floor_ma")
    points = []
    for r in rows:
        profile = ctx.profile_at(r.recorded_at)
        if profile is None:
            points.append({"recorded_at": r.recorded_at, "planned_pct": None,
                           "actual_pct": r.actual_brightness_pct, "expected_current_ma": None,
                           "current_ma": r.current_ma, "matches": None})
            continue
        override = ctx.override_at(r.recorded_at)
        planned = planned_brightness(profile, override.target_brightness_pct if override else None,
                                     r.motion_detected, r.illuminance_lux)
        exp_ma = expected_current(profile, r.actual_brightness_pct)
        matches = (abs(r.actual_brightness_pct - planned) <= tol_pct
                   and abs(r.current_ma - exp_ma) <= max(tol_floor, tol_ratio * exp_ma))
        points.append({"recorded_at": r.recorded_at, "planned_pct": planned,
                       "actual_pct": r.actual_brightness_pct, "expected_current_ma": round(exp_ma, 1),
                       "current_ma": r.current_ma, "matches": matches})
    return points
