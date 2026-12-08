"""Request and response bodies for the scoring API."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class ScoreRequest(BaseModel):
    """A batch of receivables to score."""

    task: str = Field(default="propensity", description="propensity | default")
    receivables: list[dict[str, Any]] = Field(min_length=1, max_length=5000)


class ScoredReceivable(BaseModel):
    invoice_id: str | None = None
    customer_id: str | None = None
    probability: float = Field(ge=0.0, le=1.0)
    decision: bool
    priority: int = Field(description="1 is contacted first")


class ScoreResponse(BaseModel):
    task: str
    target: str
    model: str
    source: str
    threshold: float
    scored: int
    results: list[ScoredReceivable]


class ModelInfo(BaseModel):
    task: str
    target: str
    champion: str
    source: str
    threshold: float
    features: list[str]


class HealthResponse(BaseModel):
    status: str
    models: list[str]
    version: str


class SessionRequest(BaseModel):
    """Open a conversation; without a token the session is anonymous."""

    token: str | None = Field(default=None, description="signed identity token, server-issued")
    tenant_key: str | None = Field(default=None, description="public tenant key from the embed")


class SessionResponse(BaseModel):
    session_id: str
    greeting: str
    identified: bool = Field(description="false when the visitor is anonymous")
    delivery_id: str | None = Field(default=None, description="delivery id of the greeting")


class MessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class SourcePassage(BaseModel):
    """A passage of the knowledge base the reply cites."""

    document: str
    passage: str
    text: str
    score: float


class MessageResponse(BaseModel):
    session_id: str
    text: str
    intent: str | None = None
    confidence: float = 0.0
    citations: list[str] = Field(default_factory=list)
    sources: list[SourcePassage] = Field(
        default_factory=list, description="the cited passages, for showing what grounded the reply"
    )
    escalated: bool = False
    escalation_reason: str | None = None
    opted_out: bool = False
    latency_ms: float = 0.0
    responder: str = ""
    events: list[str] = Field(default_factory=list)
    delivery_id: str | None = Field(
        default=None, description="id to report entregue/lida against; client-reported"
    )


class AudioMessageResponse(MessageResponse):
    """A voice note's reply, with what the agent heard."""

    transcript: str | None = None
    transcription_confidence: float = 0.0
    needs_confirmation: bool = False


class DeliveryReport(BaseModel):
    """Client-reportable delivery status; `enviada` and `respondida` are server-set."""

    status: Literal["entregue", "lida"]


class DeliveryResponse(BaseModel):
    delivery_id: str
    status: str = Field(description="the status on record after this report")
    applied: bool = Field(
        description="false when the report arrived late and the record was already further on"
    )


class TranscriptTurn(BaseModel):
    role: str
    text: str
    at: float
    intent: str | None = None
    delivery_id: str | None = None


class TranscriptResponse(BaseModel):
    session_id: str
    identified: bool
    escalated: bool
    turns: list[TranscriptTurn]
