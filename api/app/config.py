from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: Literal["dev", "staging", "prod"] = "dev"  # ENV: prod refuses unsafe settings (app/settings_guard.py)
    database_url: str = "postgresql+psycopg://mfd:mfd@localhost:5443/mfd_office"
    jwt_secret: str
    web_origin: str = "http://localhost:3020"
    session_hours: int = 12
    cookie_secure: bool = False  # set true behind HTTPS

    seed_partner_email: str = "partner@demo.test"
    seed_client_email: str = "client@demo.test"
    seed_owner_email: str = "owner@demo.test"
    seed_password: str = ""

    exchange_mode: str = "mock"  # mock | live (live adapters are not built yet)
    fetch_mode: str = "mock"  # portfolio fetch by OTP: mock | mfcentral | aa (only mock is built)
    mail_mode: str = "mock"


settings = Settings()

from . import settings_guard  # noqa: E402

settings_guard.enforce(settings)
