# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Backend for **Barakah**, a verified Islamic short-video and lecture PWA: Django 5.1 + Django Ninja, served by Uvicorn (ASGI). The frontend is a separate Next.js app.

## Commands

Use Python 3.12 (what the Dockerfile runs). On 3.14, Django 5.1's test client crashes with `'super' object has no attribute 'dicts'` on tests that render a 404 template.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_barakah          # canonical topics only
python -m uvicorn config.asgi:application --port 8000 --reload   # needed for /ws/interactions/

python manage.py test apps                                        # all tests
python manage.py test apps.moderation.tests.DecisionEngineTests   # one class (append .test_name for one method)
python manage.py makemigrations --check --dry-run
```

No linter or formatter is configured. API docs are at `/api/v1/docs`.

Maintenance commands, run by hand or an external scheduler (there is no Celery): `purge_stale_uploads`, `purge_deleted_clips`, `ensure_search_indexes [--check]`, `generate_clip_posters`, `sync_s3_clips`, `generate_vapid_keys`.

## Settings

- `manage.py` defaults to `config.settings.local`; `asgi.py` defaults to `production`. For local Uvicorn, set `DJANGO_SETTINGS_MODULE=config.settings.local` in `.env` or the shell.
- Local uses SQLite unless `USE_POSTGRES=True`. S3, Redis, Gemini, VAPID and ffmpeg are all optional locally, each with a fallback.
- Production refuses to boot without a strong `DJANGO_SECRET_KEY`, a non-default `DJANGO_ADMIN_PATH`, a database and `BREVO_API_KEY`. Email goes only through Brevo's HTTPS API, since Railway blocks SMTP.
- Deployment is Railway via the Dockerfile: `migrate` and `createcachetable` run on boot, with **one** Uvicorn worker. The health check is `/api/v1/health`.

## Architecture

All routers are mounted in [config/api.py](config/api.py) under `/api/v1/`. Each app keeps its endpoints in `api.py` and Pydantic schemas in `schemas.py`; several `api.py` files are large and also hold serialization and business logic. Models extend `TimeStampedUUIDModel`.

**Errors.** Raise `StructuredAPIError(status_code, code, message, field_errors)` (defined in `apps/accounts/api.py`). Every error reaches the frontend as `{status, code, message, field_errors}`.

**Auth** is checked inside each view, not through Ninja's `auth=`: use `require_authenticated_user` or `get_optional_user` from `apps/accounts/auth.py`. Credentials are a Django session, the `barakah_http_token` HttpOnly cookie or a Bearer JWT. Bumping `User.token_version` revokes all of a user's tokens. WebSockets can use a 60-second ticket that REST endpoints reject. Rate limiting is `apps/common/ratelimit.py`; scopes starting with `auth_` fail closed if the cache is down.

**Clip soft delete.** `Clip.objects` hides creator-deleted clips. Use `Clip.all_objects` only for moderation, admin, purge and quota counting (deleted posts still count against daily limits). Deletion (`deleted_at`) is independent of `verification_status`. Public surfaces must also filter to `APPROVED`.

**Upload and verification.** This spans `content`, `moderation` and `notifications`:

1. Uploads go to private `quarantine` storage and are tracked as `UploadedMedia`. File type is checked from the bytes, never the name or Content-Type.
2. Submit creates a `Clip` and calls `enqueue_verification` on commit, which runs `moderation/tasks.py::verify_submission` in a daemon thread.
3. The pipeline does file normalization, SHA-256 matching against earlier decisions, text rules, then Gemini. `moderation/decision.py::decide` is pure (no I/O) and turns the result into an outcome.
4. `moderation/services.py` owns all status transitions. `publish()` copies media to public storage and then marks `APPROVED`.

Invariants:
- The pipeline never sets `REJECTED` and never issues a `Strike`. It can only propose (`AUTO_REJECTED`); a human reviewer confirms.
- It fails closed: errors, blocked or missing AI responses go to human review, never to approval.
- All `google-genai` calls stay in `moderation/ai/client.py`. Prompts are versioned files in `ai/prompts/`, selected by `MODERATION_PROMPT_VERSION`. Production refuses free-tier Gemini calls unless explicitly allowed.

**Feed.** The feed is finite by design. `DailyWatchSession` stores a per-user deck for one Fajr-to-Fajr cycle, and slot indices are counted once so scrolling back never double-counts. `feed/ranking.py` orders candidates deterministically per (user, cycle, refresh seed) so pagination stays stable.

**Background work and realtime.** Verification, Web Push and HLS packaging run in in-process threads, so a restart loses in-flight work. `apps/common/realtime.py` fans events out to `/ws/interactions/` (handled directly in `config/asgi.py`, without Channels) through Redis when `REDIS_URL` is set, otherwise in memory.

**Media URLs.** Resolve them through the `Clip.resolved_*` properties and `apps/common/cdn.py` rather than reading the raw URL fields.

**Search.** Library search relies on `pg_trgm` indexes built by migration 0011, which logs failures instead of raising. `ensure_search_indexes` repairs them.

## Testing notes

- Set `MODERATION_SYNC_MODE=True` and `PUSH_SEND_SYNC=True` through `override_settings` to run background work inline.
- Call `cache.clear()` in `setUp`: rate-limit counters are shared across tests and can cause unrelated 429s.
- Tests that write media should override `STORAGES` with temporary directories, as `ModerationEndToEndTests` does.

## Domain limits

Code and settings are the source of truth; `README.md` is out of date on these. Clips are capped at 180 seconds (`BARAKAH_MAX_CLIP_DURATION_SECONDS`), and the daily watch limit is 30, 50 or 75 (`BARAKAH_ALLOWED_DAILY_LIMITS`). Upload and post quotas by trust level are in `moderation/trust.py`.
