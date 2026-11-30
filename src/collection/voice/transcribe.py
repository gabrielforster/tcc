"""Speech recognition: local Whisper, or a scripted control arm."""

import math
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from collection.voice.audio import AudioClip, accept, to_wav

# Uncalibrated: no real labelled audio here. Set near a clean short pt-BR clip's score.
MIN_CONFIDENCE = 0.55

# `tiny` and `base` mangle pt-BR numerals.
DEFAULT_MODEL = "small"

_MONEY = re.compile(
    r"(?:r\$\s*)?\d{1,3}(?:\.\d{3})*(?:,\d{2})?|\b\d+\s*(?:reais|x|vezes|parcelas)\b",
    re.IGNORECASE,
)
_SPOKEN_NUMBER = re.compile(
    r"\b(?:um|dois|duas|tr[êe]s|quatro|cinco|seis|sete|oito|nove|dez|onze|doze|treze|"
    r"quatorze|catorze|quinze|dezesseis|dezessete|dezoito|dezenove|vinte|trinta|quarenta|"
    r"cinquenta|sessenta|setenta|oitenta|noventa|cem|cento|duzentos|trezentos|quatrocentos|"
    r"quinhentos|seiscentos|setecentos|oitocentos|novecentos|mil)\b",
    re.IGNORECASE,
)


class TranscriptionError(RuntimeError):
    pass


@dataclass
class Transcription:
    text: str
    confidence: float
    transcriber: str
    latency_ms: float = 0.0
    duration_s: float = 0.0
    language: str = "pt"

    @property
    def usable(self) -> bool:
        return bool(self.text.strip()) and self.confidence >= MIN_CONFIDENCE

    @property
    def real_time_factor(self) -> float:
        if self.duration_s <= 0:
            return 0.0
        return (self.latency_ms / 1000) / self.duration_s


def spoken_figures(text: str) -> list[str]:
    found = [match.group(0).strip() for match in _MONEY.finditer(text)]
    found += [match.group(0).strip() for match in _SPOKEN_NUMBER.finditer(text)]
    return found


def needs_confirmation(text: str) -> bool:
    return bool(spoken_figures(text))


class Transcriber(ABC):
    name: str

    @abstractmethod
    def transcribe(self, clip: AudioClip) -> Transcription: ...

    def transcribe_path(self, path: Path | str) -> Transcription:
        return self.transcribe(accept(path))


@dataclass
class ScriptedTranscriber(Transcriber):
    """Returns the labelled transcript for a clip, keyed by file stem."""

    transcripts: dict[str, str] = field(default_factory=dict)
    confidence: float = 1.0
    name: str = "scripted"
    calls: list[str] = field(default_factory=list)

    def transcribe_path(self, path: Path | str) -> Transcription:
        # Skips `accept` so agent tests do not need ffmpeg.
        path = Path(path)
        if not path.exists():
            raise TranscriptionError(f"no such audio file: {path}")
        return self.transcribe(
            AudioClip(path=path, codec="scripted", duration_s=0.0, sample_rate=0, channels=0)
        )

    def transcribe(self, clip: AudioClip) -> Transcription:
        self.calls.append(clip.path.name)
        key = clip.path.stem
        if key not in self.transcripts:
            raise TranscriptionError(f"no scripted transcript for {key!r}")
        return Transcription(
            text=self.transcripts[key],
            confidence=self.confidence,
            transcriber=self.name,
            duration_s=clip.duration_s,
        )


class WhisperTranscriber(Transcriber):
    """Local Whisper: customer audio is LGPD personal data and must not leave the process."""

    name = "whisper"

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        language: str = "pt",
        beam_size: int = 5,
        compute_type: str = "int8",
    ) -> None:
        self.model_size = model
        self.language = language
        self.beam_size = beam_size
        self.compute_type = compute_type
        self._model = None

    def _load(self):
        if self._model is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as error:
                raise TranscriptionError(
                    "The whisper transcriber needs faster-whisper: uv sync --extra voice"
                ) from error
            try:
                self._model = WhisperModel(self.model_size, compute_type=self.compute_type)
            except Exception as error:
                raise TranscriptionError(f"{type(error).__name__}: {error}") from error
        return self._model

    def transcribe(self, clip: AudioClip) -> Transcription:
        import tempfile

        model = self._load()
        started = time.perf_counter()
        with tempfile.TemporaryDirectory() as workdir:
            wav = to_wav(clip, Path(workdir) / "clip.wav")
            try:
                # Samples, not a path: faster-whisper 1.2 decoding via PyAV 19 breaks.
                segments, info = model.transcribe(
                    _samples(wav), language=self.language, beam_size=self.beam_size
                )
                segments = list(segments)
            except Exception as error:
                raise TranscriptionError(f"{type(error).__name__}: {error}") from error
        latency_ms = (time.perf_counter() - started) * 1000

        text = " ".join(segment.text.strip() for segment in segments).strip()
        return Transcription(
            text=text,
            confidence=_confidence(segments),
            transcriber=self.name,
            latency_ms=latency_ms,
            duration_s=clip.duration_s or getattr(info, "duration", 0.0),
            language=getattr(info, "language", self.language),
        )


def _samples(wav: Path):
    import wave

    import numpy as np

    with wave.open(str(wav), "rb") as source:
        frames = source.readframes(source.getnframes())
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0


def _confidence(segments: list) -> float:
    """Duration-weighted exp(avg_logprob) * (1 - no_speech_prob) across segments."""
    if not segments:
        return 0.0
    total = 0.0
    weighted = 0.0
    for segment in segments:
        span = max(1e-3, float(getattr(segment, "end", 0.0) - getattr(segment, "start", 0.0)))
        likelihood = math.exp(float(getattr(segment, "avg_logprob", -1.0)))
        speech = 1.0 - float(getattr(segment, "no_speech_prob", 0.0))
        weighted += span * likelihood * speech
        total += span
    return max(0.0, min(1.0, weighted / total if total else 0.0))


TRANSCRIBERS: dict[str, type[Transcriber]] = {"whisper": WhisperTranscriber}


def get_transcriber(name: str = "whisper") -> Transcriber:
    if name not in TRANSCRIBERS:
        raise ValueError(f"Unknown transcriber: {name!r}. Available: {', '.join(TRANSCRIBERS)}")
    return TRANSCRIBERS[name]()
