"""Підсумки відхилень і чернетки профілів за допомогою LLM (V&S: LF-7, LIM-3, DE-1, BO-1).

Порядок роботи:
1. build_context – структурований контекст групи за період (журнал відхилень, відмови,
   агрегати енергоспоживання); персональні дані до контексту не потрапляють (LIM-2).
2. Провайдер повертає JSON; його форму перевіряє схема DraftProposal.
3. validate_proposal – детермінований валідатор допустимих рівнів, ліміту струму
   та часових інтервалів. Струм для чернетки рахує сервер за лінійною моделлю, а не LLM.
4. Чернетка застосовується лише після підтвердження диспетчером (LIM-3).
"""
import json
import re
from datetime import datetime, time, timedelta

import httpx
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.analytics import group_stats, profile_comparison
from app.config import settings
from app.logic import expected_current
from app.models import BrightnessProfile, Deviation, FailureLog, Luminaire, LuminaireGroup

MAX_DEVIATIONS_IN_CONTEXT = 20
SAVINGS_TARGET_PCT = 10


class LlmError(Exception):
    """збій зовнішнього АПІ"""

# схема відповіді
class ProposedProfile(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    base_brightness_pct: int
    motion_brightness_pct: int
    min_lux_threshold: float
    active_from: time | None = None  # необов'язковий інтервал дії чернетки
    active_to: time | None = None
    reason: str | None = Field(default=None, max_length=1000)


class DraftProposal(BaseModel):
    summary: str = Field(min_length=1, max_length=3000)
    profile: ProposedProfile | None = None


# context
def build_context(db: Session, group: LuminaireGroup, start: datetime, end: datetime) -> dict:
    lum_ids = select(Luminaire.id).where(Luminaire.group_id == group.id)
    deviations = db.scalars(select(Deviation).where(
        Deviation.luminaire_id.in_(lum_ids), Deviation.detected_at >= start, Deviation.detected_at < end)
                            .order_by(Deviation.detected_at.desc()).limit(MAX_DEVIATIONS_IN_CONTEXT)).all()
    serials = dict(db.execute(select(Luminaire.id, Luminaire.serial_number)
                              .where(Luminaire.group_id == group.id)).all())
    failures = dict(db.execute(select(FailureLog.reason_code, func.count()).where(
        FailureLog.luminaire_id.in_(lum_ids), FailureLog.created_at >= start, FailureLog.created_at < end)
                               .group_by(FailureLog.reason_code)).all())
    stats = group_stats(db, group, start, end)
    profile = db.get(BrightnessProfile, group.default_profile_id) if group.default_profile_id else None

    return {
        "group": {"id": str(group.id), "name": group.name, "max_current_ma": group.max_current_ma},
        "period": {"from": start.isoformat(), "to": end.isoformat()},
        "current_profile": None if profile is None else {
            "name": profile.name, "base_brightness_pct": profile.base_brightness_pct,
            "motion_brightness_pct": profile.motion_brightness_pct,
            "min_lux_threshold": profile.min_lux_threshold},
        "energy": {k: stats[k] for k in ("energy_wh", "baseline_wh", "savings_pct", "on_hours",
                                         "avg_brightness_pct", "motion_events")},
        "profiles": [{"name": p["name"], "avg_power_w": p["avg_power_w"], "savings_pct": p["savings_pct"]}
                     for p in profile_comparison(db, group, start, end)],
        "deviations": [{"id": str(d.id), "luminaire": serials.get(d.luminaire_id), "status": d.status,
                        "detected_at": d.detected_at.isoformat(),
                        "expected_brightness_pct": d.expected_brightness_pct,
                        "actual_brightness_pct": d.actual_brightness_pct,
                        "expected_current_ma": d.expected_current_ma,
                        "measured_current_ma": d.measured_current_ma} for d in deviations],
        "failures": failures,
    }

#providers
SYSTEM_PROMPT = (
    "Ти – асистент диспетчера вуличного освітлення. Проаналізуй контекст групи світильників "
    "і відповідай ЛИШЕ одним JSON-об'єктом без пояснень поза ним: "
    '{"summary": "короткий підсумок відхилень і енергоспоживання українською", '
    '"profile": {"name": "...", "base_brightness_pct": 0-100, "motion_brightness_pct": 0-100, '
    '"min_lux_threshold": число, "active_from": "HH:MM" або null, "active_to": "HH:MM" або null, '
    '"reason": "обґрунтування"} або null, якщо змінювати профіль не потрібно}. '
    "Яскравість при русі не менша за базову. Ти не керуєш світильниками: чернетку перевіряють "
    "правила, а застосовує лише диспетчер."
)

class LocalProvider:
    """Детермінований режим без зовнішнього запиту: для тестів, демонстрації та роботи без ключа."""
    name = "local-rules"

    def generate(self, context: dict) -> dict:
        energy, devs = context["energy"], context["deviations"]
        lines = [f"Група «{context['group']['name']}»: відхилень за період – {len(devs)}"]
        failures = context["failures"]
        if failures:
            lines.append("відмови команд: " + ", ".join(f"{k} – {v}" for k, v in sorted(failures.items())))
        if energy["savings_pct"] is not None:
            lines.append(f"спожито {energy['energy_wh']:.1f} Вт·год, економія відносно нічного графіка "
                         f"{energy['savings_pct']:.1f} %")
        lows = [d for d in devs if d["actual_brightness_pct"] < d["expected_brightness_pct"]]
        if lows:
            lines.append(f"у {len(lows)} випадках фактична яскравість нижча за план – можлива несправність "
                         "драйвера або світильника, рекомендовано огляд")
        summary = "; ".join(lines) + "."

        profile, current = None, context["current_profile"]
        savings = energy["savings_pct"]
        if current and savings is not None and savings < SAVINGS_TARGET_PCT and current["base_brightness_pct"] > 10:
            base = max(10, current["base_brightness_pct"] - 10)
            profile = {
                "name": f"{current['name']} – економний",
                "base_brightness_pct": base,
                "motion_brightness_pct": max(base, current["motion_brightness_pct"]),
                "min_lux_threshold": max(current["min_lux_threshold"], 20),
                "active_from": None, "active_to": None,
                "reason": f"економія {savings:.1f} % нижча за ціль {SAVINGS_TARGET_PCT} % (BO-2): "
                          "зниження базового рівня на 10 пунктів за збереження рівня при русі",
            }
        return {"summary": summary, "profile": profile}

class GeminiProvider:
    """Один постачальник LLM API (LF-7): Google Gemini API, відповідь у JSON."""
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def __init__(self, api_key: str, model: str, timeout: int):
        self.api_key, self.name, self.timeout = api_key, model, timeout

    def generate(self, context: dict) -> dict:
        if not self.api_key:
            raise LlmError("Не задано LLM_API_KEY")
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": json.dumps(context, ensure_ascii=False)}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
        try:
            resp = httpx.post(self.URL.format(model=self.name), json=body,
                              headers={"x-goog-api-key": self.api_key}, timeout=self.timeout)
            resp.raise_for_status()
            parts = resp.json()["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts)
        except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
            raise LlmError(f"LLM API недоступний: {exc}") from exc
        return parse_json(text)


def parse_json(text: str) -> dict:
    """Виділяє JSON-об'єкт із відповіді (модель може обгорнути його в ```json ... ```)."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match is None:
        raise LlmError("Відповідь LLM не містить JSON")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise LlmError(f"Некоректний JSON у відповіді LLM: {exc}") from exc
    if not isinstance(data, dict):
        raise LlmError("Відповідь LLM має бути JSON-об'єктом")
    return data


def get_provider():
    if settings.llm_provider == "gemini":
        return GeminiProvider(settings.llm_api_key, settings.llm_model, settings.llm_timeout_seconds)
    return LocalProvider()

#детермінований валідатор
def validate_proposal(db: Session, group: LuminaireGroup, raw: dict) -> tuple[DraftProposal | None, dict | None, list[str]]:
    """Перевіряє відповідь LLM: схема JSON, допустимі рівні, ліміт струму, часові інтервали.

    Повертає (розібрана відповідь, профіль із розрахованими струмами, помилки).
    """
    try:
        proposal = DraftProposal.model_validate(raw)
    except ValidationError as exc:
        return None, None, [f"схема: {e['loc']}: {e['msg']}" for e in exc.errors()]
    p = proposal.profile
    if p is None:
        return proposal, None, []

    errors = []
    for field in ("base_brightness_pct", "motion_brightness_pct"):
        if not 0 <= getattr(p, field) <= 100:
            errors.append(f"{field}: допустимо 0–100 %")
    if p.motion_brightness_pct < p.base_brightness_pct:
        errors.append("яскравість при русі менша за базову")
    if p.min_lux_threshold < 0:
        errors.append("min_lux_threshold: від'ємне значення")
    if (p.active_from is None) != (p.active_to is None):
        errors.append("інтервал дії: потрібні обидві межі або жодної")
    elif p.active_from is not None and p.active_from == p.active_to:
        errors.append("інтервал дії: початок і кінець збігаються")

    reference = db.get(BrightnessProfile, group.default_profile_id) if group.default_profile_id else None
    if reference is None:
        errors.append("у групи немає профілю за замовчуванням для розрахунку струму")
        return proposal, None, errors
    base_ma = round(expected_current(reference, p.base_brightness_pct), 1)
    motion_ma = round(expected_current(reference, p.motion_brightness_pct), 1)
    if motion_ma > group.max_current_ma:
        errors.append(f"очікуваний струм {motion_ma:.0f} мА перевищує ліміт групи {group.max_current_ma:.0f} мА")

    profile = {**p.model_dump(mode="json"), "expected_base_current_ma": base_ma,
               "expected_motion_current_ma": motion_ma}
    return proposal, profile, errors


def unique_profile_name(db: Session, name: str) -> str:
    candidate, n = name, 2
    while db.scalar(select(BrightnessProfile.id).where(BrightnessProfile.name == candidate)):
        candidate, n = f"{name} ({n})", n + 1
    return candidate


def period_bounds(now: datetime, hours: int) -> tuple[datetime, datetime]:
    return now - timedelta(hours=hours), now
