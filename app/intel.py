"""Attack intelligence: user-agent parsing, GeoIP, brute-force counters and alert creation."""
import ipaddress
import logging
import time
from collections import defaultdict, deque

import httpx
from user_agents import parse as ua_parse

from .config import settings
from .models import Camera, Event
from .notify import esc, notify_tenant

log = logging.getLogger("intel")

_geo_cache: dict[str, dict] = {}
_fail_windows: dict[tuple, deque] = defaultdict(deque)
_cooldown: dict[tuple, float] = {}

SEVERITY_ICON = {"critical": "🚨", "warning": "⚠️", "info": "ℹ️"}


def is_private(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
        return a.is_private or a.is_loopback or a.is_link_local
    except ValueError:
        return True


def ip_in_list(ip: str, allow: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for item in [x.strip() for x in (allow or "").split(",") if x.strip()]:
        try:
            if a in ipaddress.ip_network(item, strict=False):
                return True
        except ValueError:
            continue
    return False


async def geoip(ip: str) -> dict:
    if not settings.geoip or not ip or is_private(ip):
        return {"country": "Локальная сеть" if ip and is_private(ip) else "", "isp": ""}
    if ip in _geo_cache:
        return _geo_cache[ip]
    data = {"country": "", "isp": ""}
    try:
        async with httpx.AsyncClient(timeout=4) as c:
            r = await c.get(f"http://ip-api.com/json/{ip}?fields=status,country,city,isp,org,proxy,hosting")
            j = r.json()
            if j.get("status") == "success":
                data = {"country": ", ".join(x for x in (j.get("country"), j.get("city")) if x),
                        "isp": j.get("isp") or j.get("org") or "",
                        "proxy": bool(j.get("proxy")), "hosting": bool(j.get("hosting"))}
    except Exception as e:
        log.debug("geoip failed %s", e)
    _geo_cache[ip] = data
    return data


def parse_ua(ua: str) -> dict:
    if not ua:
        return {"device": "", "os": "", "browser": ""}
    u = ua_parse(ua)
    kind = "Бот/скрипт" if u.is_bot else "Телефон" if u.is_mobile else "Планшет" if u.is_tablet else "ПК" if u.is_pc else "Неизвестно"
    low = ua.lower()
    for tool in ("python", "curl", "wget", "go-http", "nmap", "masscan", "hydra", "zgrab", "nikto", "sqlmap", "java/"):
        if tool in low:
            kind = "Скрипт/сканер"
    model = " ".join(x for x in (u.device.brand, u.device.model) if x and x != "Other")
    return {
        "device": f"{kind}{' · ' + model if model else ''}",
        "os": f"{u.os.family} {u.os.version_string}".strip(),
        "browser": f"{u.browser.family} {u.browser.version_string}".strip(),
    }


def register_failure(camera_id: int, ip: str) -> int:
    """Count failed logins of ip on camera in the sliding window; returns the count."""
    q = _fail_windows[(camera_id, ip)]
    t = time.time()
    q.append(t)
    while q and q[0] < t - settings.bruteforce_window:
        q.popleft()
    return len(q)


def cooled_down(key: tuple) -> bool:
    t = time.time()
    if _cooldown.get(key, 0) > t:
        return False
    _cooldown[key] = t + settings.alert_cooldown
    return True


async def security_event(session, camera: Camera, kind: str, title: str, *, ip: str = "", ua: str = "",
                         severity: str = "critical", details: dict | None = None, notify: bool = True,
                         source: str = ""):
    geo = await geoip(ip) if ip else {"country": "", "isp": ""}
    u = parse_ua(ua)
    ev = Event(tenant_id=camera.tenant_id, camera_id=camera.id, kind=kind, severity=severity, title=title,
               ip=ip, country=geo.get("country", ""), isp=geo.get("isp", ""), user_agent=ua or "",
               details={**(details or {}), **({"source": source} if source else {}),
                        **({"proxy_or_vpn": True} if geo.get("proxy") else {}),
                        **({"hosting": True} if geo.get("hosting") else {})},
               **u)
    session.add(ev)
    await session.commit()
    if notify and cooled_down((camera.id, ip, kind)):
        await notify_tenant(session, camera.tenant_id, format_event(ev, camera))
    return ev


def format_event(ev: Event, camera: Camera | None) -> str:
    icon = SEVERITY_ICON.get(ev.severity, "")
    lines = [f"{icon} <b>{esc(ev.title)}</b>"]
    if camera:
        lines.append(f"📷 Камера: <b>{esc(camera.name)}</b>{' (' + esc(camera.group) + ')' if camera.group else ''}")
    if ev.ip:
        lines.append(f"🌐 IP: <code>{esc(ev.ip)}</code>")
    if ev.country:
        lines.append(f"📍 Место: {esc(ev.country)}")
    if ev.isp:
        lines.append(f"🏢 Провайдер: {esc(ev.isp)}")
    if ev.device:
        lines.append(f"💻 Устройство: {esc(ev.device)}")
    if ev.os:
        lines.append(f"🖥 ОС: {esc(ev.os)}")
    if ev.browser:
        lines.append(f"🧭 Браузер: {esc(ev.browser)}")
    d = ev.details or {}
    if d.get("attempts"):
        lines.append(f"🔁 Попыток: {d['attempts']} за {settings.bruteforce_window // 60} мин")
    if d.get("username"):
        lines.append(f"👤 Логин: <code>{esc(d['username'])}</code>")
    if d.get("path"):
        lines.append(f"🔗 Путь: <code>{esc(d['path'])}</code>")
    if d.get("proxy_or_vpn"):
        lines.append("🕵️ Через VPN/Proxy")
    if d.get("hosting"):
        lines.append("🖧 IP дата-центра (вероятно бот)")
    if d.get("source"):
        lines.append(f"📡 Источник: {esc(d['source'])}")
    if d.get("raw"):
        lines.append(f"📝 <code>{esc(str(d['raw'])[:300])}</code>")
    if ev.user_agent:
        lines.append(f"🧾 UA: <code>{esc(ev.user_agent[:250])}</code>")
    lines.append(f"🕒 {ev.created_at:%d.%m.%Y %H:%M:%S} UTC")
    return "\n".join(lines)


def client_ip(request) -> str:
    from .config import settings

    if settings.trust_proxy:
        cf = request.headers.get("cf-connecting-ip")  # Cloudflare (tunnel or proxy)
        if cf:
            return cf.strip()
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[-1].strip()
    return request.client.host if request.client else ""
