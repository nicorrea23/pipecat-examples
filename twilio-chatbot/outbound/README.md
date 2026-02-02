# Twilio Chatbot: Outbound

Pipecat-based outbound call bot that integrates with Twilio for automated voice calls with credit verification workflows. Includes a web dashboard for viewing call transcripts and continuing conversations via chat.

## Features

- Outbound voice calls via Twilio
- Credit verification conversation flow in Spanish (Sofia Sierra, SOIC agent)
- Real-time transcript logging to SQLite
- Web dashboard to view call history and transcripts
- Multichannel chat: continue voice conversations via text with full history preserved
- Google Gemini 2.0 Flash LLM, Deepgram STT, Cartesia TTS

## Architecture

```
curl /dialout → Twilio REST API → Call initiated → TwiML fetched →
WebSocket connection → Bot pipeline (STT → LLM → TTS) → Transcript saved to SQLite

Dashboard: /dashboard → View calls → View transcript → Continue via chat
```

## Project Structure

```
outbound/
  server.py               # FastAPI server (endpoints, dashboard, chat API)
  bot.py                  # Pipecat pipeline (STT → LLM → TTS + transcript loggers)
  server_utils.py         # Twilio integration utilities
  prompts.py              # System prompt for the verification agent
  db.py                   # SQLite database (calls + messages tables)
  transcript_processor.py # Pipeline processors for logging transcripts
  static/
    dashboard.html        # Web UI for call list, transcripts, and chat
  pyproject.toml          # Dependencies
  .env                    # Environment variables (not committed)
```

## Prerequisites

- Python 3.10+ (tested with 3.13)
- `uv` package manager
- A Twilio account with Account SID, Auth Token, and a purchased phone number
- API keys: Google (LLM), Deepgram (STT), Cartesia (TTS)

## Setup

1. Install dependencies:

```bash
cd outbound
uv sync
```

2. Create your `.env` file with the following variables:

```bash
# AI Services
GOOGLE_API_KEY=your-google-api-key
DEEPGRAM_API_KEY=your-deepgram-api-key
CARTESIA_API_KEY=your-cartesia-api-key
ELEVENLABS_API_KEY=your-elevenlabs-api-key

# Twilio credentials
TWILIO_ACCOUNT_SID=your-account-sid
TWILIO_AUTH_TOKEN=your-auth-token

# Environment configuration
ENV=local
LOCAL_SERVER_URL=https://your-tunnel-url.lhr.life
TTS_PROVIDER=cartesia   # cartesia or elevenlabs
ELEVENLABS_VOICE_ID=    # required if TTS_PROVIDER=elevenlabs
```

Get your Twilio credentials from the [Twilio Console Dashboard](https://console.twilio.com/).

## Local Development

You need **3 terminals** to run the full setup.

### Terminal 1: Start the tunnel

Use [localhost.run](https://localhost.run) to expose your local server (no install needed):

```bash
ssh -R 80:localhost:7860 localhost.run
```

This will output a public URL like `https://f05982ccb5cab5.lhr.life`. Copy it and update `LOCAL_SERVER_URL` in your `.env` file. Make sure there is **no trailing slash**.

> Note: The URL changes every time you restart the tunnel. Always update `.env` when you get a new URL.

### Terminal 2: Start the server

```bash
uv run server.py
```

The server starts on port 7860.

### Terminal 3: Make an outbound call

```bash
curl -X POST https://e881f7777c27a6.lhr.life/dialout \
  -H "Content-Type: application/json" \
  -d '{
    "to_number": "+573107721160",
    "from_number": "+576012542601"
  }'
```

Replace:
- `your-tunnel-url.lhr.life` with the URL from Terminal 1
- `+573107721160` with the phone number to call (E.164 format)
- `+576012542601` with your Twilio phone number (E.164 format)

> The `from_number` must be a phone number owned by your Twilio account.

## Web Dashboard

Open `http://localhost:7860/dashboard` in your browser to:

- View all calls with metadata (call SID, phone numbers, timestamps, status)
- Click a call to see the full transcript with voice/chat channel tags
- Continue the conversation via the chat input at the bottom of the transcript

The chat uses the same system prompt and full conversation history (voice + chat), so the LLM has full context from the call.

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/dialout` | Initiate an outbound call |
| POST | `/twiml` | TwiML response for Twilio (internal) |
| WS | `/ws` | WebSocket for Twilio Media Streams (internal) |
| GET | `/dashboard` | Web dashboard UI |
| GET | `/api/calls` | List all calls (JSON) |
| GET | `/api/calls/{id}` | Get call with transcript (JSON) |
| POST | `/api/chat` | Send a chat message to continue a conversation |

### Chat API

```bash
curl -X POST http://localhost:7860/api/chat \
  -H "Content-Type: application/json" \
  -d '{"call_id": 1, "message": "Hola, quiero continuar la verificación"}'
```

## Client Data Configuration

The bot uses a default client context defined in `bot.py` (`DEFAULT_CLIENT_CONTEXT`). You can override it per call by passing a `context` object in `/dialout`, and the same context is reused across **voice + chat** for that call.

```python
DEFAULT_CLIENT_CONTEXT = {
    "nombre_cliente": "Juan Pérez",
    "documento_identidad": "10.157.412",
    "tipo_credito": "Vehículo",
    "entidad_financiera_origen": "Banco Pichincha",
    ...
}
```

These values are injected into the system prompt to personalize each call. You can also pass a `system_prompt` string in `/dialout` to override the prompt template for a specific solution.

## Database

Transcripts are stored in `calls.db` (SQLite, created automatically on first run) with two tables:

- `calls`: call_sid, to_number, from_number, started_at, ended_at, status
- `messages`: call_id, role (user/assistant), content, channel (voice/chat), timestamp

## Production Deployment

1. Deploy your bot to [Pipecat Cloud](https://docs.pipecat.ai/getting-started/quickstart#step-2%3A-deploy-to-production)
2. Update `.env`:

```bash
ENV=production
AGENT_NAME=your-agent-name
ORGANIZATION_NAME=your-org-name
```

3. Deploy `server.py` on your infrastructure. When `ENV=production`, WebSocket connections route to Pipecat Cloud automatically.
