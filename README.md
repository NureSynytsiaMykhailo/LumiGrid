ПЗПІ-24-6

Синиця Михайло

Програмна система для інтелектуального управління вуличним освітленням (LumiGrid)

## Склад
- `app/`, `alembic/`, `tests/` – серверна частина (FastAPI, PostgreSQL), міграції, тести
- `iot/` – прошивка вузла світильника (ESP32, C++), схема Wokwi, тести логіки
- `docker-compose.yml` – середовище розробки
- `docker-compose.prod.yml` – розгортання: БД, сервер, HTTPS-тунель
- `deploy/check.py` – перевірка розгорнутої системи

## Розгортання
1. Створити `.env` за зразком `.env.example`, задати `POSTGRES_PASSWORD` (літери й цифри) та `JWT_SECRET`.
2. Запустити систему, міграції виконуються автоматично:
   ```
   docker compose -f docker-compose.prod.yml up -d --build
   ```
3. Один раз заповнити базу, зберегти виведені токени вузлів:
   ```
   docker compose -f docker-compose.prod.yml exec api python -m app.seed
   ```
4. Дізнатися публічну адресу:
   ```
   docker compose -f docker-compose.prod.yml logs tunnel
   ```
5. Перевірити систему:
   ```
   docker compose -f docker-compose.prod.yml exec api python deploy/check.py
   ```
6. У сервісній консолі вузла: `set url <адреса>`, `set token <токен>`, `save`.

Початкові паролі призначені для навчального стенда, для реального їх потрібно змінити (`PATCH /users/{id}`).
