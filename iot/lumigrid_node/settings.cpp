#include "settings.h"

#include <ArduinoJson.h>
#include <Preferences.h>

#if __has_include("secrets.h")
#include "secrets.h"
#endif
#ifndef LG_WIFI_SSID
#define LG_WIFI_SSID "Wokwi-GUEST"
#endif
#ifndef LG_WIFI_PASS
#define LG_WIFI_PASS ""
#endif
#ifndef LG_SERVER_URL
#define LG_SERVER_URL ""
#endif
#ifndef LG_SERIAL
#define LG_SERIAL "LG-0001"
#endif
#ifndef LG_TOKEN
#define LG_TOKEN ""
#endif

Settings S;
static Preferences prefs;
static const char *NS = "lumigrid";

static void defaults() {
    S.ssid = LG_WIFI_SSID;
    S.pass = LG_WIFI_PASS;
    S.url = LG_SERVER_URL;
    S.serial = LG_SERIAL;
    S.token = LG_TOKEN;
    S.tz = "EET-2EEST,M3.5.0/3,M10.5.0/4"; // Europe/Kyiv
    S.telS = 10;
    S.sendS = 30;
    S.pollS = 5;
    S.cfgS = 600;
    S.holdS = 30;
    S.minPct = 10;
    S.maxPct = 100;
    S.fallbackPct = 50;
    S.maxMa = 600;
    S.supplyV = 12;
}

void settingsLoad() {
    defaults();
    prefs.begin(NS, true);
    S.ssid = prefs.getString("ssid", S.ssid);
    S.pass = prefs.getString("pass", S.pass);
    S.url = prefs.getString("url", S.url);
    S.serial = prefs.getString("serial", S.serial);
    S.token = prefs.getString("token", S.token);
    S.tz = prefs.getString("tz", S.tz);
    S.telS = prefs.getUShort("tel_s", S.telS);
    S.sendS = prefs.getUShort("send_s", S.sendS);
    S.pollS = prefs.getUShort("poll_s", S.pollS);
    S.cfgS = prefs.getUShort("cfg_s", S.cfgS);
    S.holdS = prefs.getUShort("hold_s", S.holdS);
    S.minPct = prefs.getUChar("min_pct", S.minPct);
    S.maxPct = prefs.getUChar("max_pct", S.maxPct);
    S.fallbackPct = prefs.getUChar("fallback_pct", S.fallbackPct);
    S.maxMa = prefs.getFloat("max_ma", S.maxMa);
    S.supplyV = prefs.getFloat("supply_v", S.supplyV);
    prefs.end();
}

void settingsSave() {
    prefs.begin(NS, false);
    prefs.putString("ssid", S.ssid);
    prefs.putString("pass", S.pass);
    prefs.putString("url", S.url);
    prefs.putString("serial", S.serial);
    prefs.putString("token", S.token);
    prefs.putString("tz", S.tz);
    prefs.putUShort("tel_s", S.telS);
    prefs.putUShort("send_s", S.sendS);
    prefs.putUShort("poll_s", S.pollS);
    prefs.putUShort("cfg_s", S.cfgS);
    prefs.putUShort("hold_s", S.holdS);
    prefs.putUChar("min_pct", S.minPct);
    prefs.putUChar("max_pct", S.maxPct);
    prefs.putUChar("fallback_pct", S.fallbackPct);
    prefs.putFloat("max_ma", S.maxMa);
    prefs.putFloat("supply_v", S.supplyV);
    prefs.end();
}

void settingsReset() {
    prefs.begin(NS, false);
    prefs.clear();
    prefs.end();
    defaults();
}

//ключі і межі доступу
struct NumKey {
    const char *key;
    float lo, hi;
};

static const NumKey NUM_KEYS[]{
    {"tel_s", 1, 3600},
    {"send_s", 5, 3600},
    {"poll_s", 1, 600},
    {"cfg_s", 30, 86400},
    {"hold_s", 1, 3600},
    {"min_pct", 0, 100},
    {"max_pct", 1, 100},
    {"fallback_pct", 0, 100},
    {"max_ma", 0, 5000},
    {"supply_v", 1, 24},
};

static void assignNum(const String &key, float v) {
    if (key == "tel_s") S.telS = v;
    else if (key == "send_s") S.sendS = v;
    else if (key == "poll_s") S.pollS = v;
    else if (key == "cfg_s") S.cfgS = v;
    else if (key == "hold_s") S.holdS = v;
    else if (key == "min_pct") S.minPct = v;
    else if (key == "max_pct") S.maxPct = v;
    else if (key == "fallback_pct") S.fallbackPct = v;
    else if (key == "max_ma") S.maxMa = v;
    else if (key == "supply_v") S.supplyV = v;
}

bool settingsSet(const String &key, const String &value, String &err) {
    if (key == "ssid") {
        S.ssid = value;
        return true;
    }
    if (key == "pass") {
        S.pass = value;
        return true;
    }
    if (key == "serial") {
        S.serial = value;
        return true;
    }
    if (key == "token") {
        S.token = value;
        return true;
    }
    if (key == "tz") {
        S.tz = value;
        return true;
    }
    if (key == "url") {
        if (value.length() && !value.startsWith("http://")
            && !value.startsWith("https://")) {
            err = "адреса має починатися з http:// або https://";
            return false;
        }
        S.url = value;
        while (S.url.endsWith("/")) S.url.remove(S.url.length() - 1);
        return true;
    }
    for (const NumKey &k: NUM_KEYS) {
        if (key != k.key) continue;
        char *end;
        float v = strtof(value.c_str(), &end);
        if (end == value.c_str() || *end) {
            err = "очікується число";
            return false;
        }
        if (v < k.lo || v > k.hi) {
            err = String("допустимо ") + (int) k.lo + ".." + (int) k.hi;
            return false;
        }
        if (key == "min_pct" && v > S.maxPct) {
            err = "min_pct > max_pct";
            return false;
        }
        if (key == "max_pct" && v < S.minPct) {
            err = "max_pct < min_pct";
            return false;
        }
        assignNum(key, v);
        return true;
    }
    err = "невідомий параметр";
    return false;
}

void settingsPrint(Stream &out) {
    String masked = S.token.length() > 6 ? S.token.substring(0, 4) + "…" : (S.token.length() ? "***" : "(порожньо)");
    out.printf("ssid=%s  url=%s\n", S.ssid.c_str(), S.url.length() ? S.url.c_str() : "(офлайн)");
    out.printf("serial=%s  token=%s  tz=%s\n", S.serial.c_str(), masked.c_str(), S.tz.c_str());
    out.printf("tel_s=%u send_s=%u poll_s=%u cfg_s=%u hold_s=%u\n", S.telS, S.sendS, S.pollS, S.cfgS, S.holdS);
    out.printf("min_pct=%u max_pct=%u fallback_pct=%u max_ma=%.0f supply_v=%.1f\n",
               S.minPct, S.maxPct, S.fallbackPct, S.maxMa, S.supplyV);
}

//конфігурація від сервера
bool configLoad(lg::NodeConfig &cfg) {
    prefs.begin(NS, true);
    size_t n = prefs.getBytesLength("config");
    bool ok = n == sizeof(lg::NodeConfig) && prefs.getBytes("config", &cfg, n) == n
              && cfg.version == lg::CONFIG_VERSION && cfg.valid;
    prefs.end();
    if (!ok) memset(&cfg, 0, sizeof cfg);
    return ok;
}

void configSave(const lg::NodeConfig &cfg) {
    prefs.begin(NS, false);
    prefs.putBytes("config", &cfg, sizeof cfg);
    prefs.end();
}

static bool parseProfile(JsonObjectConst o, lg::Profile &p) {
    strlcpy(p.name, o["name"] | "", sizeof p.name);
    p.basePct = o["base_brightness_pct"] | -1;
    p.motionPct = o["motion_brightness_pct"] | -1;
    p.minLux = o["min_lux_threshold"] | -1.0f;
    p.baseMa = o["expected_base_current_ma"] | -1.0f;
    p.motionMa = o["expected_motion_current_ma"] | -1.0f;
    return lg::profileValid(p);
}

//Розбір і перевірка відповіді GET /device/config
bool configParse(const String &json, lg::NodeConfig &out, String &err, int64_t *serverTime) {
    JsonDocument doc;
    DeserializationError e = deserializeJson(doc, json);
    if (e) {
        err = String("JSON: ") + e.c_str();
        return false;
    }

    static lg::NodeConfig c;
    memset(&c, 0, sizeof c);
    c.version = lg::CONFIG_VERSION;
    c.maxCurrentMa = doc["max_current_ma"] | 0.0f;
    if (!doc["default_profile"].isNull()) {
        if (!parseProfile(doc["default_profile"].as<JsonObjectConst>(), c.def)) {
            err = "некоректний профіль за замовчуванням";
            return false;
        }
        c.hasDefault = true;
    }
    for (JsonObjectConst r: doc["rules"].as<JsonArrayConst>()) {
        if (c.ruleCount >= lg::MAX_RULES) {
            err = "забагато правил, решту відкинуто";
            break;
        }
        lg::Rule &x = c.rules[c.ruleCount];
        x.dow = r["day_of_week"].isNull() ? -1 : r["day_of_week"].as<int>();
        x.date = r["specific_date"].isNull() ? 0 : lg::parseDate(r["specific_date"].as<const char *>());
        x.startSec = lg::parseTimeOfDay(r["start_time"].as<const char *>());
        x.endSec = lg::parseTimeOfDay(r["end_time"].as<const char *>());
        x.priority = r["priority"] | 0;
        bool ok = x.date >= 0 && x.startSec >= 0 && x.endSec >= 0 && x.startSec != x.endSec &&
                  ((x.date > 0) != (x.dow >= 0 && x.dow <= 6)) && parseProfile(
                      r["profile"].as<JsonObjectConst>(), x.profile);
        if (!ok) {
            err = "некоректне правило розкладу";
            return false;
        }
        c.ruleCount++;
    }
    if (serverTime && !lg::parseIso8601(doc["server_time"] | "", serverTime)) *serverTime = 0;
    c.valid = true;
    out = c;

    return true;
}

void configPrint(const lg::NodeConfig &cfg, Stream &out) {
    if (!cfg.valid) {
        out.println("Конфігурації немає");
        return;
    }
    out.printf("Ліміт струму групи: %.0f мА, правил: %d\n", cfg.maxCurrentMa, cfg.ruleCount);
    if (cfg.hasDefault)
        out.printf("За замовчуванням: «%s» %d%%/%d%%, поріг %.0f лк, %.0f/%.0f мА\n", cfg.def.name,
                   cfg.def.basePct, cfg.def.motionPct, cfg.def.minLux, cfg.def.baseMa, cfg.def.motionMa);
    for (int i = 0; i < cfg.ruleCount; i++) {
        const lg::Rule &r = cfg.rules[i];
        out.printf("  %s %02ld:%02ld-%02ld:%02ld пр.%d «%s»\n",
                   r.date ? String(r.date).c_str() : (String("день ") + r.dow).c_str(),
                   (long) (r.startSec / 3600), (long) (r.startSec / 60 % 60),
                   (long) (r.endSec / 3600), (long) (r.endSec / 60 % 60), r.priority, r.profile.name);
    }
}
