from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://mfd:mfd@localhost:5443/mfd_office"
    jwt_secret: str
    web_origin: str = "http://localhost:3020"
    session_hours: int = 12
    cookie_secure: bool = False  # set true behind HTTPS

    seed_partner_email: str = "partner@demo.test"
    seed_client_email: str = "client@demo.test"
    seed_password: str = ""

    exchange_mode: str = "mock"  # mock | live (live adapters are not built yet)
    mail_mode: str = "mock"


settings = Settings()
