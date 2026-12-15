from sqlalchemy import select

from .config import settings
from .models import Plan, User
from .security import hash_password

DEFAULT_PLANS = [
    dict(name="Start", max_cameras=16, price=99000, period_days=30, ai_enabled=False,
         description="До 16 камер, мониторинг и защита, Telegram-бот"),
    dict(name="Business", max_cameras=64, price=249000, period_days=30, ai_enabled=True,
         description="До 64 камер + ИИ-поиск по кадрам"),
    dict(name="Pro", max_cameras=500, price=590000, period_days=30, ai_enabled=True,
         description="До 500 камер, ИИ-поиск, приоритетная поддержка"),
]


async def seed(s):
    if not (await s.execute(select(Plan.id).limit(1))).first():
        s.add_all([Plan(**p) for p in DEFAULT_PLANS])
    email = settings.superadmin_email.lower().strip()
    if not (await s.execute(select(User).where(User.email == email))).scalar():
        s.add(User(email=email, password_hash=hash_password(settings.superadmin_password),
                   full_name="Super Admin", role="superadmin"))
    await s.commit()
