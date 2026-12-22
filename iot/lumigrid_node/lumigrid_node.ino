#include <ArduinoJson.h>
#include <WiFi.h>

#include "api.h"
#include "logic.h"
#include "settings.h"

#ifndef ESP_ARDUINO_VERSION_MAJOR
#define ESP_ARDUINO_VERSION_MAJOR 2
#endif

const int PIN_LDR = 34; // модуль фоторезистора (AO)
const int PIN_CUR = 35; // імітатор датчика струму (потенціометр це стан драйвера)
const int PIN_PIR = 27; // PIR-датчик руху
const int PIN_LED = 25; // світлодіод (ШІМ драйвера)
const int PWM_FREQ = 5000, PWM_BITS = 10, PWM_MAX = (1 << PWM_BITS) - 1;
const float ADC_VCC = 3.3f;

//стан вузла
struct Sample {
    int64_t ts;
    float lux, ma;
    bool motion;
    uint8_t pct;
};

lg::NodeConfig cfg;
lg::RingQueue<Sample, 360> queue;
lg::Ema luxFilter(0.3f);
lg::Median<5> curFilter;
lg::MotionHold motionHold;
lg::EnergyMeter energy;

float lux = 0, currentMa = 0, driverK = 1;
bool motionRaw = false, motion = false;
int actualPct = -1;
const lg::Profile *profile = nullptr;

int overridePct = -1; // ручне перевизначення з сервера
int64_t overrideUntil = 0;
int testPct = -1; // сервісний тест техніка
uint32_t testUntilMs = 0;

int netFailures = 0, lastHttp = 0;
uint32_t netRetryAt = 0, droppedSamples = 0;
uint32_t tSensors = 0, tControl = 0, tSample = 0, tSend = 0, tPoll = 0, tConfig = 0, tWifi = 0;
bool configDue = true, rebootPending = false;

struct Done {
    char id[40];
    bool executed;
    float ma;
};

Done done[8];
int doneNext = 0;

void logMsg(const char *fmt, ...) {
    char buf[200];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    Serial.printf("[%7.1f] %s\n", millis() / 1000.0, buf);
}

bool timeSynced() { return time(nullptr) > 1700000000; }

int32_t ymd(const struct tm &t) {
    return (t.tm_year + 1900) * 10000 + (t.tm_mon + 1) * 100 + t.tm_mday;
}

lg::LocalTime localNow() {
    time_t now = time(nullptr), prev = now - 86400;
    struct tm a, b;
    localtime_r(&now, &a);
    localtime_r(&prev, &b);
    return {
        ymd(a), (a.tm_wday + 6) % 7,
        a.tm_hour * 3600 + a.tm_min * 60 + a.tm_sec,
        ymd(b), (b.tm_wday + 6) % 7
    };
}

lg::Limits limits() {
    float ma = S.maxMa;
    if (cfg.valid && cfg.maxCurrentMa > 0 && cfg.maxCurrentMa < ma)
        ma = cfg.maxCurrentMa;
    return {S.minPct, S.maxPct, ma};
}

void pwmInit() {
#if ESP_ARDUINO_VERSION_MAJOR >= 3
    ledcAttach(PIN_LED, PWM_FREQ, PWM_BITS);
#else
    ledcSetup(0, PWM_FREQ, PWM_BITS);
    ledcAttachPin(PIN_LED, 0);
#endif
}

void pwmWrite(uint32_t duty) {
#if ESP_ARDUINO_VERSION_MAJOR >= 3
    ledcWrite(PIN_LED, duty);
#else
    ledcWrite(0, duty);
#endif
}

void setBrightness(int pct, const char *reason) {
    if (pct == actualPct) return;
    pwmWrite((uint32_t) pct * PWM_MAX / 100);
    logMsg("Яскравість %d%% -> %d%% (%s)", actualPct < 0 ? 0 : actualPct, pct, reason);
    actualPct = pct;
}

//датчики
void readSensors() {
    lux = luxFilter.update(lg::luxFromAdc(analogRead(PIN_LDR), 4095, ADC_VCC));
    motionRaw = digitalRead(PIN_PIR) == HIGH;
    motion = motionHold.update(motionRaw, millis(), S.holdS * 1000UL);
    driverK = 1.0f - 0.8f * analogRead(PIN_CUR) / 4095.0f;
    float pct = actualPct < 0 ? 0 : actualPct;
    currentMa = curFilter.update(lg::expectedCurrent(profile, pct) * driverK);
}

float measureCurrentNow() {
    curFilter.reset();
    for (int i = 0; i < 5; i++) {
        readSensors();
        delay(20);
    }
    return currentMa;
}

//керування
void control() {
    if (timeSynced()) profile = lg::pickProfile(cfg, localNow());
    else profile = cfg.valid && cfg.hasDefault ? &cfg.def : nullptr;

    if (overridePct >= 0 && timeSynced() && (int64_t) time(nullptr) >= overrideUntil) {
        overridePct = -1;
        logMsg("Строк ручного перевизначення сплив");
    }
    if (testPct >= 0 && (int32_t) (millis() - testUntilMs) >= 0) {
        testPct = -1;
        logMsg("Сервісний тест завершено, повернення до автоматичного режиму");
    }

    int target;
    const char *reason;
    if (testPct >= 0) {
        target = testPct;
        reason = "сервісний тест";
    } else if (!profile) {
        target = S.fallbackPct;
        reason = "немає профілю, резервний рівень";
    } else {
        target = lg::plannedBrightness(*profile, overridePct, motion, lux);
        reason = overridePct >= 0
                     ? "перевизначення"
                     : target == 0
                           ? "денне світло"
                           : motion
                                 ? "рух"
                                 : "базовий рівень";
    }
    int safe = lg::clampTarget(target, profile, limits());
    if (safe != target) reason = "обмеження яскравості/струму";
    setBrightness(safe, reason);
}

//телеметрія
void takeSample() {
    if (!timeSynced())
        return;
    Sample s{
        (int64_t) time(nullptr),
        lux,
        currentMa,
        motion,
        (uint8_t) (actualPct < 0 ? 0 : actualPct)
    };
    if (queue.push(s))
        droppedSamples++;
}

bool onHttp(int code) {
    lastHttp = code;
    bool ok = code > 0 && code < 500;
    if (ok) netFailures = 0;
    else {
        netFailures++;
        uint32_t wait = lg::backoffMs(netFailures, 5000, 300000);
        netRetryAt = millis() + wait;
        logMsg("Сервер недоступний (код %d), повтор через %lu с",
               code, (unsigned long) (wait / 1000));
    }
    if (code == 401)
        logMsg("Сервер не прийняв серійний номер або токен вузла");
    return ok;
}

bool sendTelemetry() {
    if (!queue.size())
        return true;
    int n = queue.size() < 30 ? queue.size() : 30;
    JsonDocument doc;
    JsonArray items = doc["items"].to<JsonArray>();
    for (int i = 0; i < n; i++) {
        const Sample &s = queue.at(i);
        char ts[24];
        lg::formatIsoUtc(s.ts, ts, sizeof ts);
        JsonObject o = items.add<JsonObject>();
        o["recorded_at"] = ts;
        o["illuminance_lux"] = roundf(s.lux * 10) / 10;
        o["motion_detected"] = s.motion;
        o["current_ma"] = roundf(s.ma * 10) / 10;
        o["actual_brightness_pct"] = s.pct;
    }
    String body, resp;
    serializeJson(doc, body);
    int code = apiPost("/device/telemetry", body, resp);
    if (!onHttp(code))
        return false;
    if (code == 200 || code == 422) {
        queue.pop(n);
        logMsg("Телеметрія: %d зап., відповідь %d %s, у черзі %d",
               n, code, resp.c_str(), queue.size());
    }
    return true;
}

//конфіг
void fetchConfig() {
    String resp, err;
    int code = apiGet("/device/config", resp);
    if (!onHttp(code) || code != 200) return;
    int64_t serverTime = 0;
    static lg::NodeConfig fresh;
    if (!configParse(resp, fresh, err, &serverTime)) {
        logMsg("Конфігурацію відхилено: %s (залишається попередня)", err.c_str());
        return;
    }
    if (!timeSynced() && serverTime > 0) {
        struct timeval tv = {(time_t) serverTime, 0};
        settimeofday(&tv, nullptr);
        logMsg("Час встановлено за сервером");
    }
    if (memcmp(&fresh, &cfg, sizeof cfg) != 0) {
        cfg = fresh;
        configSave(cfg);
        logMsg("Нову конфігурацію збережено в NVS (правил: %d)", cfg.ruleCount);
    }
    configDue = false;
}

//команди
Done *findDone(const char *id) {
    for (Done &d: done)
        if (!strcmp(d.id, id)) return &d;
    return nullptr;
}

void confirm(const char *id, bool executed, float ma, const String &details) {
    JsonDocument doc;
    doc["result"] = executed ? "executed" : "rejected";
    if (!isnan(ma))
        doc["measured_current_ma"] = roundf(ma * 10) / 10;
    if (details.length())
        doc["details"] = details;
    String body, resp;
    serializeJson(doc, body);
    String path = String("/device/commands/") + id + "/confirm";
    int code = apiPost(path.c_str(), body, resp);
    onHttp(code);
    logMsg("Підтвердження %.8s: %s, відповідь %d %s",
           id, executed ? "виконано" : "відхилено", code, resp.c_str());
}

void executeCommand(JsonObjectConst c) {
    const char *id = c["id"] | "";
    const char *type = c["command_type"] | "";
    if (Done *d = findDone(id)) {
        confirm(id, d->executed, d->ma, "");
        return;
    }
    bool ok = false;
    float ma = NAN;
    String details;

    if (!strcmp(type, "set_brightness")) {
        int pct = c["payload"]["brightness_pct"] | -1;
        lg::Check chk = lg::checkTarget(pct, profile, limits());
        if (chk != lg::Check::Ok) {
            details = lg::checkText(chk);
        } else {
            int64_t until;
            overrideUntil = lg::parseIso8601(c["payload"]["until"] | "", &until)
                                ? until
                                : (int64_t) time(nullptr) + 3600;
            overridePct = pct;
            setBrightness(pct, "команда диспетчера");
            ma = measureCurrentNow();
            ok = true;
        }
    } else if (!strcmp(type, "sync_schedule")) {
        overridePct = -1;
        fetchConfig();
        ok = true;
    } else if (!strcmp(type, "reboot")) {
        ok = true;
        rebootPending = true;
    } else {
        details = "Невідомий тип команди";
    }

    Done &d = done[doneNext];
    doneNext = (doneNext + 1) % 8;
    strlcpy(d.id, id, sizeof d.id);
    d.executed = ok;
    d.ma = ma;
    logMsg("Команда %s: %s %s", type, ok ? "виконано" : "відхилено", details.c_str());
    confirm(id, ok, ma, details);
}

void pollCommands() {
    String resp;
    int code = apiGet("/device/commands", resp);
    if (!onHttp(code) || code != 200)
        return;
    JsonDocument doc;
    if (deserializeJson(doc, resp)) return;
    for (JsonObjectConst c: doc.as<JsonArrayConst>())
        executeCommand(c);
    if (rebootPending) {
        logMsg("Перезавантаження за командою");
        delay(300);
        ESP.restart();
    }
}

//мережа
void wifiConnect() {
    WiFi.disconnect(true);
    delay(100);
    WiFi.mode(WIFI_STA);
    if (S.ssid == "Wokwi-GUEST") WiFi.begin(S.ssid.c_str(), S.pass.c_str(), 6); // канал 6 — швидше в Wokwi
    else WiFi.begin(S.ssid.c_str(), S.pass.c_str());
}

void network() {
    uint32_t now = millis();
    if (WiFi.status() != WL_CONNECTED) {
        if (now - tWifi >= 30000) {
            tWifi = now;
            wifiConnect();
        }
        return;
    }
    if (S.url.isEmpty() || (int32_t) (now - netRetryAt) < 0)
        return;

    if (configDue || now - tConfig >= S.cfgS * 1000UL) {
        fetchConfig();
        tConfig = millis();
        return;
    }
    if (now - tPoll >= S.pollS * 1000UL) {
        pollCommands();
        tPoll = millis();
        return;
    }
    if (now - tSend >= S.sendS * 1000UL) {
        sendTelemetry();
        tSend = millis();
    }
}

//серверний канал техніка
void printDiag() {
    char t[40] = "не синхронізовано";
    if (timeSynced())
        lg::formatIsoUtc(time(nullptr), t, sizeof t);
    Serial.printf("Час UTC: %s  Wi-Fi: %s  HTTP: %d  збоїв поспіль: %d\n", t,
                  WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString().c_str() : "немає", lastHttp, netFailures);
    Serial.printf("Освітленість %.1f лк, рух %s (PIR %d), струм %.1f мА (k=%.2f)\n", lux,
                  motion ? "так" : "ні", motionRaw, currentMa, driverK);
    Serial.printf("Яскравість %d%%, профіль «%s», перевизначення %d, тест %d\n", actualPct,
                  profile ? profile->name : "-", overridePct, testPct);
    lg::Limits l = limits();
    Serial.printf("Межі: %d..%d%%, ліміт струму %.0f мА (макс. %d%%)\n", l.minPct, l.maxPct, l.maxMa,
                  lg::maxPctForCurrent(profile, l.maxMa));
    Serial.printf("Черга: %d/%d, втрачено %lu, енергія %.3f Вт·год\n", queue.size(), queue.capacity(),
                  (unsigned long) droppedSamples, energy.wh());
}

void printHelp() {
    Serial.println(
        "help | show | set <ключ> <значення> | save | reset | config | sync | diag\n"
        "test <0..100> [сек] | auto | reboot\n"
        "Ключі: ssid pass url serial token tz tel_s send_s poll_s cfg_s hold_s\n"
        "       min_pct max_pct fallback_pct max_ma supply_v");
}

void handleConsole(String line) {
    line.trim();
    if (!line.length())
        return;
    int sp = line.indexOf(' ');
    String cmd = sp < 0 ? line : line.substring(0, sp);
    String rest = sp < 0 ? "" : line.substring(sp + 1);
    rest.trim();

    if (cmd == "help")
        printHelp();
    else if (cmd == "show")
        settingsPrint(Serial);
    else if (cmd == "set") {
        int sp2 = rest.indexOf(' ');
        String key = sp2 < 0 ? rest : rest.substring(0, sp2);
        String value = sp2 < 0 ? "" : rest.substring(sp2 + 1);
        String err;
        if (settingsSet(key, value, err))
            Serial.printf("OK: %s (save — зберегти в NVS)\n", key.c_str());
        else
            Serial.printf("Помилка: %s\n", err.c_str());
    } else if (cmd == "save") {
        settingsSave();
        configTzTime(S.tz.c_str(), "pool.ntp.org", "time.google.com");
        netFailures = 0;
        netRetryAt = millis();
        configDue = true;
        Serial.println("Налаштування збережено (для нового Wi-Fi — reboot)");
    } else if (cmd == "reset") {
        settingsReset();
        memset(&cfg, 0, sizeof cfg);
        Serial.println("Скинуто до заводських налаштувань");
    } else if (cmd == "config")
        configPrint(cfg, Serial);
    else if (cmd == "sync") {
        configDue = true;
        netRetryAt = millis();
    } else if (cmd == "diag")
        printDiag();
    else if (cmd == "test") {
        int pct = rest.toInt();
        int sp2 = rest.indexOf(' ');
        int sec = sp2 < 0 ? 60 : rest.substring(sp2 + 1).toInt();
        lg::Check chk = lg::checkTarget(pct, profile, limits());
        if (chk != lg::Check::Ok || sec <= 0) {
            Serial.printf("Відхилено: %s\n", lg::checkText(chk));
            return;
        }
        testPct = pct;
        testUntilMs = millis() + sec * 1000UL;
        control();
        Serial.printf("Тест %d%% на %d с, струм %.1f мА\n", pct, sec, measureCurrentNow());
    } else if (cmd == "auto") {
        testUntilMs = millis();
    } else if (cmd == "reboot")
        ESP.restart();
    else
        Serial.println("Невідома команда, help — довідка");
}

void readConsole() {
    static String line;
    while (Serial.available()) {
        char ch = Serial.read();
        if (ch == '\r')
            continue;
        if (ch == '\n') {
            handleConsole(line);
            line = "";
        } else if (line.length() < 200)
            line += ch;
    }
}

//точка входу
void setup() {
    Serial.begin(115200);
    delay(200);
    Serial.println("\nLumiGrid node — help для довідки");
    settingsLoad();
    if (configLoad(cfg))
        logMsg("Відновлено конфігурацію з NVS (правил: %d)", cfg.ruleCount);
    else
        logMsg("Збереженої конфігурації немає — резервний рівень %d%%", S.fallbackPct);

    analogReadResolution(12);
    pinMode(PIN_PIR, INPUT);
    pwmInit();
    setBrightness(0, "старт");

    WiFi.mode(WIFI_STA);
    wifiConnect();
    configTzTime(S.tz.c_str(), "pool.ntp.org", "time.google.com");
    logMsg("Вузол %s, сервер %s", S.serial.c_str(), S.url.length() ? S.url.c_str() : "не задано (офлайн)");
}

void loop() {
    uint32_t now = millis();
    readConsole();
    if (now - tSensors >= 200) {
        tSensors = now;
        readSensors();
    }
    if (now - tControl >= 1000) {
        energy.add(currentMa, S.supplyV, now - tControl);
        tControl = now;
        control();
    }
    if (now - tSample >= S.telS * 1000UL) {
        tSample = now;
        takeSample();
    }
    network();
    delay(10);
}
