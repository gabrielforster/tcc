"""Energy-threshold end-of-turn detection for calls."""

import math
from array import array
from dataclasses import dataclass, field

# WebRTC packet size.
FRAME_MS = 20
# Above a quiet room through a laptop mic with browser noise suppression, below speech.
THRESHOLD_DBFS = -45.0
# Tolerates the pause a pt-BR speaker leaves before a number ("são... trezentos reais").
HANGOVER_MS = 700
MIN_SPEECH_MS = 200
PREROLL_MS = 200
MAX_UTTERANCE_S = 30.0


def frame_dbfs(frame: bytes) -> float:
    samples = array("h", frame)
    if not samples:
        return -math.inf
    mean_square = sum(sample * sample for sample in samples) / len(samples)
    if mean_square <= 0:
        return -math.inf
    return 10 * math.log10(mean_square / (32768.0 * 32768.0))


@dataclass(frozen=True)
class Utterance:
    pcm: bytes
    sample_rate: int
    speech_ms: int
    trailing_silence_ms: int
    ended_by: str

    @property
    def duration_s(self) -> float:
        return len(self.pcm) / 2 / self.sample_rate


@dataclass
class Endpointer:
    sample_rate: int = 16_000
    threshold_dbfs: float = THRESHOLD_DBFS
    hangover_ms: int = HANGOVER_MS
    min_speech_ms: int = MIN_SPEECH_MS
    preroll_ms: int = PREROLL_MS
    max_utterance_s: float = MAX_UTTERANCE_S
    _buffer: bytearray = field(default_factory=bytearray, repr=False)
    _preroll: list[bytes] = field(default_factory=list, repr=False)
    _speech_ms: int = 0
    _silence_ms: int = 0
    _in_speech: bool = False
    idle_ms: int = 0

    def reset(self) -> None:
        self._buffer.clear()
        self._preroll.clear()
        self._speech_ms = self._silence_ms = self.idle_ms = 0
        self._in_speech = False

    def push(self, frame: bytes) -> Utterance | None:
        frame_ms = round(len(frame) / 2 / self.sample_rate * 1000)
        voiced = frame_dbfs(frame) >= self.threshold_dbfs

        if not self._in_speech:
            if not voiced:
                self.idle_ms += frame_ms
                self._preroll.append(frame)
                while len(self._preroll) * frame_ms > self.preroll_ms:
                    self._preroll.pop(0)
                return None
            self._in_speech = True
            self._buffer.extend(b"".join(self._preroll))
            self._preroll.clear()

        self._buffer.extend(frame)
        if voiced:
            self._speech_ms += frame_ms
            self._silence_ms = 0
        else:
            self._silence_ms += frame_ms

        if self._silence_ms >= self.hangover_ms:
            return self._finish("silence")
        if len(self._buffer) / 2 / self.sample_rate >= self.max_utterance_s:
            return self._finish("max_length")
        return None

    def _finish(self, ended_by: str) -> Utterance | None:
        utterance = Utterance(
            pcm=bytes(self._buffer),
            sample_rate=self.sample_rate,
            speech_ms=self._speech_ms,
            trailing_silence_ms=self._silence_ms,
            ended_by=ended_by,
        )
        speech_ms = self._speech_ms
        self.reset()
        if speech_ms < self.min_speech_ms:
            return None
        return utterance
