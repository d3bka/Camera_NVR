"""Reverse tunnel for cameras behind an agent (no port forwarding needed).

go2rtc connects to a local TCP port of the web container; for every such connection we ask the agent
(which keeps a long-poll open) to open a WebSocket back to us and connect to the camera's RTSP port in the LAN.
Bytes are then piped TCP <-> WebSocket <-> TCP.
"""
import asyncio
import logging
import secrets
import time

from fastapi import Depends, Request, WebSocket
from sqlalchemy import select

from .config import settings
from .db import Session
from .main import agent_auth, app, db
from .models import Agent, Camera

log = logging.getLogger("relay")

_queues: dict[int, asyncio.Queue] = {}          # agent_id -> pending open requests
_waiting: dict[str, asyncio.Future] = {}        # sid -> future(WebSocket)
_listeners: dict[int, tuple] = {}  # camera_id -> (port, server)
_last_wait: dict[int, float] = {}                # agent_id -> last long-poll time
stats: dict[int, dict] = {}                      # camera_id -> {"opened", "error", "bytes"}


def agent_queue(agent_id: int) -> asyncio.Queue:
    return _queues.setdefault(agent_id, asyncio.Queue())


async def relay_port(cam: Camera, target_port: int | None = None) -> int:
    """Start (once) a local TCP listener that tunnels to a camera port (RTSP by default) via its agent."""
    agent_id, host, port = cam.agent_id, cam.host, target_port or cam.rtsp_port
    key = (agent_id, host, port)
    lk = (cam.id, "rtsp" if target_port is None else "tcp")
    skey = cam.id if target_port is None else f"{cam.id}:{port}"
    if lk in _listeners:
        p, srv, k = _listeners[lk]
        if k == key:
            return p
        srv.close()  # camera was moved to another IP/port/agent: start a fresh listener

    async def on_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        sid = secrets.token_urlsafe(12)
        fut = asyncio.get_running_loop().create_future()
        _waiting[sid] = fut
        await agent_queue(agent_id).put({"type": "tunnel", "sid": sid, "host": host, "port": port})
        try:
            ws: WebSocket = await asyncio.wait_for(fut, 20)
        except asyncio.TimeoutError:
            log.warning("agent %s did not open tunnel for camera %s", agent_id, cam.id)
            stats[skey] = {**stats.get(skey, {}), "error": "timeout", "at": time.time()}
            writer.close()
            return
        finally:
            _waiting.pop(sid, None)
        done = asyncio.get_running_loop().create_future()
        st = stats[skey] = {"opened": time.time(), "error": "", "bytes": 0}

        async def tcp_to_ws():
            try:
                while data := await reader.read(65536):
                    await ws.send_bytes(data)
            except Exception:
                pass
            if not done.done():
                done.set_result(True)

        async def ws_to_tcp():
            try:
                while True:
                    m = await ws.receive()
                    if m["type"] == "websocket.disconnect":
                        break
                    if m.get("bytes"):
                        st["bytes"] += len(m["bytes"])
                        writer.write(m["bytes"])
                        await writer.drain()
            except Exception:
                pass
            if not done.done():
                done.set_result(True)

        t1, t2 = asyncio.create_task(tcp_to_ws()), asyncio.create_task(ws_to_tcp())
        await done
        for t in (t1, t2):
            t.cancel()
        writer.close()
        try:
            await ws.close()
        except Exception:
            pass
        # tell the waiting websocket handler that the pipe is over
        getattr(ws, "_relay_done", asyncio.Event()).set()

    server = await asyncio.start_server(on_conn, "0.0.0.0", 0)
    p = server.sockets[0].getsockname()[1]
    _listeners[lk] = (p, server, key)
    return p


def relay_rtsp_url(cam: Camera, port: int) -> str:
    from urllib.parse import quote

    cred = f"{quote(cam.username, safe='')}:{quote(cam.password, safe='')}@" if cam.username else ""
    return f"rtsp://{cred}{settings.relay_host}:{port}{cam.rtsp_path}"


@app.get("/api/agent/wait")
async def agent_wait(request: Request, s=Depends(db)):
    """Long-poll for the agent: returns tunnel requests instantly, or import jobs, or nothing after ~25 s."""
    a = await agent_auth(request, s)
    aid = a.id
    await s.close()  # don't hold a DB connection during the long-poll
    _last_wait[aid] = time.time()
    q = agent_queue(aid)
    items = []
    try:
        items.append(await asyncio.wait_for(q.get(), 25))
        while not q.empty():
            items.append(q.get_nowait())
    except asyncio.TimeoutError:
        pass
    _last_wait[aid] = time.time()
    return {"items": items}


@app.websocket("/api/agent/stream/{sid}")
async def agent_stream(ws: WebSocket, sid: str):
    tok = ws.headers.get("authorization", "").removeprefix("Bearer ").strip()
    async with Session() as s:
        a = (await s.execute(select(Agent).where(Agent.token == tok))).scalar() if tok else None
    fut = _waiting.get(sid)
    if not a or not fut or fut.done():
        await ws.close(code=4403)
        return
    await ws.accept()
    ev = asyncio.Event()
    ws._relay_done = ev
    fut.set_result(ws)
    await ev.wait()  # keep the handler alive while the pipe runs
