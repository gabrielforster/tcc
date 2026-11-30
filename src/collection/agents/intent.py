"""Lexical intent classifier, the baseline for the LLM one.

`confidence` is the best-vs-runner-up margin, not a calibrated probability.
"""

from dataclasses import dataclass

import numpy as np

from collection.domain.intent import Intent
from collection.rag.embeddings import TfidfEmbedder

MIN_CONFIDENCE = 0.04


CUES: dict[Intent, list[str]] = {
    Intent.DEBT_INQUIRY: [
        "quanto eu devo",
        "qual o valor da minha divida",
        "tenho alguma pendencia em aberto",
        "qual o vencimento da fatura",
        "quero saber sobre o meu debito",
    ],
    Intent.SECOND_COPY: [
        "quero a segunda via do boleto",
        "pode reenviar o boleto",
        "me manda o codigo de barras",
        "preciso do link de pagamento",
        "manda o pix para eu pagar",
    ],
    Intent.NEGOTIATION: [
        "posso parcelar a divida",
        "consigo dividir em quantas vezes",
        "tem desconto para pagar a vista",
        "nao tenho como pagar tudo agora",
        "quero fazer um acordo",
        "da para diminuir o valor",
    ],
    Intent.DISPUTE: [
        "nao reconheco essa divida",
        "esse valor esta errado",
        "eu nunca comprei isso",
        "ja cancelei esse contrato",
        "vou procurar o procon",
    ],
    Intent.PAYMENT_CLAIM: [
        "ja paguei esse boleto",
        "fiz o pagamento ontem",
        "segue o comprovante do pagamento",
        "paguei mas continua aparecendo em aberto",
        "o pix ja foi feito",
    ],
    Intent.OPT_OUT: [
        "nao quero mais receber mensagens",
        "parem de me ligar",
        "me tirem da lista de cobranca",
        "nao me mandem mais nada",
    ],
    Intent.SMALL_TALK: [
        "bom dia tudo bem",
        "boa tarde",
        "boa noite",
        "obrigado pela ajuda",
        "ok entendi obrigado",
        "oi",
    ],
}


@dataclass(frozen=True)
class Classification:
    intent: Intent
    confidence: float
    scores: dict[str, float]
    inherited: bool = False

    @property
    def is_confident(self) -> bool:
        if self.inherited:
            return True
        return self.intent is not Intent.UNKNOWN and self.confidence >= MIN_CONFIDENCE


class IntentClassifier:
    name = "lexical"

    def __init__(self, cues: dict[Intent, list[str]] | None = None) -> None:
        self.cues = cues or CUES
        self._intents: list[Intent] = []
        self._corpus: list[str] = []
        for intent, phrases in self.cues.items():
            for phrase in phrases:
                self._intents.append(intent)
                self._corpus.append(phrase)
        self.embedder = TfidfEmbedder().fit(self._corpus)
        self._vectors = self.embedder.encode(self._corpus)

    def classify(self, message: str) -> Classification:
        if not message.strip():
            return Classification(Intent.UNKNOWN, 0.0, {})

        similarity = self._vectors @ self.embedder.encode([message])[0]

        per_intent: dict[Intent, float] = {}
        for intent, score in zip(self._intents, similarity, strict=True):
            per_intent[intent] = max(per_intent.get(intent, 0.0), float(score))

        ranked = sorted(per_intent.items(), key=lambda item: item[1], reverse=True)
        best, best_score = ranked[0]
        runner_up = ranked[1][1] if len(ranked) > 1 else 0.0
        margin = best_score - runner_up

        scores = {intent.value: round(score, 4) for intent, score in ranked}
        if best_score <= 0 or margin < MIN_CONFIDENCE:
            return Classification(Intent.UNKNOWN, round(margin, 4), scores)
        return Classification(best, round(margin, 4), scores)


def evaluate(classifier: IntentClassifier, labelled: list[tuple[str, Intent]]) -> dict:
    correct = 0
    per_intent: dict[str, list[int]] = {}
    for message, expected in labelled:
        predicted = classifier.classify(message).intent
        hit = int(predicted is expected)
        correct += hit
        per_intent.setdefault(expected.value, []).append(hit)

    return {
        "accuracy": correct / max(len(labelled), 1),
        "n": len(labelled),
        "recall_by_intent": {
            intent: round(float(np.mean(hits)), 3) for intent, hits in sorted(per_intent.items())
        },
    }
