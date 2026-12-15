"""Camera health checks, snapshots and status transitions (shared by worker and agent API)."""
import asyncio
import logging
import os
from datetime import timedelta

from .config import settings
from .models import Camera, Event, Snapshot, now
from .notify import esc, notify_tenant

log = logging.getLogger("monitor")


async def tcp_check(host: str, port: int, timeout: float = 5) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        w.close()
        try:
            await w.wait_closed()
        except Exception:
            pass
        return True
    except Exception:
        return False


async def check_camera(cam: Camera) -> bool:
    if await tcp_check(cam.host, cam.rtsp_port):
        return True
    # some cameras only expose HTTP to the internet
    return bool(cam.http_port) and await tcp_check(cam.host, cam.http_port)


async def grab_snapshot(rtsp_url: str, out_path: str, timeout: int = 20) -> bool:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    cmd = ["ffmpeg", "-loglevel", "error", "-y", "-rtsp_transport", "tcp", "-i", rtsp_url,
           "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "6", out_path]
    try:
        p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                 stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(p.wait(), timeout)
        return p.returncode == 0 and os.path.exists(out_path)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass
        return False


def snapshot_path(cam: Camera) -> tuple[str, str]:
    t = now()
    rel = f"{cam.tenant_id}/{cam.id}/{t:%Y%m%d}/{t:%H%M%S}.jpg"
    return rel, os.path.join(settings.media_dir, rel)


def analyze_tamper(path: str) -> str | None:
    """Cheap image AI: detect covered / blinded / defocused camera."""
    try:
        from PIL import Image, ImageFilter, ImageStat

        img = Image.open(path).convert("L").resize((160, 90))
        st = ImageStat.Stat(img)
        mean, std = st.mean[0], st.stddev[0]
        if mean < 12:
            return "Кадр почти чёрный: камера закрыта или нет ИК-подсветки"
        if mean > 245:
            return "Кадр засвечен: камеру ослепили светом"
        if std < 6:
            return "Однотонный кадр: камеру закрыли или повернули в стену"
        edges = ImageStat.Stat(img.filter(ImageFilter.FIND_EDGES)).mean[0]
        if edges < 2.0:
            return "Картинка размыта: камеру заклеили/запотел объектив"
    except Exception as e:
        log.debug("tamper analysis failed: %s", e)
    return None


async def set_status(session, cam: Camera, online: bool):
    """Apply a check result; emits offline/online events with debounce."""
    t = now()
    if online:
        cam.last_seen = t
        cam.fail_count = 0
        if cam.status != "online":
            was_offline = cam.status == "offline"
            down_since = cam.status_changed
            cam.status, cam.status_changed = "online", t
            if was_offline:
                dur = ""
                if down_since:
                    m = int((t - down_since).total_seconds() // 60)
                    dur = f" (не работала {m // 60} ч {m % 60} мин)" if m >= 60 else f" (не работала {m} мин)"
                session.add(Event(tenant_id=cam.tenant_id, camera_id=cam.id, kind="online", severity="info",
                                  title=f"Камера снова в сети{dur}"))
                await session.commit()
                await notify_tenant(session, cam.tenant_id,
                                    f"✅ <b>Камера снова работает</b>\n📷 {esc(cam.name)}"
                                    f"{' (' + esc(cam.group) + ')' if cam.group else ''}{esc(dur)}")
                return
    else:
        cam.fail_count += 1
        if cam.status != "offline" and cam.fail_count >= settings.offline_after_failures:
            cam.status, cam.status_changed = "offline", t
            session.add(Event(tenant_id=cam.tenant_id, camera_id=cam.id, kind="offline", severity="critical",
                              title="Камера не отвечает"))
            await session.commit()
            last = f"\n🕒 Последний раз на связи: {cam.last_seen:%d.%m %H:%M} UTC" if cam.last_seen else ""
            await notify_tenant(session, cam.tenant_id,
                                f"🔴 <b>Камера не работает</b>\n📷 {esc(cam.name)}"
                                f"{' (' + esc(cam.group) + ')' if cam.group else ''}\n"
                                f"🌐 {esc(cam.host)}:{cam.rtsp_port}{last}")
            return
    await session.commit()


async def store_snapshot(session, cam: Camera, rel: str, full: str, ai_client=None, tenant_ai: bool = False):
    cam.last_snapshot = rel
    snap = Snapshot(tenant_id=cam.tenant_id, camera_id=cam.id, path=rel)
    if ai_client and tenant_ai:
        snap.embedding = await ai_client.embed_image(full)
    session.add(snap)
    await session.commit()
    if settings.ai_tamper_detection:
        reason = analyze_tamper(full)
        if reason:
            from .intel import cooled_down

            if cooled_down((cam.id, "", "tamper")):
                session.add(Event(tenant_id=cam.tenant_id, camera_id=cam.id, kind="tamper", severity="warning",
                                  title=reason))
                await session.commit()
                await notify_tenant(session, cam.tenant_id,
                                    f"🤖 <b>ИИ: проблема с изображением</b>\n📷 {esc(cam.name)}\n{esc(reason)}", photo=full)


def cleanup_media(retention_hours: int):
    limit = (now() - timedelta(hours=retention_hours)).timestamp()
    for root, dirs, files in os.walk(settings.media_dir):
        for f in files:
            p = os.path.join(root, f)
            try:
                if os.path.getmtime(p) < limit:
                    os.remove(p)
            except OSError:
                pass
