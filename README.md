# Mail Relay

Mail-relay is a standalone SMTP email delivery service built with FastAPI, SQLAlchemy 2.0, and `pydantic-settings`. It stores outgoing messages in a database-backed queue, sends them sequentially, retries failed deliveries according to an absolute retry schedule, supports priorities and idempotent submissions, enforces optional SMTP send limits, and exposes a REST API for configuration and monitoring.

## Quick start with SQLite and Docker

1. Copy the example environment file:

   ```powershell
   Copy-Item .env.example .env
   ```

   ```bash
   cp .env.example .env
   ```

2. Set a strong `API_KEY` in `.env`. If SMTP credentials will be configured through the API, also set a Fernet key as `SMTP_ENCRYPTION_KEY`:

   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

3. Start Mail-relay:

   ```bash
   docker compose -f compose.sqlite.yaml up -d --build
   ```

The SQLite database is stored locally at `./data/mail-relay.db`. This local setup publishes port 8000 for development and testing. For a container-only deployment, use `compose.internal.yaml` as described below.

- Swagger UI: <http://localhost:8000/docs>
- OpenAPI schema: <http://localhost:8000/openapi.json>
- Health check: <http://localhost:8000/health>

Stop the container with `docker compose -f compose.sqlite.yaml down`. The local database file remains in place. To reset the test database, stop the container and delete `data/mail-relay.db`.

All `/api/v1/*` endpoints require the `X-API-Key` header. The `API_KEY` setting is mandatory.

## Configuration

All environment variables are loaded centrally through `pydantic-settings` in `app/config.py`. The `.env` file is loaded automatically when running locally. Docker passes it to the container through `env_file`.

| Variable | Default | Description |
|---|---:|---|
| `API_KEY` | Required | API authentication key |
| `DATABASE_URL` | `sqlite:////data/mail-relay.db` | SQLAlchemy database URL |
| `SMTP_ENCRYPTION_KEY` | Empty | Fernet key for API-stored SMTP passwords |
| `SMTP_HOST` | Empty | SMTP hostname; when set, SMTP configuration is managed by ENV |
| `SMTP_PORT` | `587` | SMTP port |
| `SMTP_USERNAME` | Empty | SMTP username |
| `SMTP_PASSWORD` | Empty | SMTP password for ENV-managed SMTP configuration |
| `SMTP_FROM` | `mail-service@example.com` | Sender address |
| `SMTP_STARTTLS` | `true` | Upgrade the connection with STARTTLS |
| `SMTP_SSL` | `false` | Use implicit TLS |
| `RETRY_INTERVALS_SECONDS` | Empty | Comma-separated absolute retry offsets in seconds |
| `RETRY_INTERVALS_REPEAT` | `0` | Number of additional repetitions of the retry schedule |
| `SENT_EMAIL_RETENTION_DAYS` | `7` | Retention period for sent email records; `0` disables cleanup |
| `POLL_INTERVAL_SECONDS` | `5` | Queue worker polling interval |

`SMTP_SSL=true` and `SMTP_STARTTLS=true` cannot be enabled simultaneously. If `SMTP_HOST` is set, SMTP settings are read from the environment and cannot be changed through the API. If it is empty, SMTP can be configured through `PATCH /api/v1/settings`.

`SMTP_ENCRYPTION_KEY` must be configured when SMTP passwords are stored through the API. The password is encrypted with Fernet and is never returned by the API. Keep the encryption key safe and stable; encrypted passwords cannot be recovered if the key is lost.

### Database backends

The database backend is selected through `DATABASE_URL`:

```dotenv
# SQLite (local testing / one Mail-relay instance)
DATABASE_URL=sqlite:////data/mail-relay.db

# PostgreSQL
DATABASE_URL=postgresql+psycopg://mailqueue:password@db:5432/mailqueue

# MySQL or MariaDB
DATABASE_URL=mysql+pymysql://mailqueue:password@db:3306/mailrelay
```

SQLite is intended for local testing and a single Mail-relay instance. Use PostgreSQL or a supported MySQL/MariaDB deployment for multiple instances or workers.

### Database initialization

At startup, SQLAlchemy runs `Base.metadata.create_all()` and applies the additive 1.6.0 schema updates required for priority and idempotency fields. Existing email records receive the default priority `normal`. No existing email content or delivery state is rewritten.

## API overview

All endpoints below are protected by `X-API-Key`, except for `/health`.

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/v1/emails` | Add an email to the queue (supports priority and `Idempotency-Key`) |
| `GET` | `/api/v1/emails` | List emails with pagination and optional status filter |
| `GET` | `/api/v1/emails/{id}` | Get an email and its delivery status |
| `DELETE` | `/api/v1/emails/{id}` | Delete an email unless it is currently being sent |
| `POST` | `/api/v1/emails/{id}/retry` | Requeue a failed email using the current retry configuration |
| `GET` | `/api/v1/queue` | List queue entries |
| `GET` | `/api/v1/queue/overview` | Get queue counts by status |
| `GET` | `/api/v1/settings` | Read effective settings and configuration sources |
| `PATCH` | `/api/v1/settings` | Update API-managed SMTP and retry settings |
| `POST` | `/api/v1/settings/test` | Test SMTP connectivity and authentication without sending an email |
| `GET` | `/api/v1/stats` | Queue, daily, delivery-performance, and rate-limit statistics |

### Submit an email

```bash
curl -X POST http://localhost:8000/api/v1/emails \
  -H "Content-Type: application/json" \
  -H "X-API-Key: YOUR_API_KEY" \
  -H "Idempotency-Key: order-12345-confirmation" \
  -d '{"to":["recipient@example.com"],"subject":"Test","text":"Hello from Mail-relay","priority":"high"}'
```

HTML, CC, BCC, and Base64-encoded attachments are also supported.

### Test SMTP settings

`POST /api/v1/settings/test` connects to the configured SMTP server, negotiates SSL/STARTTLS as configured, authenticates when a username is configured, and closes the connection. It does not send an email and does not create a queue entry. The connection timeout is 10 seconds.

```bash
curl -X POST http://localhost:8000/api/v1/settings/test \
  -H "X-API-Key: YOUR_API_KEY"
```

Example response:

```json
{
  "ok": true,
  "message": "SMTP connection and authentication successful."
}
```

Failure responses contain a safe diagnostic message. SMTP passwords are never included in the response or diagnostic text.

### Delete an email

```bash
curl -X DELETE http://localhost:8000/api/v1/emails/123 \
  -H "X-API-Key: YOUR_API_KEY"
```

Queued, failed, and sent emails can be deleted. An email with status `sending` cannot be deleted and returns `409 Conflict`.

## Priority and idempotency

Each email can use the `priority` field with one of these values:

- `high`
- `normal` (default)
- `low`

The worker always selects due emails by priority first, then FIFO by creation time within the same priority. An email that is already being sent is never interrupted by a newly queued higher-priority email.

Optionally provide an `Idempotency-Key` HTTP header when submitting an email:

```http
POST /api/v1/emails
X-API-Key: YOUR_API_KEY
Idempotency-Key: order-12345-confirmation
```

Submitting the same key with the same payload returns the original email record and does not enqueue a duplicate. Reusing the key with a different payload returns `409 Conflict`. Keys are unique across the Mail-relay instance and remain reserved while the corresponding email record exists.

## SMTP send limits

Set `MAX_EMAILS_PER_MINUTE` and/or `MAX_EMAILS_PER_HOUR` to limit SMTP delivery attempts globally. `0` means unlimited. The worker leaves messages in the queue when a limit is reached and resumes automatically when capacity becomes available. The limits count SMTP attempts, including attempts that fail, to avoid exceeding the configured outbound request rate. The attempt timestamps are retained for one hour.

```dotenv
MAX_EMAILS_PER_MINUTE=60
MAX_EMAILS_PER_HOUR=1000
```

## Internal Docker deployment

For a deployment where Mail-relay must not be reachable through a host port, create a shared external Docker network once:

```bash
docker network create backend
```

Start Mail-relay using the internal Compose file:

```bash
docker compose -f compose.internal.yaml up -d --build
```

The service exposes port `8000` only to containers attached to the `backend` network. There is no `ports` mapping. Other containers that need to send email must also join that network and can call:

```text
http://mail-relay:8000
```

Keep the `X-API-Key` header enabled even on the internal network. If your application uses a different shared network name, change the external network name in `compose.internal.yaml` accordingly.

## Statistics endpoint

`GET /api/v1/stats` returns JSON for a separate monitoring application. It includes queue counts, daily accepted/sent/failed counts, average delivery time, and current send-attempt usage against the configured rate limits. `sent` means the SMTP server accepted the message; it does not prove delivery to the recipient's inbox.

## Retry schedule

`RETRY_INTERVALS_SECONDS` contains absolute offsets in seconds from the original enqueue time. The first value may be greater than zero. Values must be sorted in ascending order; duplicates are allowed and cause attempts to run consecutively when they become due.

For example:

```dotenv
RETRY_INTERVALS_SECONDS=30,60,300
RETRY_INTERVALS_REPEAT=2
```

This produces the following attempt times, all relative to the original enqueue time:

| Attempt | Offset |
|---:|---:|
| 1 | 30 seconds |
| 2 | 60 seconds |
| 3 | 300 seconds |
| 4 | 330 seconds |
| 5 | 360 seconds |
| 6 | 600 seconds |
| 7 | 630 seconds |
| 8 | 660 seconds |
| 9 | 900 seconds |

Each additional repetition shifts the complete schedule by the last offset in the base schedule. `RETRY_INTERVALS_REPEAT=0` means the base schedule runs once without additional repetitions. The repeat count is limited to 99, and the expanded schedule is limited to 10,000 attempts.

If `RETRY_INTERVALS_SECONDS` is not set, configure `retry_intervals_seconds` through `PATCH /api/v1/settings`. If `RETRY_INTERVALS_REPEAT` is not set, configure `retry_intervals_repeat` through the API. Environment-managed values are read-only through the API.

The expanded schedule is stored with each email when it is queued. Changes to global settings affect new emails only. A manual retry uses the current schedule and starts its time calculation again from the manual retry time. Once all scheduled attempts have been used, the email status becomes `failed`.

The worker sends one email at a time. If the process stops after the SMTP server accepted a message but before Mail-relay saved the success state, a duplicate delivery is possible (at-least-once delivery semantics).

## Sent email retention

`SENT_EMAIL_RETENTION_DAYS` controls automatic deletion of sent email records. The default is `7`. Cleanup runs in the background approximately once per hour and deletes only records with status `sent` whose `sent_at` timestamp is older than the retention cutoff. Queued, sending, and failed emails are not removed by this cleanup.

Set `SENT_EMAIL_RETENTION_DAYS=0` to disable automatic cleanup. Manual deletion through `DELETE /api/v1/emails/{id}` remains available.

## SMTP configuration through the API

When `SMTP_HOST` is empty, SMTP settings can be stored through the API:

```http
PATCH /api/v1/settings
Content-Type: application/json
X-API-Key: YOUR_API_KEY
```

```json
{
  "smtp_host": "smtp.example.com",
  "smtp_port": 587,
  "smtp_username": "mailer@example.com",
  "smtp_password": "secret",
  "smtp_from": "mailer@example.com",
  "smtp_starttls": true,
  "smtp_ssl": false,
  "retry_intervals_seconds": [30, 60, 300],
  "retry_intervals_repeat": 2
}
```

The SMTP password is encrypted before it is stored. `GET /api/v1/settings` returns only `smtp_password_configured`, never the password itself.
