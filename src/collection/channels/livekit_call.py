"""Carries a `VoiceCallChannel` call over a LiveKit room. No barge-in."""

import asyncio
import contextlib
import json
import secrets
import tempfile
import time
from pathlib import Path

from collection.channels.endpointing import FRAME_MS, Endpointer, Utterance
from collection.channels.voice_call import SILENCE_TIMEOUT_S, CallTurn, VoiceCallChannel
from collection.config import settings
from collection.voice.speak import SynthesisError, Synthesizer, resample, write_wav

# LiveKit resamples the customer's 48 kHz Opus to this for us.
IN_RATE = 16_000
OUT_RATE = 48_000
JOIN_TIMEOUT_S = 60.0
DATA_TOPIC = "call"


class LiveKitUnavailable(RuntimeError):
    pass


def _livekit():
    try:
        from livekit import api, rtc
    except ImportError as error:
        raise LiveKitUnavailable("The voice call needs livekit: uv sync --extra call") from error
    return api, rtc


def room_token(identity: str, room: str, name: str | None = None) -> str:
    api, _ = _livekit()
    from datetime import timedelta

    return (
        api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
        .with_identity(identity)
        .with_name(name or identity)
        .with_ttl(timedelta(minutes=15))
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .to_jwt()
    )


def new_room_name() -> str:
    return f"call-{secrets.token_hex(6)}"


class CallAgent:
    def __init__(
        self,
        channel: VoiceCallChannel,
        synthesizer: Synthesizer,
        room: str,
        customer_token: str | None = None,
        url: str | None = None,
        records_dir: Path | None = None,
    ) -> None:
        self.channel = channel
        self.synthesizer = synthesizer
        self.room_name = room
        self.customer_token = customer_token
        self.url = url or settings.livekit_url
        self.records_dir = records_dir or settings.dir_calls / "records"
        self.call_id: str | None = None
        self.speaking = False
        self.busy = False
        self.endpointer = Endpointer(sample_rate=IN_RATE)
        self.gone = False

    async def run(self) -> str | None:
        _, rtc = _livekit()
        loop = asyncio.get_running_loop()
        room = rtc.Room()
        joined: asyncio.Future = loop.create_future()
        queue: asyncio.Queue = asyncio.Queue()

        def on_track(track, publication, participant) -> None:
            if track.kind == rtc.TrackKind.KIND_AUDIO and not joined.done():
                joined.set_result(track)

        def on_left(participant) -> None:
            self.gone = True
            queue.put_nowait(("hangup", None, 0.0))

        room.on("track_subscribed", on_track)
        room.on("participant_disconnected", on_left)
        await room.connect(self.url, room_token(f"agent-{self.room_name}", self.room_name))
        source = rtc.AudioSource(OUT_RATE, 1)
        voice = rtc.LocalAudioTrack.create_audio_track("agent-voice", source)
        await room.local_participant.publish_track(
            voice, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )
        try:
            customer = await asyncio.wait_for(joined, JOIN_TIMEOUT_S)
        except TimeoutError:
            await room.disconnect()
            return None

        call = await asyncio.to_thread(self.channel.start, self.customer_token)
        self.call_id = call.call_id
        stream = rtc.AudioStream(
            customer, sample_rate=IN_RATE, num_channels=1, frame_size_ms=FRAME_MS
        )
        reader = asyncio.create_task(self._read(stream, queue))
        workdir = tempfile.TemporaryDirectory(prefix="call-")
        try:
            await self._send(room, type="call_started", call_id=call.call_id)
            for line in call.opening:
                await self._send(room, type="agent", text=line)
                await self._say(rtc, source, line)
            self.channel.opening_played(call.call_id)
            await self._send(room, type="listening")
            self.endpointer.reset()
            self.busy = False

            turns = 0
            while True:
                kind, utterance, decided_at = await queue.get()
                if kind == "hangup":
                    self.channel.hang_up(call.call_id)
                    break
                if kind == "silence":
                    turn = self.channel.silence(call.call_id)
                else:
                    turns += 1
                    turn = await self._answer(room, utterance, workdir.name, turns)
                said = turn is not None and turn.say
                if said and await self._reply(rtc, room, source, turn, decided_at):
                    break
                self.endpointer.reset()
                self.busy = False
        except SynthesisError as error:
            self.channel.fail(call.call_id, str(error))
        finally:
            reader.cancel()
            workdir.cleanup()
            self._save(call.call_id)
            await self._send(room, type="ended", reason=self.channel.calls[call.call_id].end_reason)
            await room.disconnect()
        return call.call_id

    async def _read(self, stream, queue: asyncio.Queue) -> None:
        async for event in stream:
            if self.speaking or self.busy:
                continue
            pcm = bytes(event.frame.data)
            utterance = self.endpointer.push(pcm)
            if utterance is not None:
                self.busy = True
                queue.put_nowait(("utterance", utterance, time.perf_counter()))
            elif self.endpointer.idle_ms >= SILENCE_TIMEOUT_S * 1000:
                self.busy = True
                queue.put_nowait(("silence", None, time.perf_counter()))
        queue.put_nowait(("hangup", None, 0.0))

    async def _answer(self, room, utterance: Utterance, workdir: str, n: int) -> CallTurn | None:
        clip = write_wav(Path(workdir) / f"utterance-{n:03d}.wav", utterance.pcm, IN_RATE)
        turn = await asyncio.to_thread(
            self.channel.hear, self.call_id, clip, float(utterance.trailing_silence_ms)
        )
        if turn is not None:
            await self._send(
                room,
                type="heard",
                transcript=turn.transcript,
                intent=turn.intent,
                escalated=turn.escalated,
            )
        return turn

    async def _reply(self, rtc, room, source, turn: CallTurn, decided_at: float) -> bool:
        await self._send(room, type="agent", text=turn.say)
        timed = turn.transcript is not None or turn.intent is not None

        async def started(first_ms: float) -> None:
            if timed:
                self.channel.spoke(self.call_id, turn.timing, first_ms)
                await self._send(
                    room,
                    type="timing",
                    **turn.timing.as_dict(),
                    wall_ms=round((time.perf_counter() - decided_at) * 1000, 1),
                )

        await self._say(rtc, source, turn.say, on_first_audio=started)
        return turn.ends_call or self.gone

    async def _say(self, rtc, source, text: str, on_first_audio=None) -> float:
        self.speaking = True
        started = time.perf_counter()
        first_ms: float | None = None
        chunks = iter(self.synthesizer.synthesize(text))
        samples_per_frame = OUT_RATE // 100  # 10 ms
        step = samples_per_frame * 2
        try:
            while not self.gone:
                chunk = await asyncio.to_thread(next, chunks, None)
                if chunk is None:
                    break
                pcm = resample(chunk.pcm, chunk.sample_rate, OUT_RATE)
                for offset in range(0, len(pcm), step):
                    if self.gone:
                        break
                    piece = pcm[offset : offset + step].ljust(step, b"\x00")
                    await source.capture_frame(
                        rtc.AudioFrame(piece, OUT_RATE, 1, samples_per_frame)
                    )
                    if first_ms is None:
                        first_ms = (time.perf_counter() - started) * 1000
                        if on_first_audio is not None:
                            await on_first_audio(first_ms)
            if not self.gone:
                await source.wait_for_playout()
        finally:
            self.speaking = False
        return first_ms or 0.0

    async def _send(self, room, **message: object) -> None:
        # A lost UI message must not end the call.
        with contextlib.suppress(Exception):
            await room.local_participant.publish_data(
                json.dumps(message, ensure_ascii=False).encode(), topic=DATA_TOPIC
            )

    def _save(self, call_id: str) -> Path:
        self.records_dir.mkdir(parents=True, exist_ok=True)
        path = self.records_dir / f"{call_id}.json"
        path.write_text(
            json.dumps(self.channel.record(call_id), ensure_ascii=False, indent=2, default=str)
        )
        return path
