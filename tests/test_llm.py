"""Тести LF-7: контекст, провайдери, детермінований валідатор, підтвердження диспетчером (LIM-3)."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app import llm
from app.db import SessionLocal
from app.models import AppSetting, AuditLog, Deviation, LuminaireGroup, ScheduleRule
from tests.conftest import point


@pytest.fixture
def all_night():
    with SessionLocal() as db:
        db.add_all([AppSetting(key="baseline_night_start", value="00:00"),
                    AppSetting(key="baseline_night_end", value="00:00")])
        db.commit()


def full_brightness(minutes=10, step=30):
    """Світильник горить на 100 % – економії немає, тож локальний режим пропонує чернетку."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    n = minutes * 60 // step
    return [{**point(0, brightness=100, current=500, motion=True),
             "recorded_at": (now - timedelta(seconds=(n - i) * step)).isoformat()} for i in range(n + 1)]


def make_draft(client, world, **kw):
    return client.post("/llm/drafts", headers=world["admin"], json={"group_id": world["group"]["id"], **kw})


def use_response(monkeypatch, raw):
    class Fixed:
        name = "fixed"
        def generate(self, context):
            return raw
    monkeypatch.setattr("app.routers.llm.get_provider", lambda: Fixed())


PROFILE = {"name": "Чернетка", "base_brightness_pct": 20, "motion_brightness_pct": 80,
           "min_lux_threshold": 25, "reason": "тест"}


# ---------- локальний режим ----------
def test_local_draft_proposes_economy_profile(client, world, all_night):
    client.post("/device/telemetry", headers=world["device"], json={"items": full_brightness()})
    resp = make_draft(client, world)
    assert resp.status_code == 201
    draft = resp.json()
    assert draft["validation_status"] == "valid" and draft["status"] == "draft"
    assert "Тестова група" in draft["summary"]
    profile = draft["proposed_profile"]
    assert profile["base_brightness_pct"] == 20                    # 30 − 10
    assert profile["expected_base_current_ma"] == 100              # розраховано сервером: 150 + 5·(20−30)


def test_no_profile_when_savings_are_fine(client, world, all_night):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    items = [{**point(0), "recorded_at": (now - timedelta(seconds=(20 - i) * 30)).isoformat()} for i in range(21)]
    client.post("/device/telemetry", headers=world["device"], json={"items": items})
    draft = make_draft(client, world).json()
    assert draft["proposed_profile"] is None and draft["validation_status"] == "valid"


def test_context_has_no_personal_data(client, world):
    with SessionLocal() as db:
        group = db.get(LuminaireGroup, world["group"]["id"])
        now = datetime.now(timezone.utc)
        text = str(llm.build_context(db, group, now - timedelta(hours=24), now))
    assert "@" not in text and "password" not in text              # LIM-2


def test_deviations_are_linked_to_draft(client, world):
    client.post("/device/telemetry", headers=world["device"],
                json={"items": [point(m, brightness=0, current=0) for m in (3, 2, 1)]})
    draft = make_draft(client, world).json()
    assert "нижча за план" in draft["summary"]
    with SessionLocal() as db:
        assert str(db.scalars(select(Deviation)).one().llm_draft_id) == draft["id"]


# ---------- валідатор ----------
@pytest.mark.parametrize("profile, message", [
    ({**PROFILE, "motion_brightness_pct": 10}, "менша за базову"),
    ({**PROFILE, "base_brightness_pct": 120, "motion_brightness_pct": 130}, "0–100"),
    ({**PROFILE, "active_from": "22:00"}, "обидві межі"),
    ({**PROFILE, "active_from": "22:00", "active_to": "22:00"}, "збігаються"),
    ({**PROFILE, "min_lux_threshold": -1}, "від'ємне"),
])
def test_validator_rejects_bad_profiles(client, world, monkeypatch, profile, message):
    use_response(monkeypatch, {"summary": "s", "profile": profile})
    draft = make_draft(client, world).json()
    assert draft["validation_status"] == "invalid"
    assert any(message in e for e in draft["validation_errors"]["errors"])


def test_validator_checks_group_current_limit(client, world, monkeypatch):
    client.put(f"/groups/{world['group']['id']}", headers=world["admin"], json={
        "name": "Тестова група", "default_profile_id": world["profile"]["id"], "max_current_ma": 300})
    use_response(monkeypatch, {"summary": "s", "profile": {**PROFILE, "motion_brightness_pct": 100}})
    draft = make_draft(client, world).json()
    assert any("перевищує ліміт" in e for e in draft["validation_errors"]["errors"])


def test_schema_violation_is_invalid(client, world, monkeypatch):
    use_response(monkeypatch, {"profile": PROFILE})                # немає summary
    draft = make_draft(client, world).json()
    assert draft["validation_status"] == "invalid" and draft["summary"] is None


# ---------- підтвердження ----------
def test_group_action_requires_confirmation(client, world, monkeypatch):
    use_response(monkeypatch, {"summary": "s", "profile": PROFILE})
    draft_id = make_draft(client, world).json()["id"]
    url = f"/llm/drafts/{draft_id}/approve"
    assert client.post(url, headers=world["admin"], json={"apply_to_group": True}).status_code == 422
    resp = client.post(url, headers=world["admin"], json={"apply_to_group": True, "confirm_group": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body["draft"]["status"] == "approved" and body["profile"]["name"] == "Чернетка"
    group = client.get(f"/groups/{world['group']['id']}", headers=world["admin"]).json()
    assert group["default_profile_id"] == body["profile"]["id"]
    assert client.post(url, headers=world["admin"], json={}).status_code == 409   # уже розглянуто


def test_approve_profile_only_does_not_touch_group(client, world, monkeypatch):
    use_response(monkeypatch, {"summary": "s", "profile": PROFILE})
    draft_id = make_draft(client, world).json()["id"]
    client.post(f"/llm/drafts/{draft_id}/approve", headers=world["admin"], json={})
    group = client.get(f"/groups/{world['group']['id']}", headers=world["admin"]).json()
    assert group["default_profile_id"] == world["profile"]["id"]


def test_interval_draft_creates_weekly_rules(client, world, monkeypatch):
    use_response(monkeypatch, {"summary": "s",
                               "profile": {**PROFILE, "active_from": "23:00", "active_to": "05:00"}})
    draft_id = make_draft(client, world).json()["id"]
    client.post(f"/llm/drafts/{draft_id}/approve", headers=world["admin"],
                json={"apply_to_group": True, "confirm_group": True})
    with SessionLocal() as db:
        assert len(db.scalars(select(ScheduleRule)).all()) == 7


def test_invalid_draft_cannot_be_approved(client, world, monkeypatch):
    use_response(monkeypatch, {"summary": "s", "profile": {**PROFILE, "motion_brightness_pct": 10}})
    draft_id = make_draft(client, world).json()["id"]
    assert client.post(f"/llm/drafts/{draft_id}/approve", headers=world["admin"], json={}).status_code == 409


def test_reject_and_roles(client, world, auth, monkeypatch):
    use_response(monkeypatch, {"summary": "s", "profile": PROFILE})
    draft_id = make_draft(client, world).json()["id"]
    assert client.post(f"/llm/drafts/{draft_id}/reject", headers=world["admin"]).json()["status"] == "rejected"
    assert client.get("/llm/drafts", headers=auth("technician")).status_code == 403


# ---------- збої та зовнішній API ----------
def test_provider_failure_returns_502_and_is_audited(client, world, monkeypatch):
    class Broken:
        name = "broken"
        def generate(self, context):
            raise llm.LlmError("LLM API недоступний")
    monkeypatch.setattr("app.routers.llm.get_provider", lambda: Broken())
    assert make_draft(client, world).status_code == 502
    with SessionLocal() as db:
        assert db.scalars(select(AuditLog.action).order_by(AuditLog.id.desc())).first() == "LLM_FAILED"


def test_parse_json_from_fenced_answer():
    assert llm.parse_json('Ось:\n```json\n{"summary": "ok", "profile": null}\n```') == \
        {"summary": "ok", "profile": None}
    with pytest.raises(llm.LlmError):
        llm.parse_json("без JSON")


def test_gemini_provider_request(monkeypatch):
    captured = {}

    def fake_post(url, json, headers, timeout):
        captured.update(url=url, body=json, headers=headers)
        answer = {"candidates": [{"content": {"parts": [{"text": '{"summary": "ok"}'}]}}]}
        return httpx.Response(200, json=answer, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", fake_post)
    result = llm.GeminiProvider("key", "gemini-test", 10).generate({"group": {}})
    assert result == {"summary": "ok"}
    assert captured["url"].endswith("/models/gemini-test:generateContent")
    assert captured["headers"]["x-goog-api-key"] == "key"
    assert captured["body"]["generationConfig"]["responseMimeType"] == "application/json"


def test_gemini_provider_errors(monkeypatch):
    with pytest.raises(llm.LlmError):
        llm.GeminiProvider("", "m", 10).generate({})          # немає ключа
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(
        429, json={}, request=httpx.Request("POST", "https://x")))
    with pytest.raises(llm.LlmError):
        llm.GeminiProvider("key", "m", 10).generate({})       # вичерпано ліміт безкоштовного рівня
