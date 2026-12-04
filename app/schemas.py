from pydantic import BaseModel, EmailStr, Field, model_validator
from typing import Optional

class Attachment(BaseModel):
    filename: str
    content_type: str = "application/octet-stream"
    content_base64: str

class MailCreate(BaseModel):
    to: list[EmailStr] = Field(min_length=1)
    cc: list[EmailStr] = []
    bcc: list[EmailStr] = []
    subject: str = Field(max_length=998)
    text: Optional[str] = None
    html: Optional[str] = None
    attachments: list[Attachment] = []
    priority: str = "normal"
    @model_validator(mode="after")
    def body_required(self):
        if self.priority not in {"high", "normal", "low"}:
            raise ValueError("Priority must be one of: high, normal, low")
        if self.text is None and self.html is None:
            raise ValueError("At least one of the fields 'text' or 'html' must be provided.")
        return self

class SettingsUpdate(BaseModel):
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = Field(default=None, ge=1, le=65535)
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_from: Optional[EmailStr] = None
    smtp_starttls: Optional[bool] = None
    smtp_ssl: Optional[bool] = None
    retry_intervals_seconds: Optional[list[int]] = Field(default=None, min_length=1, max_length=100)
    retry_intervals_repeat: Optional[int] = Field(default=None, ge=0, le=99)
    poll_interval_seconds: Optional[int] = Field(default=None, ge=1, le=300)

    @model_validator(mode="after")
    def validate_retry_schedule(self):
        values = self.retry_intervals_seconds
        if values is not None:
            if any(value < 0 or value > 31536000 for value in values):
                raise ValueError("Retry offsets must be between 0 and 31,536,000 seconds")
            if values != sorted(values):
                raise ValueError("Retry offsets must be sorted in ascending order; duplicate values are allowed")
        return self

class SettingsResponse(BaseModel):
    smtp_host: str | None
    smtp_port: int
    smtp_username: str | None
    smtp_password_configured: bool
    smtp_configured: bool
    smtp_config_source: str
    smtp_managed_by_env: bool
    smtp_from: str
    smtp_starttls: bool
    smtp_ssl: bool
    retry_intervals_seconds: list[int] | None
    retry_intervals_configured: bool
    retry_intervals_source: str
    retry_intervals_managed_by_env: bool
    retry_intervals_repeat: int
    retry_intervals_repeat_managed_by_env: bool
    sent_email_retention_days: int
    poll_interval_seconds: int
    max_emails_per_minute: int
    max_emails_per_hour: int

class MailResponse(BaseModel):
    id: int
    status: str
    priority: str = "normal"
    subject: str | None = None
    recipients: list[str] = []
    attempts: int
    max_attempts: int
    created_at: str
    sent_at: str | None
    next_attempt_at: str | None
    last_error: str | None


class QueueOverview(BaseModel):
    total: int
    queued: int
    sending: int
    sent: int
    failed: int
    due_now: int

class QueuePage(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[MailResponse]


class SMTPTestResponse(BaseModel):
    ok: bool
    message: str
