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


_last_frame: dict[int, tuple] = {}  # camera id -> (thumb of last indexed frame, its time, unindexed file shown now)


def effective_snapshot_interval() -> int:
    """Snapshot interval adapted to the server load (the host may run other services too)."""
    base = settings.snapshot_interval
    try:
        load = os.getloadavg()[0] / (os.cpu_count() or 1)
    except (OSError, AttributeError):
        return base
    return base * 3 if load > 1.2 else base * 2 if load > 0.85 else base


def prepare_snapshot(cam_id: int, full: str) -> bool:
    """Shrink the picture (disk) and tell whether it shows something new. Near-identical frames (empty yard at
    night) are kept only as the current picture: not stored in the archive and not sent to the AI."""
    import time

    from PIL import Image, ImageChops

    try:
        img = Image.open(full)
        img.load()
        if img.width > 1280:
            img = img.resize((1280, round(img.height * 1280 / img.width)))
        img = img.convert("RGB")
        img.save(full, "JPEG", quality=72, optimize=True)
        th = img.resize((64, 36))
    except Exception as e:
        log.debug("snapshot prepare failed: %s", e)
        return True
    prev = _last_frame.get(cam_id)
    t = time.time()
    if prev:
        r, g, b = ImageChops.difference(th, prev[0]).split()
        moved = sum(ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v > 20 else 0)
                    .histogram()[255:])
        if moved < 3 and t - prev[1] < 600:  # fewer than 3 of 64x36 cells changed  # nothing changed (re-index at least every 10 min)
            if prev[2] and prev[2] != full:
                try:
                    os.remove(prev[2])
                except OSError:
                    pass
            _last_frame[cam_id] = (prev[0], prev[1], full)
            return False
    _last_frame[cam_id] = (th, t, None)
    return True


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
    if not await asyncio.to_thread(prepare_snapshot, cam.id, full):
        await session.commit()
        return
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
