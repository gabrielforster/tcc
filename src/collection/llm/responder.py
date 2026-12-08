"""LLM responders.

`LLMResponder`: no passages, no call; refusals escalate; failures fall back to the template.
`ToolResponder`: the same, but the model may call the account tools before it answers.
"""

import logging
import re

from collection.agents.conversation import Conversation
from collection.agents.intent import Intent
from collection.agents.responsive import Answer, Responder, TemplateResponder
from collection.agents.tools import Toolbox
from collection.llm.budget import charge
from collection.llm.client import LLMClient, LLMError, Message, get_client
from collection.llm.prompt import (
    AGENT_SYSTEM_PROMPT,
    HANDOVER,
    REFUSAL,
    SPOKEN_INSTRUCTION,
    SYSTEM_PROMPT,
    build_agent_prompt,
    build_user_prompt,
)
from collection.rag.index import Retrieved
from collection.telemetry import LLM_TOKENS, RESPONDER_FALLBACKS, describe_responder, span
from collection.voice.speak import spoken_words

logger = logging.getLogger(__name__)


def _is_refusal(text: str) -> bool:
    # Substring match: small models append a Fonte line after the refusal token.
    return REFUSAL in text.upper()


class LLMResponder(Responder):
    name = "llm"

    def __init__(
        self,
        client: LLMClient | None = None,
        fallback: Responder | None = None,
        system_prompt: str = SYSTEM_PROMPT,
    ) -> None:
        self.client = client or get_client()
        self.fallback = fallback if fallback is not None else TemplateResponder()
        self.system_prompt = system_prompt
        self.failures: list[str] = []

    def respond(
        self,
        message: str,
        intent: Intent,
        passages: list[Retrieved],
        history: Conversation | None = None,
        *,
        max_words: int | None = None,
    ) -> Answer:
        if not passages:
            return Answer(text=HANDOVER, citations=[], grounded=False, responder=self.name)

        system = self.system_prompt
        if max_words is not None:
            system += SPOKEN_INSTRUCTION.format(max_words=max_words)
        user = build_user_prompt(message, intent, passages, history)
        about = describe_responder(self)
        with span("llm.complete", **about) as current:
            try:
                completion = self.client.complete(system, user)
            except LLMError as error:
                self.failures.append(str(error))
                # The SDK error only: the prompt carries customer data.
                logger.warning("LLM call failed, answering with the template: %s", error)
                current.set_attribute("error.type", type(error.__cause__ or error).__name__)
                return self._fall_back(message, intent, passages, history, max_words, "fallback")
            # Counts only: the prompt carries customer data.
            current.set_attributes(
                {
                    "gen_ai.response.model": completion.model,
                    "gen_ai.usage.input_tokens": completion.input_tokens,
                    "gen_ai.usage.output_tokens": completion.output_tokens,
                }
            )
        LLM_TOKENS.add(completion.input_tokens, {**about, "gen_ai.token.type": "input"})
        LLM_TOKENS.add(completion.output_tokens, {**about, "gen_ai.token.type": "output"})
        charge(completion.tokens)

        text = completion.text.strip()
        if not text or _is_refusal(text):
            return Answer(text=HANDOVER, citations=[], grounded=False, responder=self.name)

        citations = self._citations(text, passages)
        if max_words is not None:
            from collection.llm.faithfulness import without_citations

            text = without_citations(text)
            if spoken_words(text) > max_words:
                return self._fall_back(message, intent, passages, history, max_words, "over_budget")

        return Answer(text=text, citations=citations, grounded=True, responder=self.name)

    def _fall_back(
        self,
        message: str,
        intent: Intent,
        passages: list[Retrieved],
        history: Conversation | None,
        max_words: int | None,
        why: str,
    ) -> Answer:
        RESPONDER_FALLBACKS.add(1, {**describe_responder(self), "reason": why})
        answer = self.fallback.respond(message, intent, passages, history, max_words=max_words)
        answer.responder = f"{self.name}:{why}"
        return answer

    def _citations(self, text: str, passages: list[Retrieved]) -> list[str]:
        # Citations of unseen documents are dropped; faithfulness still counts them.
        from collection.llm.faithfulness import citations_in

        sources = [hit.document_id for hit in passages]
        cited = [name for name in citations_in(text) if name in sources]
        # No Fonte line: credit the passages it was given.
        return cited or list(dict.fromkeys(sources))


# Tool rounds per message; a model still calling tools after this is looping.
MAX_TOOL_ROUNDS = 6
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _trim_to(text: str, max_words: int) -> str:
    kept: list[str] = []
    for sentence in _SENTENCE_END.split(text):
        if spoken_words(" ".join([*kept, sentence])) > max_words:
            break
        kept.append(sentence)
    return " ".join(kept)


class ToolResponder(LLMResponder):
    name = "agent"
    uses_tools = True

    def __init__(
        self,
        client: LLMClient | None = None,
        fallback: Responder | None = None,
        system_prompt: str = AGENT_SYSTEM_PROMPT,
    ) -> None:
        super().__init__(client=client, fallback=fallback, system_prompt=system_prompt)

    def respond(
        self,
        message: str,
        intent: Intent,
        passages: list[Retrieved],
        history: Conversation | None = None,
        *,
        max_words: int | None = None,
    ) -> Answer:
        return self.respond_with_tools(
            message, intent, passages, history, Toolbox(account=None), max_words=max_words
        )

    def respond_with_tools(
        self,
        message: str,
        intent: Intent,
        passages: list[Retrieved],
        history: Conversation | None,
        toolbox: Toolbox,
        *,
        max_words: int | None = None,
    ) -> Answer:
        system = self.system_prompt
        if max_words is not None:
            system += SPOKEN_INSTRUCTION.format(max_words=max_words)
        today = toolbox.today.strftime("%d/%m/%Y")
        messages: list[Message] = [
            {"role": "user", "content": build_agent_prompt(message, passages, history, today)}
        ]
        about = describe_responder(self)
        text = ""
        with span("llm.agent", **about) as current:
            for _ in range(MAX_TOOL_ROUNDS):
                try:
                    turn = self.client.converse(system, messages, list(toolbox.tools))
                except LLMError as error:
                    self.failures.append(str(error))
                    # The SDK error only: the prompt carries customer data.
                    logger.warning("LLM call failed, answering with the template: %s", error)
                    current.set_attribute("error.type", type(error.__cause__ or error).__name__)
                    return self._fall_back(
                        message, intent, passages, history, max_words, "fallback"
                    )
                LLM_TOKENS.add(turn.input_tokens, {**about, "gen_ai.token.type": "input"})
                LLM_TOKENS.add(turn.output_tokens, {**about, "gen_ai.token.type": "output"})
                charge(turn.tokens)
                if not turn.tool_calls:
                    text = turn.text.strip()
                    break
                messages.append(
                    {"role": "assistant", "text": turn.text, "tool_calls": turn.tool_calls}
                )
                messages.append(
                    {
                        "role": "tool",
                        "results": [
                            (call.id, toolbox.call(call.name, call.arguments))
                            for call in turn.tool_calls
                        ],
                    }
                )
            # Names only: arguments and results carry customer data.
            current.set_attributes({"tool.calls": ",".join(toolbox.calls) or "none"})

        if toolbox.escalated() is not None:
            return Answer(text=HANDOVER, citations=[], grounded=False, responder=self.name)
        if not text or _is_refusal(text):
            return Answer(text=HANDOVER, citations=[], grounded=False, responder=self.name)

        citations = self._citations(text, passages) if passages else []
        if max_words is not None:
            from collection.llm.faithfulness import without_citations

            text = without_citations(text)
            if spoken_words(text) > max_words:
                text = _trim_to(text, max_words) or text
        else:
            text = _strip_unused_source(text, passages)
        return Answer(text=text, citations=citations, grounded=True, responder=self.name)


def _strip_unused_source(text: str, passages: list[Retrieved]) -> str:
    # A `Fonte:` line naming nothing that was retrieved would mislead the customer.
    if passages:
        return text
    return "\n".join(
        line for line in text.splitlines() if not line.strip().lower().startswith("fonte:")
    ).strip()
