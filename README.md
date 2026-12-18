# Voice Ops Agent — Real-Time Support Voice Agent & Human Handoff Desk

Real-time inbound order and refund support voice agent (**Maya**) built with **Pipecat (`pipecat-ai`)**, **`pipecat-ai-flows`**, **FastAPI**, **PostgreSQL 16 + `pgvector`**, **Redis 7**, and a **React + Vite + Tailwind** split-screen demo console.

Private order records and actions (`cancel`, `return`, `refund`, `tracking`) are locked in code behind a 5-node **`FlowManager`** state machine (`greet_and_identify` → `verify_otp` → `authenticated_support` ↔ `confirm_action` → `human_handoff`) with public policy search (`search_policy`), spoken read-back confirmation guards, and live warm human handoff monitoring.

## Architecture (Phase 4)

```text
React Split-Screen Console (http://localhost:5173)
   ├── Customer Phone Panel ──▶ WebRTC (/start, /sessions/.../api/offer) ──▶ DeepgramSTTService (nova-3)
   │     ├── Live Mock SMS OTP Box (/ws/mock-sms)                                 │
   │     ├── 5-Node Stepper & Transcript (/ws/agent-desk)                         ▼
   │     └── Seeded Cheat Sheet                                              FlowManager (5 nodes)
   │                                                                              │
   └── Human Support Agent Desk ◀── /ws/agent-desk + /api/handoffs ◀──── PostgreSQL + pgvector + Redis 7
                                                                                  ▲
   ElevenLabsTTSService (eleven_flash_v2_5) ◀── _RetryingGoogleLLMService (gemini-2.5-flash)
```

## Project Layout

```text
voice-ops-agent/
├── docker-compose.yml               # pgvector/pgvector:pg16 + redis:7-alpine
├── backend/
│   ├── alembic.ini
│   ├── migrations/versions/         # 0001 baseline, 0002 Phase 3 tables, 0003 Phase 4 call_sessions & desk
│   ├── knowledge_base/              # 8 Markdown policy files ingested into pgvector
│   ├── app/
│   │   ├── main.py                  # FastAPI + WebRTC signaling + /ws/agent-desk + /api/handoffs
│   │   ├── config.py                # Pydantic Settings (API keys, DB, Redis, RAG, CORS)
│   │   ├── db/                      # Async SQLAlchemy engine, ORM models, idempotent seed.py
│   │   ├── rag/                     # FastEmbed ONNX (BAAI/bge-small-en-v1.5) + pgvector retrieval
│   │   ├── rules/                   # Deterministic eligibility rules & policy_config.py
│   │   ├── services/                # OTP, confirmation tokens, event_bus, handoff_service, transactions, audit
│   │   ├── tools/                   # Order queries, policy search, transaction helpers
│   │   └── pipeline/                # SmallWebRTC + Deepgram + Gemini + ElevenLabs + FlowManager
│   └── tests/                       # Phase 2–4 automated unit & integration tests
├── frontend/                        # React + Vite + TypeScript + Tailwind split-screen UI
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

3. **Run Alembic migrations, ingest policy docs, and seed test data:**
   ```bash
   uv run alembic upgrade head
   uv run python -m app.rag.ingest
   uv run python -m app.db.seed
   ```

4. **Start the FastAPI + WebRTC backend (`--loop asyncio` required):**
   ```bash
   uv run uvicorn app.main:app --host 0.0.0.0 --port 7860 --loop asyncio
   ```

5. **Start the React split-screen frontend (new terminal inside `voice-ops-agent/frontend/`):**
   ```bash
   cd ../frontend
   npm install
   npm run dev
   ```

6. **Open the UIs:**
   - **Split-Screen Voice Ops & Agent Desk:** `http://localhost:5173/`
   - **Fallback Prebuilt WebRTC Client:** `http://localhost:7860/prebuilt/`
   - **Latest OTP JSON (dev):** `http://localhost:7860/api/debug/latest-otp`

## Seeded Test Customers & Orders

| Customer | 10-Digit Phone | Orders |
| :--- | :--- | :--- |
| Alex Rivera | `9876543210` | `ORD-1001` (Wireless Headphones, `out_for_delivery`), `ORD-1002` (Mechanical Keyboard, `delivered` 3 days ago) |
| Priya Nair | `9876543211` | `ORD-1003` (Smartwatch, `delivered` 25 days ago), `ORD-1004` (Clearance Earbuds, `delivered` 2 days ago, `is_final_sale=True`) |
| Sam Carter | `9876543212` | `ORD-1005` (4K Monitor, `processing`), `ORD-1006` (USB-C Hub, `shipped`), `ORD-1007` (Laptop Stand, `cancelled`) |

## Useful Endpoints

- `GET /` — Redirects to `/prebuilt/`
- `GET /health` — Server status and API key check
- `GET /api/config/public` — Public non-sensitive UI flags (`mock_sms_enabled`, `otp_ttl_seconds`)
- `GET /api/calls/active` — Active call snapshot for mid-call browser refresh
- `GET /api/handoffs` — Latest 25 warm handoff tickets (`created_at DESC`)
- `PATCH /api/handoffs/{ticket_id}` — Transition ticket status (`ASSIGNED`, `RESOLVED`) with `AuditLog`
- `WS /ws/agent-desk` — Live call state, transcript turns, tool badges, and handoff updates
- `GET /api/debug/latest-otp` & `WS /ws/mock-sms` — Mock SMS OTP stream when debug flags are enabled
- `POST /start`, `POST|PATCH /sessions/{session_id}/api/offer`, `POST|PATCH /api/offer` — SmallWebRTC signaling endpoints
