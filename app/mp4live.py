"""Smooth live video: camera RTSP -> ffmpeg remux (no re-encoding) -> fragmented MP4 -> WebSocket -> browser MSE.

For cameras behind an agent, ffmpeg runs on the agent PC (in the camera LAN) and the fMP4 bytes come through the
agent's websocket; for direct cameras ffmpeg runs here. One source per camera is shared by all viewers; a new viewer
gets the init segment and starts at the next keyframe fragment. Plain binary WebSocket: passes Cloudflare fine.
"""
import asyncio
import logging
import secrets
import struct
import time

from fastapi import WebSocket

from .config import settings
from .db import Session
from .models import Camera, Tenant, User

log = logging.getLogger("mp4live")

MP4_OUT = ["-an", "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "200000",
           "pipe:1"]
# Hikvision NVRs put extra (sometimes malformed) SPS/PPS/SEI units inside the stream; Chrome rejects them with
# PIPELINE_ERROR_DECODE. The valid parameter sets from the SDP stay in the init segment (avcC).
FFMPEG_ARGS = ["-map", "0:v:0", "-c:v", "copy", "-bsf:v", "filter_units=remove_types=6|7|8"] + MP4_OUT


def ffmpeg_args(enc: bool, hi: bool) -> list[str]:
    """copy: camera stream as is (zero CPU). enc: clean re-encoded H.264 that every browser decoder accepts
    (some NVR streams are rejected by Chrome's hardware decoder: PIPELINE_ERROR_DECODE)."""
    if not enc:
        return FFMPEG_ARGS
    v = ["-map", "0:v:0", "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-profile:v", "main",
         "-pix_fmt", "yuv420p", "-g", "25", "-bf", "0", "-fps_mode", "passthrough"]
    if hi:
        v += ["-crf", "21", "-maxrate", "6M", "-bufsize", "6M"]
    else:
        v += ["-vf", "scale='min(960,iw)':-2", "-crf", "25", "-maxrate", "1500k", "-bufsize", "1500k"]
    return v + MP4_OUT


def _boxes(buf: bytearray):
    """Yield complete top-level MP4 boxes from buf (consumed in place)."""
    while len(buf) >= 8:
        size, kind = struct.unpack(">I4s", buf[:8])
        hdr = 8
        if size == 1:
            if len(buf) < 16:
                return
            size, hdr = struct.unpack(">Q", buf[8:16])[0], 16
        if size < hdr or len(buf) < size:
            return
        box = bytes(buf[:size])
        del buf[:size]
        yield kind.decode("latin1"), box


def _children(data: bytes, start: int, end: int):
    i = start
    while i + 8 <= end:
        size, kind = struct.unpack(">I4s", data[i:i + 8])
        if size < 8:
            return
        yield kind.decode("latin1"), i, i + size
        i += size


def moof_is_keyframe(moof: bytes) -> bool:
    """True if the fragment starts with a sync sample (so a decoder can start here)."""
    for k, s, e in _children(moof, 8, len(moof)):
        if k != "traf":
            continue
        default_flags = None
        for k2, s2, e2 in _children(moof, s + 8, e):
            fl = int.from_bytes(moof[s2 + 9:s2 + 12], "big")
            if k2 == "tfhd":
                p = s2 + 16  # after version/flags + track_ID
                if fl & 0x01:
                    p += 8
                if fl & 0x02:
                    p += 4
                if fl & 0x08:
                    p += 4
                if fl & 0x10:
                    p += 4
                if fl & 0x20:
                    default_flags = int.from_bytes(moof[p:p + 4], "big")
            elif k2 == "trun":
                p = s2 + 16  # after version/flags + sample_count
                if fl & 0x01:
                    p += 4
                if fl & 0x04:
                    first = int.from_bytes(moof[p:p + 4], "big")
                    return not first & 0x10000
                if fl & 0x400:  # per-sample flags: first entry
                    q = p + (4 if fl & 0x100 else 0) + (4 if fl & 0x200 else 0)
                    return not int.from_bytes(moof[q:q + 4], "big") & 0x10000
                if default_flags is not None:
                    return not default_flags & 0x10000
                return True
    return True


def _hik():
    """The agent module (stdlib only): its Hikvision stream decryption is reused for direct cameras."""
    global _hik_mod
    if _hik_mod is None:
        import importlib.util

        from .main import AGENT_FILE
        spec = importlib.util.spec_from_file_location("camnvr_agent", AGENT_FILE)
        _hik_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_hik_mod)
    return _hik_mod


_hik_mod = None


def fragment_encrypted(frag: bytes) -> bool | None:
    """Look at the first H.264 IDR slice of a fragment: a non-intra slice type there means the camera encrypts the
    video (Hikvision "Stream Encryption"). None when there is no IDR slice to judge by."""
    i = 0
    while i + 8 <= len(frag):
        size, kind = struct.unpack(">I4s", frag[i:i + 8])
        if size < 8:
            return None
        if kind == b"mdat":
            j, end = i + 8, min(i + size, len(frag))
            while j + 5 <= end:
                n = int.from_bytes(frag[j:j + 4], "big")
                if frag[j + 4] & 0x1F == 5:
                    return not _hik()._slice_is_intra(frag[j + 4:j + 4 + min(n, 16)])
                j += 4 + n
            return None
        i += size
    return None


def archive_url(url: str, at: float, seconds: int = 600) -> str | None:
    """RTSP URL that plays the NVR's recording from unix time `at` (Hikvision / Dahua), or None if unknown."""
    import re
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=settings.tz_offset_hours))
    t0 = datetime.fromtimestamp(at, tz)
    t1 = t0 + timedelta(seconds=seconds)
    m = re.search(r"/Streaming/(?:Channels|tracks)/(\d+?)0\d\b", url, re.I)
    if m:  # Hikvision: recordings of the main stream, time on the NVR clock
        f = "%Y%m%dT%H%M%SZ"
        return (url[:m.start()] + f"/Streaming/tracks/{m.group(1)}01?starttime={t0.strftime(f)}&endtime={t1.strftime(f)}")
    m = re.search(r"/cam/realmonitor\?channel=(\d+)", url, re.I)
    if m:  # Dahua
        f = "%Y_%m_%d_%H_%M_%S"
        return (url[:m.start()] + f"/cam/playback?channel={m.group(1)}&subtype=0&starttime={t0.strftime(f)}"
                f"&endtime={t1.strftime(f)}")
    return None


def main_stream(url: str) -> str:
    """Sub stream URL -> main (full quality) stream URL for common vendors."""
    import re

    url = re.sub(r"(/Streaming/(?:Channels|tracks)/\d+?)0[23]\b", r"\g<1>01", url, flags=re.I)
    return re.sub(r"subtype=[12]", "subtype=0", url)


class _Encrypted(Exception):
    pass


class Source:
    def __init__(self, cam: Camera, hi: bool = False, enc: bool = False, archive: str | None = None):
        self.args = ffmpeg_args(enc, hi)
        self.archive = archive
        self.fails = 0
        self.gave_up = 0.0
        self.cam_id, self.agent_id = cam.id, cam.agent_id
        self.url = archive or (main_stream(cam.rtsp_url) if hi else cam.rtsp_url)
        self.key = cam.stream_key or ""
        self.checked = False
        self.init: bytes | None = None
        self.gop: list[tuple[bytes, bool]] = []  # fragments since the last keyframe: a new viewer starts at once
        self.viewers: set[asyncio.Queue] = set()
        self.task: asyncio.Task | None = None
        self.idle_since = time.time()
        self.error = ""
        self.bytes = 0

    async def _feed(self, chunks):
        buf, moof = bytearray(), None
        ftyp = b""
        async for chunk in chunks:
            self.bytes += len(chunk)
            buf += chunk
            for kind, box in _boxes(buf):
                if kind == "ftyp":
                    ftyp = box
                elif kind == "moov":
                    self.init = ftyp + box
                elif kind == "moof":
                    moof = box
                elif kind == "mdat" and moof is not None:
                    frag, key = moof + box, moof_is_keyframe(moof)
                    moof = None
                    if key and not self.checked and not self.key:
                        enc = fragment_encrypted(frag)
                        if enc is not None:
                            self.checked = True
                        if enc:
                            self.error = ("видео зашифровано (Hikvision «Шифрование потока»): укажите код шифрования "
                                          "в настройках камеры или выключите шифрование в NVR")
                            raise _Encrypted()
                    if key:
                        self.gop = [(frag, True)]
                    elif self.gop:
                        self.gop.append((frag, False))
                        if len(self.gop) > 40:  # very long GOP: don't keep it
                            self.gop = []
                    for q in list(self.viewers):
                        if q.qsize() > 60:  # slow viewer: drop it, it will reconnect
                            self.viewers.discard(q)
                            q.put_nowait(None)
                            continue
                        q.put_nowait((frag, key))

    async def _agent_chunks(self):
        from .relay import _waiting, agent_queue

        sid = secrets.token_urlsafe(12)
        fut = asyncio.get_running_loop().create_future()
        _waiting[sid] = fut
        await agent_queue(self.agent_id).put({"type": "mp4", "sid": sid, "url": self.url, "args": self.args,
                                                     "key": self.key})
        try:
            ws: WebSocket = await asyncio.wait_for(fut, 20)
        except asyncio.TimeoutError:
            self.error = "агент не ответил (нужен агент 1.4.0+)"
            return
        finally:
            _waiting.pop(sid, None)
        self._agent_ws = ws
        try:
            while True:
                m = await ws.receive()
                if m["type"] == "websocket.disconnect":
                    break
                if m.get("bytes"):
                    yield m["bytes"]
                elif m.get("text"):
                    self.error = m["text"][:300]
        finally:
            try:
                await ws.close()
            except Exception:
                pass
            getattr(ws, "_relay_done", asyncio.Event()).set()

    async def _local_chunks(self):
        hik = None
        if self.key:  # Hikvision stream encryption: decrypt in a thread, ffmpeg reads clean video from stdin
            hik = await asyncio.to_thread(_hik().HikRTSP, self.url, self.key)
            src = ["-probesize", "65536", "-analyzeduration", "500000", "-f", "mpegts", "-i", "pipe:0"]
        else:
            src = ["-rtsp_transport", "tcp", "-i", self.url]
        p = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-loglevel", "error", *src, *self.args,
            stdin=asyncio.subprocess.PIPE if hik else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        if hik:
            loop = asyncio.get_running_loop()

            def write(d):
                asyncio.run_coroutine_threadsafe(_write(d), loop).result(10)

            async def _write(d):
                p.stdin.write(d)
                await p.stdin.drain()

            def feed():
                try:
                    hik.run(write, lambda: p.returncode is None)
                except Exception as e:
                    self.error = str(e)[:300]
                try:
                    p.kill()
                except Exception:
                    pass

            loop.run_in_executor(None, feed)
        try:
            while data := await p.stdout.read(65536):
                yield data
            err = (await p.stderr.read()).decode(errors="replace").strip().splitlines()
            self.error = err[-1][:300] if err else "ffmpeg остановился"
        finally:
            if p.returncode is None:
                p.kill()

    async def run(self):
        while True:
            self.init = None
            self.gop = []
            got = self.bytes
            try:
                await self._feed(self._agent_chunks() if self.agent_id else self._local_chunks())
            except asyncio.CancelledError:
                raise
            except _Encrypted:
                self.gave_up = time.time()
                for q in list(self.viewers):
                    q.put_nowait(None)
                return
            except Exception as e:
                self.error = str(e)[:300]
            if not self.viewers:
                return
            if self.archive:  # recording played to its end (or failed): tell the viewer, no retries
                if self.bytes > got:
                    self.error = "запись закончилась"
                elif not self.error or "ffmpeg" in self.error:
                    self.error = "в регистраторе нет записи за это время"
                await asyncio.sleep(3.5)  # let the status task deliver the message
                for q in list(self.viewers):
                    q.put_nowait(None)
                return
            # no data at all (e.g. 404 channel): back off, give up after 3 tries instead of looping forever
            self.fails = self.fails + 1 if self.bytes == got else 0
            if self.fails >= 3:
                self.gave_up = time.time()
                for q in list(self.viewers):
                    q.put_nowait(None)
                return
            await asyncio.sleep(2 * self.fails + 1)

    def ensure_running(self):
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self.run())

    def stop(self):
        if self.task and not self.task.done():
            self.task.cancel()
        ws = getattr(self, "_agent_ws", None)
        if ws is not None:
            async def _close():
                try:
                    await ws.close()
                except Exception:
                    pass
            asyncio.create_task(_close())
            getattr(ws, "_relay_done", asyncio.Event()).set()


_sources: dict[tuple, Source] = {}


async def _reaper():
    while True:
        await asyncio.sleep(5)
        for cid, src in list(_sources.items()):
            if not src.viewers and time.time() - src.idle_since > 15:
                src.stop()
                _sources.pop(cid, None)


_reaper_task = None


def register(app):
    @app.websocket("/live/mp4/{cid}")
    async def live_mp4(ws: WebSocket, cid: int):
        global _reaper_task
        uid = ws.scope.get("session", {}).get("uid")
        async with Session() as s:
            user = await s.get(User, uid) if uid else None
            cam = await s.get(Camera, cid)
            tenant = await s.get(Tenant, cam.tenant_id) if cam else None
        if (not user or not cam or not tenant
                or (user.role != "superadmin" and (user.tenant_id != cam.tenant_id or not tenant.is_active))):
            await ws.close(code=4403)
            return
        await ws.accept()
        if _reaper_task is None or _reaper_task.done():
            _reaper_task = asyncio.create_task(_reaper())
        hi = ws.query_params.get("q") == "hi"
        enc = ws.query_params.get("enc") == "1"
        at = ws.query_params.get("at")
        if at:  # archive playback: a private source for this viewer
            try:
                url = archive_url(cam.rtsp_url, float(at))
            except ValueError:
                url = None
            if not url:
                await ws.send_json({"type": "status", "bytes": 0, "dead": True,
                                    "error": "архив поддерживается для Hikvision и Dahua"})
                await ws.close()
                return
            src = Source(cam, True, enc, archive=url)
            sk = None
        else:
            sk = (cid, hi, enc)
            src = None
        if sk:
            src = _sources.get(sk)
        if sk and src and (src.agent_id, src.url, src.key) != (cam.agent_id, main_stream(cam.rtsp_url) if hi else cam.rtsp_url,
                                                        cam.stream_key or ""):
            src.stop()
            src = None
        if sk and not src:
            src = _sources[sk] = Source(cam, hi, enc)
        if time.time() - src.gave_up < 60:  # dead channel: don't hammer the NVR, tell the player right away
            await ws.send_json({"type": "status", "bytes": 0, "error": src.error or "камера не отдаёт поток", "dead": True})
            await ws.close()
            return
        q: asyncio.Queue = asyncio.Queue()
        for item in src.gop:
            q.put_nowait(item)
        src.viewers.add(q)
        src.ensure_running()

        async def status():
            while True:
                await asyncio.sleep(3)
                await ws.send_json({"type": "status", "bytes": src.bytes, "error": src.error})

        async def reader():  # notice the browser closing
            while (await ws.receive())["type"] != "websocket.disconnect":
                pass

        async def writer():
            sent_init = None
            started = False
            while True:
                item = await q.get()
                if item is None:
                    return
                frag, key = item
                if src.init is not None and sent_init is not src.init:
                    await ws.send_bytes(src.init)  # (re)start of the source: new init segment
                    sent_init, started = src.init, False
                if not started and not key:
                    continue  # wait for a keyframe
                started = True
                await ws.send_bytes(frag)

        tasks = [asyncio.create_task(t()) for t in (reader, writer, status)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except Exception:
            pass
        finally:
            for t in tasks:
                t.cancel()
            src.viewers.discard(q)
            if not src.viewers:
                src.idle_since = time.time()
                if src.archive:
                    src.stop()
            try:
                await ws.close()
            except Exception:
                pass
