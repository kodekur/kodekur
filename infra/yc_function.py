#!/usr/bin/env python3
"""Задеплоить Yandex Cloud Function «kodekur-proxy» (infra/proxy-function/index.py) через REST API.

  python3 infra/yc_function.py --key ~/.config/yandex/sa-key.json --folder b1gtmsetiq03uc0f189u
Создаёт функцию (если нет), заливает новую версию, делает её публичной и печатает URL вызова.
Сервисному аккаунту нужна роль functions.admin (создание версии + публичный доступ).
"""
import argparse, base64, io, json, os, sys, time, urllib.request, zipfile

import jwt

IAM_URL = "https://iam.api.cloud.yandex.net/iam/v1/tokens"
FN = "https://serverless-functions.api.cloud.yandex.net/functions/v1"
OPS = "https://operation.api.cloud.yandex.net/operations/"
HERE = os.path.dirname(os.path.abspath(__file__))


def api(url, token, data=None, method=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 method=method or ("POST" if data is not None else "GET"))
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit("HTTP %s %s: %s" % (e.code, url, e.read().decode()[:600]))


def iam_token(key_path):
    k = json.load(open(key_path))
    now = int(time.time())
    t = jwt.encode({"aud": IAM_URL, "iss": k["service_account_id"], "iat": now, "exp": now + 360},
                   k["private_key"], algorithm="PS256", headers={"kid": k["id"]})
    req = urllib.request.Request(IAM_URL, data=json.dumps({"jwt": t}).encode(), headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=60))["iamToken"]


def wait(op, token):
    while not op.get("done"):
        time.sleep(2)
        op = api(OPS + op["id"], token)
    if "error" in op:
        sys.exit("operation failed: %s" % op["error"])
    return op.get("response", {})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", default=os.path.expanduser("~/.config/yandex/sa-key.json"))
    ap.add_argument("--folder", required=True)
    ap.add_argument("--name", default="kodekur-proxy")
    a = ap.parse_args()
    token = iam_token(a.key)
    fns = [f for f in api(FN + "/functions?folderId=" + a.folder, token).get("functions", []) if f["name"] == a.name]
    if fns:
        fid = fns[0]["id"]
        print("function exists", fid)
    else:
        fid = wait(api(FN + "/functions", token, {"folderId": a.folder, "name": a.name,
                                                    "description": "kodekur.ru: EmailJS / Google Sheets / Upstash через российский адрес"}), token)["id"]
        print("function created", fid)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(HERE, "proxy-function", "index.py"), "index.py")
    ver = wait(api(FN + "/versions", token, {
        "functionId": fid, "runtime": "python312", "entrypoint": "index.handler",
        "resources": {"memory": str(128 * 1024 * 1024)}, "executionTimeout": "70s",
        "content": base64.b64encode(buf.getvalue()).decode(),
        "description": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}), token)
    print("version", ver.get("id"), ver.get("status"))
    wait(api(FN + "/functions/" + fid + ":setAccessBindings", token,
             {"accessBindings": [{"roleId": "functions.functionInvoker", "subject": {"id": "allUsers", "type": "system"}}]}), token)
    print("public: yes")
    print("invoke URL: https://functions.yandexcloud.net/" + fid)


if __name__ == "__main__":
    main()
