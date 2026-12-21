#pragma once
#include <Arduino.h>

const int API_OFFLINE = -100; // адреса сервера не задана або немає Wi-Fi
const int API_BEGIN_FAILED = -101;

int apiGet(const char *path, String &response);

int apiPost(const char *path, const String &body, String &response);
