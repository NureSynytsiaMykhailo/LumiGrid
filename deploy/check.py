import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")
ADMIN_PASSWORD = sys.argv[2] if len(sys.argv) > 2 else "admin123"
DISPATCHER_PASSWORD = sys.argv[3] if len(sys.argv) > 3 else "disp123"
failed = 0


def call(method, path, body=None, headers=None, form=False):
    headers, data = dict(headers or {}), None
    headers["User-Agent"] = "lumigrid-check"
    if body is not None:
        data = (urllib.parse.urlencode(body) if form else json.dumps(body)).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    request = urllib.request.Request(BASE + path, data, headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            return response.status, json.loads(response.read() or "null")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def check(title, ok, result=""):
    global failed
    failed += not ok
    print(f"[{'OK' if ok else 'ПОМИЛКА'}] {title}: {result}")


def login(email, password):
    code, body = call("POST", "/auth/login", {"username": email, "password": password}, form=True)
    if code != 200:
        sys.exit(f"Не вдалося увійти як {email}: {code}")
    return {"Authorization": f"Bearer {body['access_token']}"}


def create(path, body, headers):
    code, result = call("POST", path, body, headers)
    if code != 201:
        sys.exit(f"POST {path}: {code} {result}")
    return result


def main():
    tag, now = uuid.uuid4().hex[:6], datetime.now(timezone.utc)
    code, body = call("GET", "/health")
    check("Доступність сервера", code == 200, body)

    admin = login("admin@lumigrid.local", ADMIN_PASSWORD)
    disp = login("dispatcher@lumigrid.local", DISPATCHER_PASSWORD)
    code, _ = call("GET", "/admin/system", headers=disp)
    check("Розмежування ролей: диспетчер в /admin", code == 403, code)

    profile = create("/profiles", {
        "name": f"Перевірка {tag}", "base_brightness_pct": 30, "motion_brightness_pct": 80,
        "min_lux_threshold": 20, "expected_base_current_ma": 150, "expected_motion_current_ma": 400}, disp)
    group = create("/groups", {"name": f"Перевірка {tag}", "default_profile_id": profile["id"],
                               "max_current_ma": 400}, disp)
    lum = create("/luminaires", {"group_id": group["id"], "serial_number": f"CHECK-{tag}"}, disp)
    check("LF-3 Профіль, група, світильник", True, lum["serial_number"])

    node = {"X-Device-Serial": lum["serial_number"], "X-Device-Token": lum["device_token"]}
    code, config = call("GET", "/device/config", headers=node)
    check("LF-2 Конфігурація для вузла", code == 200, config["default_profile"]["name"])
    code, _ = call("GET", "/device/config", headers={**node, "X-Device-Token": "wrong"})
    check("LF-2 Невірний токен вузла", code == 401, code)

    items = [{"recorded_at": (now - timedelta(minutes=10 - i)).isoformat(), "illuminance_lux": 5,
              "motion_detected": False, "current_ma": 150 if i < 7 else 50, "actual_brightness_pct": 30}
             for i in range(10)]
    code, body = call("POST", "/device/telemetry", {"items": items}, node)
    check("LF-6 Приймання телеметрії", code == 200 and body["stored"] == 10, body)
    code, body = call("POST", "/device/telemetry", {"items": items}, node)
    check("LF-6 Повторний пакет не дублюється", code == 200 and body["stored"] == 0, body)
    _, rows = call("GET", "/deviations", headers=disp)
    found = [d for d in rows if d["luminaire_id"] == lum["id"]]
    check("LF-6 Виявлене відхилення", len(found) == 1,
          f"{found[0]['measured_current_ma']:.0f} мА замість {found[0]['expected_current_ma']:.0f}" if found else "-")
    code, stats = call("GET", f"/analytics/luminaires/{lum['id']}/stats", headers=disp)
    check("LF-6 Енергія за період", code == 200 and stats["energy_wh"] > 0, f"{stats['energy_wh']:.3f} Вт·год")

    code, draft = call("POST", "/llm/drafts", {"group_id": group["id"], "period_hours": 24}, disp)
    check("LF-7 Підсумок відхилень", code == 201, draft["summary"] if code == 201 else draft)

    def override(pct, seconds):
        until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        return call("POST", "/overrides", {"luminaire_id": lum["id"], "target_brightness_pct": pct,
                                           "expires_at": until.isoformat(), "reason": "перевірка"}, disp)

    code, _ = override(100, 600)
    check("LF-4 Перевищення ліміту струму групи", code == 422, code)

    def execute(pct, measured_ma, seconds):
        _, item = override(pct, seconds)
        _, commands = call("GET", "/device/commands", headers=node)
        command = next(c for c in commands if c["payload"].get("brightness_pct") == pct)
        _, answer = call("POST", f"/device/commands/{command['id']}/confirm",
                         {"result": "executed", "measured_current_ma": measured_ma}, node)
        return item, answer["status"], command["expected_current_ma"]

    _, state, expected = execute(70, 350, 600)
    check("LF-5 Команда зі струмом 350 мА", state == "executed", f"{state}, очікувано {expected:.0f} мА")
    item, state, expected = execute(60, 180, 8)
    check("LF-5 Команда зі струмом 180 мА", state == "rejected", f"{state}, очікувано {expected:.0f} мА")
    _, rows = call("GET", f"/failures?luminaire_id={lum['id']}", headers=disp)
    check("LF-5 Журнал відмов", [r["reason_code"] for r in rows] == ["CURRENT_MISMATCH"],
          rows[0]["details"] if rows else "-")
    status = "active"
    for _ in range(15):
        time.sleep(2)
        _, rows = call("GET", "/overrides", headers=disp)
        status = next(o["status"] for o in rows if o["id"] == item["id"])
        if status != "active":
            break
    check("LF-4 Автоматичне завершення строку", status == "expired", status)

    code, info = call("GET", "/admin/system", headers=admin)
    check("Стан системи", code == 200 and info["worker"]["last_error"] is None,
          f"версія {info['version']}, схема {info['database']['revision']}")
    code, body = call("PUT", "/admin/settings/offline_after_seconds", {"value": 5}, admin)
    check("Недопустиме значення налаштування", code == 422, code)
    code, backup = call("GET", "/admin/backup?include_telemetry=false", headers=admin)
    check("Резервна копія", code == 200 and len(backup["tables"]["users"]) > 0, f"таблиць: {len(backup['tables'])}")
    code, rows = call("GET", "/admin/audit?action=OVERRIDE_EXPIRED&limit=5", headers=admin)
    check("Журнал аудиту", code == 200 and any(r["entity_id"] == item["id"] for r in rows), f"записів: {len(rows)}")

    call("DELETE", f"/luminaires/{lum['id']}", headers=disp)
    print("Усі перевірки пройдено" if not failed else f"Помилок: {failed}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
