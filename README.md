# barakah-backend

Python (Django 5 + Django Ninja + Uvicorn ASGI) backend for **Barakah** — a calm, verified Islamic short-video and lecture PWA.

## Core Features
- **Authentication & Onboarding (`/api/v1/auth/`)**: Email/Password with Argon2id hashing, 6-digit OTP Email Verification, Password Reset, and live Islamic Onboarding Topics.
- **Finite Daily Feed (`/api/v1/feed/`)**: Configurable `20`, `30`, or `50` daily watch limit resetting at Fajr, strictly capped at `120` seconds (`02:00`) per vertical Reel, with cursor pagination (`10` items/page) and pull-to-refresh rotation.
- **Topic Library & Discovery (`/api/v1/library/`)**: Curated "Popular this week", 3-column "Explore Short Clips" grid, search, topic/duration filters, and sort orders (`recent`, `popular`, `most_saved`, `shortest`).
- **2-Step Upload & Sacred Verification Queue (`/api/v1/content/`)**: Media submission pipeline with Django Admin moderation workflow (`PENDING` -> `APPROVED` / `REJECTED`).
- **Real-Time Interactions & Saved Collections (`/api/v1/interactions/`, `/api/v1/saved/`, `/ws/interactions/`)**: Likes, threaded Tadabbur comments with WebSocket streaming and profanity filtering, private Collections, and Fajr reflection reminders.

## Quick Start
```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python -m uvicorn config.asgi:application --host 0.0.0.0 --port 8000
```
- **Swagger / OpenAPI Docs**: `http://localhost:8000/api/v1/docs`
- **Django Admin Dashboard**: `http://localhost:8000/admin/`
