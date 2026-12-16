"""Background worker: camera monitoring, snapshots, syslog receiver, subscription reminders, cleanup."""
import asyncio
import logging
from datetime import timedelta

from sqlalchemy import delete, select

from .ai_client import ai
from .config import settings
from .db import Session, init_db
from .ingest import handle_log_line
from .models import Agent, Camera, Event, Snapshot, Tenant, now
from .monitor import (check_camera, cleanup_media, effective_snapshot_interval, grab_snapshot, set_status,
                      snapshot_path, store_snapshot)
from .notify import esc, notify_admins, notify_tenant

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("worker")


async def active_direct_cameras(s):
    rows = (await s.execute(select(Camera, Tenant).join(Tenant, Tenant.id == Camera.tenant_id)
                            .where(Camera.enabled.is_(True), Camera.agent_id.is_(None)))).unique().all()
    return [(c, t) for c, t in rows if t.is_active]


async def monitor_loop():
    sem = asyncio.Semaphore(100)
    while True:
        try:
            async with Session() as s:
                cams = await active_direct_cameras(s)
                async def check(c):
                    async with sem:
                        return c, await check_camera(c)
                results = await asyncio.gather(*(check(c) for c, _ in cams))
                for cam, ok in results:
                    await set_status(s, cam, ok)
                await check_agents(s)
        except Exception:
            log.exception("monitor loop")
        await asyncio.sleep(settings.check_interval)


async def check_agents(s):
    limit = now() - timedelta(seconds=max(180, settings.check_interval * 4))
    for a in (await s.execute(select(Agent).where(Agent.status == "online", Agent.last_seen < limit))).scalars():
        a.status = "offline"
        # its cameras cannot be checked any more: mark unknown (one agent alert, no N camera alerts either way)
        for c in (await s.execute(select(Camera).where(Camera.agent_id == a.id, Camera.status == "online"))).scalars():
            c.status = "unknown"
        s.add(Event(tenant_id=a.tenant_id, kind="agent_offline", severity="critical",
                    title=f"Агент «{a.name}» не на связи"))
        await s.commit()
        await notify_tenant(s, a.tenant_id, f"🔴 <b>Агент «{esc(a.name)}» потерял связь</b>\n"
                                            "Возможно, пропал интернет или электричество на объекте.")


async def snapshot_loop():
    if settings.snapshot_interval <= 0:
        return
    sem = asyncio.Semaphore(4)
    while True:
        try:
            async with Session() as s:
                cams = [(c, t) for c, t in await active_direct_cameras(s) if c.status == "online"]

            async def snap(c, t):
                async with sem:
                    rel, full = snapshot_path(c)
                    if await grab_snapshot(c.rtsp_url, full):
                        async with Session() as s2:
                            cam = await s2.get(Camera, c.id)
                            if cam:
                                await store_snapshot(s2, cam, rel, full, ai, t.ai_enabled)

            await asyncio.gather(*(snap(c, t) for c, t in cams))
        except Exception:
            log.exception("snapshot loop")
        await asyncio.sleep(effective_snapshot_interval())


async def subscription_loop():
    while True:
        try:
            async with Session() as s:
                tenants = (await s.execute(select(Tenant).where(Tenant.is_blocked.is_(False)))).scalars().unique().all()
                soon, expired = [], []
                for t in tenants:
                    left = (t.ends_at - now()).total_seconds() / 86400
                    mark = "expired" if left < 0 else "1d" if left <= 1 else "3d" if left <= 3 else ""
                    if not mark or t.expiry_notice == f"{mark}:{t.ends_at:%Y%m%d}":
                        continue
                    t.expiry_notice = f"{mark}:{t.ends_at:%Y%m%d}"
                    (expired if mark == "expired" else soon).append(t)
                    kind = "пробный период" if t.on_trial else "подписка"
                    if mark == "expired":
                        await notify_tenant(s, t.id, f"⛔️ Ваша {kind} закончилась. Мониторинг камер приостановлен.\n"
                                                     f"Продлите подписку: {settings.public_url}/billing")
                    else:
                        await notify_tenant(s, t.id, f"⏳ Ваша {kind} заканчивается {t.ends_at:%d.%m.%Y} "
                                                     f"(осталось {max(int(left), 0)} дн.).\nПродлить: {settings.public_url}/billing")
                await s.commit()
                if soon or expired:
                    lines = ["📋 <b>Подписки клиентов</b>"]
                    for t in soon:
                        lines.append(f"⏳ {esc(t.name)} {esc(t.phone)} — до {t.ends_at:%d.%m.%Y} "
                                     f"({'пробный' if t.on_trial else (t.plan.name if t.plan else '')})")
                    for t in expired:
                        lines.append(f"⛔️ {esc(t.name)} {esc(t.phone)} — закончилась {t.ends_at:%d.%m.%Y}")
                    lines.append(f"\n{settings.public_url}/admin")
                    await notify_admins("\n".join(lines))
        except Exception:
            log.exception("subscription loop")
        await asyncio.sleep(3600)


async def cleanup_loop():
    while True:
        try:
            await asyncio.to_thread(cleanup_media, settings.snapshot_retention_hours)
            async with Session() as s:
                await s.execute(delete(Snapshot).where(
                    Snapshot.created_at < now() - timedelta(hours=settings.snapshot_retention_hours)))
                await s.execute(delete(Event).where(Event.created_at < now() - timedelta(days=90)))
                await s.commit()
        except Exception:
            log.exception("cleanup")
        await asyncio.sleep(3600)


class SyslogProtocol(asyncio.DatagramProtocol):
    def datagram_received(self, data, addr):
        asyncio.create_task(self.handle(data.decode("utf-8", "ignore"), addr[0]))

    async def handle(self, line, ip):
        try:
            async with Session() as s:
                await handle_log_line(s, ip, line)
        except Exception:
            log.exception("syslog")


async def main():
    await init_db()
    loop = asyncio.get_running_loop()
    await loop.create_datagram_endpoint(SyslogProtocol, local_addr=("0.0.0.0", settings.syslog_port))
    log.info("worker started; syslog on udp/%s", settings.syslog_port)
    await asyncio.gather(monitor_loop(), snapshot_loop(), subscription_loop(), cleanup_loop())


if __name__ == "__main__":
    asyncio.run(main())
