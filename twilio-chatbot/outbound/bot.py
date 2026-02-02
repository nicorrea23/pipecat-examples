#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

import asyncio
import os
import sys

from dotenv import load_dotenv
from loguru import logger
from deepgram.clients.listen.v1.websocket.options import LiveOptions
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.frames.frames import InputAudioRawFrame, InterimTranscriptionFrame, TranscriptionFrame
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transports.base_transport import BaseTransport
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from db import (
    create_call,
    get_call,
    get_call_with_messages,
    load_context,
    mark_call_ended,
    save_summary,
    update_call_metadata,
    update_call_status,
)
from prompts import resolve_system_prompt
from transcript_processor import AssistantTranscriptLogger, UserTranscriptLogger

load_dotenv(override=True)

logger.remove(0)
logger.add(sys.stderr, level="DEBUG")


async def generate_call_summary(call_id: int):
    """Generate a conversation summary using OpenAI and store it in the DB."""
    from openai import OpenAI

    data = await get_call_with_messages(call_id)
    if not data or not data.get("messages"):
        logger.info(f"No messages to summarize for call_id={call_id}")
        return

    logger.info(f"Generating summary for call_id={call_id} with {len(data['messages'])} messages")

    messages_text = "\n".join(
        f"{'Cliente' if m['role'] == 'user' else 'Sofía'}: {m['content']}"
        for m in data["messages"]
        if m["content"].strip()
    )

    if not messages_text.strip():
        logger.info(f"No non-empty messages to summarize for call_id={call_id}")
        return

    summary_system = (
        "Eres un analista que resume llamadas de verificación de crédito. "
        "Genera un resumen conciso en español de la conversación proporcionada. "
        "Incluye:\n"
        "1. Si se confirmó la identidad del cliente\n"
        "2. Qué datos se verificaron exitosamente y cuáles no\n"
        "3. En qué paso del flujo terminó la conversación\n"
        "4. Si quedaron temas pendientes\n"
        "5. El resultado general\n\n"
        "Al final del resumen, en una línea separada, escribe exactamente una de estas etiquetas:\n"
        "STATUS: completada\n"
        "STATUS: pendiente\n"
        "STATUS: escalada\n\n"
        "Usa 'completada' si se verificaron todos los datos exitosamente. "
        "Usa 'pendiente' si la conversación quedó incompleta o se cortó. "
        "Usa 'escalada' si el cliente solicitó hablar con un agente humano o hubo un problema."
    )

    try:
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        response = client.chat.completions.create(
            model=os.getenv("SUMMARY_LLM_MODEL", "gpt-4o-mini"),
            messages=[
                {"role": "system", "content": summary_system},
                {"role": "user", "content": f"Conversación:\n{messages_text}"},
            ],
        )
        full_response = response.choices[0].message.content.strip()

        # Parse status from the response
        status = "pendiente"
        summary = full_response
        for line in reversed(full_response.splitlines()):
            line_stripped = line.strip().lower()
            if line_stripped.startswith("status:"):
                status_value = line_stripped.replace("status:", "").strip()
                if status_value in ("completada", "pendiente", "escalada"):
                    status = status_value
                # Remove the STATUS line from the summary
                summary = full_response[:full_response.rfind(line)].strip()
                break

        await save_summary(call_id, summary)
        await update_call_status(call_id, status)
        logger.info(f"Summary saved for call_id={call_id} (status={status}): {summary[:100]}...")
    except Exception as e:
        logger.error(f"Failed to generate summary for call_id={call_id}: {e}")
        import traceback
        traceback.print_exc()


class AudioDebugLogger(FrameProcessor):
    """Logs that input audio frames are arriving."""

    def __init__(self, every_n: int = 50, **kwargs):
        super().__init__(**kwargs)
        self._count = 0
        self._every_n = max(1, every_n)

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            self._count += 1
            if self._count == 1 or self._count % self._every_n == 0:
                logger.debug(f"[AudioDebug] InputAudioRawFrame count={self._count}")
        await self.push_frame(frame, direction)


class TranscriptionDebugLogger(FrameProcessor):
    """Logs interim/final transcription frames."""

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, InterimTranscriptionFrame) and frame.text.strip():
            logger.debug(f"[TranscriptionDebug] Interim: {frame.text}")
        elif isinstance(frame, TranscriptionFrame) and frame.text.strip():
            logger.debug(f"[TranscriptionDebug] Final: {frame.text}")
        await self.push_frame(frame, direction)


DEFAULT_CLIENT_CONTEXT = {
    "nombre_cliente": "Juan Pérez",
    "documento_identidad": "10.157.412",
    "tipo_credito": "Vehículo",
    "entidad_financiera_origen": "Banco Pichincha",
    "monto_credito": "50.000.000",
    "plazo_meses": "60",
    "tasa_interes": "1.5%",
    "cuota_mensual_proyectada": "1.200.000",
    "valor_a_desembolsar": "48.500.000",
    "entidad_financiera_desembolso": "Bancolombia",
    "nombre_asesor": "Carlos Rodríguez",
    "direccion": "Calle 123 # 45-67",
    "barrio": "La Candelaria",
    "ciudad": "Bogotá",
    "correo_electronico": "juan.perez@dominio.com",
    "fecha_nacimiento": "15 de marzo de 1990",
}


async def run_bot(
    transport: BaseTransport,
    handle_sigint: bool,
    call_id: int,
    call_context: dict[str, str] | None = None,
    system_prompt: str | None = None,
):
    llm = OpenAILLMService(
        api_key=os.getenv("OPENAI_API_KEY"),
        model=os.getenv("VOICE_LLM_MODEL", "gpt-4o-mini"),
    )

    stt = DeepgramSTTService(
        api_key=os.getenv("DEEPGRAM_API_KEY"),
        live_options=LiveOptions(
            language=os.getenv("DEEPGRAM_LANGUAGE", "es"),
        ),
    )


    # Log raw Deepgram error payloads for troubleshooting.
    _orig_on_error = stt._on_error

    async def _on_error_with_raw(*args, **kwargs):
        logger.error(f"Deepgram raw error event: {kwargs}")
        await _orig_on_error(*args, **kwargs)

    stt._on_error = _on_error_with_raw

    @stt.event_handler("on_connected")
    async def _on_stt_connected(service):
        logger.debug("STT connected")

    @stt.event_handler("on_disconnected")
    async def _on_stt_disconnected(service):
        logger.debug("STT disconnected")

    @stt.event_handler("on_connection_error")
    async def _on_stt_connection_error(service, error: str):
        logger.error(f"STT connection error: {error}")

    tts_provider = os.getenv("TTS_PROVIDER", "cartesia").lower()
    if tts_provider == "elevenlabs":
        tts = ElevenLabsTTSService(
            api_key=os.getenv("ELEVENLABS_API_KEY", ""),
            voice_id=os.getenv("ELEVENLABS_VOICE_ID", ""),
        )
    else:
        tts = CartesiaTTSService(
            api_key=os.getenv("CARTESIA_API_KEY"),
            voice_id="5c5ad5e7-1020-476b-8b91-fdcbe9cc313c",  # Spanish voice
        )

    context_data = call_context or DEFAULT_CLIENT_CONTEXT
    prompt = resolve_system_prompt(system_prompt, context_data)

    messages = [
        {
            "role": "system",
            "content": prompt,
        },
    ]

    # Load existing conversation history for resumed calls
    existing = await get_call_with_messages(call_id)
    if existing and existing.get("messages"):
        # Inject a brief summary so the LLM knows where the conversation left off
        call_data = existing.get("call", {})
        stored_summary = call_data.get("summary", "")
        had_chat = any(m["channel"] == "chat" for m in existing["messages"])
        recap_instruction = (
            "[INSTRUCCIÓN OBLIGATORIA - NO LEER AL CLIENTE TEXTUALMENTE] "
            "Esta es una llamada retomada. "
        )
        if stored_summary:
            recap_instruction += f"Resumen de la conversación anterior:\n{stored_summary}\n\n"
        if had_chat:
            recap_instruction += (
                "La conversación previa incluyó mensajes por chat. "
                "Ahora retomas por voz. "
            )
        recap_instruction += (
            "Tu primer mensaje DEBE: "
            "1) Saludar brevemente al cliente. "
            "2) Dar un resumen de 2-3 oraciones de lo que se habló anteriormente. "
            "3) Mencionar en qué punto del proceso quedaron. "
            "4) Continuar con el siguiente paso pendiente. "
            "NO saltes directamente a la siguiente pregunta sin dar el resumen."
        )
        messages.append({"role": "user", "content": recap_instruction})
        messages.append({
            "role": "assistant",
            "content": "Entendido, comenzaré con un breve resumen antes de continuar.",
        })
        for msg in existing["messages"]:
            if msg["content"].startswith("Lo siento, hubo un error"):
                continue
            messages.append({"role": msg["role"], "content": msg["content"]})
        logger.info(f"Loaded {len(existing['messages'])} messages from previous conversation")

    context = LLMContext(messages)
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            user_turn_strategies=UserTurnStrategies(
                stop=[TurnAnalyzerUserTurnStopStrategy(turn_analyzer=LocalSmartTurnAnalyzerV3())]
            ),
            vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=0.2)),
        ),
    )

    user_logger = UserTranscriptLogger(call_id=call_id)
    assistant_logger = AssistantTranscriptLogger(call_id=call_id)
    audio_debug = AudioDebugLogger()
    transcription_debug = TranscriptionDebugLogger()

    pipeline = Pipeline(
        [
            transport.input(),  # Websocket input from client
            audio_debug,  # Log audio frames arriving from Twilio
            stt,  # Speech-To-Text
            transcription_debug,  # Log interim/final STT results
            user_logger,  # Log user transcriptions to DB
            user_aggregator,
            llm,  # LLM
            assistant_logger,  # Log assistant responses to DB
            tts,  # Text-To-Speech
            transport.output(),  # Websocket output to client
            assistant_aggregator,
        ]
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=8000,
            audio_out_sample_rate=8000,
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
    )

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        # Kick off the outbound conversation, waiting for the user to speak first
        logger.info("Starting outbound call conversation")

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        logger.info("Outbound call ended")
        await assistant_logger.flush_buffer()
        await mark_call_ended(call_id)
        # Generate conversation summary before cancelling the pipeline
        try:
            await generate_call_summary(call_id)
        except asyncio.CancelledError:
            logger.warning(f"Summary generation cancelled for call_id={call_id}")
        except Exception as e:
            logger.error(f"Summary generation failed for call_id={call_id}: {e}")
            import traceback
            traceback.print_exc()
        await task.cancel()

    runner = PipelineRunner(handle_sigint=handle_sigint)

    await runner.run(task)


async def bot(runner_args: RunnerArguments):
    """Main bot entry point compatible with Pipecat Cloud."""
    transport_type, call_data = await parse_telephony_websocket(runner_args.websocket)
    logger.info(f"Auto-detected transport: {transport_type}")

    # Access custom stream parameters passed from TwiML
    # Use the body data to personalize the conversation
    # by loading customer data based on the to_number or from_number
    body_data = call_data.get("body", {})
    to_number = body_data.get("to_number")
    from_number = body_data.get("from_number")

    logger.info(f"Call metadata - To: {to_number}, From: {from_number}")

    # Check if resuming an existing conversation
    existing_call_id = body_data.get("call_id")
    call_context = None
    system_prompt = None
    if existing_call_id:
        call_id = int(existing_call_id)
        logger.info(f"Resuming existing conversation with call_id={call_id}")
        call = await get_call(call_id)
        if call:
            call_context = load_context(call.get("context_json"))
            system_prompt = call.get("system_prompt")
        else:
            logger.warning(f"Call id {call_id} not found, creating a new record")
            call_sid = call_data.get("call_id", "")
            call_id = await create_call(
                call_sid,
                to_number or "",
                from_number or "",
                context=DEFAULT_CLIENT_CONTEXT,
            )
    else:
        call_sid = call_data.get("call_id", "")
        call_id = await create_call(
            call_sid,
            to_number or "",
            from_number or "",
            context=DEFAULT_CLIENT_CONTEXT,
        )
        logger.info(f"Created new call record with id={call_id}")

    serializer = TwilioFrameSerializer(
        stream_sid=call_data["stream_id"],
        call_sid=call_data["call_id"],
        account_sid=os.getenv("TWILIO_ACCOUNT_SID", ""),
        auth_token=os.getenv("TWILIO_AUTH_TOKEN", ""),
    )

    transport = FastAPIWebsocketTransport(
        websocket=runner_args.websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=serializer,
        ),
    )

    handle_sigint = runner_args.handle_sigint

    if not call_context:
        call_context = DEFAULT_CLIENT_CONTEXT
        await update_call_metadata(call_id, context=call_context)

    await run_bot(transport, handle_sigint, call_id, call_context, system_prompt)
