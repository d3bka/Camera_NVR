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

VERSION = "1.0.1"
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


def snapshot(cam):
    ff = shutil.which("ffmpeg")
    if not ff:
        return None
    fd, path = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        subprocess.run([ff, "-loglevel", "error", "-y", "-rtsp_transport", "tcp", "-i", cam["rtsp_url"],
                        "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "6", path],
                       timeout=20, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(path, "rb") as f:
            data = f.read()
        return data or None
    except Exception:
        return None
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def syslog_server(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("0.0.0.0", port))
    except OSError as e:
        print(f"[agent] syslog port {port} busy: {e}")
        return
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default=os.getenv("SERVER", ""))
    ap.add_argument("--token", default=os.getenv("TOKEN", ""))
    ap.add_argument("--syslog-port", type=int, default=int(os.getenv("SYSLOG_PORT", "5514")))
    a = ap.parse_args()
    if not a.server or not a.token:
        sys.exit("usage: camnvr_agent.py --server URL --token TOKEN")
    threading.Thread(target=syslog_server, args=(a.syslog_port,), daemon=True).start()
    threading.Thread(target=log_forwarder, args=(a.server, a.token), daemon=True).start()
    pool = ThreadPoolExecutor(32)
    last_snap = 0.0
    print(f"[agent] v{VERSION} started, server {a.server}; ffmpeg: {bool(shutil.which('ffmpeg'))}")
    while True:
        interval = 30
        try:
            cfg = api(a.server, a.token, "GET", "/api/agent/config")
            interval = int(cfg.get("interval", 30))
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
                        try:
                            api(a.server, a.token, "POST", f"/api/agent/snapshot/{cam['id']}", files=("s.jpg", img))
                        except Exception as e:
                            print(f"[agent] snapshot upload failed: {e}")

                threading.Thread(target=lambda: list(ThreadPoolExecutor(4).map(
                    send, [c for c in cams if c["id"] in online])), daemon=True).start()
        except Exception as e:
            print(f"[agent] error: {e}")
        time.sleep(interval)


if __name__ == "__main__":
    main()
