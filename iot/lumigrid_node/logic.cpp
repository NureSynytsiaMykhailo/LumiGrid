#include "logic.h"

#include <math.h>
#include <stdio.h>
#include <string.h>

namespace lg {
    static const float FALLBACK_MA_PER_PCT = 5.0f;

    bool profileValid(const Profile &p) {
        return p.basePct >= 0 && p.basePct <= 100 && p.motionPct >= p.basePct &&
               p.motionPct <= 100 && p.minLux >= 0 && p.baseMa >= 0 && p.motionMa >= 0;
    }

    //розклад
    static bool dayMatches(const Rule &r, int32_t date, int dow) {
        return r.date ? r.date == date : r.dow == dow;
    }

    static bool ruleActive(const Rule &r, const LocalTime &t) {
        if (r.startSec < r.endSec)
            return r.startSec <= t.sec && t.sec < r.endSec && dayMatches(r, t.date, t.dow);
        if (t.sec >= r.startSec) return dayMatches(r, t.date, t.dow);
        if (t.sec < r.endSec) return dayMatches(r, t.prevDate, t.prevDow);
        return false;
    }

    const Profile *pickProfile(const NodeConfig &cfg, const LocalTime &t) {
        const Rule *best = nullptr;
        for (int i = 0; i < cfg.ruleCount; i++) {
            const Rule &r = cfg.rules[i];
            if (!ruleActive(r, t)) continue;
            if (!best || (r.date != 0) > (best->date != 0) ||
                ((r.date != 0) == (best->date != 0) && r.priority > best->priority))
                best = &r;
        }
        if (best) return &best->profile;
        return cfg.hasDefault ? &cfg.def : nullptr;
    }

    //яскравість
    int plannedBrightness(const Profile &p, int overridePct, bool motion, float lux) {
        if (overridePct >= 0) return overridePct;
        if (p.minLux > 0 && lux >= p.minLux) return 0;
        return motion ? p.motionPct : p.basePct;
    }

    // Лінійна модель струму за двома калібрувальними точками
    static float slopeOf(const Profile &p) {
        if (p.motionPct != p.basePct) return (p.motionMa - p.baseMa) / (p.motionPct - p.basePct);
        if (p.basePct) return p.baseMa / p.basePct;
        return 0;
    }

    float expectedCurrent(const Profile *p, float pct) {
        if (!p) return FALLBACK_MA_PER_PCT * pct;
        float i = p->baseMa + slopeOf(*p) * (pct - p->basePct);
        return i > 0 ? i : 0;
    }

    // Обернена модель, де найбільша яскравість, за якої струм не перевищує ліміт
    int maxPctForCurrent(const Profile *p, float limitMa) {
        if (limitMa <= 0) return 100;
        float slope = p ? slopeOf(*p) : FALLBACK_MA_PER_PCT;
        if (slope <= 0) return expectedCurrent(p, 0) <= limitMa ? 100 : 0;
        float base = p ? p->baseMa : 0;
        float pb = p ? p->basePct : 0;
        float pct = pb + (limitMa - base) / slope;
        if (pct < 0) return 0;
        if (pct > 100) return 100;
        return (int) floorf(pct + 1e-4f);
    }

    float currentTolerance(float expectedMa) {
        float t = 0.2f * expectedMa;
        return t > 20 ? t : 20;
    }

    Check checkTarget(int pct, const Profile *p, const Limits &lim) {
        if (pct < 0 || pct > 100) return Check::OutOfRange;
        if (pct == 0) return Check::Ok; // вимкнення дозволене завжди
        if (pct < lim.minPct) return Check::BelowMin;
        if (pct > lim.maxPct) return Check::AboveMax;
        if (lim.maxMa > 0 && expectedCurrent(p, pct) > lim.maxMa) return Check::OverCurrent;
        return Check::Ok;
    }

    int clampTarget(int pct, const Profile *p, const Limits &lim) {
        if (pct <= 0) return 0;
        if (pct < lim.minPct) pct = lim.minPct;
        if (pct > lim.maxPct) pct = lim.maxPct;
        int byCurrent = maxPctForCurrent(p, lim.maxMa);
        if (pct > byCurrent) pct = byCurrent;
        if (pct > 100) pct = 100;
        return pct;
    }

    const char *checkText(Check c) {
        switch (c) {
            case Check::Ok: return "OK";
            case Check::OutOfRange: return "Яскравість поза межами 0..100 %";
            case Check::BelowMin: return "Яскравість нижча за мінімальну для вузла";
            case Check::AboveMax: return "Яскравість вища за максимальну для вузла";
            case Check::OverCurrent: return "Очікуваний струм перевищує ліміт вузла";
        }
        return "?";
    }

    //датчики
    // Модуль LDR
    float luxFromAdc(int raw, int maxRaw, float vcc) {
        const float GAMMA = 0.7f, RL10 = 50e3f, R_FIXED = 10e3f;
        float u = (float) raw / maxRaw * vcc;
        if (u <= 0.001f) return 100000.0f;
        if (u >= vcc - 0.001f) return 0.0f;
        float r = R_FIXED * u / (vcc - u);
        float lux = powf(RL10 * powf(10, GAMMA) / r, 1 / GAMMA);
        return lux > 100000.0f ? 100000.0f : lux;
    }

    // Експоненційна затримка повтору
    uint32_t backoffMs(int failures, uint32_t baseMs, uint32_t maxMs) {
        if (failures <= 0) return 0;
        int shift = failures - 1 > 16 ? 16 : failures - 1;
        uint64_t v = (uint64_t) baseMs << shift;
        return v > maxMs ? maxMs : (uint32_t) v;
    }

    //дата час
    int64_t daysFromCivil(int y, int m, int d) {
        y -= m <= 2;
        int64_t era = (y >= 0 ? y : y - 399) / 400;
        int yoe = y - era * 400;
        int doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
        int doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
        return era * 146097 + doe - 719468;
    }

    static void civilFromDays(int64_t z, int *y, int *m, int *d) {
        z += 719468;
        int64_t era = (z >= 0 ? z : z - 146096) / 146097;
        int doe = (int) (z - era * 146097);
        int yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
        int doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
        int mp = (5 * doy + 2) / 153;
        *d = doy - (153 * mp + 2) / 5 + 1;
        *m = mp + (mp < 10 ? 3 : -9);        *y = (int) (yoe + era * 400) + (*m <= 2);
    }

    bool parseIso8601(const char *s, int64_t *epoch) {
        if (!s) return false;
        int y, mo, d, h, mi, se, used = 0;
        if (sscanf(s, "%4d-%2d-%2dT%2d:%2d:%2d%n",
                   &y, &mo, &d, &h, &mi, &se, &used) != 6)
            return false;
        if (mo < 1 || mo > 12 || d < 1 || d > 31 || h > 23 || mi > 59 || se > 60) return false;
        const char *p = s + used;
        if (*p == '.') {
            p++;
            while (*p >= '0' && *p <= '9') p++;
        }
        int offset = 0;
        if (*p == '+' || *p == '-') {
            int oh, om;
            if (sscanf(p + 1, "%2d:%2d", &oh, &om) != 2) return false;
            offset = (oh * 3600 + om * 60) * (*p == '-' ? -1 : 1);
        } else if (*p != 'Z' && *p != '\0') {
            return false;
        }
        *epoch = daysFromCivil(y, mo, d) * 86400 + h * 3600 + mi * 60 + se - offset;
        return true;
    }

    void formatIsoUtc(int64_t epoch, char *buf, size_t n) {
        int64_t days = epoch >= 0 ? epoch / 86400 : (epoch - 86399) / 86400;
        int32_t sec = (int32_t) (epoch - days * 86400);
        int y, m, d;
        civilFromDays(days, &y, &m, &d);
        snprintf(buf, n, "%04d-%02d-%02dT%02d:%02d:%02dZ", y, m, d,
                 (int) (sec / 3600), (int) (sec / 60 % 60), (int) (sec % 60));
    }

    int32_t parseTimeOfDay(const char *s) {
        if (!s) return -1;
        int h, m, sec = 0;
        int n = sscanf(s, "%2d:%2d:%2d", &h, &m, &sec);
        if (n < 2 || h < 0 || h > 23 || m < 0 || m > 59 || sec < 0 || sec > 59) return -1;
        return h * 3600 + m * 60 + sec;
    }

    int32_t parseDate(const char *s) {
        if (!s) return -1;
        int y, m, d;
        if (sscanf(s, "%4d-%2d-%2d", &y, &m, &d) != 3
            || m < 1 || m > 12 || d < 1 || d > 31)
            return -1;
        return y * 10000 + m * 100 + d;
    }
}
