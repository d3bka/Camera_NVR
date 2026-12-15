"""Secure gateway for camera web interfaces.

Staff open a camera through https://<server>:8080/open/<token> instead of exposing the camera to the internet.
Every visitor is logged (IP, country, provider, device, OS, browser, User-Agent); failed logins and
brute-force attempts raise Telegram alerts. Then the camera's own port can be closed in the router.
"""
import base64
import re
import time

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import select

from .db import Session, init_db
from .intel import ip_in_list, register_failure, security_event
from .models import Camera, Event, Tenant

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
client = httpx.AsyncClient(timeout=httpx.Timeout(30, connect=8), verify=False, follow_redirects=False)
_seen: dict[tuple, float] = {}
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding"}
LOGIN_PATH = re.compile(r"login|userCheck|sessionLogin|RPC2_Login|auth|logon|signin", re.I)
LOGIN_FAIL_BODY = re.compile(r"<statusValue>\s*401|\"result\"\s*:\s*false|Unauthorized|invalid\s*(user|pass)|"
                             r"password\s*(error|wrong)|lockStatus>\s*lock|retryTimes|login\s*fail", re.I)
USER_BODY = re.compile(r"(?:userName|username|user|login)[\"'=:>\s]+([\w.@-]{1,32})", re.I)


@app.on_event("startup")
async def startup():
    await init_db()


def ip_of(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")


def auth_user(request: Request, body: bytes) -> str:
    a = request.headers.get("authorization", "")
    m = re.search(r'username="([^"]+)"', a)
    if m:
        return m.group(1)
    if a.lower().startswith("basic "):
        try:
            return base64.b64decode(a[6:]).decode().split(":")[0]
        except Exception:
            pass
    m = USER_BODY.search(body[:2000].decode("utf-8", "ignore"))
    return m.group(1) if m else ""


@app.get("/open/{token}")
async def open_camera(token: str):
    r = RedirectResponse("/", 303)
    r.set_cookie("cg", token, httponly=True, samesite="lax", max_age=12 * 3600)
    return r


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
async def proxy(path: str, request: Request):
    token = request.cookies.get("cg")
    if not token:
        return HTMLResponse("<h3>Откройте камеру по ссылке из личного кабинета.</h3>", 404)
    async with Session() as s:
        cam = (await s.execute(select(Camera).where(Camera.proxy_token == token))).scalar()
        tenant = await s.get(Tenant, cam.tenant_id) if cam else None
        if not cam or not tenant or not tenant.is_active or not cam.http_port:
            return HTMLResponse("<h3>Камера недоступна или подписка неактивна.</h3>", 404)
        ip = ip_of(request)
        ua = request.headers.get("user-agent", "")
        await log_visit(s, cam, tenant, ip, ua, path)

        body = await request.body()
        url = f"http://{cam.host}:{cam.http_port}/{path}"
        if request.url.query:
            url += "?" + request.url.query
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP and k.lower() != "cookie"}
        cookies = {k: v for k, v in request.cookies.items() if k != "cg"}
        if cookies:
            headers["cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        try:
            up = await client.send(client.build_request(request.method, url, headers=headers, content=body), stream=True)
        except httpx.HTTPError:
            return HTMLResponse("<h3>Камера не отвечает.</h3>", 502)

        is_login = bool(LOGIN_PATH.search(path))
        failed = up.status_code == 401 and ("authorization" in request.headers or is_login)
        if is_login and not failed and up.status_code < 400:
            content = await up.aread()
            if len(content) < 4000 and LOGIN_FAIL_BODY.search(content.decode("utf-8", "ignore")):
                failed = True
            resp = Response(content, up.status_code, headers=out_headers(up, cam, decoded=True))
            await up.aclose()
        else:
            resp = StreamingResponse(up.aiter_raw(), up.status_code, headers=out_headers(up, cam),
                                     background=_closer(up))
        if failed:
            n = register_failure(cam.id, ip)
            user = auth_user(request, body)
            if n >= 5:
                await security_event(s, cam, "bruteforce", "Подбор пароля к камере (brute-force)", ip=ip, ua=ua,
                                     details={"attempts": n, "username": user, "path": "/" + path},
                                     source="Шлюз Camera NVR")
            else:
                await security_event(s, cam, "login_failed", "Неверный пароль при входе в камеру", ip=ip, ua=ua,
                                     severity="warning", details={"attempts": n, "username": user, "path": "/" + path},
                                     source="Шлюз Camera NVR")
        return resp


def _closer(up):
    from starlette.background import BackgroundTask

    return BackgroundTask(up.aclose)


def out_headers(up: httpx.Response, cam: Camera, decoded: bool = False) -> dict:
    h = {}
    for k, v in up.headers.multi_items():
        lk = k.lower()
        if lk in HOP or (decoded and lk == "content-encoding"):
            continue
        if lk == "location":
            v = re.sub(rf"^https?://{re.escape(cam.host)}(:\d+)?", "", v) or "/"
        if lk == "set-cookie":
            v = re.sub(r";\s*domain=[^;]+", "", v, flags=re.I)
        h[k] = v
    return h


async def log_visit(s, cam: Camera, tenant: Tenant, ip: str, ua: str, path: str):
    key = (cam.id, ip, ua)
    t = time.time()
    if _seen.get(key, 0) > t - 1800:
        return
    _seen[key] = t
    trusted = ip_in_list(ip, tenant.ip_allowlist)
    if tenant.ip_allowlist and not trusted:
        await security_event(s, cam, "unknown_access", "Вход в камеру с неизвестного IP", ip=ip, ua=ua,
                             severity="critical", details={"path": "/" + path}, source="Шлюз Camera NVR")
        return
    known = (await s.execute(select(Event.id).where(Event.tenant_id == tenant.id, Event.ip == ip,
                                                    Event.kind == "access").limit(1))).first()
    await security_event(s, cam, "access", "Новое устройство открыло камеру" if not known else "Открыта камера",
                         ip=ip, ua=ua, severity="info", notify=not known and not trusted,
                         details={"path": "/" + path}, source="Шлюз Camera NVR")
