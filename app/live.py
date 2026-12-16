"""Live video: RTSP -> browser (MSE over WebSocket) via the bundled go2rtc, behind panel login."""
import asyncio
import hashlib
import logging

import httpx
from fastapi import HTTPException, Request, WebSocket
from fastapi.responses import Response
from sqlalchemy import select
from websockets.asyncio.client import connect

from .config import settings
from .db import Session
from .models import Camera, Tenant, User

log = logging.getLogger("live")


async def ensure_stream(cam: Camera, variant: str = "") -> str:
    """variant "": camera stream as is; "t": H.264 transcode (browser can't play H.265 etc.); "j": MJPEG fallback."""
    src = cam.rtsp_url
    if cam.agent_id:  # camera in a LAN behind an agent: go through the reverse tunnel
        from .relay import relay_port, relay_rtsp_url

        src = relay_rtsp_url(cam, await relay_port(cam))
    name = f"c{cam.id}_{hashlib.sha1(src.encode()).hexdigest()[:8]}"
    _names[cam.id] = name
    async with httpx.AsyncClient(timeout=5) as c:
        async def put(n, sv):
            # PUT replaces a stream and cuts off everyone already watching it: only create missing streams
            if (await c.get(f"{settings.live_url}/api/streams", params={"src": n})).status_code == 200:
                return
            await c.put(f"{settings.live_url}/api/streams", params={"name": n, "src": sv})

        await put(name, src)
        if variant in ("t", "j"):
            vname = f"{name}_{variant}"
            await put(vname, f"ffmpeg:{name}#video={'h264' if variant == 't' else 'mjpeg'}")
            return vname
    return name


_names: dict[int, str] = {}


async def diagnose(cam: Camera) -> dict:
    """Human readable reason why live video may not play (shown on the wall)."""
    import time

    out = {"codec": "", "msg": "", "recv": 0, "send": 0, "consumers": 0, "medias": []}
    name = _names.get(cam.id)
    if name:
        try:
            async with httpx.AsyncClient(timeout=4) as c:
                info = (await c.get(f"{settings.live_url}/api/streams", params={"src": name})).json() or {}
            for p in info.get("producers") or []:
                out["recv"] += int(p.get("bytes_recv") or 0)
                for m in p.get("medias") or []:
                    out["medias"].append(m)
                    if "video" in m:
                        out["codec"] = out["codec"] or m.split(",")[-1].strip()
            for cns in info.get("consumers") or []:
                out["consumers"] += 1
                out["send"] += int(cns.get("bytes_send") or 0)
        except Exception as e:
            out["medias"].append(f"go2rtc: {e}")
    if cam.agent_id:
        from .relay import _last_wait, stats

        st = stats.get(cam.id) or {}
        out["tunnel"] = st.get("bytes", 0)
        if time.time() - _last_wait.get(cam.agent_id, 0) > 90:
            out["msg"] = "Агент не принимает запросы видео. Обновите агент до версии 1.2.1+ и перезапустите его."
        elif st.get("error") == "timeout":
            out["msg"] = "Агент не открыл туннель к камере. Посмотрите строки «[agent] live:» в окне агента."
        elif st.get("opened") and not st.get("bytes") and time.time() - st["opened"] > 8:
            out["msg"] = "Туннель открыт, но камера/NVR не отвечает по RTSP (проверьте порт и путь потока)."
    if not out["msg"] and out["codec"].upper() in ("H265", "HEVC"):
        out["msg"] = ("Камера отдаёт H.265. Если браузер его не умеет, сервер перекодирует видео (нагрузка на CPU). "
                      "Лучше поставить на субпотоке NVR кодек H.264.")
    return out


def register(app):
    @app.get("/live/diag/{cid}")
    async def live_diag(request: Request, cid: int):
        uid = request.session.get("uid")
        async with Session() as s:
            user = await s.get(User, uid) if uid else None
            cam = await s.get(Camera, cid)
        if not user or not cam or (user.role != "superadmin" and user.tenant_id != cam.tenant_id):
            raise HTTPException(404)
        return await diagnose(cam)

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
            name = await ensure_stream(cam, ws.query_params.get("v", ""))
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
