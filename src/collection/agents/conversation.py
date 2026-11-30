"""Thread context: follow-up query rewriting and intent inheritance."""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace

from collection.agents.intent import Classification, Intent, IntentClassifier

# Turns, both roles. Swept in docs/multi-turn.md; 4 survives one courtesy turn.
CONTEXT_WINDOW = 4
FOLLOW_UP_MAX_WORDS = 6
MIN_KNOWN_RATIO = 0.5

_WORD = re.compile(r"[0-9a-zà-ÿ]+", re.IGNORECASE)

# The corpus contains no "sim"; without these, common follow-ups read as nonsense.
CONTINUATION_WORDS = frozenset(
    # fmt: off
    [
        "sim",
        "nao",
        "não",
        "ok",
        "certo",
        "claro",
        "isso",
        "esse",
        "essa",
        "aquele",
        "aquela",
        "quero",
        "queria",
        "pode",
        "podia",
        "consigo",
        "posso",
        "tambem",
        "também",
        "entao",
        "então",
        "mais",
        "menos",
        "tudo",
        "todo",
        "toda",
        "qual",
        "quais",
        "quanto",
        "quantos",
        "quantas",
        "quando",
        "onde",
        "como",
        "porque",
        "por",
        "que",
        "e",
        "ou",
        "mas",
        "so",
        "só",
        "ja",
        "já",
        "ainda",
        "talvez",
        "beleza",
        "blz",
        "obrigado",
        "obrigada",
        "valeu",
        "entendi",
        "sei",
        "nenhum",
        "nenhuma",
        "outro",
        "outra",
    ]
    # fmt: on
)


def words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


@dataclass(frozen=True)
class Turn:
    role: str
    text: str
    intent: str | None = None


@dataclass
class Conversation:
    turns: list[Turn] = field(default_factory=list)

    def add(self, role: str, text: str, intent: str | None = None) -> "Conversation":
        self.turns.append(Turn(role=role, text=text, intent=intent))
        return self

    @property
    def customer_turns(self) -> list[Turn]:
        return [turn for turn in self.turns if turn.role == "customer"]

    def window(self, size: int = CONTEXT_WINDOW) -> list[Turn]:
        return self.turns[-size:] if size > 0 else []

    def last_intent(self, size: int = CONTEXT_WINDOW) -> Intent | None:
        # Bounded so a stale intent from many turns ago is not inherited.
        for turn in reversed(self.window(size)):
            if turn.role == "customer" and turn.intent:
                try:
                    intent = Intent(turn.intent)
                except ValueError:
                    continue
                if intent not in (Intent.UNKNOWN, Intent.SMALL_TALK):
                    return intent
        return None

    def last_customer_message(self) -> str | None:
        customer = self.customer_turns
        return customer[-1].text if customer else None

    def transcript(self, size: int = CONTEXT_WINDOW) -> str:
        labels = {"customer": "Cliente", "agent": "Atendimento"}
        return "\n".join(
            f"{labels.get(turn.role, turn.role)}: {' '.join(turn.text.split())}"
            for turn in self.window(size)
        )

    def __len__(self) -> int:
        return len(self.turns)

    def __bool__(self) -> bool:
        return bool(self.turns)


def is_follow_up(message: str, conversation: Conversation | None) -> bool:
    if not conversation or not conversation.customer_turns:
        return False
    return len(words(message)) <= FOLLOW_UP_MAX_WORDS


class QueryRewriter(ABC):
    # Returns several queries, the bare message always among them: replacing the message
    # with message+context dropped follow-up hit rate from 0.89 to 0.78.
    name: str

    @abstractmethod
    def queries(self, message: str, conversation: Conversation | None) -> list[str]: ...

    def rewrite(self, message: str, conversation: Conversation | None) -> str:
        return self.queries(message, conversation)[-1]


class NoContextRewriter(QueryRewriter):
    name = "none"

    def queries(self, message: str, conversation: Conversation | None) -> list[str]:
        return [message]


class ConcatRewriter(QueryRewriter):
    name = "concat"

    def queries(self, message: str, conversation: Conversation | None) -> list[str]:
        if not is_follow_up(message, conversation):
            return [message]
        previous = conversation.last_customer_message() if conversation else None
        return [message, f"{previous} {message}"] if previous else [message]


class LLMRewriter(QueryRewriter):
    name = "llm"

    SYSTEM = (
        "Você reescreve a última mensagem do cliente como uma pergunta independente, "
        "usando o contexto da conversa. Responda apenas com a pergunta reescrita, sem "
        "explicação. Se a mensagem já for independente, repita-a sem alterações. "
        "Não invente informação que não esteja na conversa."
    )

    def __init__(self, client=None, fallback: QueryRewriter | None = None) -> None:
        from collection.llm.client import get_client

        self.client = client or get_client()
        self.fallback = fallback or ConcatRewriter()
        self.failures: list[str] = []

    def queries(self, message: str, conversation: Conversation | None) -> list[str]:
        from collection.llm.client import LLMError

        if not is_follow_up(message, conversation):
            return [message]
        prompt = (
            f"CONVERSA:\n{conversation.transcript() if conversation else ''}\n\n"
            f"ÚLTIMA MENSAGEM DO CLIENTE:\n{message}\n\n"
            "Pergunta independente:"
        )
        try:
            rewritten = self.client.complete(self.SYSTEM, prompt).text.strip()
        except LLMError as error:
            self.failures.append(str(error))
            return self.fallback.queries(message, conversation)
        if not rewritten or len(words(rewritten)) > 60:
            return self.fallback.queries(message, conversation)
        return [message, rewritten]


REWRITERS: dict[str, type[QueryRewriter]] = {
    "none": NoContextRewriter,
    "concat": ConcatRewriter,
    "llm": LLMRewriter,
}


def get_rewriter(name: str = "concat") -> QueryRewriter:
    if name not in REWRITERS:
        raise ValueError(f"Unknown rewriter: {name!r}. Available: {', '.join(REWRITERS)}")
    return REWRITERS[name]()


def build_vocabulary(texts: list[str], classifier: IntentClassifier | None = None) -> set[str]:
    vocabulary: set[str] = set(CONTINUATION_WORDS)
    for text in texts:
        vocabulary.update(words(text))
    if classifier is not None:
        for phrases in classifier.cues.values():
            for phrase in phrases:
                vocabulary.update(words(phrase))
    return vocabulary


def known_ratio(message: str, vocabulary: set[str]) -> float:
    tokens = words(message)
    if not tokens:
        return 0.0
    known = sum(1 for token in tokens if token.isdigit() or token in vocabulary)
    return known / len(tokens)


def resolve_intent(
    classification: Classification,
    message: str,
    conversation: Conversation | None,
    vocabulary: set[str] | None = None,
    window: int = CONTEXT_WINDOW,
) -> Classification:
    # Known-vocabulary check: char n-grams give gibberish more confidence than "sim", so
    # confidence alone would let gibberish inherit an intent and never escalate.
    if classification.is_confident or not is_follow_up(message, conversation):
        return classification
    inherited = conversation.last_intent(window) if conversation else None
    if inherited is None:
        return classification
    if vocabulary is not None and known_ratio(message, vocabulary) < MIN_KNOWN_RATIO:
        return classification
    return replace(classification, intent=inherited, inherited=True)
