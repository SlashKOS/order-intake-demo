"""Settings from environment variables. The app refuses to start without its secrets."""

import logging
import os
import secrets
from dataclasses import dataclass, field

log = logging.getLogger(__name__)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    db_path: str
    admin_password: str = field(repr=False)
    payment_secret: str = field(repr=False)
    demo_mode: bool = False
    telegram_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""

    @classmethod
    def from_env(cls, env=os.environ):
        demo = env.get("DEMO_MODE", "0") == "1"
        password = _required(env, "ADMIN_PASSWORD")
        if not password.isascii():
            raise ConfigError("ADMIN_PASSWORD must be ASCII (a Basic auth limit)")
        # Demo mode never uses the real secret and never sends real messages.
        secret = secrets.token_hex(32) if demo else _required(env, "PAYMENT_SECRET")
        token = "" if demo else env.get("TELEGRAM_TOKEN", "").strip()
        chat_id = "" if demo else env.get("TELEGRAM_CHAT_ID", "").strip()
        if bool(token) != bool(chat_id):
            raise ConfigError("set both TELEGRAM_TOKEN and TELEGRAM_CHAT_ID, or none")
        if not demo and not token:
            log.warning("Telegram is not configured: notifications are only printed")
        return cls(
            db_path=db_path(env),
            admin_password=password,
            payment_secret=secret,
            demo_mode=demo,
            telegram_token=token,
            telegram_chat_id=chat_id,
        )


def db_path(env=os.environ):
    return env.get("DB_PATH", "").strip() or "orders.db"


def _required(env, name):
    value = env.get(name, "").strip()
    if not value or value == "CHANGE_ME":
        raise ConfigError(f"{name} is not set")
    return value
