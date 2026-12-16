from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from .config import settings

engine = create_async_engine(settings.database_url, pool_pre_ping=True, pool_size=10, max_overflow=20)
Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


class Base(DeclarativeBase):
    pass


async def init_db():
    from . import models  # noqa: F401
    from .seed import seed

    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(424242)"))
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("ALTER TABLE cameras ADD COLUMN IF NOT EXISTS stream_key VARCHAR(64) NOT NULL DEFAULT ''"))
    async with Session() as s:
        await s.execute(text("SELECT pg_advisory_xact_lock(424243)"))
        await seed(s)
