"""Тести аналітики LF-6: інтегрування енергії, базова лінія, агрегати, огляд, план/факт."""
from datetime import datetime, time, timedelta, timezone

import pytest
from sqlalchemy import select

from app.analytics import Sample, in_window, interval_metrics
from app.db import SessionLocal
from app.models import AppSetting, EnergyHourly, ManualOverride
from tests.conftest import point

T0 = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)


def s(seconds, current=300, brightness=50, motion=False):
    return Sample(T0 + timedelta(seconds=seconds), current, brightness, motion)


# математика
def test_trapezoid_energy():
    m = interval_metrics(s(0, 200), s(60, 400), voltage=12, baseline_ma=500, gap_seconds=300)
    assert m["energy"] == pytest.approx(12 * 0.3 * 60 / 3600)  # середній струм 300 мА
    assert m["baseline"] == pytest.approx(12 * 0.5 * 60 / 3600)
    assert m["covered"] == 60 and m["on"] == 60 and m["bright"] == 50 * 60


def test_gap_is_not_integrated():
    assert interval_metrics(s(0), s(301), 12, 500, 300) is None


def test_lamp_off_has_no_on_time():
    assert interval_metrics(s(0, 0, 0), s(60, 0, 0), 12, 500, 300)["on"] == 0


def test_motion_rising_edge_counted_once():
    assert interval_metrics(s(0), s(30, motion=True), 12, 0, 300)["motion"] == 1
    assert interval_metrics(s(0, motion=True), s(30, motion=True), 12, 0, 300)["motion"] == 0


def test_night_window_across_midnight():
    night = (time(18), time(7))
    assert in_window(time(23), *night) and in_window(time(3), *night)
    assert not in_window(time(12), *night)
    assert in_window(time(12), time(0), time(0))  # 00:00–00:00 = цілодобово


# агрегати та звіти
@pytest.fixture
def all_night():
    """Базова лінія діє цілодобово, щоб результат не залежав від часу запуску тестів."""
    with SessionLocal() as db:
        db.add_all([AppSetting(key="baseline_night_start", value="00:00"),
                    AppSetting(key="baseline_night_end", value="00:00")])
        db.commit()


def send(client, world, items):
    return client.post("/device/telemetry", json={"items": items}, headers=world["device"]).json()


def series(minutes, step_s=30, **kw):
    """Рівномірний ряд вимірювань за останні `minutes` хвилин."""
    n = minutes * 60 // step_s
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return [{**point(0, **kw), "recorded_at": (now - timedelta(seconds=(n - i) * step_s)).isoformat()}
            for i in range(n + 1)]


def test_telemetry_builds_hourly_aggregates(client, world, all_night):
    send(client, world, series(10))  # 21 точка, 600 с
    with SessionLocal() as db:
        rows = db.scalars(select(EnergyHourly)).all()
    assert sum(r.covered_seconds for r in rows) == pytest.approx(600)
    assert sum(r.energy_wh for r in rows) == pytest.approx(12 * 0.15 * 600 / 3600, rel=1e-4)


def test_luminaire_stats_and_savings(client, world, all_night):
    send(client, world, series(10))
    stats = client.get(f"/analytics/luminaires/{world['lum']['id']}/stats",
                       headers=world["admin"]).json()
    assert stats["energy_wh"] == pytest.approx(0.3, abs=1e-3)  # 12 В · 0,15 А · 1/6 год
    assert stats["savings_pct"] == 70.0  # 150 мА замість 500 мА
    assert stats["avg_brightness_pct"] == 30.0
    assert stats["avg_power_w"] == pytest.approx(1.8, abs=1e-3)


def test_resending_is_idempotent(client, world, all_night):
    items = series(10)
    send(client, world, items)
    send(client, world, items)
    send(client, world, items[5:12])  # частина повторно
    stats = client.get(f"/analytics/luminaires/{world['lum']['id']}/stats",
                       headers=world["admin"]).json()
    assert stats["covered_hours"] == pytest.approx(600 / 3600, abs=1e-3)


def test_late_batch_fills_older_hour(client, world, all_night):
    old = [{**p, "recorded_at": (datetime.fromisoformat(p["recorded_at"]) - timedelta(hours=3)).isoformat()}
           for p in series(10)]
    send(client, world, series(10))
    send(client, world, old)  # черга після розриву зв'язку
    stats = client.get(f"/analytics/luminaires/{world['lum']['id']}/stats",
                       headers=world["admin"]).json()
    assert stats["covered_hours"] == pytest.approx(1200 / 3600, abs=1e-3)


def test_group_stats_and_profile_comparison(client, world, all_night):
    send(client, world, series(10))
    group = client.get(f"/analytics/groups/{world['group']['id']}/stats", headers=world["admin"]).json()
    assert len(group["luminaires"]) == 1 and group["energy_wh"] == pytest.approx(0.3, abs=1e-3)
    profiles = client.get(f"/analytics/groups/{world['group']['id']}/profiles",
                          headers=world["admin"]).json()
    assert [p["name"] for p in profiles] == ["Нічний"]
    assert profiles[0]["savings_pct"] == 70.0


def test_override_intervals_excluded_from_comparison(client, world, all_night):
    override_id = client.post("/overrides", headers=world["admin"], json={
        "luminaire_id": world["lum"]["id"], "target_brightness_pct": 80,
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}).json()["id"]
    with SessionLocal() as db:  # перевизначення діяло весь ряд
        db.get(ManualOverride, override_id).created_at = datetime.now(timezone.utc) - timedelta(hours=1)
        db.commit()
    send(client, world, series(5, brightness=80, current=390))
    profiles = client.get(f"/analytics/groups/{world['group']['id']}/profiles",
                          headers=world["admin"]).json()
    assert profiles == []


def test_period_validation(client, world):
    url = f"/analytics/luminaires/{world['lum']['id']}/stats"
    now = datetime.now(timezone.utc)
    bad = client.get(url, headers=world["admin"],
                     params={"date_from": now.isoformat(), "date_to": (now - timedelta(hours=1)).isoformat()})
    too_long = client.get(url, headers=world["admin"],
                          params={"date_from": (now - timedelta(days=40)).isoformat()})
    assert bad.status_code == 422 and too_long.status_code == 422


def test_technician_has_no_energy_reports(client, world, auth):
    url = f"/analytics/luminaires/{world['lum']['id']}/stats"
    assert client.get(url, headers=auth("technician")).status_code == 403


def test_review_list_ranks_problem_nodes(client, world):
    send(client, world, [point(m, brightness=0, current=0) for m in (3, 2, 1)])
    items = client.get("/analytics/review", headers=world["admin"]).json()
    assert len(items) == 1 and items[0]["serial_number"] == "T-0001"
    assert items[0]["score"] == 3 + 2  # стан deviation + 1 відхилення


def test_plan_fact_series(client, world):
    send(client, world, [point(3), point(2, brightness=0, current=0)])
    pts = client.get(f"/analytics/luminaires/{world['lum']['id']}/plan-fact",
                     headers=world["admin"]).json()
    assert [p["planned_pct"] for p in pts] == [30, 30]
    assert [p["matches"] for p in pts] == [True, False]
