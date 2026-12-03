import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from fastapi import FastAPI, Depends, Header, HTTPException, status, Query
from sqlalchemy import select, func
from app.database import SessionLocal, engine, Base
from app.models import Mail, Setting
from app.config import settings
from app.schemas import MailCreate, SettingsUpdate, SettingsResponse, MailResponse, QueueOverview, QueuePage, SMTPTestResponse
from app.service import get_settings, save_settings, worker_loop, encrypt_legacy_smtp_passwords, SMTP_SETTING_KEYS, smtp_env_config, retry_intervals_env_config, expand_retry_schedule, test_smtp_connection

stop_event = threading.Event()
worker_thread = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    global worker_thread
    if not API_KEY:
        raise RuntimeError("API_KEY is missing. The REST API must not be started without authentication.")
    # Initial schema creation only. Existing tables are not altered automatically.
    Base.metadata.create_all(bind=engine)
    # Validate environment-provided SMTP settings before starting the worker.
    smtp_env_config()
    retry_intervals_env_config()
    encrypt_legacy_smtp_passwords()
    stop_event.clear()
    worker_thread = threading.Thread(target=worker_loop, args=(stop_event,), daemon=True)
    worker_thread.start()
    yield
    stop_event.set()
    worker_thread.join(timeout=10)

app = FastAPI(title="Mail-relay", version="1.5.3",
              description="Persistent SMTP email delivery with configurable databases, retry scheduling, SMTP diagnostics, and queue monitoring.",
              lifespan=lifespan)
API_KEY = settings.api_key
def check_api_key(x_api_key: str | None = Header(default=None)):
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

def mail_out(row):
    return MailResponse(id=row.id, status=row.status, subject=row.subject, recipients=list(row.recipients or []), attempts=row.attempts, max_attempts=row.max_attempts,
        created_at=row.created_at.isoformat(), sent_at=row.sent_at.isoformat() if row.sent_at else None,
        next_attempt_at=row.next_attempt_at.isoformat() if row.next_attempt_at else None, last_error=row.last_error)

def settings_out(s):
    return {**s, "smtp_password_configured": bool(s.get("smtp_password")), "smtp_password": None}

@app.get("/health", tags=["System"])
def health():
    with SessionLocal() as db:
        db.execute(select(1))
    return {"status": "ok", "database": "connected", "database_dialect": engine.dialect.name}

@app.post("/api/v1/emails", response_model=MailResponse, status_code=status.HTTP_202_ACCEPTED, tags=["Emails"], dependencies=[Depends(check_api_key)])
def enqueue_email(payload: MailCreate):
    with SessionLocal() as db:
        settings = get_settings(db)
        if not settings["retry_intervals_configured"]:
            raise HTTPException(409, "Retry offsets have not been configured. Set RETRY_INTERVALS_SECONDS or configure retry_intervals_seconds via PATCH /api/v1/settings.")
        schedule = expand_retry_schedule(list(settings["retry_intervals_seconds"]), settings["retry_intervals_repeat"])
        created = datetime.now(timezone.utc)
        row = Mail(recipients=[str(x) for x in payload.to], cc=[str(x) for x in payload.cc], bcc=[str(x) for x in payload.bcc],
                   subject=payload.subject, text_body=payload.text, html_body=payload.html,
                   attachments=[a.model_dump() for a in payload.attachments], max_attempts=len(schedule),
                   retry_intervals_seconds=schedule, retry_started_at=created,
                   created_at=created, next_attempt_at=created + timedelta(seconds=schedule[0]))
        db.add(row); db.commit(); db.refresh(row)
        return mail_out(row)

@app.get("/api/v1/emails/{mail_id}", response_model=MailResponse, tags=["Emails"], dependencies=[Depends(check_api_key)])
def get_email(mail_id: int):
    with SessionLocal() as db:
        row = db.get(Mail, mail_id)
        if not row: raise HTTPException(404, "Email not found")
        return mail_out(row)

@app.delete("/api/v1/emails/{mail_id}", tags=["Emails"], dependencies=[Depends(check_api_key)])
def delete_email(mail_id: int):
    with SessionLocal() as db:
        statement = select(Mail).where(Mail.id == mail_id).with_for_update()
        row = db.execute(statement).scalar_one_or_none()
        if row is None:
            raise HTTPException(404, "Email not found")
        if row.status == "sending":
            raise HTTPException(409, "An email currently being sent cannot be deleted")
        db.delete(row)
        db.commit()
        return {"ok": True, "message": "Email deleted successfully."}


@app.get("/api/v1/emails", response_model=QueuePage, tags=["Emails"], dependencies=[Depends(check_api_key)])
def list_emails(status_filter: str | None = None, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    allowed = {"queued", "sending", "sent", "failed"}
    if status_filter and status_filter not in allowed: raise HTTPException(422, "Invalid status filter")
    with SessionLocal() as db:
        stmt = select(Mail)
        count_stmt = select(func.count(Mail.id))
        if status_filter:
            stmt = stmt.where(Mail.status == status_filter); count_stmt = count_stmt.where(Mail.status == status_filter)
        rows = db.scalars(stmt.order_by(Mail.created_at.desc()).limit(limit).offset(offset)).all()
        return QueuePage(total=db.scalar(count_stmt) or 0, limit=limit, offset=offset, items=[mail_out(row) for row in rows])

@app.get("/api/v1/queue/overview", response_model=QueueOverview, tags=["Queue"], dependencies=[Depends(check_api_key)])
def queue_overview():
    with SessionLocal() as db:
        counts = dict(db.query(Mail.status, func.count(Mail.id)).group_by(Mail.status).all())
        due = db.scalar(select(func.count(Mail.id)).where(Mail.status == "queued", Mail.next_attempt_at <= datetime.now(timezone.utc))) or 0
        return QueueOverview(total=sum(counts.values()), queued=counts.get("queued", 0), sending=counts.get("sending", 0),
                             sent=counts.get("sent", 0), failed=counts.get("failed", 0), due_now=due)

@app.get("/api/v1/queue", response_model=QueuePage, tags=["Queue"], dependencies=[Depends(check_api_key)])
def queue_items(status_filter: str | None = None, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    return list_emails(status_filter, limit, offset)

@app.post("/api/v1/emails/{mail_id}/retry", response_model=MailResponse, tags=["Emails"], dependencies=[Depends(check_api_key)])
def retry_email(mail_id: int):
    with SessionLocal() as db:
        row = db.get(Mail, mail_id)
        if not row: raise HTTPException(404, "Email not found")
        if row.status != "failed": raise HTTPException(409, "Only failed emails can be requeued")
        settings = get_settings(db)
        if not settings["retry_intervals_configured"]:
            raise HTTPException(409, "Retry offsets have not been configured")
        now = datetime.now(timezone.utc)
        schedule = expand_retry_schedule(list(settings["retry_intervals_seconds"]), settings["retry_intervals_repeat"])
        row.status = "queued"; row.attempts = 0; row.max_attempts = len(schedule)
        row.retry_intervals_seconds = schedule; row.retry_started_at = now
        row.next_attempt_at = now + timedelta(seconds=schedule[0]); row.last_error = None
        db.commit(); db.refresh(row)
        return mail_out(row)

@app.post("/api/v1/settings/test", response_model=SMTPTestResponse, tags=["Settings"], dependencies=[Depends(check_api_key)])
def test_smtp_settings():
    with SessionLocal() as db:
        current = get_settings(db)
    if not current.get("smtp_configured"):
        return SMTPTestResponse(ok=False, message="SMTP settings are not configured.")
    ok, message = test_smtp_connection(current)
    return SMTPTestResponse(ok=ok, message=message)


@app.get("/api/v1/settings", response_model=SettingsResponse, tags=["Settings"], dependencies=[Depends(check_api_key)])
def read_settings():
    with SessionLocal() as db: return settings_out(get_settings(db))

@app.patch("/api/v1/settings", response_model=SettingsResponse, tags=["Settings"], dependencies=[Depends(check_api_key)])
def update_settings(payload: SettingsUpdate):
    values = payload.model_dump(exclude_unset=True)
    with SessionLocal() as db:
        current = get_settings(db)
        smtp_changes = SMTP_SETTING_KEYS.intersection(values)
        if current["smtp_managed_by_env"] and smtp_changes:
            raise HTTPException(409, "The SMTP configuration is managed through environment variables and cannot be changed via the API.")
        if current["retry_intervals_managed_by_env"] and "retry_intervals_seconds" in values:
            raise HTTPException(409, "The retry schedule is managed through RETRY_INTERVALS_SECONDS and cannot be changed via the API.")
        if current["retry_intervals_repeat_managed_by_env"] and "retry_intervals_repeat" in values:
            raise HTTPException(409, "The retry repeat count is managed through RETRY_INTERVALS_REPEAT and cannot be changed via the API.")
        effective = {**current, **values}
        if effective["smtp_ssl"] and effective["smtp_starttls"]:
            raise HTTPException(422, "smtp_ssl and smtp_starttls cannot both be enabled at the same time")
        save_settings(db, values)
        return settings_out(get_settings(db))

@app.get("/api/v1/stats", tags=["System"], dependencies=[Depends(check_api_key)])
def stats():
    return queue_overview()
