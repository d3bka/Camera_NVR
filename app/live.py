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


# ---------- JPEG frames straight from the camera/NVR (Hikvision ISAPI, Dahua CGI) ----------
# The most robust live mode: plain HTTPS requests, works through any proxy/CDN, no ffmpeg/MSE involved.
import re as _re
import time as _time

_frame_clients: dict[int, tuple] = {}   # cam id -> (key, httpx client, working path)
_frame_cache: dict[int, tuple] = {}     # cam id -> (time, jpeg)
_frame_locks: dict[int, asyncio.Lock] = {}


def _picture_paths(cam: Camera) -> list[str]:
    path = cam.rtsp_path or ""
    out = []
    m = _re.search(r"/Streaming/(?:Channels|tracks)/(\d+?)(0[1-3])\b", path, _re.I)
    if m:
        ch = m.group(1)
        out += [f"/ISAPI/Streaming/channels/{ch}02/picture", f"/ISAPI/Streaming/channels/{ch}01/picture",
                f"/Streaming/channels/{ch}01/picture"]
    m = _re.search(r"channel=(\d+)", path)
    if m:
        out.append(f"/cgi-bin/snapshot.cgi?channel={m.group(1)}")
    if not out:
        out = ["/ISAPI/Streaming/channels/101/picture", "/cgi-bin/snapshot.cgi?channel=1", "/snapshot.jpg"]
    return out


async def grab_frame(cam: Camera, hi: bool = False) -> bytes | None:
    now_ = _time.time()
    ck = (cam.id, hi)
    hit = _frame_cache.get(ck)
    if hit and now_ - hit[0] < 0.25:  # several viewers share one request
        return hit[1]
    lock = _frame_locks.setdefault(ck, asyncio.Lock())
    async with lock:
        hit = _frame_cache.get(ck)
        if hit and _time.time() - hit[0] < 0.25:
            return hit[1]
        http_port = cam.http_port or 80
        if cam.agent_id:
            from .relay import relay_port

            base = f"http://127.0.0.1:{await relay_port(cam, http_port)}"
        else:
            base = f"http://{cam.host}:{http_port}"
        key = (base, cam.username, cam.password, cam.rtsp_path)
        entry = _frame_clients.get(ck)
        if not entry or entry[0] != key:
            if entry:
                await entry[1].aclose()
            client = httpx.AsyncClient(auth=httpx.DigestAuth(cam.username, cam.password) if cam.username else None,
                                       timeout=httpx.Timeout(10, connect=25), trust_env=False,
                                       limits=httpx.Limits(max_keepalive_connections=1, max_connections=2))
            entry = _frame_clients[ck] = (key, client, None)
        _, client, good = entry
        paths = [good] if good else _picture_paths(cam)
        if hi and not good:  # full quality picture first (main stream = X01)
            paths = sorted(paths, key=lambda x: 0 if "01/picture" in x else 1)
        for p in paths:
            try:
                r = await client.get(base + p)
            except Exception as e:
                log.info("frame %s %s: %s", cam.id, p, e)
                continue
            if r.status_code == 200 and r.content[:2] == b"\xff\xd8":
                _frame_clients[ck] = (key, client, p)
                _frame_cache[ck] = (_time.time(), r.content)
                return r.content
        if good:  # path stopped working: rediscover next time
            _frame_clients[ck] = (key, client, None)
        return None


def register_frames(app):
    @app.get("/live/frame/{cid}")
    async def live_frame(request: Request, cid: int):
        uid = request.session.get("uid")
        async with Session() as s:
            user = await s.get(User, uid) if uid else None
            cam = await s.get(Camera, cid)
            tenant = await s.get(Tenant, cam.tenant_id) if cam else None
        if (not user or not cam or not tenant
                or (user.role != "superadmin" and (user.tenant_id != cam.tenant_id or not tenant.is_active))):
            raise HTTPException(404)
        img = await grab_frame(cam, request.query_params.get("hi") == "1")
        if not img:
            raise HTTPException(502, "camera did not return a picture")
        return Response(img, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
