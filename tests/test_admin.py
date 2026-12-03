"""Тести функцій адміністрування: налаштування, аудит, стан, резервні копії, обслуговування даних."""
import io
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.admin import SETTINGS_SPEC, validate_setting, SettingError
from app.db import SessionLocal
from app.logic import DEFAULT
from app.models import EnergyHourly, Telemetry
from tests.conftest import point


def test_settings_spec_covers_all_defaults():
    assert set(SETTINGS_SPEC) == set(DEFAULT)


@pytest.mark.parametrize("key, value", [
    ("deviation_window", 1), ("deviation_window", 2.5), ("supply_voltage_v", 48),
    ("baseline_night_start", "25:00"), ("command_timeout_seconds", "60"), ("override_max_hours", True),
])
def test_setting_validation(key, value):
    with pytest.raises(SettingError):
        validate_setting(key, value)


def test_settings_crud_and_effect(client, world):
    admin = world["admin"]
    listed = {s["key"]: s for s in client.get("/admin/settings", headers=admin).json()}
    assert listed["override_max_hours"]["value"] == 168 and listed["override_max_hours"]["is_default"]
    assert client.put("/admin/settings/override_max_hours", headers=admin,
                      json={"value": 500}).status_code == 422
    resp = client.put("/admin/settings/override_max_hours", headers=admin, json={"value": 2})
    assert resp.json()["value"] == 2 and not resp.json()["is_default"]
    too_long = client.post("/overrides", headers=admin, json={
        "luminaire_id": world["lum"]["id"], "target_brightness_pct": 50,
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()})
    assert too_long.status_code == 422  # нове обмеження діє одразу
    assert client.delete("/admin/settings/override_max_hours", headers=admin).json()["is_default"]
    assert client.put("/admin/settings/unknown", headers=admin, json={"value": 1}).status_code == 404


def test_admin_endpoints_require_admin(client, world, auth):
    for role in ("dispatcher", "technician"):
        assert client.get("/admin/settings", headers=auth(role)).status_code == 403
        assert client.get("/admin/backup", headers=auth(role)).status_code == 403


def test_audit_log_filters(client, world):
    admin = world["admin"]
    client.put("/admin/settings/deviation_window", headers=admin, json={"value": 5})
    items = client.get("/admin/audit", headers=admin, params={"action": "SETTING_UPDATED"}).json()
    assert len(items) == 1
    assert items[0]["details"] == {"old": 3, "new": 5} and items[0]["user_email"] == "admin@test.local"
    all_items = client.get("/admin/audit", headers=admin, params={"limit": 2}).json()
    assert len(all_items) == 2 and all_items[0]["id"] > all_items[1]["id"]


def test_system_status(client, world):
    status = client.get("/admin/system", headers=world["admin"]).json()
    assert status["tables"]["luminaires"] == 1 and status["tables"]["users"] == 1
    assert status["database"]["size_bytes"] > 0
    assert set(status["operations"]) == {"active_overrides", "pending_commands",
                                         "open_deviations", "offline_luminaires"}


def test_last_admin_is_protected(client, world):
    admin = world["admin"]
    me = client.get("/auth/me", headers=admin).json()
    assert client.patch(f"/users/{me['id']}", headers=admin, json={"is_active": False}).status_code == 409
    assert client.patch(f"/users/{me['id']}", headers=admin, json={"role": "dispatcher"}).status_code == 409


def test_admin_can_be_demoted_when_another_exists(client, world):
    admin = world["admin"]
    other = client.post("/users", headers=admin, json={
        "email": "second@test.local", "password": "pass1234", "full_name": "Другий", "role": "admin"}).json()
    resp = client.patch(f"/users/{other['id']}", headers=admin, json={"role": "dispatcher"})
    assert resp.status_code == 200 and resp.json()["role"] == "dispatcher"


def test_backup_and_restore_roundtrip(client, world):
    admin, dev = world["admin"], world["device"]
    client.post("/device/telemetry", headers=dev, json={"items": [point(m) for m in (5, 4, 3)]})
    backup = client.get("/admin/backup", headers=admin)
    assert backup.status_code == 200 and "attachment" in backup.headers["content-disposition"]
    data = backup.json()
    assert len(data["tables"]["telemetry"]) == 3

    client.delete(f"/luminaires/{world['lum']['id']}", headers=admin)  # зміна після копії
    files = {"file": ("b.json", io.BytesIO(json.dumps(data).encode()), "application/json")}
    assert client.post("/admin/restore", headers=admin, files=files).status_code == 422  # без confirm
    files = {"file": ("b.json", io.BytesIO(json.dumps(data).encode()), "application/json")}
    resp = client.post("/admin/restore", headers=admin, params={"confirm": True}, files=files)
    assert resp.status_code == 200 and resp.json()["restored"]["telemetry"] == 3
    lum = client.get(f"/luminaires/{world['lum']['id']}", headers=admin).json()
    assert lum["is_archived"] is False  # стан до архівації
    # лічильник BIGSERIAL продовжує нумерацію після відновлення
    client.post("/device/telemetry", headers=dev, json={"items": [point(1)]})
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Telemetry)) == 4


def test_restore_rejects_foreign_file(client, world):
    files = {"file": ("x.json", io.BytesIO(b'{"hello": 1}'), "application/json")}
    resp = client.post("/admin/restore", headers=world["admin"], params={"confirm": True}, files=files)
    assert resp.status_code == 422
    assert client.get("/luminaires", headers=world["admin"]).status_code == 200  # дані не зачеплено


def test_recompute_and_cleanup(client, world):
    admin = world["admin"]
    old = datetime.now(timezone.utc) - timedelta(days=100)
    items = [{**point(0), "recorded_at": (old + timedelta(seconds=30 * i)).isoformat()} for i in range(5)]
    client.post("/device/telemetry", headers=world["device"], json={"items": items})
    with SessionLocal() as db:
        db.query(EnergyHourly).delete()
        db.commit()
    resp = client.post("/admin/energy/recompute", headers=admin, json={
        "date_from": (old - timedelta(hours=1)).isoformat(), "date_to": (old + timedelta(days=1)).isoformat()})
    assert resp.json() == {"luminaires": 1}
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(EnergyHourly)) == 1
    assert client.post("/admin/telemetry/cleanup", headers=admin,
                       json={"older_than_days": 10}).status_code == 422  # менше 30 діб заборонено
    assert client.post("/admin/telemetry/cleanup", headers=admin,
                       json={"older_than_days": 90}).json() == {"deleted": 5}
    with SessionLocal() as db:  # агрегати для звітів лишаються
        assert db.scalar(select(func.count()).select_from(EnergyHourly)) == 1
