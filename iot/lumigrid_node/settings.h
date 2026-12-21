#pragma once
#include <Arduino.h>

#include "logic.h"

struct Settings {
    //час в с
    String ssid, pass; //wi-fi
    String url; //адреса сервера
    String serial, token; //X-Device-Serial / X-Device-Token
    String tz; //часовий пояс POSIX
    uint16_t telS; //період вимірювання телеметрії
    uint16_t sendS; //період надсилання пакетів телеметрії
    uint16_t pollS; //період опитування команд
    uint16_t cfgS; //період оновлення конфігу
    uint16_t holdS; //утримання стану руху після PIR
    uint8_t minPct, maxPct, fallbackPct; //межі яскравості і рівень без профілю
    float maxMa; //локальний граничний струм вузла мА
    float supplyV; //напруга живлення
};

extern Settings S;

void settingsLoad();

void settingsSave();

void settingsReset();

bool settingsSet(const String &key, const String &value, String &err);

void settingsPrint(Stream &out);

bool configLoad(lg::NodeConfig &cfg);

void configSave(const lg::NodeConfig &cfg);

bool configParse(const String &json, lg::NodeConfig &out, String &err, int64_t *serverTime);

void configPrint(const lg::NodeConfig &cfg, Stream &out);
