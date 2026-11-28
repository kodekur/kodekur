"""Yandex Cloud Function «kodekur-proxy» (с 2026-11-28): российская точка входа для внешних сервисов сайта.

Зачем: с мобильного интернета в РФ (белые списки операторов) у покупателей рвались запросы к EmailJS (Cloudflare),
Google Sheets и Upstash. Адрес functions.yandexcloud.net — в белых списках, поэтому сайт ходит сюда, а функция —
дальше. Это НЕ открытый прокси: три фиксированных маршрута, остальное — 404.

Точка входа functions.yandexcloud.net/<id> не принимает путь после id, поэтому маршрут — в query:
  GET  ?route=gsheet                          → опубликованный лист прайса (Google), всегда один и тот же
  GET  ?route=hincrby&key=…&field=…           → мониторинг (Upstash HINCRBY key field 1), токен — в функции
  GET  ?route=expire&key=…&ttl=…              → мониторинг (Upstash EXPIRE)
  POST ?route=emailjs  (JSON как у EmailJS)   → EmailJS /api/v1.0/email/send; Origin пробрасывается как есть,
                                                EmailJS сам проверяет, что запрос с kodekur.ru (чужой → 403)
CORS: только https://kodekur.ru. Деплой: infra/yc_function.py.
"""
import base64
import json
import re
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
ALLOWED_ORIGIN = "https://kodekur.ru"
SAFE = re.compile(r"^[A-Za-z0-9_.:|+ -]{1,200}$")  # key/field/ttl для Upstash (уже раскодированы платформой)


def cors(extra=None):
    h = {"Access-Control-Allow-Origin": ALLOWED_ORIGIN,
         "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
         "Access-Control-Allow-Headers": "Authorization, Content-Type",
         "Access-Control-Max-Age": "86400",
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


def handler(event, context):
    method = (event.get("httpMethod") or "GET").upper()
    q = event.get("queryStringParameters") or {}
    route = q.get("route", "")
    hdr = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    origin = hdr.get("origin", "")

    if method == "OPTIONS":
        return reply(204)

    if route == "gsheet" and method == "GET":
        status, ctype, body = forward(SHEET, "GET", {"User-Agent": "kodekur-proxy"}, timeout=60)
        return reply(status, body, ctype, {"Cache-Control": "no-store"})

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
