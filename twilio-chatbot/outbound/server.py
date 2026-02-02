#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""server.py

Webhook server to handle outbound call requests, initiate calls via Twilio API,
and handle subsequent WebSocket connections for Media Streams.
"""

import os
from contextlib import asynccontextmanager

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, File, Request, UploadFile, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel
from server_utils import (
    DialoutResponse,
    dialout_request_from_request,
    generate_twiml,
    make_twilio_call,
    parse_twiml_request,
)

from db import (
    add_message,
    create_call,
    get_call,
    get_call_with_messages,
    get_calls,
    init_db,
    load_context,
    reactivate_call,
)
from prompts import resolve_system_prompt

load_dotenv(override=True)

# Maps Twilio CallSid → internal call_id for resuming conversations
_pending_calls: dict[str, int] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    logger.info("Database initialized")
    yield


app = FastAPI(lifespan=lifespan)

# Mount static files
static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/dashboard")
async def dashboard():
    """Serve the call dashboard."""
    return FileResponse(os.path.join(static_dir, "dashboard.html"))


@app.get("/api/calls")
async def api_get_calls():
    """List all calls."""
    calls = await get_calls()
    return JSONResponse(content=calls)


@app.get("/api/calls/{call_id}")
async def api_get_call(call_id: int):
    """Get a call with its messages."""
    data = await get_call_with_messages(call_id)
    if not data:
        return JSONResponse(content={"error": "Call not found"}, status_code=404)
    return JSONResponse(content=data)


@app.post("/api/stt-test")
async def api_stt_test(file: UploadFile = File(...)):
    """Test Deepgram STT with an uploaded audio file."""
    from deepgram import DeepgramClient, DeepgramClientOptions, PrerecordedOptions

    audio_bytes = await file.read()
    if not audio_bytes:
        return JSONResponse(content={"error": "Empty file"}, status_code=400)

    dg_language = os.getenv("DEEPGRAM_LANGUAGE", "es")
    dg_model = os.getenv("DEEPGRAM_MODEL", "").strip() or None

    client = DeepgramClient(
        os.getenv("DEEPGRAM_API_KEY", ""),
        config=DeepgramClientOptions(options={"keepalive": "true"}),
    )

    options = PrerecordedOptions(
        language=dg_language,
        model=dg_model,
        smart_format=True,
        punctuate=True,
    )

    response = await client.listen.prerecorded.v("1").transcribe_file(
        {"buffer": audio_bytes, "mimetype": file.content_type or "audio/wav"},
        options,
    )

    transcript = ""
    try:
        transcript = response["results"]["channels"][0]["alternatives"][0]["transcript"]
    except Exception:
        transcript = ""

    return JSONResponse(
        content={
            "language": dg_language,
            "model": dg_model,
            "transcript": transcript,
            "raw": response,
        }
    )


class ChatRequest(BaseModel):
    call_id: int
    message: str


@app.post("/api/chat")
async def api_chat(req: ChatRequest):
    """Continue a conversation via text chat using OpenAI."""
    from openai import OpenAI

    data = await get_call_with_messages(req.call_id)
    if not data:
        return JSONResponse(content={"error": "Call not found"}, status_code=404)

    # Check if this is the first chat message (transition from voice to chat)
    is_first_chat = all(m["channel"] != "chat" for m in data["messages"])

    # Store user message first
    await add_message(req.call_id, "user", req.message, channel="chat")

    # Inject summary context if available so the LLM knows prior conversation
    call = data["call"]
    stored_summary = call.get("summary", "")

    # Build OpenAI messages list
    call_context = load_context(call.get("context_json"))
    system_prompt = resolve_system_prompt(call.get("system_prompt"), call_context)

    messages = [{"role": "system", "content": system_prompt}]

    has_voice_messages = any(m["channel"] == "voice" for m in data["messages"])

    if is_first_chat and has_voice_messages:
        # First chat message after a voice call - force a recap
        recap_instruction = (
            "[INSTRUCCIÓN OBLIGATORIA] "
            "Estás cambiando de canal: la conversación anterior fue por voz y ahora continúa por chat. "
        )
        if stored_summary:
            recap_instruction += (
                f"Resumen de la conversación de voz anterior:\n{stored_summary}\n\n"
            )
        recap_instruction += (
            "Tu respuesta DEBE comenzar con un breve saludo y resumen de lo que se habló "
            "en la llamada anterior (2-3 oraciones). Menciona en qué punto del proceso quedaron. "
            "Después responde al mensaje del cliente de forma natural. "
            "NO saltes directamente a la siguiente pregunta del flujo sin dar el resumen primero."
        )
        messages.append({"role": "user", "content": recap_instruction})
        messages.append({
            "role": "assistant",
            "content": "Entendido, comenzaré con un breve resumen de la conversación anterior.",
        })
    elif stored_summary:
        messages.append({
            "role": "user",
            "content": (
                "[CONTEXTO INTERNO] "
                "Esta conversación continúa por chat. "
                f"Resumen de la conversación anterior:\n{stored_summary}\n"
                "Continúa la conversación desde donde quedó. "
                "No repitas el resumen, ya lo mencionaste antes. "
                "Responde de forma natural al mensaje del cliente."
            ),
        })
        messages.append({
            "role": "assistant",
            "content": "Entendido, continúo la conversación por chat.",
        })

    for m in data["messages"]:
        # Skip stored error messages
        if m["content"].startswith("Lo siento, hubo un error"):
            continue
        role = "assistant" if m["role"] == "assistant" else "user"
        messages.append({"role": role, "content": m["content"]})

    # Add the new user message
    messages.append({"role": "user", "content": req.message})

    # Call OpenAI
    chat_model = os.getenv("CHAT_LLM_MODEL", "gpt-4o-mini")
    try:
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        response = client.chat.completions.create(
            model=chat_model,
            messages=messages,
        )
        assistant_text = response.choices[0].message.content.strip()
    except Exception as e:
        logger.error(f"Chat LLM error: {e}")
        import traceback
        traceback.print_exc()
        return JSONResponse(content={"response": "Lo siento, hubo un error al procesar su mensaje."})

    # Store assistant response
    await add_message(req.call_id, "assistant", assistant_text, channel="chat")

    return JSONResponse(content={"response": assistant_text})


class CallRequest(BaseModel):
    call_id: int


@app.post("/api/call")
async def api_resume_call(req: CallRequest):
    """Initiate a voice call to resume an existing conversation."""
    call = await get_call(req.call_id)
    if not call:
        return JSONResponse(content={"error": "Call not found"}, status_code=404)

    from server_utils import DialoutRequest, make_twilio_call as _make_call

    dialout_request = DialoutRequest(
        to_number=call["to_number"],
        from_number=call["from_number"],
    )

    await reactivate_call(req.call_id)
    call_result = await _make_call(dialout_request)

    # Store mapping so /twiml can pass call_id to the bot
    _pending_calls[call_result.call_sid] = req.call_id
    logger.info(f"Resuming call_id={req.call_id} with new CallSid={call_result.call_sid}")

    return JSONResponse(content={
        "call_sid": call_result.call_sid,
        "status": "call_initiated",
        "call_id": req.call_id,
    })


@app.post("/dialout", response_model=DialoutResponse)
async def handle_dialout_request(request: Request) -> DialoutResponse:
    """Handle outbound call request and initiate call via Twilio."""
    logger.info("Received outbound call request")

    dialout_request = await dialout_request_from_request(request)

    call_result = await make_twilio_call(dialout_request)

    call_id = await create_call(
        call_result.call_sid,
        dialout_request.to_number,
        dialout_request.from_number,
        context=dialout_request.context,
        system_prompt=dialout_request.system_prompt,
    )
    _pending_calls[call_result.call_sid] = call_id

    return DialoutResponse(
        call_sid=call_result.call_sid,
        status="call_initiated",
        to_number=call_result.to_number,
        call_id=call_id,
    )


@app.post("/twiml")
async def get_twiml(request: Request) -> HTMLResponse:
    """Return TwiML instructions for connecting call to WebSocket."""
    logger.info("Serving TwiML for outbound call")

    twiml_request = await parse_twiml_request(request)

    # Check if this call is resuming an existing conversation
    form_data = await request.form()
    twilio_call_sid = form_data.get("CallSid", "")
    if twilio_call_sid in _pending_calls:
        call_id = _pending_calls.pop(twilio_call_sid)
        twiml_request.call_id = str(call_id)
        logger.info(f"TwiML: Passing call_id={call_id} for resumed call")

    twiml_content = generate_twiml(twiml_request)

    return HTMLResponse(content=twiml_content, media_type="application/xml")


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """Handle WebSocket connection from Twilio Media Streams.

    This endpoint receives the WebSocket connection from Twilio's Media Streams
    and runs the bot to handle the voice conversation. Stream parameters passed
    from TwiML are available to the bot for customization.

    Args:
        websocket (WebSocket): FastAPI WebSocket connection from Twilio.
    """
    from bot import bot
    from pipecat.runner.types import WebSocketRunnerArguments

    await websocket.accept()
    logger.info("WebSocket connection accepted for outbound call")

    try:
        runner_args = WebSocketRunnerArguments(websocket=websocket)
        await bot(runner_args)
    except Exception as e:
        logger.error(f"Error in WebSocket endpoint: {e}")
        await websocket.close()


if __name__ == "__main__":
    # Run the server
    port = int(os.getenv("PORT", "7860"))
    logger.info(f"Starting Twilio outbound chatbot server on port {port}")
    uvicorn.run(app, host="0.0.0.0", port=port)
