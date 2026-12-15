"""Public website: landing page (RU/UZ), legal pages, lead form."""
from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from .config import settings
from .db import Session
from .i18n import TEXTS
from .main import app, tpl
from .models import Plan, User
from .notify import esc, notify_admins


def lang_of(request: Request) -> str:
    q = request.query_params.get("lang")
    if q in TEXTS:
        return q
    c = request.cookies.get("lang")
    if c in TEXTS:
        return c
    al = request.headers.get("accept-language", "")
    return "uz" if al.lower().startswith("uz") else "ru"


async def page(request: Request, name: str, **ctx):
    lang = lang_of(request)
    uid = request.session.get("uid")
    user = None
    async with Session() as s:
        if uid:
            user = await s.get(User, uid)
        plans = (await s.execute(select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.price))).scalars().all()
    r = tpl.TemplateResponse(request, name, dict(T=TEXTS[lang], lang=lang, me=user, plans=plans, **ctx))
    if request.query_params.get("lang") in TEXTS:
        r.set_cookie("lang", lang, max_age=365 * 86400)
    return r


@app.get("/", response_class=HTMLResponse)
async def landing(request: Request):
    return await page(request, "site/landing.html", sent=request.query_params.get("sent"))


@app.get("/privacy", response_class=HTMLResponse)
async def privacy(request: Request):
    return await page(request, "site/legal.html", doc="privacy")


@app.get("/terms", response_class=HTMLResponse)
async def terms(request: Request):
    return await page(request, "site/legal.html", doc="terms")


@app.post("/lead")
async def lead(name: str = Form(""), phone: str = Form(...), cameras: str = Form(""), company: str = Form(""),
               website: str = Form("")):
    if website:  # honeypot for bots
        return RedirectResponse("/?sent=1#contact", 303)
    await notify_admins(f"🔥 <b>Новая заявка с сайта</b>\n👤 {esc(name)}\n🏢 {esc(company)}\n📞 {esc(phone)}\n"
                        f"📷 Камер: {esc(cameras)}")
    return RedirectResponse("/?sent=1#contact", 303)


@app.get("/robots.txt")
async def robots():
    from fastapi.responses import PlainTextResponse

    return PlainTextResponse(f"User-agent: *\nAllow: /\nDisallow: /app\nDisallow: /admin\n"
                             f"Sitemap: {settings.public_url}/sitemap.xml\n")


@app.get("/sitemap.xml")
async def sitemap():
    from fastapi.responses import Response

    urls = "".join(f"<url><loc>{settings.public_url}{p}</loc></url>" for p in ("/", "/register", "/privacy", "/terms"))
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
                    media_type="application/xml")
