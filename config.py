import os
from pathlib import Path
from sqlalchemy.engine import make_url


def database_url(value):
    url = make_url(value)
    if url.drivername in ("postgres", "postgresql"):
        return url.set(drivername="postgresql+psycopg")
    return url


def configured_database_url():
    value = os.environ.get("DATABASE_URL")
    if not value:
        local_config = Path(__file__).resolve().parent / "instance" / "postgres.url"
        if local_config.is_file():
            value = local_config.read_text(encoding="utf-8").strip()
    return database_url(value or "sqlite:///canteen.db")


class Config:
    """Base configuration class."""

    SECRET_KEY = os.environ.get("SECRET_KEY")

    SQLALCHEMY_DATABASE_URI = configured_database_url()

    SQLALCHEMY_TRACK_MODIFICATIONS = False
    TICKET_RSA_PRIVATE_KEY_PEM = os.environ.get("TICKET_RSA_PRIVATE_KEY_PEM")

    ITEMS_PER_PAGE = 12
    MAX_ORDER_ITEMS = 20

    PAYNOW_INTEGRATION_ID = os.environ.get("PAYNOW_INTEGRATION_ID")
    PAYNOW_INTEGRATION_KEY = os.environ.get("PAYNOW_INTEGRATION_KEY")
    PAYNOW_MERCHANT_EMAIL = os.environ.get("PAYNOW_MERCHANT_EMAIL")
    PAYNOW_PUBLIC_URL = os.environ.get("PAYNOW_PUBLIC_URL", "").rstrip("/")
    ACCOUNT_PUBLIC_URL = os.environ.get("ACCOUNT_PUBLIC_URL", "").rstrip("/")

    # Email configuration for 2FA
    # Port 465 uses implicit SSL (MAIL_USE_SSL=True).
    # Port 587 uses STARTTLS (MAIL_USE_TLS=True). Never mix the two.
    MAIL_SERVER = os.environ.get("MAIL_SERVER", "smtp.gmail.com")
    MAIL_PORT = int(os.environ.get("MAIL_PORT", 587))
    MAIL_USE_SSL = os.environ.get("MAIL_USE_SSL", "False").lower() == "true"   # port 465 = SSL
    MAIL_USE_TLS = os.environ.get("MAIL_USE_TLS", "True").lower() == "true"  # port 587 = TLS
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD")
    MAIL_DEFAULT_SENDER = os.environ.get("MAIL_DEFAULT_SENDER") or MAIL_USERNAME


class DevelopmentConfig(Config):
    DEBUG = True


class ProductionConfig(Config):
    DEBUG = False
    TICKET_REQUIRE_CONFIGURED_KEY = True
    SESSION_COOKIE_SECURE = True
    SESSION_COOKIE_SAMESITE = "Lax"


class TestingConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"


config = {
    "development": DevelopmentConfig,
    "production": ProductionConfig,
    "testing": TestingConfig,
    "default": DevelopmentConfig
}
