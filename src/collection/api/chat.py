"""HTTP routes for the web chat channel."""

import logging
import os
import re
import secrets
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock

from fastapi import APIRouter, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, RedirectResponse

from collection.agents.account import DemoAccountBook
from collection.agents.responsive import Responder, get_responder
from collection.api.schemas import (
    AudioMessageResponse,
    DeliveryReport,
    DeliveryResponse,
    MessageRequest,
    MessageResponse,
    SessionRequest,
    SessionResponse,
    TranscriptResponse,
    TranscriptTurn,
)
from collection.channels.delivery import (
    BackwardsStatus,
    ConversationDeliveries,
    DatabaseDeliveryLog,
    DeliveryStatus,
)
from collection.channels.session import (
    ConversationEnded,
    DatabaseSessionStore,
    InvalidMessage,
    RateLimited,
    SessionNotFound,
    TenantNotServable,
    TokenError,
    UnknownTenant,
    resolve_tenant,
    tenant_key_for_slug,
)
from collection.channels.web import ChatChannel
from collection.config import settings
from collection.db.repository import TenantScope
from collection.db.session import session_factory
from collection.llm.budget import BudgetExceeded, TokenBudget
from collection.rag.documents import load_customer_facing
from collection.rag.index import VectorIndex
from collection.rag.retriever import PgVectorRetriever
from collection.voice.audio import AudioError
from collection.voice.transcribe import Transcriber, WhisperTranscriber

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parents[1] / "web"

_STATUS = {
    TokenError: 401,
    UnknownTenant: 404,
    SessionNotFound: 404,
    ConversationEnded: 409,
    # Spec 6.2.
    TenantNotServable: 403,
    InvalidMessage: 422,
    RateLimited: 429,
    BudgetExceeded: 429,
    # TranscriptionError never reaches here: the agent escalates it.
    AudioError: 422,
}

MAX_UPLOAD_BYTES = 16 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 64 * 1024


def _read_capped(file: UploadFile) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := file.file.read(UPLOAD_CHUNK_BYTES):
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413, detail=f"upload is larger than {MAX_UPLOAD_BYTES} bytes"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _http_error(error: Exception) -> HTTPException:
    if isinstance(error, BudgetExceeded):
        # Retry-After is how the pages tell a spent budget from the per-minute limit.
        return HTTPException(
            status_code=429, detail=str(error), headers={"Retry-After": str(error.retry_after)}
        )
    for kind, status in _STATUS.items():
        if isinstance(error, kind):
            return HTTPException(status_code=status, detail=str(error))
    return HTTPException(status_code=400, detail=str(error))


def default_responder() -> Responder:
    if llm_configured():
        return get_responder("agent")
    # The template quotes the retrieved passages verbatim, so a missing key is easy to miss.
    logger.warning(
        "Chat has no LLM: LLM_PROVIDER=%s and no ANTHROPIC_API_KEY, so replies quote the "
        "retrieved passages instead of answering",
        settings.llm_provider,
    )
    return get_responder("template")


_transcriber: Transcriber | None = None
_transcriber_lock = Lock()


def default_transcriber() -> Transcriber:
    global _transcriber
    with _transcriber_lock:
        if _transcriber is None:
            _transcriber = WhisperTranscriber()
        return _transcriber


def llm_configured() -> bool:
    if settings.llm_provider == "openai":
        return True
    return bool(settings.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY"))


VISITOR_COOKIE = "tcc_visitor"
VISITOR_COOKIE_MAX_AGE = 365 * 24 * 60 * 60
_VISITOR_ID = re.compile(r"[A-Za-z0-9_-]{22}")


def visitor_of(request: Request, response: Response) -> str:
    """The browser's visitor id, minted into a cookie on its first conversation.

    A cookie and not the IP: people on one network share an address. Clearing it resets the
    budget, which the per-session turn cap and rate limit bound.
    """
    visitor = request.cookies.get(VISITOR_COOKIE, "")
    if _VISITOR_ID.fullmatch(visitor):
        return visitor
    visitor = secrets.token_urlsafe(16)
    response.set_cookie(
        VISITOR_COOKIE,
        visitor,
        max_age=VISITOR_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=request.headers.get("x-forwarded-proto", request.url.scheme) == "https",
    )
    return visitor


class ChatService:
    # Session-to-tenant routing is in-process only; after a restart widgets get 404.
    def __init__(
        self, channel: ChatChannel | None = None, budget: TokenBudget | None = None
    ) -> None:
        self._channel = channel
        self._tenants: dict[str, ChatChannel] = {}
        self._sessions: dict[str, ChatChannel] = {}
        self._visitors: dict[str, str] = {}
        self.budget = budget or TokenBudget(settings.chat_daily_tokens_per_visitor)
        self._lock = Lock()
        self._default_key: str | None = None

    @property
    def default_key(self) -> str:
        if self._default_key is None:
            key = settings.default_tenant_key.strip()
            slug = settings.default_tenant_slug.strip()
            self._default_key = key or (tenant_key_for_slug(slug) if slug else "")
        return self._default_key

    def load(self) -> None:
        if self._channel is None:
            self._channel = self._build(self.default_key)

    @property
    def channel(self) -> ChatChannel:
        if self._channel is None:
            raise HTTPException(
                status_code=503, detail="Chat is still starting. Try again in a moment."
            )
        return self._channel

    def channel_for(self, tenant_key: str | None) -> ChatChannel:
        key = (tenant_key or self.default_key).strip()
        if not key or key == self.default_key:
            return self.channel
        with self._lock:
            if key not in self._tenants:
                self._tenants[key] = self._build(key)
            return self._tenants[key]

    def of_session(self, session_id: str) -> ChatChannel:
        with self._lock:
            return self._sessions.get(session_id, self.channel)

    def remember(self, session_id: str, channel: ChatChannel, visitor: str) -> None:
        with self._lock:
            self._sessions[session_id] = channel
            self._visitors[session_id] = visitor

    def forget(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)
            self._visitors.pop(session_id, None)

    def visitor(self, session_id: str) -> str:
        # A session from before a restart has lost its visitor: it spends on its own.
        with self._lock:
            return self._visitors.get(session_id, session_id)

    def _build(self, tenant_key: str) -> ChatChannel:
        if not tenant_key.strip():
            index = VectorIndex()
            index.add_documents(load_customer_facing(settings.dir_knowledge)).build()
            return ChatChannel(
                retriever=index,
                responder=default_responder(),
                transcriber=default_transcriber(),
                accounts=DemoAccountBook(),
            )

        tenant = resolve_tenant(tenant_key.strip())
        scope = TenantScope(session_factory()(), tenant.id)
        store = DatabaseSessionStore(scope)
        return ChatChannel(
            retriever=PgVectorRetriever(scope),
            responder=default_responder(),
            transcriber=default_transcriber(),
            accounts=DemoAccountBook(),
            store=store,
            delivery=ConversationDeliveries(DatabaseDeliveryLog(scope), store),
        )


@asynccontextmanager
async def chat_lifespan(service: ChatService) -> AsyncIterator[None]:
    service.load()
    yield


def create_router(service: ChatService) -> APIRouter:
    router = APIRouter(prefix="/chat", tags=["chat"])

    @router.post("/sessions", response_model=SessionResponse, status_code=201)
    def open_session(request: SessionRequest, http: Request, response: Response) -> SessionResponse:
        """Open a conversation on the tenant the embed names, or on the default one."""
        try:
            channel = service.channel_for(request.tenant_key)
            session, greeting = channel.open(request.token)
        except Exception as error:
            raise _http_error(error) from error
        service.remember(session.session_id, channel, visitor_of(http, response))
        return SessionResponse(
            session_id=session.session_id,
            greeting=greeting,
            identified=session.identified,
            delivery_id=session.greeting_delivery_id,
        )

    @router.post("/sessions/{session_id}/messages", response_model=MessageResponse)
    def send_message(session_id: str, request: MessageRequest) -> MessageResponse:
        visitor = service.visitor(session_id)
        try:
            service.budget.check(visitor)
            with service.budget.spending(visitor):
                reply = service.of_session(session_id).send(session_id, request.text)
        except Exception as error:
            raise _http_error(error) from error
        return MessageResponse(**vars(reply))

    @router.post("/sessions/{session_id}/audio", response_model=AudioMessageResponse)
    def send_audio(session_id: str, file: UploadFile) -> AudioMessageResponse:
        """Accept a voice note."""
        name = Path(file.filename or "").name or "upload"
        channel = service.of_session(session_id)
        try:
            # Rate-limit before reading the body: session creation needs no auth.
            session = channel.store.get(session_id)
            session.check_rate()
            visitor = service.visitor(session_id)
            service.budget.check(visitor)
            data = _read_capped(file)
            with (
                tempfile.TemporaryDirectory(prefix="voice-") as directory,
                service.budget.spending(visitor),
            ):
                path = Path(directory) / name
                path.write_bytes(data)
                reply = channel.send_audio(session_id, path, rate_checked=True)
        except tuple(_STATUS) as error:
            raise _http_error(error) from error
        return AudioMessageResponse(**vars(reply))

    @router.post("/sessions/{session_id}/deliveries/{delivery_id}", response_model=DeliveryResponse)
    def report_delivery(
        session_id: str, delivery_id: str, report: DeliveryReport
    ) -> DeliveryResponse:
        """Report a message as rendered (`entregue`) or shown (`lida`).

        A late report against `respondida` returns 200 with `applied: false`; any other
        backwards step is 409.
        """
        channel = service.of_session(session_id)
        try:
            channel.store.get(session_id)
        except Exception as error:
            raise _http_error(error) from error
        status = DeliveryStatus(report.status)
        try:
            owner = channel.delivery.of(delivery_id).owner
            # Another session's id is reported as absent, not forbidden.
            if owner is not None and owner != session_id:
                raise KeyError(delivery_id)
            record = channel.delivery.advance(delivery_id, status)
        except KeyError:
            raise HTTPException(status_code=404, detail="unknown delivery id") from None
        except BackwardsStatus as late:
            if late.current is DeliveryStatus.RESPONDIDA:
                return DeliveryResponse(
                    delivery_id=delivery_id, status=late.current.value, applied=False
                )
            raise HTTPException(status_code=409, detail=str(late)) from late
        return DeliveryResponse(delivery_id=delivery_id, status=record.status.value, applied=True)

    @router.get("/sessions/{session_id}", response_model=TranscriptResponse)
    def transcript(session_id: str) -> TranscriptResponse:
        try:
            session = service.of_session(session_id).store.get(session_id)
        except Exception as error:
            raise _http_error(error) from error
        return TranscriptResponse(
            session_id=session.session_id,
            identified=session.identified,
            escalated=session.escalated,
            turns=[
                TranscriptTurn(
                    role=turn.role,
                    text=turn.text,
                    at=turn.at,
                    intent=turn.intent,
                    delivery_id=turn.delivery_id,
                )
                for turn in session.transcript
            ],
        )

    @router.delete("/sessions/{session_id}", status_code=204)
    def close_session(session_id: str) -> None:
        service.of_session(session_id).store.close(session_id)
        service.forget(session_id)

    @router.get("/widget.js", include_in_schema=False)
    def widget() -> FileResponse:
        return FileResponse(
            WEB_DIR / "widget.js",
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=300"},
        )

    @router.get("/demo", include_in_schema=False)
    def demo() -> RedirectResponse:
        return RedirectResponse("/app/chat", status_code=301)

    return router
