"""Import cameras from an NVR / DVR: list its channels (Hikvision ISAPI, Dahua CGI, ONVIF) and add them."""
import asyncio
from datetime import timedelta

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, select

from agent.agent import discover_channels

from .main import agent_auth, app, client_user, db, flash, render
from .models import Agent, Camera, ImportJob, now

VENDOR_FOR_SAVE = {"hikvision": "hikvision", "dahua": "dahua", "onvif": "generic"}


@app.get("/cameras/import", response_class=HTMLResponse)
async def import_form(request: Request, user=Depends(client_user), s=Depends(db)):
    agents = (await s.execute(select(Agent).where(Agent.tenant_id == user.tenant_id))).scalars().all()
    return render(request, "import.html", user=user, agents=agents, job=None)


@app.post("/cameras/import/scan")
async def import_scan(request: Request, user=Depends(client_user), s=Depends(db)):
    f = await request.form()
    params = {k: (f.get(k) or "").strip() for k in ("host", "username", "password", "vendor", "group", "stream_key")}
    params["http_port"] = int(f.get("http_port") or 80)
    params["rtsp_port"] = int(f.get("rtsp_port") or 554)
    if not params["host"]:
        flash(request, "Укажите IP регистратора", "err")
        return RedirectResponse("/cameras/import", 303)
    agent_id = int(f["agent_id"]) if f.get("agent_id") else None
    if agent_id:
        a = await s.get(Agent, agent_id)
        if not a or a.tenant_id != user.tenant_id:
            agent_id = None
    job = ImportJob(tenant_id=user.tenant_id, agent_id=agent_id, params=params)
    if not agent_id:
        job.result = await asyncio.to_thread(discover_channels, params["host"], params["http_port"],
                                             params["username"], params["password"], params["vendor"] or "auto")
        job.status = "done"
    s.add(job)
    await s.commit()
    return RedirectResponse(f"/cameras/import/{job.id}", 303)


async def own_job(s, user, jid) -> ImportJob:
    job = await s.get(ImportJob, jid)
    if not job or job.tenant_id != user.tenant_id:
        raise HTTPException(404)
    return job


@app.get("/cameras/import/{jid}", response_class=HTMLResponse)
async def import_result(request: Request, jid: int, user=Depends(client_user), s=Depends(db)):
    job = await own_job(s, user, jid)
    existing = set((await s.execute(select(Camera.rtsp_path).where(
        Camera.tenant_id == user.tenant_id, Camera.host == job.params.get("host")))).scalars())
    count = (await s.execute(select(func.count(Camera.id)).where(Camera.tenant_id == user.tenant_id))).scalar()
    timeout = job.status != "done" and job.created_at < now() - timedelta(seconds=90)
    return render(request, "import.html", user=user, job=job, existing=existing, count=count, timeout=timeout,
                  agents=[])


@app.post("/cameras/import/{jid}/save")
async def import_save(request: Request, jid: int, user=Depends(client_user), s=Depends(db)):
    job = await own_job(s, user, jid)
    f = await request.form()
    chans = {str(c["ch"]): c for c in (job.result or {}).get("channels", [])}
    picked = [c for c in f.getlist("ch") if c in chans]
    count = (await s.execute(select(func.count(Camera.id)).where(Camera.tenant_id == user.tenant_id))).scalar()
    limit = user.tenant.max_cameras
    if count + len(picked) > limit:
        flash(request, f"Лимит тарифа {limit} камер: можно добавить ещё {max(limit - count, 0)}.", "err")
        return RedirectResponse(f"/cameras/import/{jid}", 303)
    p = job.params
    vendor = VENDOR_FOR_SAVE.get((job.result or {}).get("vendor", ""), "generic")
    for key in picked:
        c = chans[key]
        s.add(Camera(tenant_id=user.tenant_id, name=(f.get(f"name_{key}") or c["name"])[:128],
                     group=p.get("group") or p["host"], host=p["host"], rtsp_port=c.get("rtsp_port") or p["rtsp_port"],
                     http_port=p["http_port"], rtsp_path=c["rtsp_path"], username=p["username"],
                     password=p["password"], vendor=vendor, agent_id=job.agent_id,
                     stream_key=(p.get("stream_key") or "")[:64]))
    job.params = {**p, "password": "", "stream_key": ""}  # do not keep the password in the job
    await s.commit()
    flash(request, f"Импортировано камер: {len(picked)}")
    return RedirectResponse("/app", 303)


@app.get("/api/agent/jobs")
async def agent_jobs(request: Request, s=Depends(db)):
    a = await agent_auth(request, s)
    jobs = (await s.execute(select(ImportJob).where(ImportJob.agent_id == a.id, ImportJob.status == "pending",
                                                     ImportJob.created_at > now() - timedelta(minutes=5)))).scalars().all()
    for j in jobs:
        j.status = "running"
    await s.commit()
    return {"jobs": [{"id": j.id, "params": j.params} for j in jobs]}


@app.post("/api/agent/job/{jid}")
async def agent_job_result(jid: int, request: Request, s=Depends(db)):
    a = await agent_auth(request, s)
    job = await s.get(ImportJob, jid)
    if not job or job.agent_id != a.id:
        raise HTTPException(404)
    job.result = await request.json()
    job.status = "done"
    await s.commit()
    return JSONResponse({"ok": True})
