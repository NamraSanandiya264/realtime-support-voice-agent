# Voice Ops Agent — Phase 2: PostgreSQL, Redis, Seed Orders & Pipecat Flows OTP Gate

Real-time inbound order and refund support voice agent built with **Pipecat (`pipecat-ai`)**, **`pipecat-ai-flows`**, **FastAPI**, **PostgreSQL 16**, and **Redis 7**.

In Phase 2, private order records live in PostgreSQL and are structurally locked behind a 4-node **`FlowManager`** state machine (`greet_and_identify` → `verify_otp` → `authenticated_support` → `human_handoff`). Until a caller verifies a 6-digit OTP stored in Redis (5-minute TTL, max 2 attempts), the LLM has **no order-lookup tool**.

## Architecture (Phase 2)

```text
Browser Mic/Speaker (WebRTC via /prebuilt/)
   │
   ▼
SmallWebRTCTransport ──▶ DeepgramSTTService (nova-3)
   │                         │
   │                         ▼
   │                    FlowManager (4-node OTP gate)
   │                    ├─ 1. greet_and_identify (identify_caller)
   │                    ├─ 2. verify_otp         (verify_otp_code, escalate_to_human)
   │                    ├─ 3. authenticated_support (get_order_status, escalate_to_human)
   │                    └─ 4. human_handoff      (no tools)
   │                         │
   │                         ├──▶ PostgreSQL 16 (customers, orders)
   │                         └──▶ Redis 7 (otp:{customer_id}, latest_otp + /ws/mock-sms)
   │
   └── ElevenLabsTTSService ◀── GoogleLLMService (gemini-2.5-flash)
```

## Project Layout

```text
voice-ops-agent/
├── docker-compose.yml               # PostgreSQL 16 + Redis 7 with healthchecks & volumes
├── backend/
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py                  # FastAPI + WebRTC signaling + /ws/mock-sms + /api/debug/latest-otp
│   │   ├── config.py                # Pydantic Settings (API keys, DB, Redis, OTP TTL)
│   │   ├── db/
│   │   │   ├── __init__.py
│   │   │   ├── session.py           # Async SQLAlchemy engine, session factory, init_db()
│   │   │   ├── models.py            # Customer (strict 10-digit phone) & Order ORM models
│   │   │   └── seed.py              # Idempotent seed script (3 customers, 7 orders)
│   │   ├── services/
│   │   │   ├── __init__.py
│   │   │   └── otp_service.py       # Redis OTP generation, verification, 2-attempt lockout & WS broadcast
│   │   ├── tools/
│   │   │   ├── __init__.py
│   │   │   └── orders.py            # Strict 10-digit phone normalizer + async PostgreSQL queries
│   │   └── pipeline/
│   │       ├── __init__.py
│   │       ├── bot.py               # SmallWebRTC + STT/LLM/TTS + FlowManager
│   │       ├── flows.py             # 4-node Pipecat Flows state machine
│   │       └── prompts.py           # Voice-optimized role and per-node instructions
│   ├── pyproject.toml
│   └── .env.example
└── README.md
```

## Prerequisites

- **Docker** & **Docker Compose** (for PostgreSQL 16 & Redis 7)
- **`uv`** (Python 3.11+ package/environment manager)
- **API Keys** in `backend/.env`:
  - `DEEPGRAM_API_KEY`
  - `GOOGLE_API_KEY`
  - `ELEVENLABS_API_KEY`

## Setup & Run Instructions

1. **Start PostgreSQL and Redis via Docker Compose** (from `voice-ops-agent/`):
   ```bash
   docker compose up -d
   ```

2. **Install Python dependencies and configure `.env`** (from `voice-ops-agent/backend/`):
   ```bash
   cd backend
   cp .env.example .env   # if not already created; add your API keys
   uv sync
   ```

3. **Seed the PostgreSQL database** (idempotent — safe to re-run):
   ```bash
   uv run python -m app.db.seed
   ```

4. **Start the FastAPI + WebRTC server:**
   ```bash
   uv run uvicorn app.main:app --host 0.0.0.0 --port 7860 --loop asyncio --reload
   ```

5. **Open the Browser Test Client & Watch Mock SMS OTPs:**
   - Voice UI: `http://localhost:7860/` (redirects to `/prebuilt/`)
   - Latest OTP JSON: `http://localhost:7860/api/debug/latest-otp`
   - Live OTP WebSocket: `ws://localhost:7860/ws/mock-sms`
   - Prominent terminal logs also print every generated OTP (`[MOCK SMS] OTP for ...`).

## Seeded Test Customers & Orders

| Customer | 10-Digit Phone | Orders |
| :--- | :--- | :--- |
| Alex Rivera | `9876543210` | `ORD-1001` (Wireless Headphones, `out_for_delivery`), `ORD-1002` (Mechanical Keyboard, `delivered` 3 days ago) |
| Priya Nair | `9876543211` | `ORD-1003` (Smartwatch, `delivered` 25 days ago), `ORD-1004` (Clearance Earbuds, `delivered` 2 days ago, `is_final_sale=True`) |
| Sam Carter | `9876543212` | `ORD-1005` (4K Monitor, `processing`), `ORD-1006` (USB-C Hub, `shipped`), `ORD-1007` (Laptop Stand, `cancelled`) |

## Useful Endpoints

- `GET /` — Redirects to the prebuilt WebRTC test UI (`/prebuilt/`)
- `GET /health` — Server status and API key check
- `GET /api/debug/latest-otp` — Most recent active OTP stored in Redis
- `WS /ws/mock-sms` — Live WebSocket stream of generated mock SMS OTP payloads
- `POST /start`, `POST|PATCH /sessions/{session_id}/api/offer`, `POST|PATCH /api/offer` — SmallWebRTC signaling endpoints
