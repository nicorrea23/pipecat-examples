from loguru import logger
from pipecat.frames.frames import Frame, LLMFullResponseEndFrame, LLMTextFrame, TranscriptionFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from db import add_message


class UserTranscriptLogger(FrameProcessor):
    """Logs user speech (after STT) to the database."""

    def __init__(self, call_id: int, **kwargs):
        super().__init__(**kwargs)
        self._call_id = call_id

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, TranscriptionFrame) and frame.text.strip():
            logger.debug(f"[Transcript] User: {frame.text}")
            try:
                await add_message(self._call_id, "user", frame.text)
            except Exception as e:
                logger.error(f"Failed to log user message: {e}")

        await self.push_frame(frame, direction)


class AssistantTranscriptLogger(FrameProcessor):
    """Accumulates LLM text chunks and logs the full response to the database."""

    def __init__(self, call_id: int, **kwargs):
        super().__init__(**kwargs)
        self._call_id = call_id
        self._buffer = ""

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, LLMTextFrame):
            self._buffer += frame.text
        elif isinstance(frame, LLMFullResponseEndFrame):
            if self._buffer.strip():
                logger.debug(f"[Transcript] Assistant: {self._buffer}")
                try:
                    await add_message(self._call_id, "assistant", self._buffer.strip())
                except Exception as e:
                    logger.error(f"Failed to log assistant message: {e}")
            self._buffer = ""

        await self.push_frame(frame, direction)

    async def flush_buffer(self):
        """Flush any remaining text in the buffer (e.g., on disconnect)."""
        if self._buffer.strip():
            try:
                await add_message(self._call_id, "assistant", self._buffer.strip())
            except Exception as e:
                logger.error(f"Failed to flush assistant buffer: {e}")
            self._buffer = ""
