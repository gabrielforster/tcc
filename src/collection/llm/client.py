"""LLM clients behind one interface; every provider failure is raised as `LLMError`."""

import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from collection.config import settings


class LLMError(RuntimeError):
    """Generation failed: no key, transport error, rate limit, refusal to answer."""


@dataclass
class Completion:
    text: str
    model: str
    latency_ms: float
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class LLMClient(ABC):
    name: str
    model: str

    @abstractmethod
    def complete(self, system: str, user: str) -> Completion: ...


class AnthropicClient(LLMClient):
    name = "anthropic"

    def __init__(
        self,
        model: str | None = None,
        max_tokens: int = 512,
        timeout: float = 20.0,
    ) -> None:
        self.model = model or settings.llm_model
        self.max_tokens = max_tokens
        # No temperature: SDK 1.x removed it and current models reject non-defaults.
        self.timeout = timeout
        self._client = None

    def _load(self):
        if self._client is None:
            try:
                from anthropic import Anthropic
            except ImportError as error:
                raise LLMError(
                    "The LLM responder needs the anthropic SDK: uv sync --extra llm"
                ) from error
            key = settings.anthropic_api_key or os.environ.get("ANTHROPIC_API_KEY", "")
            if not key:
                raise LLMError(
                    "No ANTHROPIC_API_KEY. Set it in .env or the environment, or run with "
                    "--responder template."
                )
            self._client = Anthropic(api_key=key, timeout=self.timeout)
        return self._client

    def complete(self, system: str, user: str) -> Completion:
        client = self._load()
        started = time.perf_counter()
        try:
            response = client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
        except LLMError:
            raise
        except Exception as error:  # the SDK raises a family of transport/API errors
            raise LLMError(f"{type(error).__name__}: {error}") from error
        latency_ms = (time.perf_counter() - started) * 1000
        text = "".join(block.text for block in response.content if block.type == "text")
        usage = getattr(response, "usage", None)
        return Completion(
            text=text.strip(),
            model=self.model,
            latency_ms=latency_ms,
            input_tokens=getattr(usage, "input_tokens", 0) or 0,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
        )


@dataclass
class ScriptedClient(LLMClient):
    replies: list[str] = field(default_factory=list)
    name: str = "scripted"
    model: str = "scripted"
    calls: list[tuple[str, str]] = field(default_factory=list)

    def complete(self, system: str, user: str) -> Completion:
        self.calls.append((system, user))
        if not self.replies:
            raise LLMError("ScriptedClient ran out of replies")
        return Completion(text=self.replies.pop(0), model=self.model, latency_ms=0.0)


class EchoClient(LLMClient):
    name = "echo"
    model = "echo"

    def complete(self, system: str, user: str) -> Completion:
        return Completion(text=user, model=self.model, latency_ms=0.0)


class OpenAICompatibleClient(LLMClient):
    # Longer timeout than Anthropic: a CPU-bound local model takes tens of seconds.
    name = "openai"

    def __init__(
        self,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        max_tokens: int = 512,
        temperature: float = 0.0,
        timeout: float | None = None,
        session=None,
    ) -> None:
        self.model = model or settings.llm_model
        self.base_url = (base_url or settings.llm_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.llm_api_key
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.timeout = timeout if timeout is not None else settings.llm_timeout
        self._session = session

    def _post(self, payload: dict) -> dict:
        if self._session is None:
            import requests

            self._session = requests.Session()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            response = self._session.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )
        except Exception as error:  # connection refused, timeout, DNS
            raise LLMError(f"{type(error).__name__}: {error}") from error
        if response.status_code != 200:
            raise LLMError(f"HTTP {response.status_code} from {self.base_url}: {response.text}")
        try:
            return response.json()
        except ValueError as error:
            raise LLMError(f"Not JSON from {self.base_url}: {response.text[:200]}") from error

    def complete(self, system: str, user: str) -> Completion:
        started = time.perf_counter()
        body = self._post(
            {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "max_tokens": self.max_tokens,
                "temperature": self.temperature,
            }
        )
        latency_ms = (time.perf_counter() - started) * 1000
        try:
            text = body["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as error:
            raise LLMError(f"Unexpected response shape: {str(body)[:200]}") from error
        usage = body.get("usage") or {}
        return Completion(
            text=text.strip(),
            model=body.get("model") or self.model,
            latency_ms=latency_ms,
            input_tokens=usage.get("prompt_tokens", 0) or 0,
            output_tokens=usage.get("completion_tokens", 0) or 0,
        )


CLIENTS: dict[str, type[LLMClient]] = {
    "anthropic": AnthropicClient,
    "openai": OpenAICompatibleClient,
    "echo": EchoClient,
}


def stamp() -> str:
    from datetime import date

    return f"> **LLM arm measured {date.today().isoformat()} against {describe()}.**"


def describe() -> str:
    if settings.llm_provider == "openai":
        return f"`openai` ({settings.llm_base_url}) · `{settings.llm_model}`"
    return f"`{settings.llm_provider}` · `{settings.llm_model}`"


def get_client(name: str | None = None) -> LLMClient:
    name = name or settings.llm_provider
    if name not in CLIENTS:
        raise ValueError(f"Unknown LLM provider: {name!r}. Available: {', '.join(CLIENTS)}")
    return CLIENTS[name]()
