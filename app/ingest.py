"""Turn camera / NVR logs and alarm pushes into security events."""
import json
import re
import socket

from sqlalchemy import or_, select

from .config import settings
from .intel import register_failure, security_event
from .models import Camera
from .vendors import ALARM_TYPES, FAIL_PATTERNS

FAIL_RE = re.compile("|".join(FAIL_PATTERNS), re.I)
IP_RE = re.compile(r"(?<![\d.])((?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3})(?![\d.])")
USER_RE = re.compile(r"(?:user(?:name)?|login|account)\s*[:=]?\s*\[?['\"]?([\w.@-]{1,32})", re.I)


def resolve(host: str) -> str:
    try:
        return socket.gethostbyname(host)
    except Exception:
        return host


async def cameras_for_source(session, src_ip: str, tenant_id: int | None = None) -> list[Camera]:
    q = select(Camera).where(Camera.enabled.is_(True))
    if tenant_id:
        q = q.where(Camera.tenant_id == tenant_id)
    q = q.where(or_(Camera.host == src_ip, Camera.syslog_ip == src_ip))
    cams = list((await session.execute(q)).scalars().unique())
    if not cams and not tenant_id:
        # hosts may be DNS names (DDNS) - resolve them
        for cam in (await session.execute(select(Camera).where(Camera.enabled.is_(True)))).scalars().unique():
            if not cam.host[0].isdigit() and resolve(cam.host) == src_ip:
                cams.append(cam)
    return cams


async def handle_log_line(session, src_ip: str, line: str, tenant_id: int | None = None, source="syslog"):
    if not FAIL_RE.search(line):
        return
    cams = await cameras_for_source(session, src_ip, tenant_id)
    if not cams:
        return
    cam = cams[0]
    ips = [ip for ip in IP_RE.findall(line) if ip != src_ip]
    attacker = ips[0] if ips else ""
    m = USER_RE.search(line)
    username = m.group(1) if m else ""
    n = register_failure(cam.id, attacker or "?")
    details = {"raw": line.strip()[:500], "username": username, "attempts": n}
    if n >= settings.bruteforce_threshold:
        await security_event(session, cam, "bruteforce", "Подбор пароля к камере (brute-force)", ip=attacker,
                             details=details, source=source)
    else:
        await security_event(session, cam, "login_failed", "Неудачная попытка входа в камеру", ip=attacker,
                             severity="warning", details=details, source=source)


def _flatten(obj, out: dict, prefix=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            _flatten(v, out, f"{k}".lower())
    elif isinstance(obj, list):
        for v in obj:
            _flatten(v, out, prefix)
    else:
        out.setdefault(prefix, obj)


def parse_alarm(body: bytes, content_type: str) -> dict:
    """Parse Hikvision ISAPI XML/JSON, Dahua JSON or any key=value payload into a flat dict."""
    text = body.decode("utf-8", "ignore")
    flat: dict = {}
    try:
        _flatten(json.loads(text), flat)
    except Exception:
        for k, v in re.findall(r"<(\w+)>([^<]{1,200})</\1>", text):  # simple XML
            flat.setdefault(k.lower(), v)
        for k, v in re.findall(r"(\w+)=([^&\s;]{1,200})", text):
            flat.setdefault(k.lower(), v)
    flat["_raw"] = text[:500]
    return flat


async def handle_alarm(session, cam: Camera, body: bytes, content_type: str, sender_ip: str):
    d = parse_alarm(body, content_type)
    etype = str(d.get("eventtype") or d.get("code") or d.get("event") or d.get("type") or "").strip()
    state = str(d.get("eventstate") or d.get("action") or "active").lower()
    if state in ("inactive", "stop"):
        return None
    key = etype.lower().replace("_", "").replace(" ", "")
    title, sev = ALARM_TYPES.get(key, (f"Событие камеры: {etype or 'неизвестно'}", "warning"))
    if key in ("videomotion", "vmd", "motion", "heartbeat", ""):
        return None  # motion/heartbeat are not security events
    attacker = str(d.get("remoteip") or d.get("ipaddress") or d.get("sourceip") or "")
    if attacker in (cam.host, sender_ip) and not d.get("remoteip"):
        attacker = ""
    return await security_event(session, cam, "camera_alarm", title, ip=attacker, severity=sev,
                                details={"event": etype, "raw": d["_raw"]}, source="Камера/NVR (HTTP push)")
