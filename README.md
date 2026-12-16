# Voice Ops Agent — Phase 1: Real-Time WebRTC Voice Loop & Barge-In

Phase 1 stands up the real-time browser-to-agent WebRTC voice pipeline using **Pipecat (`pipecat-ai`)**, **FastAPI**, and Pipecat's **SmallWebRTC** prebuilt browser test client. It focuses strictly on low-latency bidirectional audio and **barge-in** (mid-sentence interruption handling), without database, Redis, OTP verification, or RAG integrations yet.

## Architecture (Phase 1)

```text
Browser Mic (WebRTC)
   │
   ▼
SmallWebRTCTransport (input)
   │
   ▼
DeepgramSTTService (nova-3 streaming STT)
   │
   ▼
LLMContextAggregatorPair + SileroVADAnalyzer (barge-in / turn detection)
   │
   ▼
GoogleLLMService (gemini-2.5-flash)
   │
   ▼
CartesiaTTSService (sonic-3.6 streaming TTS with word timestamps)
   │
   ▼
SmallWebRTCTransport (output) ──▶ Browser Speaker (WebRTC)
```

## Project Layout

```text
voice-ops-agent/
├── backend/
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py              # FastAPI app, /api/offer signaling, /prebuilt UI mount
│   │   ├── config.py            # Pydantic Settings loading API keys from .env
│   │   └── pipeline/
│   │       ├── __init__.py
│   │       ├── prompts.py       # Spoken-audio customer support persona prompt
│   │       └── bot.py           # Pipecat SmallWebRTCTransport + STT/LLM/TTS + barge-in
│   ├── pyproject.toml
│   └── .env.example
└── README.md
```

## Prerequisites

1. **`uv`** (manages Python 3.11+ and virtual environments automatically):
   ```bash
   brew install uv
   # or: curl -LsSf https://astral.sh/uv/install.sh | sh
   ```
2. **API Keys** for the three real-time voice services:
   - **`DEEPGRAM_API_KEY`** — Deepgram streaming speech-to-text ([Deepgram Console](https://console.deepgram.com/))
   - **`GOOGLE_API_KEY`** — Google Gemini LLM ([Google AI Studio](https://aistudio.google.com/))
   - **`CARTESIA_API_KEY`** — Cartesia Sonic streaming text-to-speech ([Cartesia Playground](https://play.cartesia.ai/))

## Setup & Run Instructions

1. **Navigate to `backend/` and create your `.env` file:**
   ```bash
   cd voice-ops-agent/backend
   cp .env.example .env
   ```
   Edit `.env` and fill in `DEEPGRAM_API_KEY`, `GOOGLE_API_KEY`, and `CARTESIA_API_KEY`.

2. **Install dependencies (including Python 3.11+ via `uv` if needed):**
   ```bash
   uv sync
   ```

3. **Start the FastAPI + WebRTC server:**
   ```bash
   uv run uvicorn app.main:app --host 0.0.0.0 --port 7860 --reload
   ```

4. **Test in your browser:**
   - Open `http://localhost:7860/` (redirects to `http://localhost:7860/prebuilt/`).
   - Click **Connect** and allow microphone permissions.
   - Maya (Order Support) should greet you immediately.
   - **Verify barge-in:** While Maya is speaking a sentence, start talking over her. Silero VAD should trigger an immediate interruption, stop her current audio output, and respond to your new utterance.

## Useful Endpoints

- `GET /` — Redirects to the prebuilt WebRTC test UI (`/prebuilt/`)
- `GET /health` — Reports server status and whether required API keys are configured
- `POST /start` — Initializes a WebRTC session for the prebuilt UI (`sessionId` + ICE config)
- `POST /sessions/{session_id}/api/offer` & `PATCH /sessions/{session_id}/api/offer` — Session-scoped WebRTC SDP offer and trickle ICE endpoints used by the prebuilt UI
- `POST /api/offer` & `PATCH /api/offer` — Direct WebRTC SDP offer and trickle ICE endpoints
