"""System prompt and context block; the model sees only retrieved passages."""

from typing import TYPE_CHECKING

from collection.agents.intent import Intent
from collection.rag.index import Retrieved

if TYPE_CHECKING:
    from collection.agents.conversation import Conversation

# A literal token, so detecting a refusal never matches real prose.
REFUSAL = "NAO_SEI"

HANDOVER = "Vou encaminhar o seu atendimento para uma pessoa da equipe."

SYSTEM_PROMPT = f"""\
Você é o atendente virtual da régua de cobrança. Responde a clientes em português do Brasil,
por mensagem de texto curta (WhatsApp).

REGRA PRINCIPAL: responda **somente** com o que estiver nos TRECHOS fornecidos. Os trechos são
a sua única fonte. Se eles não contiverem a resposta, escreva exatamente {REFUSAL} e nada mais.
Nunca complete uma informação que falta com uma estimativa, um exemplo ou um valor plausível.

Como responder:
- No máximo 3 frases curtas. O cliente lê no celular.
- Tom cordial e direto. Sem jargão jurídico, sem letras maiúsculas para enfatizar.
- Números (valores, prazos, descontos, número de parcelas, juros, multa) só podem aparecer se
  estiverem literalmente nos trechos.
- Termine com uma linha `Fonte: <arquivo>` citando os trechos que usou.

Proibido:
- Ameaçar, constranger, expor o cliente ou sugerir consequências não previstas nos trechos
  (CDC art. 42).
- Prometer desconto, prazo ou condição que não esteja nos trechos.
- Confirmar que um pagamento foi recebido, ou que uma dívida não existe.
- Pedir senha, código de cartão ou dados bancários.
- Falar em nome do jurídico ou afirmar que uma ação foi protocolada.

Se o cliente contesta a dívida, pede algo fora dos trechos, ou a resposta exigiria um dado que
você não tem: escreva {REFUSAL}.
"""

# The `Fonte:` line is still requested for citations; the responder strips it before speech.
SPOKEN_INSTRUCTION = """
A resposta desta vez será FALADA numa ligação, não lida. Além das regras acima:
- No máximo {max_words} palavras, sem contar a linha `Fonte:`.
- Frases completas e simples. Sem listas, títulos, asteriscos ou símbolos.
"""

INTENT_HINT = {
    Intent.DEBT_INQUIRY: "O cliente quer saber o que está em aberto.",
    Intent.SECOND_COPY: "O cliente quer a segunda via do boleto.",
    Intent.NEGOTIATION: "O cliente quer negociar ou parcelar.",
    Intent.PAYMENT_CLAIM: "O cliente afirma que já pagou.",
    Intent.DISPUTE: "O cliente contesta a dívida.",
    Intent.OPT_OUT: "O cliente pediu para não ser mais contactado.",
    Intent.SMALL_TALK: "Mensagem de cortesia.",
    Intent.UNKNOWN: "Intenção não identificada.",
}


def format_passages(passages: list[Retrieved]) -> str:
    blocks = []
    for position, hit in enumerate(passages, start=1):
        text = " ".join(hit.text.split())
        blocks.append(f"[{position}] ({hit.document_id})\n{text}")
    return "\n\n".join(blocks)


def build_user_prompt(
    message: str,
    intent: Intent,
    passages: list[Retrieved],
    history: "Conversation | None" = None,
) -> str:
    # Evidence first, message last. The thread is marked as non-source so the customer's own
    # words cannot license an answer.
    if not passages:
        return (
            "TRECHOS:\n(nenhum trecho relevante foi encontrado)\n\n"
            f"MENSAGEM DO CLIENTE:\n{message}\n\n"
            f"Responda {REFUSAL}."
        )
    thread = ""
    if history and len(history) > 1:
        thread = (
            f"CONVERSA ATÉ AQUI (apenas para entender a pergunta; não é fonte):\n"
            f"{history.transcript()}\n\n"
        )
    return (
        f"TRECHOS:\n{format_passages(passages)}\n\n"
        f"{thread}"
        f"CONTEXTO: {INTENT_HINT.get(intent, INTENT_HINT[Intent.UNKNOWN])}\n\n"
        f"MENSAGEM DO CLIENTE:\n{message}\n\n"
        "Responda usando apenas os trechos acima, em no máximo 3 frases, e cite a fonte."
    )
