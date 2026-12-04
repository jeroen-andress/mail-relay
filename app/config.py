from functools import lru_cache
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration loaded from environment and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        case_sensitive=False,
    )

    database_url: str = "sqlite:////data/mail-relay.db"
    api_key: str | None = None
    smtp_encryption_key: str | None = None

    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from: str = "mail-service@example.com"
    smtp_starttls: bool = True
    smtp_ssl: bool = False

    retry_intervals_seconds: str | None = None
    retry_intervals_repeat: int | None = Field(default=None, ge=0, le=99)
    poll_interval_seconds: int = Field(default=5, ge=1, le=300)
    sent_email_retention_days: int = Field(default=7, ge=0, le=36500)
    max_emails_per_minute: int = Field(default=0, ge=0)
    max_emails_per_hour: int = Field(default=0, ge=0)

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("DATABASE_URL must not be empty")
        return value

    @field_validator("smtp_host", "smtp_username", "smtp_password", mode="before")
    @classmethod
    def empty_to_none(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value


@lru_cache
def get_config() -> Settings:
    return Settings()


settings = get_config()
