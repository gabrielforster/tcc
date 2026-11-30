"""Text-to-speech: local Piper, or a tone stand-in for tests."""

import math
import re
import struct
import time
import wave
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from collection.config import settings

AGENT_VOICE = "pt_BR-faber-medium"
CUSTOMER_VOICE = "pt_BR-cadu-medium"
# Measured over the knowledge base's 47 speakable sentences; `make call-bench` reports drift.
SLOWEST_WORDS_PER_SECOND = 2.15

_SPOKEN_TOKEN = re.compile(r"\d+|[^\W\d_]+|%")


def spoken_words(text: str) -> int:
    # Not str.split: Piper says `entrada_minima_percentual` as three words and `%` as two.
    return sum(2 if word == "%" else 1 for word in _SPOKEN_TOKEN.findall(text))


def speaking_rates(synthesizer: "Synthesizer", sentences: list[str]) -> list[float]:
    rates = []
    for sentence in sentences:
        seconds = sum(chunk.duration_s for chunk in synthesizer.synthesize(sentence))
        if seconds > 0:
            rates.append(spoken_words(sentence) / seconds)
    return rates


class SynthesisError(RuntimeError):
    pass


@dataclass(frozen=True)
class SpeechChunk:
    pcm: bytes
    sample_rate: int

    @property
    def duration_s(self) -> float:
        return len(self.pcm) / 2 / self.sample_rate


class Synthesizer(ABC):
    name: str

    @abstractmethod
    def synthesize(self, text: str) -> Iterator[SpeechChunk]: ...

    def warm(self) -> None:
        return None


class PiperSynthesizer(Synthesizer):
    name = "piper"

    def __init__(self, voice: str = AGENT_VOICE, voices_dir: Path | None = None) -> None:
        self.voice = voice
        self.voices_dir = voices_dir or settings.dir_voices
        self._voice = None

    @property
    def model_path(self) -> Path:
        return self.voices_dir / f"{self.voice}.onnx"

    def _load(self):
        if self._voice is None:
            try:
                from piper import PiperVoice
            except ImportError as error:
                raise SynthesisError(
                    "The Piper synthesizer needs piper-tts: uv sync --extra call"
                ) from error
            if not self.model_path.exists():
                raise SynthesisError(
                    f"No voice at {self.model_path}. Download it with `make voices`."
                )
            try:
                self._voice = PiperVoice.load(self.model_path)
            except Exception as error:
                raise SynthesisError(f"{type(error).__name__}: {error}") from error
        return self._voice

    def warm(self) -> None:
        self._load()

    def synthesize(self, text: str) -> Iterator[SpeechChunk]:
        voice = self._load()
        try:
            for chunk in voice.synthesize(text):
                yield SpeechChunk(pcm=chunk.audio_int16_bytes, sample_rate=chunk.sample_rate)
        except Exception as error:
            raise SynthesisError(f"{type(error).__name__}: {error}") from error


@dataclass
class ToneSynthesizer(Synthesizer):
    sample_rate: int = 16_000
    seconds_per_char: float = 0.01
    name: str = "tone"
    spoken: list[str] = field(default_factory=list)

    def synthesize(self, text: str) -> Iterator[SpeechChunk]:
        self.spoken.append(text)
        for sentence in [part for part in text.replace("!", ".").split(".") if part.strip()]:
            samples = max(1, int(len(sentence) * self.seconds_per_char * self.sample_rate))
            pcm = b"".join(
                struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / self.sample_rate)))
                for i in range(samples)
            )
            yield SpeechChunk(pcm=pcm, sample_rate=self.sample_rate)


def first_audio(synthesizer: Synthesizer, text: str) -> tuple[list[SpeechChunk], float]:
    started = time.perf_counter()
    chunks: list[SpeechChunk] = []
    first_ms = 0.0
    for chunk in synthesizer.synthesize(text):
        if not chunks:
            first_ms = (time.perf_counter() - started) * 1000
        chunks.append(chunk)
    return chunks, first_ms


def write_wav(path: Path | str, pcm: bytes, sample_rate: int) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        out.writeframes(pcm)
    return path


def resample(pcm: bytes, source_rate: int, target_rate: int) -> bytes:
    if source_rate == target_rate or not pcm:
        return pcm
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    count = max(1, int(round(len(samples) * target_rate / source_rate)))
    positions = np.linspace(0, len(samples) - 1, count)
    out = np.interp(positions, np.arange(len(samples)), samples)
    return np.clip(out, -32768, 32767).astype("<i2").tobytes()
