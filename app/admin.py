from datetime import timedelta

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import case, func, select

from .main import SECURITY_KINDS, admin_user, app, db, flash, render
from .models import Camera, Event, Payment, Plan, Tenant, User, now
from .notify import esc, notify_tenant
from .security import hash_password


async def tenant_rows(s):
    cam_stats = dict(((r[0], (r[1], r[2])) for r in (await s.execute(
        select(Camera.tenant_id, func.count(Camera.id),
               func.sum(case((Camera.status == "online", 1), else_=0))).group_by(Camera.tenant_id))).all()))
    owners = dict((await s.execute(select(User.tenant_id, User.email).where(User.role == "client"))).all())
    tenants = (await s.execute(select(Tenant))).scalars().unique().all()
    tenants.sort(key=lambda t: t.ends_at)
    return [(t, owners.get(t.id, ""), *cam_stats.get(t.id, (0, 0))) for t in tenants]


@app.get("/admin", response_class=HTMLResponse)
async def admin_home(request: Request, f: str = "", user=Depends(admin_user), s=Depends(db)):
    rows = await tenant_rows(s)
    if f == "soon":
        rows = [r for r in rows if r[0].is_active and r[0].days_left < 7]
    elif f == "expired":
        rows = [r for r in rows if not r[0].is_active]
    elif f == "trial":
        rows = [r for r in rows if r[0].on_trial and r[0].is_active]
    elif f == "paid":
        rows = [r for r in rows if not r[0].on_trial and r[0].is_active]
    all_rows = await tenant_rows(s)
    month = now() - timedelta(days=30)
    revenue = (await s.execute(select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.created_at > month))).scalar()
    stats = {
        "tenants": len(all_rows), "active": sum(r[0].is_active for r in all_rows),
        "trial": sum(r[0].on_trial and r[0].is_active for r in all_rows),
        "soon": sum(r[0].is_active and r[0].days_left < 7 for r in all_rows),
        "cameras": sum(r[2] for r in all_rows), "online": sum(r[3] or 0 for r in all_rows), "revenue": revenue,
        "attacks": (await s.execute(select(func.count(Event.id)).where(
            Event.kind.in_(SECURITY_KINDS[:-1]), Event.created_at > now() - timedelta(hours=24)))).scalar(),
    }
    return render(request, "admin/home.html", user=user, rows=rows, stats=stats, f=f)


@app.get("/admin/tenants/{tid}", response_class=HTMLResponse)
async def admin_tenant(request: Request, tid: int, user=Depends(admin_user), s=Depends(db)):
    t = await s.get(Tenant, tid)
    if not t:
        raise HTTPException(404)
    users = (await s.execute(select(User).where(User.tenant_id == tid))).scalars().unique().all()
    cams = (await s.execute(select(Camera).where(Camera.tenant_id == tid).order_by(Camera.name))).scalars().unique().all()
    payments = (await s.execute(select(Payment).where(Payment.tenant_id == tid)
                                .order_by(Payment.created_at.desc()))).scalars().unique().all()
    plans = (await s.execute(select(Plan).order_by(Plan.price))).scalars().all()
    events = (await s.execute(select(Event).where(Event.tenant_id == tid).order_by(Event.created_at.desc())
                              .limit(30))).scalars().unique().all()
    return render(request, "admin/tenant.html", user=user, t=t, users=users, cams=cams, payments=payments,
                  plans=plans, events=events)


@app.post("/admin/tenants/{tid}/pay")
async def admin_pay(request: Request, tid: int, plan_id: int = Form(...), months: int = Form(1),
                    amount: str = Form(""), note: str = Form(""), user=Depends(admin_user), s=Depends(db)):
    t = await s.get(Tenant, tid)
    plan = await s.get(Plan, plan_id)
    if not t or not plan:
        raise HTTPException(404)
    days = plan.period_days * max(1, months)
    start = max(now(), t.ends_at)
    t.paid_until = start + timedelta(days=days)
    t.plan_id = plan.id
    t.expiry_notice = ""
    t.is_blocked = False
    amt = float(amount.replace(" ", "").replace(",", ".")) if amount.strip() else plan.price * max(1, months)
    s.add(Payment(tenant_id=tid, plan_id=plan.id, amount=amt, days=days, note=note))
    await s.commit()
    await notify_tenant(s, tid, f"✅ <b>Подписка активирована</b>\nТариф: {esc(plan.name)}\n"
                                f"Действует до: {t.paid_until:%d.%m.%Y}")
    flash(request, f"Оплата проведена. Подписка до {t.paid_until:%d.%m.%Y}")
    return RedirectResponse(f"/admin/tenants/{tid}", 303)


@app.post("/admin/tenants/{tid}/extend-trial")
async def admin_extend_trial(request: Request, tid: int, days: int = Form(7), user=Depends(admin_user), s=Depends(db)):
    t = await s.get(Tenant, tid)
    t.trial_ends = max(t.trial_ends, now()) + timedelta(days=days)
    t.expiry_notice = ""
    await s.commit()
    flash(request, f"Пробный период продлён до {t.trial_ends:%d.%m.%Y}")
    return RedirectResponse(f"/admin/tenants/{tid}", 303)


@app.post("/admin/tenants/{tid}/block")
async def admin_block(request: Request, tid: int, user=Depends(admin_user), s=Depends(db)):
    t = await s.get(Tenant, tid)
    t.is_blocked = not t.is_blocked
    await s.commit()
    flash(request, "Клиент заблокирован" if t.is_blocked else "Клиент разблокирован")
    return RedirectResponse(f"/admin/tenants/{tid}", 303)


@app.post("/admin/tenants/{tid}/delete")
async def admin_delete(request: Request, tid: int, user=Depends(admin_user), s=Depends(db)):
    t = await s.get(Tenant, tid)
    if t:
        await s.delete(t)
        await s.commit()
    flash(request, "Клиент удалён")
    return RedirectResponse("/admin", 303)


@app.post("/admin/users/{uid}/password")
async def admin_reset_pw(request: Request, uid: int, password: str = Form(...), user=Depends(admin_user), s=Depends(db)):
    u = await s.get(User, uid)
    if u and len(password) >= 6:
        u.password_hash = hash_password(password)
        await s.commit()
        flash(request, "Пароль изменён")
    return RedirectResponse(f"/admin/tenants/{u.tenant_id}" if u and u.tenant_id else "/admin", 303)


@app.get("/admin/plans", response_class=HTMLResponse)
async def admin_plans(request: Request, user=Depends(admin_user), s=Depends(db)):
    plans = (await s.execute(select(Plan).order_by(Plan.price))).scalars().all()
    return render(request, "admin/plans.html", user=user, plans=plans)


@app.post("/admin/plans/save")
async def admin_plan_save(request: Request, user=Depends(admin_user), s=Depends(db)):
    f = await request.form()
    pid = int(f.get("id") or 0)
    p = await s.get(Plan, pid) if pid else Plan()
    p.name = f.get("name", "Тариф")
    p.max_cameras = int(f.get("max_cameras") or 16)
    p.price = float(f.get("price") or 0)
    p.period_days = int(f.get("period_days") or 30)
    p.ai_enabled = f.get("ai_enabled") == "on"
    p.is_active = f.get("is_active") == "on"
    p.description = f.get("description", "")
    if not pid:
        s.add(p)
    await s.commit()
    flash(request, "Тариф сохранён")
    return RedirectResponse("/admin/plans", 303)


@app.get("/admin/events", response_class=HTMLResponse)
async def admin_events(request: Request, user=Depends(admin_user), s=Depends(db)):
    events = (await s.execute(select(Event).where(Event.kind.in_(SECURITY_KINDS[:-1]))
                              .order_by(Event.created_at.desc()).limit(300))).scalars().unique().all()
    names = dict((await s.execute(select(Tenant.id, Tenant.name))).all())
    return render(request, "admin/events.html", user=user, events=events, names=names)


@app.get("/admin/payments", response_class=HTMLResponse)
async def admin_payments(request: Request, user=Depends(admin_user), s=Depends(db)):
    payments = (await s.execute(select(Payment).order_by(Payment.created_at.desc()).limit(500))).scalars().unique().all()
    names = dict((await s.execute(select(Tenant.id, Tenant.name))).all())
    return render(request, "admin/payments.html", user=user, payments=payments, names=names)


@app.post("/admin/password")
async def admin_own_pw(request: Request, password: str = Form(...), user=Depends(admin_user), s=Depends(db)):
    if len(password) >= 8:
        u = await s.get(User, user.id)
        u.password_hash = hash_password(password)
        await s.commit()
        flash(request, "Пароль изменён")
    else:
        flash(request, "Минимум 8 символов", "err")
    return RedirectResponse("/admin/plans", 303)
