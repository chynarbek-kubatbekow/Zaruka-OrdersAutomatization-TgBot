import os
import re
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class Settings:
    database_url: str
    bot_token: str
    webhook_secret: str
    jobs_secret: str
    admin_ids: frozenset[int]
    service_title: str = "Консультация"
    service_price: int = 100

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", self.webhook_secret):
            raise ValueError("TELEGRAM_WEBHOOK_SECRET must be 32-256 URL-safe characters")
        if len(self.jobs_secret) < 32 or not self.bot_token or not self.admin_ids:
            raise ValueError("Bot token, ADMIN_IDS and strong JOBS_SECRET are required")
        if not 1 <= self.service_price <= 100000 or not 1 <= len(self.service_title) <= 32:
            raise ValueError("Invalid service configuration")


@lru_cache
def settings() -> Settings:
    url = os.environ["DATABASE_URL"]
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    if not url.startswith("postgresql+psycopg://"):
        raise ValueError("Production requires PostgreSQL")
    return Settings(url, os.environ["TELEGRAM_BOT_TOKEN"],
                    os.environ["TELEGRAM_WEBHOOK_SECRET"], os.environ["JOBS_SECRET"],
                    frozenset(int(x.strip()) for x in os.environ["ADMIN_IDS"].split(",") if x.strip()),
                    os.getenv("SERVICE_TITLE", "Консультация"), int(os.getenv("SERVICE_PRICE_XTR", "100")))
