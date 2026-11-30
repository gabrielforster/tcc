"""LLM clients behind one interface; every provider failure is raised as `LLMError`."""

import json
import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from collection.config import settings

if TYPE_CHECKING:
    from collection.agents.tools import Tool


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


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class ToolTurn(Completion):
    """One model turn in a tool loop: text, the tools it asked for, or both."""

    text: str = ""
    model: str = ""
    latency_ms: float = 0.0
    tool_calls: list[ToolCall] = field(default_factory=list)


# Provider-neutral thread for `converse`:
#   {"role": "user", "content": str}
#   {"role": "assistant", "text": str, "tool_calls": [ToolCall, ...]}
#   {"role": "tool", "results": [(call_id, content), ...]}
Message = dict[str, Any]


class LLMClient(ABC):
    name: str
    model: str

    @abstractmethod
    def complete(self, system: str, user: str) -> Completion: ...

    def converse(self, system: str, messages: list[Message], tools: "list[Tool]") -> ToolTurn:
        raise LLMError(f"The {self.name} client does not support tool use")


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

    def converse(self, system: str, messages: list[Message], tools: "list[Tool]") -> ToolTurn:
        client = self._load()
        started = time.perf_counter()
        try:
            response = client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[self._message(message) for message in messages],
                tools=[
                    {"name": t.name, "description": t.description, "input_schema": t.schema}
                    for t in tools
                ],
            )
        except LLMError:
            raise
        except Exception as error:  # the SDK raises a family of transport/API errors
            raise LLMError(f"{type(error).__name__}: {error}") from error
        usage = getattr(response, "usage", None)
        return ToolTurn(
            text="".join(b.text for b in response.content if b.type == "text").strip(),
            tool_calls=[
                ToolCall(id=b.id, name=b.name, arguments=dict(b.input or {}))
                for b in response.content
                if b.type == "tool_use"
            ],
            model=self.model,
            latency_ms=(time.perf_counter() - started) * 1000,
            input_tokens=getattr(usage, "input_tokens", 0) or 0,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
        )

    @staticmethod
    def _message(message: Message) -> dict[str, Any]:
        if message["role"] == "user":
            return {"role": "user", "content": message["content"]}
        if message["role"] == "assistant":
            blocks: list[dict[str, Any]] = []
            if message.get("text"):
                blocks.append({"type": "text", "text": message["text"]})
            blocks += [
                {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                for c in message.get("tool_calls", [])
            ]
            return {"role": "assistant", "content": blocks}
        return {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": call_id, "content": content}
                for call_id, content in message["results"]
            ],
        }


@dataclass
class ScriptedClient(LLMClient):
    """Replies in order; a `ToolTurn` reply asks for tools when called through `converse`."""

    replies: list[str | ToolTurn] = field(default_factory=list)
    name: str = "scripted"
    model: str = "scripted"
    calls: list[tuple[str, str]] = field(default_factory=list)
    conversations: list[list[Message]] = field(default_factory=list)

    def _next(self) -> str | ToolTurn:
        if not self.replies:
            raise LLMError("ScriptedClient ran out of replies")
        return self.replies.pop(0)

    def complete(self, system: str, user: str) -> Completion:
        self.calls.append((system, user))
        reply = self._next()
        text = reply.text if isinstance(reply, ToolTurn) else reply
        return Completion(text=text, model=self.model, latency_ms=0.0)

    def converse(self, system: str, messages: list[Message], tools: "list[Tool]") -> ToolTurn:
        self.conversations.append(list(messages))
        reply = self._next()
        if isinstance(reply, ToolTurn):
            return reply
        return ToolTurn(text=reply, model=self.model)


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

    def converse(self, system: str, messages: list[Message], tools: "list[Tool]") -> ToolTurn:
        started = time.perf_counter()
        thread: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for message in messages:
            thread.extend(self._messages(message))
        body = self._post(
            {
                "model": self.model,
                "messages": thread,
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.schema,
                        },
                    }
                    for t in tools
                ],
                "max_tokens": self.max_tokens,
                "temperature": self.temperature,
            }
        )
        try:
            reply = body["choices"][0]["message"]
            calls = [
                ToolCall(
                    id=call["id"],
                    name=call["function"]["name"],
                    arguments=json.loads(call["function"].get("arguments") or "{}"),
                )
                for call in reply.get("tool_calls") or []
            ]
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise LLMError(f"Unexpected response shape: {str(body)[:200]}") from error
        usage = body.get("usage") or {}
        return ToolTurn(
            text=(reply.get("content") or "").strip(),
            tool_calls=calls,
            model=body.get("model") or self.model,
            latency_ms=(time.perf_counter() - started) * 1000,
            input_tokens=usage.get("prompt_tokens", 0) or 0,
            output_tokens=usage.get("completion_tokens", 0) or 0,
        )

    @staticmethod
    def _messages(message: Message) -> list[dict[str, Any]]:
        if message["role"] == "user":
            return [{"role": "user", "content": message["content"]}]
        if message["role"] == "assistant":
            out: dict[str, Any] = {"role": "assistant", "content": message.get("text") or None}
            if message.get("tool_calls"):
                out["tool_calls"] = [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                    }
                    for c in message["tool_calls"]
                ]
            return [out]
        return [
            {"role": "tool", "tool_call_id": call_id, "content": content}
            for call_id, content in message["results"]
        ]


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
