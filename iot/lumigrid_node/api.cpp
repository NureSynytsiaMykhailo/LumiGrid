#include "api.h"

#include <HTTPClient.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>

#include "settings.h"

static int request(const char *path, const String *body, String &response) {
    if (S.url.isEmpty() || WiFi.status() != WL_CONNECTED)
        return API_OFFLINE;

    WiFiClient plain;
    WiFiClientSecure secure;
    bool tls = S.url.startsWith("https://");
    if (tls) secure.setInsecure();

    HTTPClient http;
    String url = S.url + path;
    if (!(tls ? http.begin(secure, url) : http.begin(plain, url))) return API_BEGIN_FAILED;
    http.setConnectTimeout(5000);
    http.setTimeout(5000);
    http.addHeader("X-Device-Serial", S.serial);
    http.addHeader("X-Device-Token", S.token);

    int code;
    if (body) {
        http.addHeader("Content-Type", "application/json");
        code = http.POST(*body);
    } else {
        code = http.GET();
    }
    response = code > 0 ? http.getString() : String();
    http.end();
    return code;
}

int apiGet(const char *path, String &response) { return request(path, nullptr, response); }

int apiPost(const char *path, const String &body, String &response) {
    return request(path, &body, response);
}
