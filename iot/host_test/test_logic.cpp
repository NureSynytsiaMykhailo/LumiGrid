#include <math.h>
#include <stdio.h>
#include <string.h>

#include "../lumigrid_node/logic.h"

using namespace lg;

static int failed = 0, passed = 0;
#define CHECK(cond)                                              \
  do {                                                           \
    if (cond) passed++;                                          \
    else { failed++; printf("FAIL %s:%d  %s\n", __FILE__, __LINE__, #cond); } \
  } while (0)
#define NEAR(a, b, eps) CHECK(fabs((a) - (b)) <= (eps))

//Нічний з початкових даних сервера
static Profile night() {
    Profile p{};
    strcpy(p.name, "Нічний");
    p.basePct = 30;
    p.motionPct = 100;
    p.minLux = 20;
    p.baseMa = 150;
    p.motionMa = 500;
    return p;
}

static LocalTime at(int32_t date, int dow, int h, int m, int32_t prevDate, int prevDow) {
    return {date, dow, h * 3600 + m * 60, prevDate, prevDow};
}

static void testPlannedBrightness() {
    Profile p = night();
    CHECK(plannedBrightness(p, -1, false, 5) == 30);
    CHECK(plannedBrightness(p, -1, true, 5) == 100);
    CHECK(plannedBrightness(p, -1, true, 20) == 0);
    CHECK(plannedBrightness(p, 70, false, 500) == 70);
    p.minLux = 0;
    CHECK(plannedBrightness(p, -1, false, 5000) == 30);
}

static void testCurrentModel() {
    Profile p = night();
    NEAR(expectedCurrent(&p, 30), 150, 0.01);
    NEAR(expectedCurrent(&p, 100), 500, 0.01);
    NEAR(expectedCurrent(&p, 60), 300, 0.01);
    NEAR(expectedCurrent(&p, 0), 0, 0.01);
    NEAR(expectedCurrent(nullptr, 40), 200, 0.01);
    CHECK(maxPctForCurrent(&p, 400) == 80);
    CHECK(maxPctForCurrent(&p, 800) == 100);
    CHECK(maxPctForCurrent(&p, 0) == 100);
    NEAR(currentTolerance(50), 20, 0.01);
    NEAR(currentTolerance(500), 100, 0.01);
}

static void testLimits() {
    Profile p = night();
    Limits lim{10, 90, 400};
    CHECK(checkTarget(0, &p, lim) == Check::Ok);
    CHECK(checkTarget(5, &p, lim) == Check::BelowMin);
    CHECK(checkTarget(95, &p, lim) == Check::AboveMax);
    CHECK(checkTarget(85, &p, lim) == Check::OverCurrent);
    CHECK(checkTarget(101, &p, lim) == Check::OutOfRange);
    CHECK(checkTarget(80, &p, lim) == Check::Ok);
    CHECK(clampTarget(100, &p, lim) == 80);
    CHECK(clampTarget(5, &p, lim) == 10);
    CHECK(clampTarget(0, &p, lim) == 0);
}

static void testSchedule() {
    NodeConfig c{};
    c.valid = true;
    c.hasDefault = true;
    c.def = night();
    Profile holiday = night();
    strcpy(holiday.name, "Свято");
    Profile late = night();
    strcpy(late.name, "Пізній");

    // Понеділок (0) 22:00–06:00, пріоритет 1
    c.rules[0] = {0, 0, 22 * 3600, 6 * 3600, 1, late};
    // 31.12.2026 20:00–23:00 правило на дату
    c.rules[1] = {-1, 20261231, 20 * 3600, 23 * 3600, 0, holiday};
    c.ruleCount = 2;

    CHECK(!strcmp(pickProfile(c, at(20261221, 0, 23, 0, 20261220, 6))->name, "Пізній"));
    // вівторок 03:00 продовження нічного правила понеділка
    CHECK(!strcmp(pickProfile(c, at(20261222, 1, 3, 0, 20261221, 0))->name, "Пізній"));
    // вівторок 23:00 правило не діє, профіль за замовчуванням
    CHECK(!strcmp(pickProfile(c, at(20261222, 1, 23, 0, 20261221, 0))->name, "Нічний"));
    // правило на дату перемагає правило дня тижня з вищим пріоритетом
    c.rules[2] = {3, 0, 18 * 3600, 23 * 3600, 9, late};
    c.ruleCount = 3;
    CHECK(!strcmp(pickProfile(c, at(20261231, 3, 21, 0, 20261230, 2))->name, "Свято"));
    c.hasDefault = false;
    CHECK(pickProfile(c, at(20261222, 1, 12, 0, 20261221, 0)) == nullptr);
}

static void testFilters() {
    Ema e(0.5f);
    NEAR(e.update(10), 10, 1e-6);
    NEAR(e.update(20), 15, 1e-6);
    Median < 5 > m;
    m.update(100);
    m.update(102);
    m.update(5000);
    m.update(101);
    NEAR(m.update(99), 101, 1e-6);
    MotionHold h;
    CHECK(h.update(true, 1000, 30000));
    CHECK(h.update(false, 20000, 30000));
    CHECK(!h.update(false, 31000, 30000));
    EnergyMeter en;
    en.add(500, 12, 3600000);
    NEAR(en.wh(), 6.0, 1e-9);
}

static void testLux() {
    // зворотна перевірка
    float r = 50e3f;
    float u = 3.3f * r / (r + 10e3f);
    int raw = (int) lroundf(u / 3.3f * 4095);
    NEAR(luxFromAdc(raw, 4095, 3.3f), 10, 0.5);
    CHECK(luxFromAdc(4095, 4095, 3.3f) == 0);
    CHECK(luxFromAdc(0, 4095, 3.3f) == 100000);
}

static void testBackoff() {
    CHECK(backoffMs(0, 5000, 300000) == 0);
    CHECK(backoffMs(1, 5000, 300000) == 5000);
    CHECK(backoffMs(3, 5000, 300000) == 20000);
    CHECK(backoffMs(20, 5000, 300000) == 300000);
}

static void testQueue() {
    RingQueue < int, 3 > q;
    CHECK(!q.push(1));
    CHECK(!q.push(2));
    CHECK(!q.push(3));
    CHECK(q.push(4));
    CHECK(q.size() == 3 && q.at(0) == 2 && q.at(2) == 4);
    q.pop(2);
    CHECK(q.size() == 1 && q.at(0) == 4);
}

static void testTime() {
    int64_t t;
    CHECK(parseIso8601("2026-12-21T18:00:00+00:00", &t));
    char buf[24];
    formatIsoUtc(t, buf, sizeof buf);
    CHECK(!strcmp(buf, "2026-12-21T18:00:00Z"));
    int64_t t2;
    CHECK(parseIso8601("2026-12-21T20:00:00.123456+02:00", &t2) && t2 == t);
    CHECK(parseIso8601("1970-01-01T00:00:00Z", &t2) && t2 == 0);
    CHECK(!parseIso8601("21.12.2026", &t2));
    CHECK(parseTimeOfDay("18:30:00") == 66600);
    CHECK(parseTimeOfDay("07:00") == 25200);
    CHECK(parseTimeOfDay("25:00") == -1);
    CHECK(parseDate("2026-12-31") == 20261231);
}

int main() {
    testPlannedBrightness();
    testCurrentModel();
    testLimits();
    testSchedule();
    testFilters();
    testLux();
    testBackoff();
    testQueue();
    testTime();
    printf("passed: %d, failed: %d\n", passed, failed);
    return failed ? 1 : 0;
}
