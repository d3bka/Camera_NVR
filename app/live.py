"""Live video: RTSP -> browser (MSE over WebSocket) via the bundled go2rtc, behind panel login."""
import asyncio
import hashlib
import logging

import httpx
from fastapi import HTTPException, WebSocket
from fastapi.responses import Response
from sqlalchemy import select
from websockets.asyncio.client import connect

from .config import settings
from .db import Session
from .models import Camera, Tenant, User

log = logging.getLogger("live")


async def ensure_stream(cam: Camera) -> str:
    src = cam.rtsp_url
    if cam.agent_id:  # camera in a LAN behind an agent: go through the reverse tunnel
        from .relay import relay_port, relay_rtsp_url

        src = relay_rtsp_url(cam, await relay_port(cam))
    name = f"c{cam.id}_{hashlib.sha1(src.encode()).hexdigest()[:8]}"
    async with httpx.AsyncClient(timeout=5) as c:
        await c.put(f"{settings.live_url}/api/streams", params={"name": name, "src": src})
    return name


def register(app):
    @app.get("/live/{fname}.js")
    async def live_js(fname: str):
        if fname not in ("video-rtc", "video-stream") or not settings.live_url:
            raise HTTPException(404)
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{settings.live_url}/{fname}.js")
        return Response(r.content, media_type="application/javascript",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.websocket("/live/ws/{cid}")
    async def live_ws(ws: WebSocket, cid: int):
        uid = ws.scope.get("session", {}).get("uid")
        async with Session() as s:
            user = await s.get(User, uid) if uid else None
            cam = await s.get(Camera, cid)
            tenant = await s.get(Tenant, cam.tenant_id) if cam else None
        if (not settings.live_url or not user or not cam or not tenant
                or (user.role != "superadmin" and (user.tenant_id != cam.tenant_id or not tenant.is_active))):
            await ws.close(code=4403)
            return
        await ws.accept()
        try:
            name = await ensure_stream(cam)
            url = settings.live_url.replace("http", "ws", 1) + f"/api/ws?src={name}"
            async with connect(url, max_size=None, open_timeout=10) as up:
                async def client_to_up():
                    while True:
                        msg = await ws.receive()
                        if msg["type"] == "websocket.disconnect":
                            break
                        await up.send(msg.get("text") if msg.get("text") is not None else msg.get("bytes"))

                async def up_to_client():
                    async for m in up:
                        if isinstance(m, bytes):
                            await ws.send_bytes(m)
                        else:
                            await ws.send_text(m)

                tasks = [asyncio.create_task(client_to_up()), asyncio.create_task(up_to_client())]
                _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
        except Exception as e:
            log.info("live ws closed: %s", e)
        finally:
            try:
                await ws.close()
            except Exception:
                pass
