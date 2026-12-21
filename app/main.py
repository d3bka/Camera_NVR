import os
from datetime import timedelta

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from starlette.middleware.sessions import SessionMiddleware

from .ai_client import ai
from .config import settings
from .db import Session, init_db
from .ingest import handle_alarm, handle_log_line
from .intel import client_ip
from .models import SECURITY_KINDS, Agent, Camera, Event, Payment, Plan, Snapshot, Tenant, User, now
from .monitor import effective_snapshot_interval, set_status, snapshot_path, store_snapshot
from .security import hash_password, verify_password
from .vendors import VENDORS

BASE = os.path.dirname(__file__)
AGENT_FILE = os.path.join(BASE, "..", "agent", "agent.py")


def _agent_version() -> str:
    import re

    try:
        m = re.search(r'^VERSION = "([\d.]+)"', open(AGENT_FILE, encoding="utf-8").read(), re.M)
        return m.group(1) if m else ""
    except OSError:
        return ""


AGENT_VERSION = _agent_version()
app = FastAPI(title="Camera NVR", docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, same_site="lax", max_age=14 * 86400)
app.mount("/static", StaticFiles(directory=os.path.join(BASE, "static")), name="static")
tpl = Jinja2Templates(directory=os.path.join(BASE, "templates"))
tpl.env.globals.update(settings=settings, vendors=VENDORS)

@app.on_event("startup")
async def startup():
    os.makedirs(settings.media_dir, exist_ok=True)
    await init_db()


async def db():
    async with Session() as s:
        yield s


class Redirect(Exception):
    def __init__(self, url):
        self.url = url


@app.exception_handler(Redirect)
async def _redir(request, exc):
    return RedirectResponse(exc.url, 303)


async def current_user(request: Request, s=Depends(db)) -> User:
    uid = request.session.get("uid")
    user = await s.get(User, uid) if uid else None
    if not user:
        raise Redirect("/login")
    return user


async def client_user(user: User = Depends(current_user)) -> User:
    if user.role == "superadmin":
        raise Redirect("/admin")
    return user


async def admin_user(user: User = Depends(current_user)) -> User:
    if user.role != "superadmin":
        raise HTTPException(403)
    return user


def render(request, name, **ctx):
    return tpl.TemplateResponse(request, name, ctx)


def flash(request, msg, kind="ok"):
    request.session["flash"] = [kind, msg]


# ---------------------------------------------------------------- auth
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return render(request, "login.html")


@app.post("/login")
async def login(request: Request, email: str = Form(...), password: str = Form(...), s=Depends(db)):
    user = (await s.execute(select(User).where(User.email == email.lower().strip()))).scalar()
    if not user or not verify_password(password, user.password_hash):
        flash(request, "Неверный email или пароль", "err")
        return RedirectResponse("/login", 303)
    request.session["uid"] = user.id
    return RedirectResponse("/admin" if user.role == "superadmin" else "/app", 303)


@app.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    return render(request, "register.html")


@app.post("/register")
async def register(request: Request, company: str = Form(...), name: str = Form(""), phone: str = Form(""),
                   email: str = Form(...), password: str = Form(...), s=Depends(db)):
    email = email.lower().strip()
    if len(password) < 6:
        flash(request, "Пароль минимум 6 символов", "err")
        return RedirectResponse("/register", 303)
    if (await s.execute(select(User).where(User.email == email))).scalar():
        flash(request, "Этот email уже зарегистрирован", "err")
        return RedirectResponse("/register", 303)
    t = Tenant(name=company.strip(), phone=phone.strip(), trial_ends=now() + timedelta(days=settings.trial_days))
    s.add(t)
    await s.flush()
    u = User(email=email, password_hash=hash_password(password), full_name=name, role="client", tenant_id=t.id)
    s.add(u)
    await s.commit()
    request.session["uid"] = u.id
    from .notify import esc, notify_admins

    await notify_admins(f"🆕 <b>Новый клиент</b>\n{esc(t.name)}\n{esc(email)} {esc(phone)}\n"
                        f"Пробный период до {t.trial_ends:%d.%m.%Y}")
    flash(request, f"Добро пожаловать! Пробный период {settings.trial_days} дней активирован.")
    return RedirectResponse("/app", 303)


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", 303)


# ---------------------------------------------------------------- client pages
def _wall_cams(cams):
    return [{"id": c.id, "name": c.name, "group": c.group or "Без группы", "status": c.status,
             "snap": f"/media/{c.last_snapshot}" if c.last_snapshot else ""} for c in cams if c.enabled]


@app.get("/app", response_class=HTMLResponse)
async def wall(request: Request, group: str = "", user=Depends(client_user), s=Depends(db)):
    cams = (await s.execute(select(Camera).where(Camera.tenant_id == user.tenant_id)
                            .order_by(Camera.group, Camera.name))).scalars().unique().all()
    if not cams:
        return RedirectResponse("/app/overview", 303)
    groups: dict[str, list] = {}
    for c in cams:
        groups.setdefault(c.group or "Без группы", []).append(c)
    return render(request, "wall.html", user=user, groups=groups, group=group, wall=_wall_cams(cams),
                  live=bool(settings.live_url))


@app.get("/api/wall")
async def wall_data(user=Depends(client_user), s=Depends(db)):
    cams = (await s.execute(select(Camera).where(Camera.tenant_id == user.tenant_id)
                            .order_by(Camera.group, Camera.name))).scalars().unique().all()
    return {"cams": _wall_cams(cams)}


@app.get("/app/overview", response_class=HTMLResponse)
async def dashboard(request: Request, group: str = "", status: str = "", live: int = 0, user=Depends(client_user), s=Depends(db)):
    cams = (await s.execute(select(Camera).where(Camera.tenant_id == user.tenant_id)
                            .order_by(Camera.group, Camera.name))).scalars().unique().all()
    groups: dict[str, list] = {}
    for c in cams:
        groups.setdefault(c.group or "Без группы", []).append(c)
    shown = [c for c in cams if (not group or (c.group or "Без группы") == group) and (not status or c.status == status)]
    since = now() - timedelta(hours=24)
    alerts = (await s.execute(select(func.count(Event.id)).where(
        Event.tenant_id == user.tenant_id, Event.kind.in_(SECURITY_KINDS[:-1]), Event.created_at > since))).scalar()
    stats = {"total": len(cams), "online": sum(c.status == "online" for c in cams),
             "offline": sum(c.status == "offline" for c in cams), "alerts": alerts}
    from .models import TelegramChat

    tg = (await s.execute(select(func.count(TelegramChat.id)).where(TelegramChat.tenant_id == user.tenant_id))).scalar()
    protected = any(c.last_snapshot for c in cams) or stats["alerts"] > 0
    stats["unknown"] = stats["total"] - stats["online"] - stats["offline"]
    recent = (await s.execute(select(Event).where(Event.tenant_id == user.tenant_id, Event.kind.in_(SECURITY_KINDS[:-1]))
                              .order_by(Event.created_at.desc()).limit(4))).scalars().all()
    return render(request, "dashboard.html", user=user, cams=shown, groups=groups, group=group, status=status,
                  tg=tg, protected=protected, recent=recent,
                  stats=stats, live=bool(live and settings.live_url))


@app.get("/cameras/new", response_class=HTMLResponse)
async def camera_new(request: Request, user=Depends(client_user), s=Depends(db)):
    agents = (await s.execute(select(Agent).where(Agent.tenant_id == user.tenant_id))).scalars().all()
    return render(request, "camera_form.html", user=user, cam=None, agents=agents)


@app.get("/cameras/{cid}/edit", response_class=HTMLResponse)
async def camera_edit(request: Request, cid: int, user=Depends(client_user), s=Depends(db)):
    cam = await own_camera(s, user, cid)
    agents = (await s.execute(select(Agent).where(Agent.tenant_id == user.tenant_id))).scalars().all()
    return render(request, "camera_form.html", user=user, cam=cam, agents=agents)


async def own_camera(s, user, cid) -> Camera:
    cam = await s.get(Camera, cid)
    if not cam or cam.tenant_id != user.tenant_id:
        raise HTTPException(404)
    return cam


@app.post("/cameras/save")
async def camera_save(request: Request, user=Depends(client_user), s=Depends(db)):
    f = await request.form()
    cid = int(f.get("id") or 0)
    tenant = user.tenant
    if cid:
        cam = await own_camera(s, user, cid)
    else:
        count = (await s.execute(select(func.count(Camera.id)).where(Camera.tenant_id == user.tenant_id))).scalar()
        bulk = max(1, min(int(f.get("channels") or 1), 128))
        if count + bulk > tenant.max_cameras:
            flash(request, f"Лимит тарифа: {tenant.max_cameras} камер. Перейдите на тариф выше.", "err")
            return RedirectResponse("/billing", 303)
        cam = None
    data = dict(
        name=f.get("name", "").strip() or "Камера", group=f.get("group", "").strip(),
        host=f.get("host", "").strip(), rtsp_port=int(f.get("rtsp_port") or 554),
        http_port=int(f.get("http_port") or 0), rtsp_path=f.get("rtsp_path", "").strip() or "/",
        username=f.get("username", "").strip(), vendor=f.get("vendor", "generic"),
        agent_id=int(f["agent_id"]) if f.get("agent_id") else None, syslog_ip=f.get("syslog_ip", "").strip(),
        enabled=f.get("enabled") == "on",
    )
    if not data["rtsp_path"].startswith("/"):
        data["rtsp_path"] = "/" + data["rtsp_path"]
    if f.get("password"):
        data["password"] = f["password"]
    key = (f.get("stream_key") or "").strip()
    if key == "-":
        data["stream_key"] = ""
    elif key:
        data["stream_key"] = key[:64]
    if data["agent_id"] and not await s.get(Agent, data["agent_id"]):
        data["agent_id"] = None
    if cam:
        for k, v in data.items():
            setattr(cam, k, v)
        cam.status = "unknown" if cam.status != "online" else cam.status
        if f.get("key_all") == "on" and "stream_key" in data:  # same NVR: every camera with this address
            others = (await s.execute(select(Camera).where(Camera.tenant_id == user.tenant_id,
                                                           Camera.host == cam.host))).scalars().all()
            for o in others:
                o.stream_key = data["stream_key"]
    else:
        # NVR with many channels: create one camera per channel
        bulk = max(1, min(int(f.get("channels") or 1), 128))
        for ch in range(1, bulk + 1):
            d = dict(data)
            if bulk > 1:
                d["name"] = f"{data['name']} {ch}"
                d["rtsp_path"] = channel_path(data["vendor"], data["rtsp_path"], ch)
                d["group"] = data["group"] or data["name"]
            s.add(Camera(tenant_id=user.tenant_id, **d))
    await s.commit()
    flash(request, "Сохранено")
    return RedirectResponse("/app", 303)


@app.post("/api/cameras/test")
async def camera_test(request: Request, user=Depends(client_user), s=Depends(db)):
    """Check a camera from the server before saving: ports + one snapshot."""
    import base64
    import tempfile

    from urllib.parse import quote

    from .monitor import grab_snapshot, tcp_check

    f = await request.form()
    host = (f.get("host") or "").strip()
    if not host:
        return {"ok": False, "msg": "Укажите IP или домен"}
    if f.get("agent_id"):
        return {"ok": True, "msg": "Камера за агентом: её проверит агент после сохранения (статус появится через минуту)."}
    password = f.get("password") or ""
    if not password and f.get("id"):
        cam = await own_camera(s, user, int(f["id"]))
        password = cam.password
    rtsp_port, http_port = int(f.get("rtsp_port") or 554), int(f.get("http_port") or 0)
    path = f.get("rtsp_path") or "/"
    rtsp_ok = await tcp_check(host, rtsp_port)
    http_ok = bool(http_port) and await tcp_check(host, http_port)
    res = {"rtsp": rtsp_ok, "http": http_ok, "image": None}
    if rtsp_ok:
        user_ = f.get("username") or ""
        cred = f"{quote(user_, safe='')}:{quote(password, safe='')}@" if user_ else ""
        url = f"rtsp://{cred}{host}:{rtsp_port}{path if path.startswith('/') else '/' + path}"
        with tempfile.TemporaryDirectory() as d:
            out = f"{d}/t.jpg"
            if await grab_snapshot(url, out, timeout=15):
                res["image"] = "data:image/jpeg;base64," + base64.b64encode(open(out, "rb").read()).decode()
    if res["image"]:
        res.update(ok=True, msg="✅ Камера доступна, видео получено.")
    elif rtsp_ok:
        res.update(ok=False, msg="⚠️ Порт RTSP открыт, но видео не получено. Проверьте логин, пароль и RTSP-путь.")
    elif http_ok:
        res.update(ok=False, msg="⚠️ Веб-порт доступен, RTSP-порт закрыт. Пробросьте RTSP-порт на роутере.")
    else:
        res.update(ok=False, msg="❌ Камера не отвечает с сервера. Проверьте IP и проброс портов или используйте агента.")
    return res


def channel_path(vendor: str, path: str, ch: int) -> str:
    if vendor == "hikvision":
        return f"/Streaming/Channels/{ch}02"
    if vendor == "dahua":
        return f"/cam/realmonitor?channel={ch}&subtype=1"
    if vendor == "uniview":
        return f"/unicast/c{ch}/s1/live"
    if vendor == "reolink":
        return f"/h264Preview_{ch:02d}_sub"
    return path.replace("{ch}", str(ch))


@app.post("/cameras/{cid}/delete")
async def camera_delete(request: Request, cid: int, user=Depends(client_user), s=Depends(db)):
    await s.delete(await own_camera(s, user, cid))
    await s.commit()
    flash(request, "Камера удалена")
    return RedirectResponse("/app", 303)


@app.get("/cameras/{cid:int}", response_class=HTMLResponse)
async def camera_view(request: Request, cid: int, user=Depends(client_user), s=Depends(db)):
    cam = await own_camera(s, user, cid)
    snaps = (await s.execute(select(Snapshot).where(Snapshot.camera_id == cid)
                             .order_by(Snapshot.created_at.desc()).limit(96))).scalars().unique().all()
    events = (await s.execute(select(Event).where(Event.camera_id == cid)
                              .order_by(Event.created_at.desc()).limit(50))).scalars().unique().all()
    return render(request, "camera_view.html", user=user, cam=cam, snaps=snaps, events=events)


@app.get("/events", response_class=HTMLResponse)
async def events_page(request: Request, kind: str = "security", user=Depends(client_user), s=Depends(db)):
    q = select(Event).where(Event.tenant_id == user.tenant_id)
    if kind == "security":
        q = q.where(Event.kind.in_(SECURITY_KINDS))
    elif kind == "status":
        q = q.where(Event.kind.in_(("offline", "online", "agent_offline", "tamper")))
    events = (await s.execute(q.order_by(Event.created_at.desc()).limit(300))).scalars().unique().all()
    top_ips = (await s.execute(
        select(Event.ip, Event.country, func.count(Event.id).label("n")).where(
            Event.tenant_id == user.tenant_id, Event.ip != "", Event.kind.in_(SECURITY_KINDS[:-1]))
        .group_by(Event.ip, Event.country).order_by(func.count(Event.id).desc()).limit(10))).all()
    return render(request, "events.html", user=user, events=events, kind=kind, top_ips=top_ips)


# Plain scenes a camera shows when "nothing" is there: a frame only counts as found when the query describes it
# clearly better than all of these (CLIP zero-shot with negatives; raw similarity alone ranks noise too).
SEARCH_NEGATIVES = ["пустой двор", "пустая улица ночью", "пустая парковка", "пустой коридор", "здание", "стена",
                    "фото с камеры видеонаблюдения", "тёмная ночная картинка", "двор с деревьями", "асфальт"]
_neg_vecs: list | None = None


async def _relevant(q: str, vec, rows) -> list:
    import numpy as np

    global _neg_vecs
    if _neg_vecs is None:
        got = [await ai.embed_text(t) for t in SEARCH_NEGATIVES]
        if all(got):
            _neg_vecs = got
    if not rows:
        return []
    imgs = np.array([np.asarray(snap.embedding, dtype=np.float32) for snap, _ in rows])
    qs = imgs @ np.asarray(vec, dtype=np.float32)
    out = []
    if _neg_vecs:
        negs = np.asarray(_neg_vecs, dtype=np.float32)
        negs = negs[negs @ np.asarray(vec, dtype=np.float32) < 0.75]  # the query itself may be a plain scene
        ns = imgs @ negs.T  # (frames, negatives)
        logits = np.concatenate([qs[:, None], ns], axis=1) * 100  # CLIP logit scale
        logits -= logits.max(axis=1, keepdims=True)
        p = np.exp(logits[:, 0]) / np.exp(logits).sum(axis=1)
        for (snap, _), prob, sim in zip(rows, p, qs):
            if prob >= 0.5 and sim >= 0.2:
                out.append((snap, round(float(prob) * 100)))
        out.sort(key=lambda x: -x[1])
    else:
        out = [(snap, round(float(sim) * 100)) for (snap, _), sim in zip(rows, qs) if sim >= 0.27]
    return out[:60]


@app.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, q: str = "", hours: int = 24, camera: int = 0,
                      user=Depends(client_user), s=Depends(db)):
    results, error = [], ""
    cams = (await s.execute(select(Camera).where(Camera.tenant_id == user.tenant_id).order_by(Camera.name))).scalars().unique().all()
    if q:
        if not ai:
            error = "ИИ-модуль не включён на сервере (см. README: docker compose --profile ai up -d)."
        elif not user.tenant.ai_enabled:
            error = "ИИ-поиск доступен на тарифах Business и Pro."
        else:
            vec = await ai.embed_text(q)
            if vec is None:
                error = "ИИ-сервис недоступен, попробуйте позже."
            else:
                dist = Snapshot.embedding.cosine_distance(vec)
                sq = select(Snapshot, dist.label("d")).where(
                    Snapshot.tenant_id == user.tenant_id, Snapshot.embedding.is_not(None),
                    Snapshot.created_at > now() - timedelta(hours=hours))
                if camera:
                    sq = sq.where(Snapshot.camera_id == camera)
                rows = (await s.execute(sq.order_by(dist).limit(300))).unique().all()
                results = await _relevant(q, vec, rows)
    return render(request, "search.html", user=user, q=q, hours=hours, results=results, error=error,
                  cams=cams, camera=camera)


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, user=Depends(client_user), s=Depends(db)):
    from .models import TelegramChat

    chats = (await s.execute(select(TelegramChat).where(TelegramChat.tenant_id == user.tenant_id))).scalars().all()
    agents = (await s.execute(select(Agent).where(Agent.tenant_id == user.tenant_id))).scalars().all()
    bot_username = await get_bot_username()
    return render(request, "settings.html", user=user, chats=chats, agents=agents, bot_username=bot_username)


_bot_name = {}


async def get_bot_username():
    if not settings.client_bot_token:
        return ""
    if "n" not in _bot_name:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(f"https://api.telegram.org/bot{settings.client_bot_token}/getMe")
                _bot_name["n"] = r.json()["result"]["username"]
        except Exception:
            return ""
    return _bot_name["n"]


@app.post("/settings")
async def settings_save(request: Request, ip_allowlist: str = Form(""), company: str = Form(""),
                        phone: str = Form(""), user=Depends(client_user), s=Depends(db)):
    t = await s.get(Tenant, user.tenant_id)
    t.ip_allowlist = ip_allowlist.strip()
    if company.strip():
        t.name = company.strip()
    t.phone = phone.strip()
    await s.commit()
    flash(request, "Настройки сохранены")
    return RedirectResponse("/settings", 303)


@app.post("/settings/telegram/{chat_pk}/delete")
async def tg_delete(request: Request, chat_pk: int, user=Depends(client_user), s=Depends(db)):
    from .models import TelegramChat

    c = await s.get(TelegramChat, chat_pk)
    if c and c.tenant_id == user.tenant_id:
        await s.delete(c)
        await s.commit()
    return RedirectResponse("/settings", 303)


@app.post("/agents/new")
async def agent_new(request: Request, name: str = Form("Агент"), user=Depends(client_user), s=Depends(db)):
    s.add(Agent(tenant_id=user.tenant_id, name=name.strip() or "Агент"))
    await s.commit()
    flash(request, "Агент создан. Установите его на компьютер/сервер в локальной сети объекта.")
    return RedirectResponse("/settings#agents", 303)


@app.post("/agents/{aid}/delete")
async def agent_delete(request: Request, aid: int, user=Depends(client_user), s=Depends(db)):
    a = await s.get(Agent, aid)
    if a and a.tenant_id == user.tenant_id:
        await s.delete(a)
        await s.commit()
    return RedirectResponse("/settings#agents", 303)


@app.get("/billing", response_class=HTMLResponse)
async def billing(request: Request, user=Depends(current_user), s=Depends(db)):
    if user.role == "superadmin":
        return RedirectResponse("/admin", 303)
    plans = (await s.execute(select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.price))).scalars().all()
    payments = (await s.execute(select(Payment).where(Payment.tenant_id == user.tenant_id)
                                .order_by(Payment.created_at.desc()))).scalars().unique().all()
    count = (await s.execute(select(func.count(Camera.id)).where(Camera.tenant_id == user.tenant_id))).scalar()
    return render(request, "billing.html", user=user, plans=plans, payments=payments, count=count)


@app.post("/billing/request")
async def billing_request(request: Request, plan_id: int = Form(...), user=Depends(client_user), s=Depends(db)):
    from .notify import esc, notify_admins

    plan = await s.get(Plan, plan_id)
    t = user.tenant
    await notify_admins(f"💳 <b>Заявка на оплату</b>\nКлиент: {esc(t.name)} {esc(t.phone)}\n{esc(user.email)}\n"
                        f"Тариф: {esc(plan.name if plan else '?')} — {plan.price if plan else 0:,.0f} {settings.currency}\n"
                        f"{settings.public_url}/admin/tenants/{t.id}")
    flash(request, "Заявка отправлена администратору. С вами свяжутся для оплаты.")
    return RedirectResponse("/billing", 303)


@app.get("/media/{path:path}")
async def media(path: str, request: Request, user=Depends(current_user)):
    parts = path.split("/")
    if ".." in parts or (user.role != "superadmin" and parts[0] != str(user.tenant_id)):
        raise HTTPException(404)
    full = os.path.join(settings.media_dir, path)
    if not os.path.isfile(full):
        return FileResponse(os.path.join(BASE, "static", "nosignal.svg"), media_type="image/svg+xml")
    return FileResponse(full, headers={"Cache-Control": "private, max-age=60"})


# ---------------------------------------------------------------- camera alarm push (HTTP host / webhook)
@app.api_route("/hook/{token}", methods=["POST", "PUT", "GET"])
@app.api_route("/hook/{token}/{rest:path}", methods=["POST", "PUT", "GET"])
async def camera_hook(token: str, request: Request, rest: str = "", s=Depends(db)):
    cam = (await s.execute(select(Camera).where(Camera.hook_token == token))).scalar()
    if not cam:
        raise HTTPException(404)
    body = await request.body()
    if request.method == "GET":
        body = str(request.query_params).encode()
    await handle_alarm(s, cam, body, request.headers.get("content-type", ""), client_ip(request))
    return {"ok": True}


# ---------------------------------------------------------------- agent API
async def agent_auth(request: Request, s) -> Agent:
    tok = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    a = (await s.execute(select(Agent).where(Agent.token == tok))).scalar() if tok else None
    if not a:
        raise HTTPException(401, "bad agent token")
    return a


@app.get("/api/agent/config")
async def agent_config(request: Request, s=Depends(db)):
    a = await agent_auth(request, s)
    t = await s.get(Tenant, a.tenant_id)
    was = a.status
    a.status, a.last_seen, a.last_ip = "online", now(), client_ip(request)
    a.version = request.headers.get("x-agent-version", "")[:32]
    await s.commit()
    if was == "offline":
        from .notify import esc, notify_tenant

        await notify_tenant(s, a.tenant_id, f"✅ Агент «{esc(a.name)}» снова на связи")
    cams = (await s.execute(select(Camera).where(Camera.agent_id == a.id, Camera.enabled.is_(True)))).scalars().unique()
    return {
        "active": t.is_active, "agent_version": AGENT_VERSION, "interval": settings.check_interval, "snapshot_interval": effective_snapshot_interval(),
        "cameras": [{"id": c.id, "name": c.name, "host": c.host, "rtsp_port": c.rtsp_port, "http_port": c.http_port,
                     "rtsp_url": c.rtsp_url, "syslog_ip": c.syslog_ip} for c in cams] if t.is_active else [],
    }


@app.post("/api/agent/report")
async def agent_report(request: Request, s=Depends(db)):
    a = await agent_auth(request, s)
    data = await request.json()
    a.last_seen, a.status = now(), "online"
    for r in data.get("results", []):
        cam = await s.get(Camera, int(r["id"]))
        if cam and cam.agent_id == a.id:
            await set_status(s, cam, bool(r.get("online")))
    await s.commit()
    return {"ok": True}


@app.post("/api/agent/snapshot/{cid}")
async def agent_snapshot(cid: int, request: Request, file: UploadFile = File(...), s=Depends(db)):
    a = await agent_auth(request, s)
    cam = await s.get(Camera, cid)
    if not cam or cam.agent_id != a.id:
        raise HTTPException(404)
    rel, full = snapshot_path(cam)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    data = await file.read(5_000_000)
    with open(full, "wb") as fh:
        fh.write(data)
    t = await s.get(Tenant, cam.tenant_id)
    await store_snapshot(s, cam, rel, full, ai, t.ai_enabled)
    return {"ok": True}


@app.post("/api/agent/logs")
async def agent_logs(request: Request, s=Depends(db)):
    a = await agent_auth(request, s)
    data = await request.json()
    for item in data.get("lines", [])[:500]:
        await handle_log_line(s, item.get("src", ""), item.get("line", ""), tenant_id=a.tenant_id,
                              source=f"Агент «{a.name}» (syslog)")
    return {"ok": True}


@app.get("/agent/download")
async def agent_download():
    return FileResponse(AGENT_FILE, filename="camnvr_agent.py")


@app.get("/api/health")
async def health():
    return JSONResponse({"ok": True, "ai": bool(ai)})


from . import admin  # noqa: E402,F401  (registers /admin routes)
from .live import register as _register_live, register_frames as _register_frames  # noqa: E402

_register_live(app)
_register_frames(app)
from .mp4live import register as _register_mp4  # noqa: E402

_register_mp4(app)
from . import site  # noqa: E402,F401  (public website: landing, legal pages)
from . import importer  # noqa: E402,F401  (import cameras from NVR)
from . import relay  # noqa: E402,F401  (live video for cameras behind an agent)
