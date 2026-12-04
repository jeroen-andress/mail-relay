import base64
import logging
import smtplib
import ssl
import socket
import time
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formatdate
from sqlalchemy import select, update, delete, func
from app.database import SessionLocal
from app.models import Mail, Setting, SendAttempt, utcnow
from app.crypto import encrypt_secret, decrypt_secret
from app.config import settings as app_settings

log = logging.getLogger("mail-worker")
DEFAULTS = {
    "smtp_host": None, "smtp_port": 587, "smtp_username": None,
    "smtp_password": None, "smtp_from": "mail-service@example.com",
    "smtp_starttls": True, "smtp_ssl": False,
    "poll_interval_seconds": app_settings.poll_interval_seconds,
    "retry_intervals_repeat": 0,
    "sent_email_retention_days": app_settings.sent_email_retention_days,
    "max_emails_per_minute": app_settings.max_emails_per_minute,
    "max_emails_per_hour": app_settings.max_emails_per_hour,
}


SMTP_SETTING_KEYS = {
    "smtp_host", "smtp_port", "smtp_username", "smtp_password",
    "smtp_from", "smtp_starttls", "smtp_ssl",
}


def retry_intervals_env_config():
    """Return ENV-managed absolute retry offsets, or None when unset."""
    raw = app_settings.retry_intervals_seconds
    if raw is None or raw.strip() == "":
        return None
    try:
        values = [int(part.strip()) for part in raw.split(",")]
    except ValueError as exc:
        raise RuntimeError(
            "RETRY_INTERVALS_SECONDS must be a comma-separated list of integers"
        ) from exc
    if not values or len(values) > 100:
        raise RuntimeError("RETRY_INTERVALS_SECONDS must contain between 1 and 100 values")
    if any(value < 0 or value > 31536000 for value in values):
        raise RuntimeError("Retry offsets must be between 0 and 31,536,000 seconds")
    if values != sorted(values):
        raise RuntimeError(
            "RETRY_INTERVALS_SECONDS must be sorted in ascending order; duplicate values are allowed"
        )
    return values


def retry_intervals_repeat_env_config():
    """Return the ENV-managed retry schedule repeat count, or None when unset."""
    return app_settings.retry_intervals_repeat


def expand_retry_schedule(offsets: list[int], repeat: int = 0) -> list[int]:
    """Repeat an absolute-offset schedule, shifting each cycle by its last offset."""
    if not offsets:
        return []
    cycle_length = offsets[-1]
    expanded = []
    for cycle in range(repeat + 1):
        expanded.extend(offset + cycle * cycle_length for offset in offsets)
    if len(expanded) > 10000:
        raise ValueError("The expanded retry schedule must not exceed 10,000 attempts")
    return expanded


def smtp_env_config():
    """Return an environment-managed SMTP config, or None if SMTP_HOST is unset."""
    host = app_settings.smtp_host
    if not host:
        return None
    config = {
        "smtp_host": host,
        "smtp_port": app_settings.smtp_port,
        "smtp_username": app_settings.smtp_username,
        "smtp_password": app_settings.smtp_password,
        "smtp_from": app_settings.smtp_from,
        "smtp_starttls": app_settings.smtp_starttls,
        "smtp_ssl": app_settings.smtp_ssl,
    }
    if config["smtp_ssl"] and config["smtp_starttls"]:
        raise RuntimeError("smtp_ssl and smtp_starttls cannot both be enabled at the same time")
    return config


def get_settings(db):
    stored = {row.key: row.value for row in db.scalars(select(Setting)).all()}
    result = {**DEFAULTS, **stored}
    result["retry_intervals_repeat"] = result.get("retry_intervals_repeat") or 0
    result["smtp_password"] = decrypt_secret(result.get("smtp_password"))
    retry_env = retry_intervals_env_config()
    if retry_env is not None:
        result["retry_intervals_seconds"] = retry_env
        result["retry_intervals_source"] = "environment"
    else:
        retry_values = result.get("retry_intervals_seconds")
        result["retry_intervals_source"] = "api" if retry_values else "unconfigured"
    result["retry_intervals_configured"] = bool(result.get("retry_intervals_seconds"))
    result["retry_intervals_managed_by_env"] = retry_env is not None
    repeat_env = retry_intervals_repeat_env_config()
    if repeat_env is not None:
        result["retry_intervals_repeat"] = repeat_env
    result["retry_intervals_repeat_managed_by_env"] = repeat_env is not None
    env_config = smtp_env_config()
    if env_config is not None:
        result.update(env_config)
        result["smtp_config_source"] = "environment"
    else:
        result["smtp_config_source"] = "api" if result.get("smtp_host") else "unconfigured"
    result["smtp_configured"] = bool(result.get("smtp_host"))
    result["smtp_managed_by_env"] = env_config is not None
    return result


def save_settings(db, values):
    values = dict(values)
    if "smtp_password" in values:
        values["smtp_password"] = encrypt_secret(values["smtp_password"])
    for key, value in values.items():
        row = db.get(Setting, key)
        if row is None:
            db.add(Setting(key=key, value=value))
        else:
            row.value = value
    db.commit()




def rate_limit_wait_seconds(db, now=None):
    """Return seconds until another SMTP attempt is allowed, or zero."""
    now = now or utcnow()
    waits = []
    for limit, window in (
        (app_settings.max_emails_per_minute, 60),
        (app_settings.max_emails_per_hour, 3600),
    ):
        if limit <= 0:
            continue
        cutoff = now - timedelta(seconds=window)
        count = db.scalar(select(func.count(SendAttempt.id)).where(SendAttempt.attempted_at > cutoff)) or 0
        if count >= limit:
            oldest = db.scalar(select(func.min(SendAttempt.attempted_at)).where(SendAttempt.attempted_at > cutoff))
            if oldest is not None:
                if oldest.tzinfo is None:
                    oldest = oldest.replace(tzinfo=now.tzinfo)
                waits.append(max(0.1, (oldest + timedelta(seconds=window) - now).total_seconds()))
    return max(waits, default=0.0)


def record_send_attempt(db, mail_id, now=None):
    db.add(SendAttempt(mail_id=mail_id, attempted_at=now or utcnow()))
    db.commit()


def get_rate_limit_stats(db, now=None):
    now = now or utcnow()
    minute_count = db.scalar(select(func.count(SendAttempt.id)).where(
        SendAttempt.attempted_at > now - timedelta(minutes=1)
    )) or 0
    hour_count = db.scalar(select(func.count(SendAttempt.id)).where(
        SendAttempt.attempted_at > now - timedelta(hours=1)
    )) or 0
    return {
        "minute_limit": app_settings.max_emails_per_minute,
        "hour_limit": app_settings.max_emails_per_hour,
        "attempts_last_minute": minute_count,
        "attempts_last_hour": hour_count,
    }


def cleanup_old_send_attempts():
    cutoff = utcnow() - timedelta(hours=1)
    with SessionLocal() as db:
        db.execute(delete(SendAttempt).where(SendAttempt.attempted_at < cutoff))
        db.commit()

def send_mail(mail: Mail, settings: dict):
    msg = EmailMessage()
    msg["From"] = settings["smtp_from"]
    msg["To"] = ", ".join(mail.recipients)
    if mail.cc:
        msg["Cc"] = ", ".join(mail.cc)
    msg["Subject"] = mail.subject
    msg["Date"] = formatdate(localtime=True)
    if mail.text_body:
        msg.set_content(mail.text_body)
    else:
        msg.set_content("This message contains an HTML version.")
    if mail.html_body:
        msg.add_alternative(mail.html_body, subtype="html")
    for item in mail.attachments or []:
        raw = base64.b64decode(item["content_base64"], validate=True)
        maintype, _, subtype = item.get("content_type", "application/octet-stream").partition("/")
        msg.add_attachment(raw, maintype=maintype, subtype=subtype or "octet-stream", filename=item["filename"])
    recipients = list(mail.recipients) + list(mail.cc or []) + list(mail.bcc or [])
    context = ssl.create_default_context()
    if settings["smtp_ssl"]:
        with smtplib.SMTP_SSL(settings["smtp_host"], settings["smtp_port"], timeout=30, context=context) as server:
            if settings["smtp_username"]:
                server.login(settings["smtp_username"], settings["smtp_password"] or "")
            server.send_message(msg, to_addrs=recipients)
    else:
        with smtplib.SMTP(settings["smtp_host"], settings["smtp_port"], timeout=30) as server:
            server.ehlo()
            if settings["smtp_starttls"]:
                server.starttls(context=context)
                server.ehlo()
            if settings["smtp_username"]:
                server.login(settings["smtp_username"], settings["smtp_password"] or "")
            server.send_message(msg, to_addrs=recipients)


def test_smtp_connection(config: dict) -> tuple[bool, str]:
    """Connect, negotiate TLS and authenticate without sending a message."""
    host = config.get("smtp_host")
    if not host:
        return False, "SMTP host is not configured."
    server = None
    context = ssl.create_default_context()
    try:
        if config.get("smtp_ssl"):
            server = smtplib.SMTP_SSL(
                host,
                config["smtp_port"],
                timeout=10,
                context=context
            )
        else:
            server = smtplib.SMTP(
                host,
                config["smtp_port"],
                timeout=10
            )
            server.ehlo()
            if config.get("smtp_starttls"):
                server.starttls(context=context)
                server.ehlo()
        if config.get("smtp_username"):
            server.login(config["smtp_username"], config.get("smtp_password") or "")
        server.quit()
        server = None
        return True, "SMTP connection and authentication successful."
    except ssl.SSLCertVerificationError:
        return False, "TLS certificate verification failed."
    except ssl.SSLError:
        return False, "TLS negotiation failed."
    except smtplib.SMTPAuthenticationError as exc:
        return False, f"SMTP authentication rejected ({exc.smtp_code})."
    except smtplib.SMTPNotSupportedError:
        return False, "The SMTP server does not support the requested TLS operation."
    except smtplib.SMTPConnectError as exc:
        return False, f"SMTP connection rejected ({exc.smtp_code})."
    except (socket.timeout, TimeoutError):
        return False, "Connection to the SMTP server timed out."
    except socket.gaierror:
        return False, "SMTP server could not be resolved."
    except (ConnectionRefusedError, ConnectionError, OSError):
        return False, "SMTP server is unreachable."
    except smtplib.SMTPResponseException as exc:
        return False, f"SMTP server returned an error ({exc.smtp_code})."
    except smtplib.SMTPException:
        return False, "SMTP protocol error while testing the connection."
    except Exception:
        log.exception("Unexpected error while testing SMTP connectivity")
        return False, "Unexpected error while testing the SMTP connection."
    finally:
        if server is not None:
            try:
                server.close()
            except Exception:
                pass


def cleanup_sent_emails() -> int:
    """Delete sent email records older than the configured retention period."""
    retention_days = app_settings.sent_email_retention_days
    if retention_days == 0:
        return 0
    cutoff = utcnow() - timedelta(days=retention_days)
    with SessionLocal() as db:
        result = db.execute(
            delete(Mail).where(Mail.status == "sent", Mail.sent_at.is_not(None), Mail.sent_at < cutoff)
        )
        db.commit()
        deleted_count = result.rowcount or 0
        if deleted_count:
            log.info("Deleted %s sent email record(s) older than %s days", deleted_count, retention_days)
        return deleted_count


def process_one():
    with SessionLocal() as db:
        settings = get_settings(db)
        # Do not consume queued mail until both SMTP and retry policy are configured.
        if not settings["smtp_configured"] or not settings["retry_intervals_configured"]:
            return settings["poll_interval_seconds"]
        now = utcnow()
        wait_seconds = rate_limit_wait_seconds(db, now)
        if wait_seconds > 0:
            return min(wait_seconds, settings["poll_interval_seconds"])
        db.execute(update(Mail).where(Mail.status == "sending", Mail.locked_at < now - timedelta(minutes=10)).values(status="queued", locked_at=None, next_attempt_at=now, last_error="The worker restarted during delivery; the email has been scheduled for another attempt."))
        db.commit()
        ready_query = (
            select(Mail)
            .where(Mail.status == "queued", Mail.next_attempt_at <= now)
            .order_by(
                # High priority first; preserve FIFO ordering within a priority.
                __import__("sqlalchemy").case(
                    (Mail.priority == "high", 0),
                    (Mail.priority == "normal", 1),
                    else_=2,
                ),
                Mail.created_at,
                Mail.id,
            )
            .limit(1)
        )
        # Row-level SKIP LOCKED is available on PostgreSQL and modern MySQL /
        # MariaDB. SQLite has no equivalent; it is supported for a single
        # Mail-relay instance only (documented deployment constraint).
        if db.bind.dialect.name in {"postgresql", "mysql", "mariadb"}:
            ready_query = ready_query.with_for_update(skip_locked=True)
        mail = db.execute(ready_query).scalar_one_or_none()
        if mail is None:
            return settings["poll_interval_seconds"]
        # Snapshot the policy per message so later settings changes do not
        # silently alter the retry schedule of already queued messages.
        if not mail.retry_intervals_seconds:
            mail.retry_intervals_seconds = list(settings["retry_intervals_seconds"])
            mail.max_attempts = len(mail.retry_intervals_seconds)
        if mail.retry_started_at is None:
            mail.retry_started_at = mail.created_at
        mail.status = "sending"
        mail.locked_at = now
        mail.attempts += 1
        db.commit()
        mail_id = mail.id
        record_send_attempt(db, mail_id, now)
        schedule = list(mail.retry_intervals_seconds)
        retry_started_at = mail.retry_started_at
        snapshot = {"id": mail.id, "recipients": mail.recipients, "cc": mail.cc, "bcc": mail.bcc,
                    "subject": mail.subject, "text_body": mail.text_body, "html_body": mail.html_body,
                    "attachments": mail.attachments}
    try:
        class MailData: pass
        data = MailData()
        for k, v in snapshot.items():
            setattr(data, k, v)
        send_mail(data, settings)
        with SessionLocal() as db:
            row = db.get(Mail, mail_id)
            row.status = "sent"
            row.locked_at = None
            row.sent_at = utcnow()
            row.last_error = None
            db.commit()
    except Exception as exc:
        log.exception("Could not send email %s", mail_id)
        with SessionLocal() as db:
            row = db.get(Mail, mail_id)
            if row:
                row.locked_at = None
                row.last_error = str(exc)[:8000]
                # attempts is 1-based; the next schedule entry is indexed by
                # the number of attempts already made. Every offset is relative
                # to retry_started_at, never relative to the previous attempt.
                next_index = row.attempts
                if next_index >= len(schedule):
                    row.status = "failed"
                else:
                    row.status = "queued"
                    row.next_attempt_at = retry_started_at + timedelta(seconds=schedule[next_index])
                db.commit()
    # Immediately drain any additional attempts that are already due (e.g.
    # repeated offsets such as 60,60,60), without waiting for the poll interval.
    return 0

def worker_loop(stop_event):
    log.info("Mail worker started")
    next_retention_cleanup = 0.0
    while not stop_event.is_set():
        now_monotonic = time.monotonic()
        if now_monotonic >= next_retention_cleanup:
            try:
                cleanup_sent_emails()
                cleanup_old_send_attempts()
            except Exception:
                log.exception("Sent email retention cleanup failed")
            next_retention_cleanup = now_monotonic + 3600
        try:
            delay = process_one()
        except Exception:
            log.exception("Unexpected error in worker")
            delay = 5
        if delay > 0:
            stop_event.wait(delay)


def encrypt_legacy_smtp_passwords():
    """Encrypt legacy plaintext credentials when an encryption key is configured."""
    if not app_settings.smtp_encryption_key:
        return
    with SessionLocal() as db:
        row = db.get(Setting, "smtp_password")
        if row is not None and row.value and not str(row.value).startswith("fernet$"):
            row.value = encrypt_secret(str(row.value))
            db.commit()
