import secrets
from datetime import datetime, timezone

from pgvector.sqlalchemy import Vector
from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


SECURITY_KINDS = ("bruteforce", "login_failed", "unknown_access", "camera_alarm", "access")


def now() -> datetime:
    return datetime.now(timezone.utc)


def token(n: int = 16) -> str:
    return secrets.token_urlsafe(n)


class Plan(Base):
    __tablename__ = "plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    max_cameras: Mapped[int] = mapped_column(Integer, default=16)
    price: Mapped[float] = mapped_column(Float, default=0)
    period_days: Mapped[int] = mapped_column(Integer, default=30)
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    description: Mapped[str] = mapped_column(Text, default="")


class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    phone: Mapped[str] = mapped_column(String(32), default="")
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id"), nullable=True)
    trial_ends: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    paid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    tg_link_code: Mapped[str] = mapped_column(String(32), default=lambda: token(6))
    ip_allowlist: Mapped[str] = mapped_column(Text, default="")  # comma separated trusted IPs / CIDRs
    expiry_notice: Mapped[str] = mapped_column(String(32), default="")  # last threshold notified
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    plan: Mapped[Plan | None] = relationship(lazy="joined")

    @property
    def ends_at(self) -> datetime:
        return max([d for d in (self.trial_ends, self.paid_until) if d])

    @property
    def on_trial(self) -> bool:
        return not self.paid_until or self.paid_until < self.trial_ends

    @property
    def is_active(self) -> bool:
        return not self.is_blocked and self.ends_at > now()

    @property
    def days_left(self) -> int:
        return (self.ends_at - now()).days

    @property
    def max_cameras(self) -> int:
        from .config import settings

        if self.on_trial or not self.plan:
            return max(settings.trial_max_cameras, self.plan.max_cameras if self.plan else 0)
        return self.plan.max_cameras

    @property
    def ai_enabled(self) -> bool:
        return self.on_trial or bool(self.plan and self.plan.ai_enabled)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    full_name: Mapped[str] = mapped_column(String(128), default="")
    role: Mapped[str] = mapped_column(String(16), default="client")  # superadmin | client
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    tenant: Mapped[Tenant | None] = relationship(lazy="joined")


class Agent(Base):
    """Small program in the client's LAN that checks cameras locally and reports to the cloud."""
    __tablename__ = "agents"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    token: Mapped[str] = mapped_column(String(64), default=lambda: token(24), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="unknown")
    last_seen: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_ip: Mapped[str] = mapped_column(String(64), default="")
    version: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Camera(Base):
    __tablename__ = "cameras"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    group: Mapped[str] = mapped_column(String(128), default="")  # building / NVR
    host: Mapped[str] = mapped_column(String(255))
    rtsp_port: Mapped[int] = mapped_column(Integer, default=554)
    http_port: Mapped[int] = mapped_column(Integer, default=80)
    rtsp_path: Mapped[str] = mapped_column(String(255), default="/Streaming/Channels/102")
    username: Mapped[str] = mapped_column(String(64), default="admin")
    password: Mapped[str] = mapped_column(String(128), default="")
    vendor: Mapped[str] = mapped_column(String(32), default="generic")
    # Hikvision "Stream Encryption" key (device verification code); empty = stream is not encrypted
    stream_key: Mapped[str] = mapped_column(String(64), default="", server_default="")
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agents.id", ondelete="SET NULL"), nullable=True)
    syslog_ip: Mapped[str] = mapped_column(String(64), default="")  # source IP of camera/NVR logs, if differs
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(16), default="unknown")  # online | offline | unknown
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status_changed: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_snapshot: Mapped[str] = mapped_column(String(255), default="")
    proxy_token: Mapped[str] = mapped_column(String(64), default=lambda: token(12), unique=True)
    hook_token: Mapped[str] = mapped_column(String(64), default=lambda: token(12), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    agent: Mapped[Agent | None] = relationship(lazy="joined")

    @property
    def rtsp_url(self) -> str:
        from urllib.parse import quote

        cred = f"{quote(self.username, safe='')}:{quote(self.password, safe='')}@" if self.username else ""
        return f"rtsp://{cred}{self.host}:{self.rtsp_port}{self.rtsp_path}"


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=True)
    camera_id: Mapped[int | None] = mapped_column(ForeignKey("cameras.id", ondelete="SET NULL"), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)  # offline, online, bruteforce, access, unknown_access, camera_alarm, tamper
    severity: Mapped[str] = mapped_column(String(16), default="info")  # info | warning | critical
    title: Mapped[str] = mapped_column(String(255))
    ip: Mapped[str] = mapped_column(String(64), default="")
    country: Mapped[str] = mapped_column(String(128), default="")
    isp: Mapped[str] = mapped_column(String(255), default="")
    device: Mapped[str] = mapped_column(String(128), default="")
    os: Mapped[str] = mapped_column(String(128), default="")
    browser: Mapped[str] = mapped_column(String(128), default="")
    user_agent: Mapped[str] = mapped_column(Text, default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    camera: Mapped[Camera | None] = relationship(lazy="joined")


class TelegramChat(Base):
    __tablename__ = "telegram_chats"
    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id"), nullable=True)
    amount: Mapped[float] = mapped_column(Float, default=0)
    days: Mapped[int] = mapped_column(Integer, default=30)
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    plan: Mapped[Plan | None] = relationship(lazy="joined")


class Snapshot(Base):
    __tablename__ = "snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    camera_id: Mapped[int] = mapped_column(ForeignKey("cameras.id", ondelete="CASCADE"), index=True)
    path: Mapped[str] = mapped_column(String(255))
    embedding = mapped_column(Vector(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    camera: Mapped[Camera] = relationship(lazy="joined")


class ImportJob(Base):
    """Discovery of NVR channels (run by the server directly or by an agent in the LAN)."""
    __tablename__ = "import_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), nullable=True)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | done
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
