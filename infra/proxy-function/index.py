"""Yandex Cloud Function «kodekur-proxy» (с 2026-11-28): российская точка входа для внешних сервисов сайта.

Зачем: с мобильного интернета в РФ (белые списки операторов) у покупателей рвались запросы к EmailJS (Cloudflare),
Google Sheets и Upstash. Адрес functions.yandexcloud.net — в белых списках, поэтому сайт ходит сюда, а функция —
дальше. Это НЕ открытый прокси: три фиксированных маршрута, остальное — 404.

Точка входа functions.yandexcloud.net/<id> не принимает путь после id, поэтому маршрут — в query:
  GET  ?route=gsheet                          → опубликованный лист прайса (Google), всегда один и тот же.
                                                КЭШ (с 2026-12-01): копия листа лежит в Upstash (gzip+base64, ключ
                                                priceCache; плюс память инстанса, сверяемая по priceCacheAt).
                                                Отдаём ВСЕГДА из копии и после каждого запроса
                                                обновляем её отдельным вызовом (?route=refresh). В Google синхронно
                                                ходим только когда копии нет вовсе. X-Kodekur-Cache: mem | upstash | google.
Чужие запросы (Origin не kodekur.ru — скрипты, чужие сайты) считаются в proxyAlien:<дата> и попадают в отчёт.
  GET  ?route=hincrby&key=…&field=…           → мониторинг (Upstash HINCRBY key field 1), токен — в функции
  GET  ?route=expire&key=…&ttl=…              → мониторинг (Upstash EXPIRE)
  POST ?route=emailjs  (JSON как у EmailJS)   → EmailJS /api/v1.0/email/send; Origin пробрасывается как есть,
                                                EmailJS сам проверяет, что запрос с kodekur.ru (чужой → 403)
CORS: только https://kodekur.ru. Деплой: infra/yc_function.py.
"""
import base64
import gzip
import json
import datetime
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote

SHEET = ("https://docs.google.com/spreadsheets/d/e/2PACX-1vQTTtHAJNH7OCmHvWk6DB8N4t5ddgM74H_P5dcbX4Jq4Glv7Oyy2P08"
         "HLiuf6-qu2EwXSIxsfyDC_JZ/pubhtml/sheet?headers=false&gid=0&single=true")
UPSTASH = "https://finer-lynx-247963.upstash.io"
# Токен Upstash живёт здесь, а не приходит от браузера: заголовок Authorization платформа функций
# перехватывает как свой (403 «Not authorized»). Токен и так публичный (был в HTML сайта), база — только мониторинг.
UPSTASH_TOKEN = "Bearer gQAAAAAAA8ibAAIgcDIzZGY0NGZjZDhmNDM0MzEzYTM1MzIxMGY0MjU3NmVmZA"
EMAILJS = "https://api.emailjs.com/api/v1.0/email/send"
ALIEN_KEY = "proxyAlien:"    # Upstash-хэш proxyAlien:<дата>: запросы к функции НЕ со страниц kodekur.ru (считаем, не глушим —
                             # решение Наташи 01.12: «если левые запросы есть — нужно об этом знать»); печатает ежедневный отчёт
SELF_URL = "https://functions.yandexcloud.net/d4eq83qgvkadhp7mplb2"  # эта же функция (для ?route=refresh)
PRICE_KEY = "priceCache"     # Upstash: gzip+base64 HTML листа; priceCacheAt — unix-время копии
_mem = {"at": None, "html": None}  # та же копия в памяти тёплого инстанса; действительна, пока priceCacheAt в Upstash тот же
ALLOWED_ORIGIN = "https://kodekur.ru"
SAFE = re.compile(r"^[A-Za-z0-9_.:|+ -]{1,200}$")  # key/field/ttl для Upstash (уже раскодированы платформой)


def cors(extra=None):
    h = {"Access-Control-Allow-Origin": ALLOWED_ORIGIN,
         "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
         "Access-Control-Allow-Headers": "Authorization, Content-Type",
         "Access-Control-Max-Age": "86400",
         "Access-Control-Expose-Headers": "X-Kodekur-Cache",
         "Vary": "Origin"}
    if extra:
        h.update(extra)
    return h


def reply(status, body=b"", content_type="text/plain; charset=utf-8", extra=None):
    return {"statusCode": status, "headers": cors(dict({"Content-Type": content_type}, **(extra or {}))),
            "body": base64.b64encode(body).decode(), "isBase64Encoded": True}


def forward(url, method, headers, body=None, timeout=60):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", "application/octet-stream"), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "text/plain"), e.read()


def upstash(cmd, timeout=10):
    """Одна команда Upstash через REST (POST JSON-массивом — значения любого размера)."""
    req = urllib.request.Request(UPSTASH, data=json.dumps(cmd).encode(), method="POST",
                                 headers={"Authorization": UPSTASH_TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r).get("result")


def price_cached():
    """(HTML копии прайса, откуда: "mem" / "upstash") или (None, None). Память функции — ускорение: сверяем только
    отметку времени копии в Upstash (маленький GET) и качаем 164 КБ, лишь если копия сменилась. Копию в Upstash
    пишет ДРУГОЙ вызов функции, поэтому без сверки тёплый инстанс отдавал бы старое вечно."""
    try:
        at = upstash(["GET", PRICE_KEY + "At"])
        if at and at == _mem["at"]:
            return _mem["html"], "mem"
        packed = upstash(["GET", PRICE_KEY])
        if packed:
            _mem.update(at=at, html=gzip.decompress(base64.b64decode(packed)))
            return _mem["html"], "upstash"
    except Exception:  # noqa: BLE001 — кэш не должен ломать выдачу
        pass
    if _mem["html"] is not None:  # Upstash не ответил — старая копия из памяти
        return _mem["html"], "mem"
    return None, None


def price_store(html):
    at = str(int(time.time()))
    _mem.update(at=at, html=html)
    try:
        upstash(["MSET", PRICE_KEY, base64.b64encode(gzip.compress(html, 6)).decode(), PRICE_KEY + "At", at])
    except Exception:  # noqa: BLE001
        pass


def price():
    """HTML листа + откуда он: mem (память инстанса) / upstash (копия из Upstash) / google (копии не было — сходили
    в Google синхронно). В первых двух случаях после ответа запускается обновление копии."""
    html, source = price_cached()
    if html is not None:
        kick_refresh()
        return 200, html, source
    try:
        status, _, body = forward(SHEET, "GET", {"User-Agent": "kodekur-proxy"}, timeout=40)
    except Exception:  # noqa: BLE001 — таймаут/сеть до Google
        status, body = 599, b""
    if status == 200 and b"<table" in body:
        price_store(body)
        return 200, body, "google"
    return (status if status != 599 else 504), body or b"price source unavailable", "none"


def refresh_price():
    """Обновить копию прайса из Google (вызывается самой функцией после каждого ответа; таймером, если он будет)."""
    try:
        status, _, body = forward(SHEET, "GET", {"User-Agent": "kodekur-proxy"}, timeout=40)
    except Exception:  # noqa: BLE001
        status, body = 599, b""
    if status == 200 and b"<table" in body:
        price_store(body)
        return "refreshed"
    return "failed %s" % status


def note_alien(route, origin, ua):
    """Запомнить запрос не со страниц kodekur.ru: proxyAlien:<дата> → "<маршрут>|<origin>|<user-agent>" += 1."""
    try:
        key = ALIEN_KEY + datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        field = "%s|%s|%s" % (route or "-", origin or "no-origin", re.sub(r"[^\w .;/()-]+", " ", ua)[:60])
        upstash(["HINCRBY", key, field, 1])
        upstash(["EXPIRE", key, 90 * 24 * 3600])
    except Exception:  # noqa: BLE001
        pass


def kick_refresh():
    """Запустить обновление копии отдельным вызовом функции, не дожидаясь (схема Наташи 01.12: ВСЕГДА отдавать
    копию, после каждого запроса обновлять её; устаревшим будет ровно один запрос после правки прайса). «После
    ответа» в функции работать нельзя, поэтому второй вызов из фонового потока: запрос успевает уйти за ~0.5 с,
    соединение остаётся открытым (закрытие до ответа отменяет вызов на стороне Яндекса), дальше вызов живёт сам."""
    def go():
        try:
            req = urllib.request.Request(SELF_URL + "?route=refresh", headers={"User-Agent": "kodekur-proxy"})
            urllib.request.urlopen(req, timeout=50).read()
        except Exception:  # noqa: BLE001
            pass
    threading.Thread(target=go, daemon=True).start()
    time.sleep(0.5)


def log_refresh(source, result, started):
    """Журнал обновлений копии в Upstash (список priceRefreshLog, последние 100): чтобы видеть, доходят ли вызовы."""
    try:
        upstash(["RPUSH", "priceRefreshLog", "%s|%s|%s|%.1fs" % (
            datetime.datetime.now(datetime.timezone.utc).strftime("%m-%d %H:%M:%S"), source, result, time.time() - started)])
        upstash(["LTRIM", "priceRefreshLog", -100, -1])
    except Exception:  # noqa: BLE001
        pass


def handler(event, context):
    if event.get("messages"):  # вызов таймером (триггер Yandex Cloud), не HTTP
        started = time.time()
        result = refresh_price()
        log_refresh("timer", result, started)
        return {"statusCode": 200, "body": result}
    method = (event.get("httpMethod") or "GET").upper()
    q = event.get("queryStringParameters") or {}
    route = q.get("route", "")
    hdr = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    origin = hdr.get("origin", "")
    # Браузер всегда ставит Origin на запросы с другого сайта; у скриптов/чужих страниц он пустой или чужой.
    # Такие запросы НЕ глушим (прайс и так публичный), а считаем — см. note_alien; отчёт их показывает.
    self_call = route == "refresh" and hdr.get("user-agent") == "kodekur-proxy"  # функция дёргает сама себя
    alien = origin != ALLOWED_ORIGIN and method != "OPTIONS" and not self_call
    if alien:
        note_alien(route, origin, hdr.get("user-agent", ""))

    if method == "OPTIONS":
        return reply(204)

    if route == "refresh" and method == "GET":
        started = time.time()
        result = refresh_price()
        log_refresh("self" if self_call else "direct", result, started)
        return reply(200, result.encode())

    if route == "gsheet" and method == "GET":
        status, body, cache = price()
        return reply(status, body, "text/html; charset=utf-8", {"Cache-Control": "no-store", "X-Kodekur-Cache": cache})

    if route in ("hincrby", "expire") and method == "GET":
        key, arg = q.get("key", ""), q.get("field", "") if route == "hincrby" else q.get("ttl", "")
        if not (SAFE.match(key) and SAFE.match(arg)):
            return reply(400, b"bad key/field")
        path = ("/hincrby/%s/%s/1" if route == "hincrby" else "/expire/%s/%s") % (quote(key, safe=""), quote(arg, safe=""))
        status, ctype, body = forward(UPSTASH + path, "GET", {"Authorization": UPSTASH_TOKEN}, timeout=15)
        return reply(status, body, ctype)

    if route == "emailjs" and method == "POST":
        raw = event.get("body") or ""
        body = base64.b64decode(raw) if event.get("isBase64Encoded") else raw.encode()
        headers = {"Content-Type": hdr.get("content-type", "application/json"), "User-Agent": "kodekur-proxy"}
        if origin:
            headers["Origin"] = origin  # EmailJS проверяет whitelist origin'ов сам
        status, ctype, body = forward(EMAILJS, "POST", headers, body, timeout=30)
        return reply(status, body, ctype)

    return reply(404, b"no such route")
