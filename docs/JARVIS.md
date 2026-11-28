# Jarvis: voice co-pilot (free and local)

```
 Browser                                   Local server (uvicorn terminal.server:app)
 ┌──────────────────────┐   WS /api/voice/ws   ┌───────────────────────────────────────────────┐
 │ 🎙 Talk to Jarvis     │ ── webm blob ──────► │ voice/stt.py   faster-whisper (small.en, int8) │
 │ (hold / tap)         │                      │        │ text                                  │
 │ Hands-free toggle    │ ── 16 kHz PCM ─────► │ voice/wakeword.py openWakeWord "hey jarvis"    │
 │                      │                      │        ▼                                       │
 │ Confirm / Cancel     │ ── {"confirm"} ────► │ agents/orchestrator.py ── nlu (rules) ─┐       │
 │                      │                      │        │        (optional Ollama via    │       │
 │ panel: speech +      │ ◄── reply JSON ───── │        │         Pydantic AI, typed)    │       │
 │ tables + citations   │ ◄── WAV ──────────── │        ├─► briefing.py (read-only tools)│       │
 └──────────────────────┘                      │        ├─► guardrail.py ── PENDING ──► confirm │
  no local engines? → Web Speech API +         │        │                  └► ExecutionBridge   │
  SpeechSynthesis + POST /api/agent/ask        │ voice/tts.py   Kokoro-82M → WAV (24 kHz)      │
                                               │ agents/scanner.py  (18:50 IST, 3-bullet notes)│
                                               └───────────────────────────────────────────────┘
```

## Three agents

| Agent | What it does | Can it trade? |
|---|---|---|
| **Filing & Dividend Scanner** (`agents/scanner.py`) | Weekdays at 18:50 IST: fetches XBRL results, board-outcome PDFs and corporate actions for the watchlist. Writes 3 bullets per filing: figures, red flags, then dividend/board/guidance. | No |
| **Market Briefing** (`agents/briefing.py`) | Morning briefing, per-stock checks (price, delivery % vs 20-day average, latest board outcome, next meeting), bulk/block deals, dividends. Speaks 2–4 sentences; tables and PDF/XBRL links go to the screen. | No |
| **Risk & Execution Guardrail** (`agents/guardrail.py`) | The **only** route to an order. It prepares, reads back and waits. | Only after your explicit confirmation |

The orchestrator is a small explicit state graph rather than a LangGraph dependency. Its "interrupt" (a pending order waiting for a human) is stored in SQLite, so it survives reloads and restarts. If the rules can't understand you and `JARVIS_LLM=ollama` is set, a local model via **Pydantic AI** returns a strictly typed `Intent`. The LLM can never confirm an order. It can only propose one using numbers you actually said, and that proposal still goes through the guardrail.

## Why a voice command can't place a trade by accident

1. **Voice only *prepares*.** "Prepare a GTT buy order for ITC at 452, stop 438" creates a PENDING record and nothing else.
2. **Checks before the read-back:**
   - kill switch, daily loss limit, max positions, no duplicate holding or GTT
   - a stop-loss is required: if you don't say one, Jarvis proposes 2 × ATR and says so
   - stop distance between 0.5% and 10%, and the target must be above the price
   - position size from your 1%-risk rule, with the price rounded to the 5-paisa tick
   - **mis-hearing guard:** a price more than 15% from the last close is refused. Speech-to-text can turn 452 into 4520.
3. **Read-back:** for example, "Paper GTT buy: 221 shares of ITC when the price reaches ₹452. Stop-loss ₹438 (3.1 percent). Risk ₹3,094, 0.6 percent of capital. To place it, say confirm 4 7 2 1, or tap Confirm, within 2 minutes."
4. **Confirmation must be deliberate:** a bare "yes" or "confirm" is rejected. You must say the random 4-digit code, or click the button, which carries the order id and code. Other details:
   - The code belongs to your session.
   - Three wrong codes cancel the order.
   - It expires after `CONFIRM_TTL_SEC`.
   - Preparing a new order replaces the old one.
5. **Final checks at confirm time:** all risk checks run again. The order is claimed atomically, so it can never be placed twice. Then the bridge places it:
   - PAPER (default): a simulated GTT trigger; when it fires, a stop-loss/target GTT protects the position.
   - LIVE (Phase 2): a Kite GTT BUY, from your static IP, after the daily login.
6. **Audit trail:** every exchange goes to `agent_log`, every decision to `pending_orders`, every order to `trade_log`. On the hosted Vercel site, orders are refused.

## Voice engines (all optional, all free)

| Job | Local (best) | Zero-install fallback |
|---|---|---|
| Ears | **faster-whisper** `small.en`. Handles Indian English well; a prompt with your watchlist symbols helps it hear "COALINDIA". | Browser **Web Speech API** (`en-IN`). Chrome/Edge only, and Chrome sends the audio to Google. |
| Voice | **Kokoro-82M** (`bm_george`, `bf_emma`…), 24 kHz WAV. Turns "₹" into "rupees" and "GTT" into "G T T". | Browser **SpeechSynthesis**, prefers an en-IN voice |
| Wake word | **openWakeWord** "hey jarvis". Runs on the server, and only while the Hands-free switch is on. | Browser continuous recognition, acting only on phrases that start with "Jarvis" |
| Free-form understanding | Ollama + Pydantic AI (`qwen2.5:3b`) | Rule parser (`agents/nlu.py`) |

```bash
pip install -r requirements-local.txt -r requirements-voice.txt
sudo apt install espeak-ng            # Kokoro's phonemizer (brew install espeak-ng on macOS)
uvicorn terminal.server:app --port 8000     # open http://localhost:8000 (localhost only: no login)
python -m voice.jarvis_local                # optional: desktop "Hey Jarvis" without a browser
```

**Limits:**
- **First-run downloads:** the first use downloads the models (Whisper small.en ~460 MB, Kokoro ~330 MB). After that, everything runs offline.
- **Speed:** on a 4-core laptop CPU, expect about 1–2 s to transcribe a 5 s command and about 1 s of synthesis per sentence.
- **Accuracy:** `base.en` is faster but less accurate.
- **Wake word on Windows:** openWakeWord's default backend (tflite) may not install. This project uses its ONNX backend instead (`onnxruntime`).
- **Mic permission:** a browser grants microphone access only on `https://` or `http://localhost`.

## Endpoints

```
POST /api/agent/ask       {"text", "session_id"}            -> AgentReply (speech, tables, citations, pending)
POST /api/agent/confirm   {"session_id", "pending_id", "code"}
POST /api/agent/cancel    {"session_id"}
GET  /api/agent/pending?session_id=
POST /api/agent/scan      run the scanner now (local only)
GET  /api/voice/status    which engines are installed
POST /api/voice/ask       multipart audio -> transcript + reply + base64 WAV
WS   /api/voice/ws        push-to-talk blobs, typed text, confirm/cancel, hands-free PCM stream
```
