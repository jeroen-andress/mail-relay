# Mail Relay

Standalone SMTP mail service using FastAPI, SQLAlchemy 2.0, a configurable database, a fixed retry schedule, and queue monitoring.

## Quick Start with SQLite (Docker)

```bash
cp .env.example .env
```

Set at least one custom `API_KEY` in `.env`. If you plan to configure SMTP via the REST API later, also generate a Fernet key:

```bash
python -c “from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())”
```

Enter it as `SMTP_ENCRYPTION_KEY` in `.env`. Then:

```bash
docker compose -f compose.sqlite.yaml up -d --build
```

The SQLite database is stored directly in the project directory at `./data/mail-relay.db`. You can back up, copy, or open the file there using an SQLite tool.

- Swagger UI: http://localhost:8000/docs
- OpenAPI: http://localhost:8000/openapi.json
- Health: http://localhost:8000/health

To stop: `docker compose -f compose.sqlite.yaml down`. The persistent volume remains intact. To delete the test data, additionally run `docker compose -f compose.sqlite.yaml down -v`.

All `/api/v1/*` endpoints require the `X-API-Key` header. `API_KEY` must be set.

## Configuration with pydantic-settings

All environment variables are loaded centrally in `app/config.py` via `pydantic-settings`. Locally, `.env` is automatically read; in Docker, the variables are passed to the container via `env_file`. Types and valid ranges are validated at startup.

Important parameters:

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `sqlite:////data/mail-relay.db` | SQLAlchemy database URL |
| `API_KEY` | – | API protection, required |
| `SMTP_ENCRYPTION_KEY` | – | Fernet key for API-stored SMTP passwords |
| `SMTP_HOST` | empty | SMTP host; enables ENV configuration |
| `SMTP_PORT` | `587` | SMTP port |
| `SMTP_USERNAME` | empty | SMTP username |
| `SMTP_PASSWORD` | empty | SMTP password |
| `SMTP_FROM` | `mail-service@example.com` | Sender address |
| `SMTP_STARTTLS` | `true` | Use STARTTLS |
| `SMTP_SSL` | `false` | Use implicit TLS |
| `RETRY_INTERVALS_SECONDS` | empty | Absolute retry intervals, comma-separated |
| `POLL_INTERVAL_SECONDS` | `5` | Worker polling interval in seconds |

`SMTP_SSL=true` and `SMTP_STARTTLS=true` cannot be set simultaneously. If `SMTP_HOST` is set, the SMTP configuration is read exclusively from ENV and cannot be changed via the API. Without `SMTP_HOST`, configuration is possible via `PATCH /api/v1/settings`.

`SMTP_ENCRYPTION_KEY` is required whenever an SMTP password needs to be stored via the API or an encrypted password needs to be read. Store the key securely; without this key, stored passwords cannot be decrypted.

## Database Backends

The database is selected via `DATABASE_URL`. The application uses SQLAlchemy 2.0 and generic ORM types.

```dotenv
# SQLite (local development / single instance)
DATABASE_URL=sqlite:////data/mail-relay.db

# PostgreSQL
DATABASE_URL=postgresql+psycopg://mailqueue:password@db:5432/mailqueue

# MySQL or MariaDB
DATABASE_URL=mysql+pymysql://mailqueue:password@db:3306/mailrelay
```

SQLite is intended for local testing and a single mail relay instance. For multiple instances/workers, PostgreSQL or a supported MySQL/MariaDB backend should be used.

### PostgreSQL with Docker Compose

The optional PostgreSQL instance can be started additionally:

```bash
# Set POSTGRES_PASSWORD in .env
docker compose -f compose.yaml -f compose.postgres.yaml up -d --build
```

For SQLite, however, the following is sufficient:

```bash
docker compose -f compose.sqlite.yaml up -d --build
```

## Database Schema

Upon startup, the application executes `Base.metadata.create_all()`. This creates any missing tables; existing tables are **not** modified or migrated to new model versions. For future schema changes, a suitable manual adjustment or a new schema design must be provided.

## Submit an Email

```bash
curl -X POST http://localhost:8000/api/v1/emails \
  -H ‘Content-Type: application/json’ -H ‘X-API-Key: YOUR_API_KEY’ \
  -d ‘{“to”:[“empfaenger@example.com”],“subject”:“Test”,‘text’:“Hello from the queue”}’
```

HTML, CC, BCC, and attachments (Base64) are also supported.

## Queue and Monitoring

- `GET /api/v1/queue/overview` – Count of all statuses and emails ready to be sent immediately
- `GET /api/v1/queue?status_filter=queued&limit=50&offset=0` – paginated queue
- `GET /api/v1/emails/{id}` – Status of an email
- `GET /api/v1/emails` – paginated list of emails
- `POST /api/v1/emails/{id}/retry` – Re-queue a failed email
- `GET /api/v1/settings` – actual configuration
- `PATCH /api/v1/settings` – API configuration
- `GET /api/v1/stats` – alias for queue overview

## SMTP Configuration via API

If `SMTP_HOST` is not set, SMTP can be configured via the API:

```http
PATCH /api/v1/settings
Content-Type: application/json
X-API-Key: YOUR_API_KEY
```

```json
{
  “smtp_host”: “smtp.example.com”,
  “smtp_port”: 587,
  “smtp_username”: “mailer@example.com”,
  “smtp_password”: “secret”,
  “smtp_from”: “mailer@example.com”,
  “smtp_starttls”: true,
  “smtp_ssl”: false
}
```

The password is stored in the database in an encrypted format using Fernet and is never returned in API responses. `GET /api/v1/settings` returns `smtp_password_configured` instead.

## Retry Times

The retry strategy is based on absolute times in seconds since the item was added to the queue, not on intervals since the previous attempt. The first attempt to send the message is also determined by the first value and can therefore be intentionally delayed.

Example:

```dotenv
RETRY_INTERVALS_SECONDS=30,60,300,600,3600
```

Or via the API if the ENV variable is empty:

```json
{
  “retry_intervals_seconds”: [30, 60, 300, 600, 3600]
}
```

In this example, the first attempt to send the email occurs 30 seconds after submission, the second after 60 seconds, the third after 5 minutes, and so on. All times are relative to the same submission time. The ENV configuration is read-only via the API. Identical values are allowed and indicate immediately consecutive attempts at the same time. The list must be sorted in ascending order; the first value may also be greater than `0`. Once all entries have been exhausted, the email is assigned the status `failed`.

The retry list is stored with the email upon submission. Changes to the global configuration affect only new emails. A manual retry adopts the currently valid list and restarts the schedule.

The worker processes one email at a time in sequence. Orphaned `sending` entries are rescheduled after ten minutes. A process termination after SMTP delivery but before the success is saved can result in duplicate delivery (at-least-once behavior).

## Version 1.0.0

- Centralized configuration via `pydantic-settings` and `.env`.
- Alembic and all migrations removed.
- Missing tables are initialized using SQLAlchemy’s `Base.metadata.create_all()`.
- SQLite Docker Compose added for local testing.
- SQLAlchemy database selection remains configurable via `DATABASE_URL`.
