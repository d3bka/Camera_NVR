from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://camnvr:camnvr@db:5432/camnvr"
    secret_key: str = "change-me"
    public_url: str = "http://localhost:8000"
    gateway_url: str = "http://localhost:8080"  # camera web gateway (secure access + attack logging)
    trust_proxy: bool = False  # true when running behind Caddy/Nginx (HTTPS profile)
    syslog_host: str = ""  # public IP/host of this server for camera syslog settings

    # branding / public site
    brand_name: str = "Camera NVR"
    company_name: str = "MyStolik"
    contact_phone: str = "+998 90 000 00 00"
    contact_telegram: str = ""  # username without @
    contact_email: str = "info@mystolik.uz"

    superadmin_email: str = "admin@example.com"
    superadmin_password: str = "admin12345"

    client_bot_token: str = ""
    admin_bot_token: str = ""
    admin_chat_ids: str = ""  # comma separated telegram chat ids for superadmin bot

    tz_offset_hours: int = 5  # local time of cameras/NVRs (Uzbekistan UTC+5): used for archive playback
    trial_days: int = 14
    trial_max_cameras: int = 32
    currency: str = "UZS"

    # monitoring
    check_interval: int = 30  # seconds
    offline_after_failures: int = 2
    snapshot_interval: int = 30  # seconds, 0 = disable (doubled automatically when the server is busy)
    snapshot_retention_hours: int = 24
    media_dir: str = "/data/media"

    # attack detection
    bruteforce_threshold: int = 5  # failed logins
    bruteforce_window: int = 300  # seconds
    alert_cooldown: int = 600  # seconds per (camera, ip, type)
    syslog_port: int = 5514
    geoip: bool = True

    # live video (bundled go2rtc); empty = snapshots only
    live_url: str = ""
    relay_host: str = "web"  # how go2rtc reaches the web container (agent camera tunnel)

    # AI
    ai_url: str = ""  # e.g. http://ai:8001 ; empty = AI search disabled
    ai_tamper_detection: bool = True

    @property
    def admin_chat_id_list(self) -> list[int]:
        return [int(x) for x in self.admin_chat_ids.replace(" ", "").split(",") if x]


settings = Settings()
