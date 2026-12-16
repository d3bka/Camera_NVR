#!/usr/bin/env python3
"""Camera NVR local agent. Pure Python 3.9+ standard library (ffmpeg optional, for snapshots).

Runs inside the client's LAN: checks cameras, sends snapshots, receives camera syslog (UDP 5514)
and forwards failed-login lines to the cloud. No port forwarding needed.

    python camnvr_agent.py --server https://nvr.example.com --token AGENT_TOKEN
    (or environment variables SERVER and TOKEN)
"""
import argparse
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

VERSION = "1.4.1"
log_q: "queue.Queue[dict]" = queue.Queue(maxsize=5000)


def api(server, token, method, path, data=None, files=None):
    headers = {"Authorization": f"Bearer {token}", "X-Agent-Version": VERSION,
               "User-Agent": f"CameraNVR-Agent/{VERSION} (+https://github.com/d3bka/Camera_NVR)", "Accept": "application/json"}
    body = None
    if files:
        boundary = uuid.uuid4().hex
        name, content = files
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
                f"Content-Type: image/jpeg\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(server.rstrip("/") + path, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"{}")


def tcp_ok(host, port, timeout=5):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def check(cam):
    return {"id": cam["id"], "online": tcp_ok(cam["host"], cam["rtsp_port"]) or
            (bool(cam.get("http_port")) and tcp_ok(cam["host"], cam["http_port"]))}


FFMPEG = None


def find_ffmpeg(explicit=""):
    """ffmpeg from --ffmpeg / FFMPEG env, PATH, or typical Windows install folders (winget, choco, scoop, C:\\ffmpeg)."""
    import glob

    cands = [explicit, os.getenv("FFMPEG", ""), shutil.which("ffmpeg") or ""]
    if os.name == "nt":
        la, pf = os.getenv("LOCALAPPDATA", ""), os.getenv("ProgramFiles", r"C:\Program Files")
        cands += [os.path.join(la, "Microsoft", "WinGet", "Links", "ffmpeg.exe")]
        cands += sorted(glob.glob(os.path.join(la, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "**", "bin", "ffmpeg.exe"),
                                  recursive=True), reverse=True)
        cands += [os.path.join(pf, "ffmpeg", "bin", "ffmpeg.exe"), r"C:\ffmpeg\bin\ffmpeg.exe",
                  r"C:\ProgramData\chocolatey\bin\ffmpeg.exe",
                  os.path.join(os.path.expanduser("~"), "scoop", "shims", "ffmpeg.exe")]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


_snap_warned: set = set()


def _http_snapshot(cam):
    """JPEG straight from the camera/NVR over HTTP (Hikvision ISAPI, Dahua CGI). Fast and light."""
    from urllib.parse import urlparse, unquote
    u = urlparse(cam["rtsp_url"])
    user, pw = unquote(u.username or ""), unquote(u.password or "")
    path = (u.path or "") + ("?" + u.query if u.query else "")
    ports = [cam.get("http_port")] if cam.get("http_port") else [80]
    urls = []
    m = _re.search(r"/Streaming/(?:Channels|tracks)/(\d+?)(0[1-3])\b", path, _re.I)
    if m:
        ch = m.group(1)
        urls += [f"/ISAPI/Streaming/channels/{ch}01/picture", f"/ISAPI/Streaming/channels/{ch}02/picture",
                 f"/Streaming/channels/{ch}01/picture"]
    m = _re.search(r"channel=(\d+)", path)
    if m:
        urls += [f"/cgi-bin/snapshot.cgi?channel={m.group(1)}"]
    last = ""
    for port in ports:
        base = f"http://{u.hostname}:{port}"
        for p in urls:
            try:
                with _opener(base, user, pw).open(urllib.request.Request(base + p), timeout=10) as r:
                    data = r.read()
                if data[:2] == b"\xff\xd8":
                    return data, ""
                last = f"HTTP {p}: not a JPEG"
            except urllib.error.HTTPError as e:
                last = f"HTTP {p}: {e.code}"
            except Exception as e:
                last = f"HTTP {base}: {e}"
    return None, last


def _ffmpeg_grab(ff, url, transport, path):
    try:
        p = subprocess.run([ff, "-loglevel", "error", "-y", "-rtsp_transport", transport, "-i", url,
                            "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "6", path],
                           timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        return False, "timeout 20s"
    if os.path.getsize(path) > 0:
        return True, ""
    e = p.stderr.decode("utf-8", "ignore").strip().splitlines()[-1:] or ["no output"]
    return False, e[0]


def snapshot(cam):
    img, http_err = _http_snapshot(cam)
    if img:
        return img
    ff = FFMPEG
    errs = [http_err] if http_err else []
    if ff:
        urls = [cam["rtsp_url"]]
        # substream missing/disabled on many NVR channels: fall back to the main stream
        main = _re.sub(r"(/Streaming/(?:Channels|tracks)/\d+?)0[23]\b", r"\g<1>01", cam["rtsp_url"], flags=_re.I)
        main = _re.sub(r"subtype=[12]", "subtype=0", main)
        if main != cam["rtsp_url"]:
            urls.append(main)
        fd, path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        try:
            for url in urls:
                for transport in ("tcp", "udp"):
                    ok, err = _ffmpeg_grab(ff, url, transport, path)
                    if ok:
                        with open(path, "rb") as f:
                            return f.read()
                    errs.append(f"{url.split('@')[-1].split('/', 1)[-1]} {transport}: {err}")
                    if "404" in err or "401" in err:
                        break  # same answer over UDP
        except Exception as e:
            errs.append(str(e))
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    if cam["id"] not in _snap_warned:
        _snap_warned.add(cam["id"])
        safe = cam["rtsp_url"].split("@")[-1]
        print(f"[agent] snapshot failed for '{cam['name']}' (rtsp://{safe}):\n         " + "\n         ".join(errs))
    return None


def syslog_server(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    for attempt in range(10):  # after auto-update the old process may still hold the port for a moment
        try:
            s.bind(("0.0.0.0", port))
            break
        except OSError as e:
            if attempt == 9:
                print(f"[agent] syslog port {port} busy: {e}")
                return
            time.sleep(1)
    print(f"[agent] syslog listening on udp/{port}")
    while True:
        data, addr = s.recvfrom(8192)
        try:
            log_q.put_nowait({"src": addr[0], "line": data.decode("utf-8", "ignore")})
        except queue.Full:
            pass


def log_forwarder(server, token):
    while True:
        batch = [log_q.get()]
        time.sleep(2)
        while not log_q.empty() and len(batch) < 500:
            batch.append(log_q.get_nowait())
        try:
            api(server, token, "POST", "/api/agent/logs", {"lines": batch})
        except Exception as e:
            print(f"[agent] log forward failed: {e}")


# ---------------------------------------------------------------- NVR channel discovery (also used by the server)
import base64 as _b64
import datetime as _dt
import hashlib as _hl
import re as _re
import urllib.error
from urllib.parse import urlparse as _urlparse


def _opener(base, user, pw):
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, base, user, pw)
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr),
                                       urllib.request.HTTPBasicAuthHandler(mgr),
                                       urllib.request.HTTPSHandler(context=ctx),
                                       urllib.request.ProxyHandler({}))


def _get(base, path, user, pw, data=None, headers=None):
    req = urllib.request.Request(base + path, data=data, headers=headers or {})
    with _opener(base, user, pw).open(req, timeout=10) as r:
        return r.read().decode("utf-8", "ignore")


def _tags(xml, tag):
    return _re.findall(rf"<(?:\w+:)?{tag}[^>]*>(.*?)</(?:\w+:)?{tag}>", xml, _re.S)


def _hikvision(base, user, pw):
    out = []
    try:
        xml = _get(base, "/ISAPI/ContentMgmt/InputProxy/channels", user, pw)
        online = {}
        try:
            st = _get(base, "/ISAPI/ContentMgmt/InputProxy/channels/status", user, pw)
            for blk in _tags(st, "InputProxyChannelStatus"):
                i = _tags(blk, "id")
                o = _tags(blk, "online")
                if i:
                    online[i[0]] = (o[0].strip() == "true") if o else None
        except Exception:
            pass
        for blk in _tags(xml, "InputProxyChannel"):
            i, n = _tags(blk, "id"), _tags(blk, "name")
            if i:
                ch = int(i[0])
                out.append({"ch": ch, "name": (n[0] if n else "") or f"Канал {ch}",
                            "rtsp_path": f"/Streaming/Channels/{ch}02", "online": online.get(i[0])})
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise PermissionError("Неверный логин или пароль NVR")
    except Exception:
        pass
    if not out:  # DVR analog inputs or a single camera
        xml = _get(base, "/ISAPI/System/Video/inputs/channels", user, pw)
        for blk in _tags(xml, "VideoInputChannel"):
            i, n = _tags(blk, "id"), _tags(blk, "name")
            if i:
                ch = int(i[0])
                out.append({"ch": ch, "name": (n[0] if n else "") or f"Канал {ch}",
                            "rtsp_path": f"/Streaming/Channels/{ch}02", "online": None})
    return out


def _dahua(base, user, pw):
    try:
        txt = _get(base, "/cgi-bin/configManager.cgi?action=getConfig&name=ChannelTitle", user, pw)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise PermissionError("Неверный логин или пароль NVR")
        raise
    out = []
    for idx, name in _re.findall(r"ChannelTitle\[(\d+)\]\.Name=(.*)", txt):
        ch = int(idx) + 1
        out.append({"ch": ch, "name": name.strip() or f"Канал {ch}",
                    "rtsp_path": f"/cam/realmonitor?channel={ch}&subtype=1", "online": None})
    return out


def _wsse(user, pw):
    nonce = os.urandom(16)
    created = _dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")
    digest = _b64.b64encode(_hl.sha1(nonce + created.encode() + pw.encode()).digest()).decode()
    return ('<s:Header><Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
            f'<UsernameToken><Username>{user}</Username><Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest}</Password>'
            f'<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">{_b64.b64encode(nonce).decode()}</Nonce>'
            f'<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">{created}</Created></UsernameToken></Security></s:Header>')


def _soap(url, user, pw, body):
    env = ('<?xml version="1.0" encoding="UTF-8"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
           'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" xmlns:tt="http://www.onvif.org/ver10/schema">'
           f'{_wsse(user, pw)}<s:Body>{body}</s:Body></s:Envelope>')
    req = urllib.request.Request(url, data=env.encode(), headers={"Content-Type": "application/soap+xml; charset=utf-8"})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as r:
            return r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "ignore")
        if e.code in (400, 401) and ("NotAuthorized" in txt or e.code == 401):
            raise PermissionError("ONVIF: неверный логин или пароль (или ONVIF-пользователь не создан)")
        raise


def _onvif(base, user, pw):
    url = base + "/onvif/media_service"
    try:
        xml = _soap(url, user, pw, "<trt:GetProfiles/>")
    except urllib.error.HTTPError:
        url = base + "/onvif/Media"
        xml = _soap(url, user, pw, "<trt:GetProfiles/>")
    by_src = {}
    for m in _re.finditer(r"<(?:\w+:)?Profiles[^>]*token=\"([^\"]+)\"[^>]*>(.*?)</(?:\w+:)?Profiles>", xml, _re.S):
        token, blk = m.group(1), m.group(2)
        src = _tags(blk, "SourceToken")
        name = _tags(blk, "Name")
        by_src.setdefault(src[0] if src else token, []).append((token, name[0] if name else token))
    out = []
    for n, (src, profs) in enumerate(by_src.items(), 1):
        token, pname = profs[1] if len(profs) > 1 else profs[0]  # prefer sub stream
        r = _soap(url, user, pw, '<trt:GetStreamUri><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream>'
                                 '<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>'
                                 f'<trt:ProfileToken>{token}</trt:ProfileToken></trt:GetStreamUri>')
        uri = (_tags(r, "Uri") or [""])[0].replace("&amp;", "&")
        if not uri:
            continue
        p = _urlparse(uri)
        out.append({"ch": n, "name": f"Канал {n}", "rtsp_path": p.path + (("?" + p.query) if p.query else ""),
                    "online": None, "rtsp_port": p.port or 554})
    return out


def discover_channels(host, http_port=80, user="admin", pw="", vendor="auto"):
    """Return list of channels [{ch, name, rtsp_path, online}] of an NVR / DVR / camera."""
    scheme = "https" if int(http_port) == 443 else "http"
    base = f"{scheme}://{host}:{http_port}"
    order = {"hikvision": [_hikvision], "dahua": [_dahua], "onvif": [_onvif]}.get(
        vendor, [_hikvision, _dahua, _onvif])
    errors = []
    for fn in order:
        try:
            res = fn(base, user, pw)
            if res:
                return {"ok": True, "vendor": fn.__name__.strip("_"), "channels": res}
        except PermissionError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            errors.append(f"{fn.__name__.strip('_')}: {e}")
    return {"ok": False, "error": "Не удалось получить список каналов. " + "; ".join(errors)[:300]}


# ---------------------------------------------------------------- live video tunnel (minimal WebSocket client, stdlib only)
import struct as _struct


class _WS:
    def __init__(self, url, headers):
        import ssl
        u = _urlparse(url)
        secure = u.scheme in ("wss", "https")
        port = u.port or (443 if secure else 80)
        sock = socket.create_connection((u.hostname, port), timeout=20)
        if secure:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
        key = _b64.b64encode(os.urandom(16)).decode()
        path = u.path + ("?" + u.query if u.query else "")
        hdr = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n{hdr}\r\n").encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(1024)
            if not chunk:
                raise ConnectionError("websocket handshake failed")
            resp += chunk
        if b" 101 " not in resp.split(b"\r\n", 1)[0]:
            raise ConnectionError("websocket rejected: " + resp.split(b"\r\n", 1)[0].decode(errors="ignore"))
        self.buf = resp.split(b"\r\n\r\n", 1)[1]
        sock.settimeout(None)
        self.sock = sock
        self.lock = threading.Lock()

    def send(self, data: bytes, opcode=2):
        n = len(data)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + _struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + _struct.pack(">Q", n)
        mask = os.urandom(4)
        if n:
            m = (mask * (n // 4 + 1))[:n]
            data = (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")
        with self.lock:
            self.sock.sendall(head + mask + data)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        while True:
            b1, b2 = self._read(2)
            op, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = _struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = _struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                m = (mask * (n // 4 + 1))[:n]
                data = (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")
            if op == 8:
                raise ConnectionError("closed")
            if op == 9:  # ping (uvicorn sends one every 20 s): answer and return, never block waiting for data
                self.send(data, 10)
                return b""
            if op in (0, 1, 2):
                return data
            return b""  # pong / unknown control frame

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


_live_ok = set()


def open_tunnel(server, token, item):
    """Connect camera RTSP (LAN) <-> server websocket for live video."""
    try:
        cam = socket.create_connection((item["host"], int(item["port"])), timeout=10)
        cam.settimeout(None)
    except OSError as e:
        print(f"[agent] live: camera {item['host']}:{item['port']} unreachable: {e}")
        return
    url = server.rstrip("/").replace("https://", "wss://").replace("http://", "ws://") + f"/api/agent/stream/{item['sid']}"
    try:
        ws = _WS(url, {"Authorization": f"Bearer {token}", "User-Agent": f"CameraNVR-Agent/{VERSION}"})
    except Exception as e:
        print(f"[agent] live: tunnel failed: {e}")
        cam.close()
        return

    # One thread for both directions: an SSL socket must not be read and written from two threads at once
    # (that silently stalls wss:// tunnels on Windows).
    import select
    try:
        while True:
            if not ws.buf and not (hasattr(ws.sock, "pending") and ws.sock.pending()):
                r, _, _ = select.select([cam, ws.sock], [], [], 60)
                if not r:
                    continue
            else:
                r = [ws.sock]
            if cam in r:
                d = cam.recv(65536)
                if not d:
                    break
                ws.send(d)
            if ws.sock in r:
                d = ws.recv()
                if d:
                    cam.sendall(d)
    except Exception:
        pass
    ws.close()
    cam.close()


def open_mp4(server, token, item):
    """Live video: ffmpeg remuxes camera RTSP to fragmented MP4 (no re-encoding), we stream it to the server."""
    import select
    url = server.rstrip("/").replace("https://", "wss://").replace("http://", "ws://") + f"/api/agent/stream/{item['sid']}"
    try:
        ws = _WS(url, {"Authorization": f"Bearer {token}", "User-Agent": f"CameraNVR-Agent/{VERSION}"})
    except Exception as e:
        print(f"[agent] live: tunnel failed: {e}")
        return
    if not FFMPEG:
        ws.send("на ПК агента нет ffmpeg".encode(), 1)
        ws.close()
        return
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-i", item["url"]] + item["args"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
    q = queue.Queue(maxsize=200)

    def pump():  # pipes can't be select()ed on Windows: read in a thread, send from the main loop only
        while True:
            d = p.stdout.read1(65536) if hasattr(p.stdout, "read1") else p.stdout.read(65536)
            q.put(d)
            if not d:
                return

    threading.Thread(target=pump, daemon=True).start()
    safe = item["url"].split("@")[-1].replace("rtsp://", "")
    print(f"[agent] live video started: rtsp://{safe}")
    try:
        while True:
            r, _, _ = select.select([ws.sock], [], [], 0.02)
            if r or ws.buf or (hasattr(ws.sock, "pending") and ws.sock.pending()):
                ws.recv()  # server closes when nobody watches -> raises
            while not q.empty():
                d = q.get_nowait()
                if not d:
                    err = p.stderr.read().decode("utf-8", "replace").strip().splitlines()
                    ws.send(("ffmpeg: " + (err[-1] if err else "поток закончился")).encode(), 1)
                    raise EOFError
                ws.send(d)
    except Exception:
        pass
    try:
        p.kill()
    except Exception:
        pass
    ws.close()
    print(f"[agent] live video stopped: rtsp://{safe}")


def tunnel_waiter(server, token):
    while True:
        try:
            for item in api(server, token, "GET", "/api/agent/wait").get("items", []):
                if item.get("type") == "tunnel":
                    threading.Thread(target=open_tunnel, args=(server, token, item), daemon=True).start()
                elif item.get("type") == "mp4":
                    threading.Thread(target=open_mp4, args=(server, token, item), daemon=True).start()
        except Exception as e:
            print(f"[agent] wait error: {e}")
            time.sleep(5)


def _vt(v):
    try:
        return tuple(int(x) for x in v.split("."))
    except ValueError:
        return (0,)


def self_update(server, token, new_version):
    """Download the newer agent from our own server, check it, replace this file and restart."""
    try:
        req = urllib.request.Request(server.rstrip("/") + "/agent/download", headers={
            "Authorization": f"Bearer {token}", "User-Agent": f"CameraNVR-Agent/{VERSION}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            code = r.read()
        compile(code, "camnvr_agent.py", "exec")  # never install a broken/truncated file
        if f'VERSION = "{new_version}"'.encode() not in code:
            raise ValueError("unexpected version in downloaded file")
        me = os.path.abspath(__file__)
        tmp = me + ".new"
        with open(tmp, "wb") as f:
            f.write(code)
        os.replace(tmp, me)
    except Exception as e:
        print(f"[agent] auto-update to {new_version} failed: {e}")
        return False
    print(f"[agent] updated {VERSION} -> {new_version}, restarting…")
    args = [sys.executable, os.path.abspath(__file__)] + sys.argv[1:]
    if os.name == "nt":
        subprocess.Popen(args, creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        os._exit(0)
    os.execv(sys.executable, args)


def _rtsp_probe(url, seconds=6):
    """Do what go2rtc does: DESCRIBE/SETUP/PLAY over TCP and count received video bytes."""
    from urllib.parse import urlparse, unquote
    u = urlparse(url)
    user, pw = unquote(u.username or ""), unquote(u.password or "")
    clean = f"rtsp://{u.hostname}:{u.port or 554}{u.path}" + (f"?{u.query}" if u.query else "")
    sock = socket.create_connection((u.hostname, u.port or 554), timeout=8)
    sock.settimeout(8)
    st = {"cseq": 0, "auth": None, "buf": b""}

    def req(method, uri, extra=""):
        for _ in range(2):
            st["cseq"] += 1
            hdr = f"{method} {uri} RTSP/1.0\r\nCSeq: {st['cseq']}\r\nUser-Agent: CameraNVR-Agent\r\n{extra}"
            if st["auth"]:
                realm, nonce = st["auth"]
                ha1 = _hl.md5(f"{user}:{realm}:{pw}".encode()).hexdigest()
                ha2 = _hl.md5(f"{method}:{uri}".encode()).hexdigest()
                resp = _hl.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
                hdr += (f'Authorization: Digest username="{user}", realm="{realm}", nonce="{nonce}", '
                        f'uri="{uri}", response="{resp}"\r\n')
            sock.sendall((hdr + "\r\n").encode())
            while b"\r\n\r\n" not in st["buf"]:
                d = sock.recv(65536)
                if not d:
                    raise ConnectionError("connection closed by NVR")
                st["buf"] += d
            head, st["buf"] = st["buf"].split(b"\r\n\r\n", 1)
            head = head.decode("utf-8", "replace")
            m = _re.search(r"Content-Length:\s*(\d+)", head, _re.I)
            n = int(m.group(1)) if m else 0
            while len(st["buf"]) < n:
                st["buf"] += sock.recv(65536)
            body, st["buf"] = st["buf"][:n].decode("utf-8", "replace"), st["buf"][n:]
            code = int(head.split(" ", 2)[1])
            if code == 401 and not st["auth"]:
                m = _re.search(r'Digest\s+realm="([^"]*)".*?nonce="([^"]*)"', head, _re.I | _re.S)
                if not m:
                    if "Basic" in head:
                        st["auth"] = None
                        extra += "Authorization: Basic " + _b64.b64encode(f"{user}:{pw}".encode()).decode() + "\r\n"
                        continue
                    return code, head, body
                st["auth"] = (m.group(1), m.group(2))
                continue
            return code, head, body
        return code, head, body

    code, head, sdp = req("DESCRIBE", clean, "Accept: application/sdp\r\n")
    if code != 200:
        return f"DESCRIBE -> {code} ({head.splitlines()[0]})"
    vid = sdp.split("m=video", 1)
    if len(vid) < 2:
        return "в потоке нет видео (SDP без m=video)"
    codec = (_re.search(r"a=rtpmap:\d+\s+([\w.-]+)/", vid[1]) or [None, "?"])[1]
    ctrl = (_re.search(r"a=control:(\S+)", vid[1]) or [None, ""])[1]
    base = (_re.search(r"Content-Base:\s*(\S+)", head, _re.I) or [None, clean.rstrip("/") + "/"])[1]
    track = ctrl if ctrl.startswith("rtsp://") else base.rstrip("/") + "/" + ctrl.lstrip("/") if ctrl and ctrl != "*" else base
    code, head, _ = req("SETUP", track, "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
    if code != 200:
        return f"codec {codec}; SETUP -> {code}"
    sess = (_re.search(r"Session:\s*([^;\r\n]+)", head, _re.I) or [None, ""])[1]
    code, head, _ = req("PLAY", clean, f"Session: {sess}\r\nRange: npt=0.000-\r\n")
    if code != 200:
        return f"codec {codec}; PLAY -> {code}"
    got, t0 = len(st["buf"]), time.time()
    try:
        while time.time() - t0 < seconds:
            d = sock.recv(65536)
            if not d:
                break
            got += len(d)
    except socket.timeout:
        pass
    sock.close()
    return f"codec {codec}; видео за {seconds}с: {got // 1024} КБ" + ("" if got > 10240 else "  <-- ПОТОК НЕ ИДЁТ")


def run_diag(a):
    print(f"[diag] agent v{VERSION}, python {sys.version.split()[0]}, ffmpeg: {FFMPEG or 'нет'}")
    try:
        cfg = api(a.server, a.token, "GET", "/api/agent/config")
        print(f"[diag] server OK, cameras: {len(cfg.get('cameras', []))}, server agent version: {cfg.get('agent_version', '?')}")
    except Exception as e:
        print(f"[diag] server API FAILED: {e}")
        return
    url = a.server.rstrip("/").replace("https://", "wss://").replace("http://", "ws://") + "/api/agent/stream/diag"
    try:
        _WS(url, {"Authorization": f"Bearer {a.token}", "User-Agent": f"CameraNVR-Agent/{VERSION}"}).close()
        print("[diag] websocket: accepted (unexpected)")
    except Exception as e:
        ok = "403" in str(e)
        print(f"[diag] websocket to server: {'OK (сервер отвечает)' if ok else 'FAILED: ' + str(e)}")
    for cam in cfg.get("cameras", []):
        safe = cam["rtsp_url"].split("@")[-1]
        try:
            res = _rtsp_probe(cam["rtsp_url"])
        except Exception as e:
            res = f"ОШИБКА: {e}"
        print(f"[diag] {cam['name'][:24]:24} {safe}: {res}")
    print("[diag] готово. Скопируйте весь вывод и отправьте.")


TASK = "CameraNVR-Agent"


def install_autostart(a):
    """Windows: run the agent in background at every boot (or logon), restart-proof. Linux: print a systemd unit."""
    me = os.path.abspath(__file__)
    args = f'"{me}" --server {a.server} --token {a.token} --log'
    if FFMPEG:
        args += f' --ffmpeg "{FFMPEG}"'
    if os.name != "nt":
        print(f"""[Unit]
Description=Camera NVR agent
After=network-online.target
[Service]
ExecStart={sys.executable} {args}
Restart=always
RestartSec=10
[Install]
WantedBy=multi-user.target
# save as /etc/systemd/system/camnvr-agent.service, then: systemctl enable --now camnvr-agent""")
        return
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    tr = f'"{pyw}" {args}'
    launcher = os.path.join(os.path.dirname(me), "camnvr_agent_run.cmd")  # schtasks /TR is limited to 261 chars
    with open(launcher, "w", encoding="utf-8") as f:
        f.write(f"@{tr}\n")
    r = subprocess.run(["schtasks", "/Create", "/F", "/TN", TASK, "/SC", "ONSTART", "/RU", "SYSTEM", "/RL", "HIGHEST",
                        "/TR", f'"{launcher}"'], capture_output=True)  # bytes: console codepage (cp866/cp1251) varies
    if r.returncode == 0:
        subprocess.run(["schtasks", "/Run", "/TN", TASK], capture_output=True)
        print(f"[agent] autostart installed: task '{TASK}' runs at every boot (even without login).")
    else:
        err = (r.stderr or r.stdout or b"").decode("cp866" if os.name == "nt" else "utf-8", "replace").strip()
        print(f"[agent] scheduled task not created: {err}")
        startup = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup")
        with open(os.path.join(startup, "camnvr_agent.cmd"), "w", encoding="utf-8") as f:
            f.write(f'@start "" {tr}\n')
        subprocess.Popen(f'start "" {tr}', shell=True)
        print("[agent] no admin rights: autostart added to the Startup folder (starts when this user logs in).")
        print("        For start at boot without login run PowerShell as Administrator and repeat --install.")
    print(f"[agent] it is running in background now; log file: {os.path.join(os.path.dirname(me), 'camnvr_agent.log')}")
    print("[agent] you can close this window. To remove: py camnvr_agent.py --uninstall")


def uninstall_autostart():
    if os.name == "nt":
        subprocess.run(["schtasks", "/End", "/TN", TASK], capture_output=True)
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", TASK], capture_output=True)
        p = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup\camnvr_agent.cmd")
        if os.path.exists(p):
            os.remove(p)
    print("[agent] autostart removed (stop a running background agent in Task Manager: pythonw.exe)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default=os.getenv("SERVER", ""))
    ap.add_argument("--token", default=os.getenv("TOKEN", ""))
    ap.add_argument("--ffmpeg", default="", help="path to ffmpeg(.exe) if it is not found automatically")
    ap.add_argument("--syslog-port", type=int, default=int(os.getenv("SYSLOG_PORT", "5514")))
    ap.add_argument("--install", action="store_true", help="autostart in background (Windows task / systemd unit)")
    ap.add_argument("--uninstall", action="store_true", help="remove autostart")
    ap.add_argument("--log", action="store_true", help="write output to camnvr_agent.log next to this file")
    ap.add_argument("--diag", action="store_true", help="check server, websocket and RTSP of every camera, then exit")
    ap.add_argument("--no-update", action="store_true", help="do not auto-update from the server")
    a = ap.parse_args()
    if a.uninstall:
        return uninstall_autostart()
    if not a.server or not a.token:
        sys.exit("usage: camnvr_agent.py --server URL --token TOKEN [--install]")
    if a.log or sys.stdout is None:
        lp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "camnvr_agent.log")
        try:
            if os.path.getsize(lp) > 5_000_000:
                os.replace(lp, lp + ".1")
        except OSError:
            pass
        sys.stdout = sys.stderr = open(lp, "a", encoding="utf-8", buffering=1)
    global FFMPEG
    FFMPEG = find_ffmpeg(a.ffmpeg)
    if a.install:
        return install_autostart(a)
    if a.diag:
        return run_diag(a)
    threading.Thread(target=syslog_server, args=(a.syslog_port,), daemon=True).start()
    threading.Thread(target=log_forwarder, args=(a.server, a.token), daemon=True).start()
    def job_poller():  # quick reaction to "import channels from NVR" requests
        while True:
            try:
                for job in api(a.server, a.token, "GET", "/api/agent/jobs").get("jobs", []):
                    p = job["params"]
                    res = discover_channels(p["host"], p.get("http_port", 80), p.get("username", ""),
                                            p.get("password", ""), p.get("vendor", "auto"))
                    api(a.server, a.token, "POST", f"/api/agent/job/{job['id']}", res)
            except Exception as e:
                print(f"[agent] job error: {e}")
            time.sleep(4)

    threading.Thread(target=job_poller, daemon=True).start()
    threading.Thread(target=tunnel_waiter, args=(a.server, a.token), daemon=True).start()
    pool = ThreadPoolExecutor(32)
    last_snap = 0.0
    print(f"[agent] v{VERSION} started, server {a.server}; ffmpeg: {FFMPEG or 'НЕ НАЙДЕН — кадров не будет (укажите --ffmpeg путь)'}")
    while True:
        interval = 30
        try:
            cfg = api(a.server, a.token, "GET", "/api/agent/config")
            interval = int(cfg.get("interval", 30))
            nv = cfg.get("agent_version", "")
            if nv and not a.no_update and _vt(nv) > _vt(VERSION):
                self_update(a.server, a.token, nv)
            cams = cfg.get("cameras", [])
            results = list(pool.map(check, cams))
            api(a.server, a.token, "POST", "/api/agent/report", {"results": results})
            off = sum(not r["online"] for r in results)
            print(f"[agent] {len(cams)} cameras, offline {off}")
            snap_iv = int(cfg.get("snapshot_interval", 120))
            if snap_iv > 0 and time.time() - last_snap > snap_iv:
                last_snap = time.time()
                online = {r["id"] for r in results if r["online"]}

                def send(cam):
                    img = snapshot(cam)
                    if img:
                        _snap_warned.discard(cam["id"])
                        try:
                            api(a.server, a.token, "POST", f"/api/agent/snapshot/{cam['id']}", files=("s.jpg", img))
                            return True
                        except Exception as e:
                            print(f"[agent] snapshot upload failed: {e}")
                    return False

                def snap_all(batch):
                    ok = sum(1 for r in ThreadPoolExecutor(2).map(send, batch) if r)
                    print(f"[agent] snapshots sent: {ok}/{len(batch)}")

                threading.Thread(target=snap_all, args=([c for c in cams if c["id"] in online],), daemon=True).start()
        except Exception as e:
            print(f"[agent] error: {e}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
