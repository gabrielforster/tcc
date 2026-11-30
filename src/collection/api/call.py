"""Voice call app; separate from the chat because it loads Whisper and a voice model."""

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel

from collection.agents.responsive import get_responder
from collection.api import pages
from collection.channels.livekit_call import CallAgent, new_room_name, room_token
from collection.channels.voice_call import VoiceCallChannel
from collection.config import settings
from collection.rag.documents import load_customer_facing
from collection.rag.index import VectorIndex
from collection.telemetry import instrument_app
from collection.voice.speak import PiperSynthesizer, Synthesizer
from collection.voice.transcribe import WhisperTranscriber

logger = logging.getLogger("collection.call")


class StartRequest(BaseModel):
    token: str | None = None


class StartResponse(BaseModel):
    url: str
    room: str
    token: str


class CheckResponse(BaseModel):
    url: str
    token: str
    turn: bool


class CheckReport(BaseModel):
    outcome: Literal["direct_ok", "turn_tls_ok", "blocked", "signal_failed", "unavailable"]


def build_channel(whisper_model: str = "small") -> VoiceCallChannel:
    # Customer-facing only: the in-memory index has no audience filter.
    index = VectorIndex()
    index.add_documents(load_customer_facing(settings.dir_knowledge)).build()
    transcriber = WhisperTranscriber(model=whisper_model)
    transcriber._load()
    return VoiceCallChannel(
        retriever=index, responder=get_responder("template"), transcriber=transcriber
    )


def create_call_app(
    channel: VoiceCallChannel | None = None,
    synthesizer: Synthesizer | None = None,
    whisper_model: str = "small",
) -> FastAPI:
    state: dict[str, object] = {"channel": channel, "synthesizer": synthesizer, "tasks": set()}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if state["channel"] is None:
            state["channel"] = await asyncio.to_thread(build_channel, whisper_model)
        if state["synthesizer"] is None:
            voice = PiperSynthesizer()
            await asyncio.to_thread(voice.warm)
            state["synthesizer"] = voice
        yield
        for task in list(state["tasks"]):  # type: ignore[union-attr]
            task.cancel()

    app = FastAPI(title="Voice call", lifespan=lifespan)
    instrument_app(app, "collection-call")

    @app.get("/app/call", response_class=HTMLResponse)
    def page(request: Request) -> Response:
        if redirect := pages.gate(request):
            return redirect
        return HTMLResponse(pages.render("call.html"))

    @app.get("/call/demo", include_in_schema=False)
    def demo() -> RedirectResponse:
        return RedirectResponse("/app/call", status_code=301)

    @app.post("/call/check", response_model=CheckResponse, status_code=201)
    def check() -> CheckResponse:
        """Token for the page's network check: a throwaway room with no agent."""
        room = f"check-{secrets.token_hex(6)}"
        return CheckResponse(
            url=settings.livekit_url,
            token=room_token(room, room),
            turn=bool(settings.turn_domain),
        )

    @app.post("/call/check/result", status_code=204)
    def check_result(report: CheckReport) -> None:
        # No IP logged: personal data.
        logger.info("call_network_check outcome=%s", report.outcome)

    @app.get("/health")
    def health() -> dict[str, str]:
        # Uvicorn serves nothing until the lifespan has loaded the models.
        return {"status": "ok", "version": settings.app_version}

    @app.post("/call/start", response_model=StartResponse, status_code=201)
    async def start(request: StartRequest) -> StartResponse:
        room = new_room_name()
        agent = CallAgent(
            channel=state["channel"],  # type: ignore[arg-type]
            synthesizer=state["synthesizer"],  # type: ignore[arg-type]
            room=room,
            customer_token=request.token,
        )
        task = asyncio.create_task(agent.run())
        tasks: set = state["tasks"]  # type: ignore[assignment]
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return StartResponse(
            url=settings.livekit_url, room=room, token=room_token(f"customer-{room}", room)
        )

    @app.get("/call/records/{call_id}")
    def record(call_id: str) -> dict[str, object]:
        channel: VoiceCallChannel = state["channel"]  # type: ignore[assignment]
        if call_id not in channel.calls:
            raise HTTPException(status_code=404, detail="Unknown call.")
        return channel.record(call_id)

    # Local only; in production Caddy routes these to the API.
    @app.get("/", include_in_schema=False)
    @app.get("/app/chat", include_in_schema=False)
    @app.get("/app/fila", include_in_schema=False)
    @app.get("/app/modelo", include_in_schema=False)
    def elsewhere(request: Request) -> RedirectResponse:
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(
            f"{settings.api_public_url}{request.url.path}{query}", status_code=307
        )

    return app
