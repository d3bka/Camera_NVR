"""Telegram bots: client bot (alerts + status) and superadmin bot (subscriptions)."""
import asyncio
import logging
from datetime import timedelta

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BotCommand, KeyboardButton, Message, ReplyKeyboardMarkup
from sqlalchemy import func, select

from .config import settings
from .db import Session, init_db
from .models import SECURITY_KINDS, Camera, Event, Payment, Tenant, TelegramChat, User, now
from .notify import esc

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bots")

# ------------------------------------------------------------------ client bot
client = Router()
KB = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
    [KeyboardButton(text="📊 Статус"), KeyboardButton(text="🔴 Не работают")],
    [KeyboardButton(text="🛡 Атаки"), KeyboardButton(text="💳 Подписка")],
])


async def tenant_of(chat_id: int, s):
    row = (await s.execute(select(TelegramChat).where(TelegramChat.chat_id == chat_id))).scalars().first()
    return await s.get(Tenant, row.tenant_id) if row else None


@client.message(CommandStart())
async def c_start(m: Message, command: CommandObject):
    code = (command.args or "").strip()
    async with Session() as s:
        if code:
            t = (await s.execute(select(Tenant).where(Tenant.tg_link_code == code))).scalar()
            if not t:
                return await m.answer("❌ Код не найден. Скопируйте ссылку в личном кабинете → Настройки.")
            exists = (await s.execute(select(TelegramChat).where(TelegramChat.chat_id == m.chat.id,
                                                                 TelegramChat.tenant_id == t.id))).first()
            if not exists:
                s.add(TelegramChat(chat_id=m.chat.id, tenant_id=t.id,
                                   title=m.chat.title or m.chat.full_name or str(m.chat.id)))
                await s.commit()
            return await m.answer(f"✅ Подключено к <b>{esc(t.name)}</b>.\n"
                                  "Сюда будут приходить уведомления о неработающих камерах и попытках взлома.",
                                  reply_markup=KB)
        t = await tenant_of(m.chat.id, s)
    if t:
        return await m.answer(f"Вы подключены к <b>{esc(t.name)}</b>.", reply_markup=KB)
    await m.answer("👋 Это бот мониторинга камер Camera NVR.\n\n"
                   f"Чтобы подключить уведомления, войдите в кабинет {settings.public_url}, "
                   "откройте «Настройки» и нажмите «Подключить Telegram».")


@client.message(Command("status"))
@client.message(F.text == "📊 Статус")
async def c_status(m: Message):
    async with Session() as s:
        t = await tenant_of(m.chat.id, s)
        if not t:
            return await m.answer("Чат не подключён. /start")
        cams = (await s.execute(select(Camera).where(Camera.tenant_id == t.id))).scalars().unique().all()
        attacks = (await s.execute(select(func.count(Event.id)).where(
            Event.tenant_id == t.id, Event.kind.in_(SECURITY_KINDS[:-1]),
            Event.created_at > now() - timedelta(hours=24)))).scalar()
    on = sum(c.status == "online" for c in cams)
    off = sum(c.status == "offline" for c in cams)
    groups: dict[str, list] = {}
    for c in cams:
        groups.setdefault(c.group or "Без группы", []).append(c)
    lines = [f"📊 <b>{esc(t.name)}</b>", f"Камер: {len(cams)} · 🟢 {on} · 🔴 {off}",
             f"Атак за 24 ч: {attacks}", ""]
    for g, cs in groups.items():
        lines.append(f"🏢 {esc(g)}: 🟢 {sum(c.status == 'online' for c in cs)} / 🔴 {sum(c.status == 'offline' for c in cs)}")
    if not t.is_active:
        lines.append("\n⛔️ Подписка неактивна — мониторинг приостановлен.")
    await m.answer("\n".join(lines))


@client.message(Command("offline"))
@client.message(F.text == "🔴 Не работают")
async def c_offline(m: Message):
    async with Session() as s:
        t = await tenant_of(m.chat.id, s)
        if not t:
            return await m.answer("Чат не подключён. /start")
        cams = (await s.execute(select(Camera).where(Camera.tenant_id == t.id, Camera.status == "offline")
                                .order_by(Camera.group, Camera.name))).scalars().unique().all()
    if not cams:
        return await m.answer("✅ Все камеры работают.")
    lines = [f"🔴 <b>Не работают: {len(cams)}</b>"]
    for c in cams[:80]:
        since = f" с {c.status_changed:%d.%m %H:%M}" if c.status_changed else ""
        lines.append(f"• {esc(c.name)}{' (' + esc(c.group) + ')' if c.group else ''}{since}")
    await m.answer("\n".join(lines))


@client.message(Command("events"))
@client.message(F.text == "🛡 Атаки")
async def c_events(m: Message):
    async with Session() as s:
        t = await tenant_of(m.chat.id, s)
        if not t:
            return await m.answer("Чат не подключён. /start")
        evs = (await s.execute(select(Event).where(Event.tenant_id == t.id, Event.kind.in_(SECURITY_KINDS[:-1]))
                               .order_by(Event.created_at.desc()).limit(10))).scalars().unique().all()
    if not evs:
        return await m.answer("🛡 Подозрительной активности не обнаружено.")
    lines = ["🛡 <b>Последние события безопасности</b>"]
    for e in evs:
        cam = e.camera.name if e.camera else ""
        dev = " · ".join(esc(x) for x in (e.device, e.os, e.browser) if x)
        lines.append(f"\n{e.created_at:%d.%m %H:%M} · <b>{esc(e.title)}</b>\n📷 {esc(cam)} · 🌐 <code>{esc(e.ip or '?')}</code> "
                     f"{esc(e.country)}" + (f"\n💻 {dev}" if dev else ""))
    await m.answer("\n".join(lines))


@client.message(Command("sub"))
@client.message(F.text == "💳 Подписка")
async def c_sub(m: Message):
    async with Session() as s:
        t = await tenant_of(m.chat.id, s)
    if not t:
        return await m.answer("Чат не подключён. /start")
    kind = "Пробный период" if t.on_trial else f"Тариф {t.plan.name if t.plan else ''}"
    state = "✅ активна" if t.is_active else "⛔️ неактивна"
    await m.answer(f"💳 {kind}: {state}\nДо: {t.ends_at:%d.%m.%Y} (осталось {max(t.days_left, 0)} дн.)\n"
                   f"Лимит камер: {t.max_cameras}\n\nПродлить: {settings.public_url}/billing")


# ------------------------------------------------------------------ superadmin bot
admin = Router()
AKB = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
    [KeyboardButton(text="⏳ Скоро заканчиваются"), KeyboardButton(text="⛔️ Просрочены")],
    [KeyboardButton(text="👥 Клиенты"), KeyboardButton(text="📈 Статистика")],
])


def is_admin(m: Message) -> bool:
    return m.chat.id in settings.admin_chat_id_list


@admin.message(Command("id"))
async def a_id(m: Message):
    await m.answer(f"Ваш chat id: <code>{m.chat.id}</code>")


@admin.message(Command("admin"))
@admin.message(CommandStart())
async def a_start(m: Message):
    if not is_admin(m):
        return await m.answer(f"Ваш chat id: <code>{m.chat.id}</code>\n"
                              "Добавьте его в ADMIN_CHAT_IDS в файле .env и перезапустите: docker compose up -d")
    await m.answer("👑 Панель суперадмина Camera NVR", reply_markup=AKB)


@admin.message(Command("expiring"))
@admin.message(F.text == "⏳ Скоро заканчиваются")
async def a_expiring(m: Message):
    if not is_admin(m):
        return
    await m.answer(await tenants_text(lambda t: t.is_active and t.days_left < 7, "⏳ Заканчиваются в течение 7 дней"))


@admin.message(Command("expired"))
@admin.message(F.text == "⛔️ Просрочены")
async def a_expired(m: Message):
    if not is_admin(m):
        return
    await m.answer(await tenants_text(lambda t: not t.is_active, "⛔️ Неактивные подписки"))


@admin.message(Command("clients"))
@admin.message(F.text == "👥 Клиенты")
async def a_clients(m: Message):
    if not is_admin(m):
        return
    await m.answer(await tenants_text(lambda t: True, "👥 Все клиенты"))


async def tenants_text(pred, header) -> str:
    async with Session() as s:
        ts = [t for t in (await s.execute(select(Tenant))).scalars().unique().all() if pred(t)]
        owners = dict((await s.execute(select(User.tenant_id, User.email).where(User.role == "client"))).all())
        counts = dict((await s.execute(select(Camera.tenant_id, func.count(Camera.id)).group_by(Camera.tenant_id))).all())
    ts.sort(key=lambda t: t.ends_at)
    if not ts:
        return f"{header}\n\nНет клиентов."
    lines = [f"<b>{header}</b> ({len(ts)})"]
    for t in ts[:60]:
        plan = "пробный" if t.on_trial else (t.plan.name if t.plan else "-")
        lines.append(f"\n<b>{esc(t.name)}</b> · {plan} · 📷 {counts.get(t.id, 0)}\n"
                     f"до {t.ends_at:%d.%m.%Y} ({t.days_left} дн.) · {esc(owners.get(t.id, ''))} {esc(t.phone)}\n"
                     f"{settings.public_url}/admin/tenants/{t.id}")
    return "\n".join(lines)[:4000]


@admin.message(Command("stats"))
@admin.message(F.text == "📈 Статистика")
async def a_stats(m: Message):
    if not is_admin(m):
        return
    async with Session() as s:
        ts = (await s.execute(select(Tenant))).scalars().unique().all()
        cams = (await s.execute(select(func.count(Camera.id)))).scalar()
        online = (await s.execute(select(func.count(Camera.id)).where(Camera.status == "online"))).scalar()
        rev = (await s.execute(select(func.coalesce(func.sum(Payment.amount), 0)).where(
            Payment.created_at > now() - timedelta(days=30)))).scalar()
        attacks = (await s.execute(select(func.count(Event.id)).where(
            Event.kind.in_(SECURITY_KINDS[:-1]), Event.created_at > now() - timedelta(hours=24)))).scalar()
    await m.answer(f"📈 <b>Статистика</b>\nКлиентов: {len(ts)} (активных {sum(t.is_active for t in ts)}, "
                   f"на пробном {sum(t.on_trial and t.is_active for t in ts)})\n"
                   f"Камер: {cams} (онлайн {online})\nАтак за 24 ч: {attacks}\n"
                   f"Выручка за 30 дней: {rev:,.0f} {settings.currency}")


# ------------------------------------------------------------------ runner
async def run(token: str, routers: list[Router], commands: list[BotCommand]):
    bot = Bot(token, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    for r in routers:
        dp.include_router(r)
    try:
        await bot.set_my_commands(commands)
    except Exception as e:
        log.warning("set commands: %s", e)
    await dp.start_polling(bot)


async def main():
    await init_db()
    tasks = []
    c_cmds = [BotCommand(command="status", description="Статус камер"),
              BotCommand(command="offline", description="Какие камеры не работают"),
              BotCommand(command="events", description="Попытки взлома"),
              BotCommand(command="sub", description="Подписка")]
    a_cmds = [BotCommand(command="expiring", description="Скоро заканчиваются"),
              BotCommand(command="expired", description="Просроченные"),
              BotCommand(command="clients", description="Все клиенты"),
              BotCommand(command="stats", description="Статистика"), BotCommand(command="id", description="Мой chat id")]
    if settings.admin_bot_token and settings.admin_bot_token != settings.client_bot_token:
        if settings.client_bot_token:
            tasks.append(run(settings.client_bot_token, [client], c_cmds))
        tasks.append(run(settings.admin_bot_token, [admin], a_cmds))
    elif settings.client_bot_token:
        # one bot for everything: admin commands work only for ADMIN_CHAT_IDS
        tasks.append(run(settings.client_bot_token, [admin_cmds_only(), client], c_cmds))
    if not tasks:
        log.warning("No bot tokens configured (CLIENT_BOT_TOKEN / ADMIN_BOT_TOKEN). Bots are idle.")
        while True:
            await asyncio.sleep(3600)
    await asyncio.gather(*tasks)


client.message.register(a_id, Command("id"))


def admin_cmds_only() -> Router:
    r = Router()
    r.message.filter(F.chat.id.in_(set(settings.admin_chat_id_list)))
    r.message.register(a_expiring, Command("expiring"))
    r.message.register(a_expired, Command("expired"))
    r.message.register(a_clients, Command("clients"))
    r.message.register(a_stats, Command("stats"))
    r.message.register(a_start, Command("admin"))
    r.message.register(a_expiring, F.text == "⏳ Скоро заканчиваются")
    r.message.register(a_expired, F.text == "⛔️ Просрочены")
    r.message.register(a_clients, F.text == "👥 Клиенты")
    r.message.register(a_stats, F.text == "📈 Статистика")
    r.message.register(a_id, Command("id"))
    return r


if __name__ == "__main__":
    asyncio.run(main())
