"""The voice call channel. Speech heard before the legal recording notice finishes is discarded."""

import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from threading import Lock

from collection.agents.responsive import Responder
from collection.channels.base import ChannelCapabilities
from collection.channels.session import (
    ConversationEnded,
    RateLimited,
    SessionNotFound,
    SessionStore,
)
from collection.channels.web import GREETING, HANDOVER_NOTICE, ChatChannel, Retriever
from collection.config import settings
from collection.telemetry import VOICE_TURN_DURATION, span
from collection.voice.audio import AudioClip, AudioError
from collection.voice.speak import SLOWEST_WORDS_PER_SECOND
from collection.voice.transcribe import Transcriber, Transcription

# Must match the notice on the approved call screen.
RECORDING_NOTICE = "Esta ligação está sendo transcrita e registrada."
SILENCE_PROMPT = "Você ainda está na linha? Pode falar, estou ouvindo."
SILENCE_GOODBYE = (
    "Como não ouvi resposta, vou encerrar a ligação. Você pode retomar o atendimento quando quiser."
)
SILENCE_TIMEOUT_S = 8.0
MAX_SILENCE_PROMPTS = 1
# About five of the customer's own turns (median 4.1 s in the call benchmark).
REPLY_TARGET_S = 20.0
REPLY_MAX_WORDS = int(REPLY_TARGET_S * SLOWEST_WORDS_PER_SECOND)
MAX_CALL_S = 600.0


class CallState(StrEnum):
    OPENING = "opening"
    LISTENING = "listening"
    ENDED = "ended"


class CallEnded(RuntimeError):
    pass


@dataclass
class CallEvent:
    kind: str
    at: float
    detail: dict[str, object] = field(default_factory=dict)


@dataclass
class TurnTiming:
    endpointing_ms: float = 0.0
    stt_ms: float = 0.0
    agent_ms: float = 0.0
    tts_first_audio_ms: float | None = None

    @property
    def total_ms(self) -> float:
        return self.endpointing_ms + self.stt_ms + self.agent_ms + (self.tts_first_audio_ms or 0.0)

    def as_dict(self) -> dict[str, float | None]:
        return {
            "endpointing_ms": round(self.endpointing_ms, 1),
            "stt_ms": round(self.stt_ms, 1),
            "agent_ms": round(self.agent_ms, 1),
            "tts_first_audio_ms": (
                None if self.tts_first_audio_ms is None else round(self.tts_first_audio_ms, 1)
            ),
            "total_ms": round(self.total_ms, 1),
        }


@dataclass
class CallTurn:
    say: str
    ends_call: bool = False
    end_reason: str | None = None
    transcript: str | None = None
    intent: str | None = None
    escalated: bool = False
    escalation_reason: str | None = None
    needs_confirmation: bool = False
    timing: TurnTiming = field(default_factory=TurnTiming)


@dataclass
class Call:
    call_id: str
    customer_id: str
    started_at: float
    opening: list[str]
    state: CallState = CallState.OPENING
    events: list[CallEvent] = field(default_factory=list)
    clips: list[Path] = field(default_factory=list)
    timings: list[TurnTiming] = field(default_factory=list)
    end_reason: str | None = None
    transcript: list[dict[str, object]] = field(default_factory=list)
    silence_prompts: int = 0

    def log(self, kind: str, **detail: object) -> CallEvent:
        event = CallEvent(kind=kind, at=time.time(), detail=detail)
        self.events.append(event)
        return event


class _TimedTranscriber(Transcriber):
    def __init__(self, inner: Transcriber) -> None:
        self.inner = inner
        self.name = inner.name
        self.last_ms: float | None = None

    def transcribe(self, clip: AudioClip) -> Transcription:
        return self.inner.transcribe(clip)

    def transcribe_path(self, path: Path | str) -> Transcription:
        started = time.perf_counter()
        try:
            with span("stt", transcriber=self.name):
                return self.inner.transcribe_path(path)
        finally:
            self.last_ms = (time.perf_counter() - started) * 1000


class VoiceCallChannel:
    name = "voice"
    capabilities = ChannelCapabilities(
        accepts_audio=True,
        accepts_text=False,
        shows_delivery_status=False,
        realtime=True,
        max_reply_words=REPLY_MAX_WORDS,
    )

    def __init__(
        self,
        retriever: Retriever,
        responder: Responder | None = None,
        store: SessionStore | None = None,
        opted_out: set[str] | None = None,
        transcriber: Transcriber | None = None,
        audio_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.transcriber = _TimedTranscriber(transcriber) if transcriber is not None else None
        self._core = ChatChannel(
            retriever=retriever,
            responder=responder,
            store=store,
            opted_out=opted_out,
            transcriber=self.transcriber,
        )
        self._core.event_channel = self.name
        self._core.reply_max_words = self.capabilities.max_reply_words
        self.audio_dir = audio_dir or settings.dir_calls
        self.clock = clock
        self.calls: dict[str, Call] = {}
        self._pending: dict[str, list[str]] = {}
        self._lock = Lock()

    @property
    def opted_out(self) -> set[str]:
        return self._core.opted_out

    @property
    def audit(self) -> list:
        return self._core.audit

    def deliver(self, customer_id: str, text: str, **meta: object) -> str:
        delivery_id = self._core.delivery.record(text, owner=customer_id).id
        with self._lock:
            self._pending.setdefault(customer_id, []).append(text)
        return delivery_id

    def start(self, token: str | None = None) -> Call:
        session = self._core.store.open(token)
        with self._lock:
            pending = self._pending.pop(session.customer_id, [])
        if session.customer_id in self.opted_out:
            pending = []
        opening = [RECORDING_NOTICE, GREETING, *pending]
        for line in opening:
            session.record("agent", line)
        call = Call(
            call_id=session.session_id,
            customer_id=session.customer_id,
            started_at=self.clock(),
            opening=opening,
        )
        call.log("call_started", identified=session.identified)
        call.log("notice_playing", text=RECORDING_NOTICE)
        with self._lock:
            self.calls[call.call_id] = call
        return call

    def opening_played(self, call_id: str) -> None:
        call = self._live(call_id)
        if call.state is CallState.OPENING:
            call.state = CallState.LISTENING
            call.log("notice_played")

    def hear(self, call_id: str, clip: Path, endpointing_ms: float = 0.0) -> CallTurn | None:
        call = self._live(call_id)
        if call.state is CallState.OPENING:
            call.log("speech_during_notice_ignored")
            return None
        if self._overrun(call):
            return self._end(call, "max_duration", SILENCE_GOODBYE)
        call.silence_prompts = 0

        kept = self._keep(call, clip)
        if self.transcriber is not None:
            self.transcriber.last_ms = None
        started = time.perf_counter()
        try:
            # The original clip, not the kept copy: the scripted recogniser keys on the file.
            with span("call.turn"):
                reply = self._core.send_audio(call_id, Path(clip))
        except AudioError as error:
            call.log("utterance_rejected", detail=str(error))
            return None
        except ConversationEnded:
            return self._end(call, "turn_cap", HANDOVER_NOTICE)
        except RateLimited:
            return self._end(call, "rate_limited", HANDOVER_NOTICE)
        elapsed_ms = (time.perf_counter() - started) * 1000
        stt_ms = (self.transcriber.last_ms if self.transcriber is not None else None) or 0.0
        timing = TurnTiming(
            endpointing_ms=endpointing_ms, stt_ms=stt_ms, agent_ms=max(0.0, elapsed_ms - stt_ms)
        )
        call.timings.append(timing)
        for stage in ("endpointing", "stt", "agent"):
            VOICE_TURN_DURATION.record(getattr(timing, f"{stage}_ms") / 1000, {"stage": stage})

        turn = CallTurn(
            say=reply.text,
            transcript=reply.transcript,
            intent=reply.intent,
            escalated=reply.escalated,
            escalation_reason=reply.escalation_reason,
            needs_confirmation=reply.needs_confirmation,
            timing=timing,
        )
        call.log(
            "turn",
            clip=kept.name,
            transcript=reply.transcript,
            intent=reply.intent,
            escalated=reply.escalated,
            escalation_reason=reply.escalation_reason,
            opted_out=reply.opted_out,
            needs_confirmation=reply.needs_confirmation,
            events=reply.events,
        )
        if reply.opted_out:
            self._end(call, "opt_out")
            turn.ends_call, turn.end_reason = True, "opt_out"
        elif reply.escalated:
            self._end(call, "handover")
            turn.ends_call, turn.end_reason = True, "handover"
        return turn

    def spoke(self, call_id: str, timing: TurnTiming, first_audio_ms: float) -> None:
        call = self.calls[call_id]
        timing.tts_first_audio_ms = first_audio_ms
        call.log("turn_timed", **timing.as_dict())
        VOICE_TURN_DURATION.record(first_audio_ms / 1000, {"stage": "tts_first_audio"})
        VOICE_TURN_DURATION.record(timing.total_ms / 1000, {"stage": "total"})

    def silence(self, call_id: str) -> CallTurn | None:
        call = self._live(call_id)
        if call.state is CallState.OPENING:
            return None
        if call.silence_prompts < MAX_SILENCE_PROMPTS and not self._overrun(call):
            call.silence_prompts += 1
            call.log("silence_prompt")
            self._record_agent(call, SILENCE_PROMPT)
            return CallTurn(say=SILENCE_PROMPT)
        reason = "max_duration" if self._overrun(call) else "silence_timeout"
        return self._end(call, reason, SILENCE_GOODBYE)

    def hang_up(self, call_id: str) -> None:
        call = self.calls.get(call_id)
        if call is not None and call.state is not CallState.ENDED:
            self._end(call, "customer_hung_up")

    def fail(self, call_id: str, detail: str) -> None:
        call = self.calls.get(call_id)
        if call is not None and call.state is not CallState.ENDED:
            self._end(call, "transport_error", detail=detail)

    def record(self, call_id: str) -> dict[str, object]:
        call = self.calls[call_id]
        transcript = call.transcript if call.state is CallState.ENDED else self._transcript(call)
        return {
            "call_id": call.call_id,
            "customer_id": call.customer_id,
            "channel": self.name,
            "state": call.state.value,
            "end_reason": call.end_reason,
            "started_at": call.started_at,
            "transcript": transcript,
            "events": [
                {"kind": event.kind, "at": event.at, **event.detail} for event in call.events
            ],
            "timings": [timing.as_dict() for timing in call.timings],
            "clips": [str(path) for path in call.clips],
        }

    def erase_audio(self, customer_id: str) -> int:
        """LGPD erasure of a customer's voice recordings; transcripts and events are kept."""
        erased = 0
        folder = self.audio_dir / customer_id
        if folder.exists():
            erased = sum(1 for path in folder.rglob("*") if path.is_file())
            shutil.rmtree(folder)
        for call in self.calls.values():
            if call.customer_id == customer_id:
                call.clips = []
                call.log("audio_erased", clips=erased)
        return erased

    def _live(self, call_id: str) -> Call:
        call = self.calls.get(call_id)
        if call is None:
            raise SessionNotFound("Unknown call.")
        if call.state is CallState.ENDED:
            raise CallEnded(f"call {call_id} ended: {call.end_reason}")
        return call

    def _overrun(self, call: Call) -> bool:
        return self.clock() - call.started_at > MAX_CALL_S

    def _keep(self, call: Call, clip: Path) -> Path:
        folder = self.audio_dir / call.customer_id
        folder.mkdir(parents=True, exist_ok=True)
        kept = folder / f"{call.call_id}-{len(call.clips) + 1:03d}{Path(clip).suffix or '.wav'}"
        shutil.copyfile(clip, kept)
        call.clips.append(kept)
        return kept

    def _record_agent(self, call: Call, text: str) -> None:
        try:
            session = self._core.store.get(call.call_id)
        except (SessionNotFound, ConversationEnded):
            return
        session.record("agent", text)

    def _transcript(self, call: Call) -> list[dict[str, object]]:
        try:
            return self._core.transcript(call.call_id)
        except (SessionNotFound, ConversationEnded):
            return call.transcript

    def _end(
        self, call: Call, reason: str, closing: str | None = None, **detail: object
    ) -> CallTurn:
        if closing:
            self._record_agent(call, closing)
        call.transcript = self._transcript(call)
        call.state = CallState.ENDED
        call.end_reason = reason
        call.log("call_ended", reason=reason, **detail)
        return CallTurn(say=closing or "", ends_call=True, end_reason=reason)
