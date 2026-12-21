#pragma once
#include <stddef.h>
#include <stdint.h>
#include <time.h>


namespace lg {
    //конфігурація від сервера
    struct Profile {
        char name[32];
        int basePct; //базова яскравість %
        int motionPct; //яскрасість при русі
        float minLux; //поріг денного світла в лк
        float baseMa;
        float motionMa;
    };

    struct Rule {
        int dow;
        int32_t date;
        int32_t startSec;
        int32_t endSec;
        int priority;
        Profile profile;
    };

    const int MAX_RULES = 16;
    const uint16_t CONFIG_VERSION = 1;

    struct NodeConfig {
        uint16_t version;
        bool valid;
        float maxCurrentMa; //limit
        bool hasDefault;
        Profile def;
        int ruleCount;
        Rule rules[MAX_RULES];
    };

    // Місцевий час у форматі, потрібному для вибору правила
    struct LocalTime {
        int32_t date;
        int dow;
        int32_t sec;
        int32_t prevDate;
        int prevDow;
    };

    bool profileValid(const Profile &p);

    const Profile *pickProfile(const NodeConfig &cfg, const LocalTime &t);

    //яскравість і струм
    int plannedBrightness(const Profile &p, int overridePct, bool motion, float lux);

    float expectedCurrent(const Profile *p, float pct);

    int maxPctForCurrent(const Profile *p, float limitMa);

    float currentTolerance(float expectedMa);

    struct Limits {
        int minPct;
        int maxPct;
        float maxMa;
    };

    enum class Check { Ok, OutOfRange, BelowMin, AboveMax, OverCurrent };

    Check checkTarget(int pct, const Profile *p, const Limits &lim);

    int clampTarget(int pct, const Profile *p, const Limits &lim);

    const char *checkText(Check c);

    //обробка сигналів датчиків
    float luxFromAdc(int raw, int maxRaw, float vcc);

    class Ema {
    public:
        explicit Ema(float alpha) : alpha_(alpha) {
        }

        float update(float x) {
            value_ = has_ ? value_ + alpha_ * (x - value_) : x;
            has_ = true;
            return value_;
        }

        float value() const { return value_; }
        void reset() { has_ = false; }

    private:
        float alpha_;
        float value_ = 0;
        bool has_ = false;
    };

    template<int N>
    class Median {
    public:
        float update(float x) {
            buf_[pos_] = x;
            pos_ = (pos_ + 1) % N;
            if (count_ < N) count_++;
            float tmp[N];
            for (int i = 0; i < count_; i++) tmp[i] = buf_[i];
            for (int i = 1; i < count_; i++) {
                float v = tmp[i];
                int j = i - 1;
                while (j >= 0 && tmp[j] > v) {
                    tmp[j + 1] = tmp[j];
                    j--;
                }
                tmp[j + 1] = v;
            }
            return count_ % 2 ? tmp[count_ / 2] : (tmp[count_ / 2 - 1] + tmp[count_ / 2]) / 2;
        }

        void reset() {
            count_ = 0;
            pos_ = 0;
        }

    private:
        float buf_[N];
        int count_ = 0, pos_ = 0;
    };

    class MotionHold {
    public:
        bool update(bool raw, uint32_t nowMs, uint32_t holdMs) {
            if (raw) {
                active_ = true;
                last_ = nowMs;
            } else if (active_ && nowMs - last_ >= holdMs) active_ = false;
            return active_;
        }

    private:
        bool active_ = false;
        uint32_t last_ = 0;
    };

    class EnergyMeter {
    public:
        void add(float ma, float volts, uint32_t dtMs) {
            wh_ += volts * ma / 1000.0 * dtMs / 3.6e6;
        }

        double wh() const { return wh_; }

    private:
        double wh_ = 0;
    };

    uint32_t backoffMs(int failures, uint32_t baseMs, uint32_t maxMs);

    //черга телеметрії на час втрати зв'язку
    template<typename T, int N>
    class RingQueue {
    public:
        bool push(const T &v) {
            bool dropped = false;
            if (count_ == N) {
                head_ = (head_ + 1) % N;
                count_--;
                dropped = true;
            }
            buf_[(head_ + count_) % N] = v;
            count_++;
            return dropped;
        }

        const T &at(int i) const { return buf_[(head_ + i) % N]; }

        void pop(int n) {
            if (n > count_) n = count_;
            head_ = (head_ + n) % N;
            count_ -= n;
        }

        int size() const { return count_; }
        int capacity() const { return N; }

    private:
        T buf_[N];
        int head_ = 0, count_ = 0;
    };

    //дата час
    int64_t daysFromCivil(int y, int m, int d);

    bool parseIso8601(const char *s, int64_t *epoch);

    void formatIsoUtc(int64_t epoch, char *buf, size_t n);

    int32_t parseTimeOfDay(const char *s);

    int32_t parseDate(const char *s);
}
