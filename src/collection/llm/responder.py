"""LLM responder: no passages, no call; refusals escalate; failures fall back to the template."""

from collection.agents.conversation import Conversation
from collection.agents.intent import Intent
from collection.agents.responsive import Answer, Responder, TemplateResponder
from collection.llm.client import LLMClient, LLMError, get_client
from collection.llm.prompt import (
    HANDOVER,
    REFUSAL,
    SPOKEN_INSTRUCTION,
    SYSTEM_PROMPT,
    build_user_prompt,
)
from collection.rag.index import Retrieved
from collection.telemetry import LLM_TOKENS, RESPONDER_FALLBACKS, describe_responder, span
from collection.voice.speak import spoken_words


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
