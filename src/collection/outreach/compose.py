"""Outbound message composers: template (control) and LLM (treatment)."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from collection.llm.client import LLMClient, LLMError, get_client
from collection.outreach.brief import Brief, brl

# Required in every message; see compliance.py.
OPT_OUT_TOKEN = "SAIR"  # noqa: S105  the opt-out keyword a customer types
AUTOMATED_MARKER = "mensagem automática"

SHORT_CHANNEL_CAP = 160


@dataclass
class OutboundMessage:
    text: str
    composer: str
    stage: str
    channel: str
    latency_ms: float = 0.0
    facts: dict[str, object] = field(default_factory=dict)


class Composer(ABC):
    name: str

    @abstractmethod
    def compose(self, brief: Brief) -> OutboundMessage: ...


# Stages escalate what is offered, never tone (CDC art. 42).
TEMPLATES = {
    "pre_due": (
        "Olá{saudacao}, aqui é a {credor} ({automatica}). "
        "Sua fatura de {valor} vence em {vencimento}. "
        "Se precisar da segunda via, é só responder. "
        "Para não receber mais avisos, responda {sair}."
    ),
    "1-7": (
        "Olá{saudacao}, aqui é a {credor} ({automatica}). "
        "Consta em aberto o valor de {valor}, com {dias} dias de atraso. "
        "Podemos dividir em até {parcelas}x ou aplicar {desconto}% de desconto à vista. "
        "Responda esta mensagem para combinar, ou {sair} para não receber mais."
    ),
    "8-30": (
        "Olá{saudacao}, aqui é a {credor} ({automatica}). "
        "Seu débito de {valor} está com {dias} dias de atraso. "
        "Dá para parcelar em até {parcelas}x com entrada de {entrada}%, "
        "ou pagar à vista com {desconto}% de desconto. "
        "Responda para combinar, ou {sair} para não receber mais."
    ),
    "31-60": (
        "Olá{saudacao}, aqui é a {credor} ({automatica}). "
        "Seu débito de {valor} está com {dias} dias de atraso. "
        "Temos condição de parcelar em até {parcelas}x com entrada de {entrada}%, "
        "ou {desconto}% de desconto à vista. "
        "Responda para combinar, ou {sair} para não receber mais."
    ),
    "60+": (
        "Olá{saudacao}, aqui é a {credor} ({automatica}). "
        "Seu débito de {valor} está com {dias} dias de atraso e segue em aberto. "
        "Ainda dá para negociar: até {parcelas}x com entrada de {entrada}%, "
        "ou {desconto}% de desconto à vista. "
        "Responda para combinar, ou {sair} para não receber mais."
    ),
}


# Full templates run ~250 chars; an SMS segment is 160.
SHORT_TEMPLATES = {
    "pre_due": (
        "{credor} ({automatica}): sua fatura de {valor} vence em {vencimento}. "
        "Responda para a segunda via, ou {sair} para não receber mais."
    ),
    "1-7": (
        "{credor} ({automatica}): {valor} em aberto há {dias} dias. "
        "Parcelamos em até {parcelas}x ou {desconto}% à vista. "
        "Responda para combinar, ou {sair} para sair."
    ),
    "8-30": (
        "{credor} ({automatica}): {valor} em aberto há {dias} dias. "
        "Até {parcelas}x com entrada de {entrada}%, ou {desconto}% à vista. "
        "Responda para combinar, ou {sair} para sair."
    ),
    "31-60": (
        "{credor} ({automatica}): {valor} em aberto há {dias} dias. "
        "Até {parcelas}x com entrada de {entrada}%, ou {desconto}% à vista. "
        "Responda para combinar, ou {sair} para sair."
    ),
    "60+": (
        "{credor} ({automatica}): {valor} em aberto há {dias} dias. "
        "Dá para negociar: até {parcelas}x ou {desconto}% à vista. "
        "Responda para combinar, ou {sair} para sair."
    ),
}


class TemplateComposer(Composer):
    name = "template"

    def __init__(
        self,
        templates: dict[str, str] | None = None,
        short_templates: dict[str, str] | None = None,
    ) -> None:
        self.templates = templates or TEMPLATES
        self.short_templates = short_templates or SHORT_TEMPLATES

    def compose(self, brief: Brief) -> OutboundMessage:
        from collection.outreach.compliance import LENGTH_CAP

        terms = brief.terms
        narrow = LENGTH_CAP.get(brief.channel, LENGTH_CAP["chat"]) <= SHORT_CHANNEL_CAP
        library = self.short_templates if narrow else self.templates
        template = library.get(brief.stage, library["1-7"])
        text = template.format(
            saudacao=f" {brief.first_name}" if brief.first_name else "",
            credor=brief.creditor,
            automatica=AUTOMATED_MARKER,
            valor=brl(brief.amount),
            vencimento=brief.due_date.strftime("%d/%m/%Y") if brief.due_date else "breve",
            dias=brief.days_late,
            parcelas=brief.instalments,
            desconto=_plain(terms.discount_percent) if terms else 0,
            entrada=_plain(terms.entrada_percent) if terms else 0,
            sair=OPT_OUT_TOKEN,
        )
        return OutboundMessage(
            text=text,
            composer=self.name,
            stage=brief.stage,
            channel=brief.channel,
            facts=brief.facts(),
        )


def _plain(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}".replace(".", ",")


SYSTEM_PROMPT = f"""\
Você escreve mensagens de cobrança para uma empresa brasileira, enviadas por WhatsApp ou SMS.

REGRA PRINCIPAL: use **somente** os dados do bloco FATOS. Qualquer número que apareça na sua
mensagem (valor, dias, parcelas, desconto, entrada, juros, data) precisa estar literalmente nos
FATOS. Nunca estime, arredonde nem invente um valor, um prazo ou uma condição.

A mensagem precisa obrigatoriamente:
- identificar o credor pelo nome que está nos FATOS;
- dizer que é uma {AUTOMATED_MARKER};
- terminar oferecendo a saída: responder {OPT_OUT_TOKEN} para não receber mais mensagens;
- caber em no máximo 4 frases curtas.

Proibido (CDC art. 42 e LGPD):
- ameaçar, constranger, expor o cliente ou mencionar cobrador, advogado, processo, protesto,
  negativação, serasa ou "último aviso";
- usar urgência artificial, letras maiúsculas para pressionar, ou emojis de alerta;
- afirmar consequências que não estão nos FATOS;
- pedir senha, código de cartão ou dados bancários;
- oferecer desconto ou número de parcelas acima do que está nos FATOS.

Tom: cordial, direto, adulto. O cliente está com uma dívida, não em falta moral.
Escreva apenas a mensagem, sem comentários e sem aspas.
"""


def build_user_prompt(brief: Brief) -> str:
    facts = "\n".join(f"- {key}: {value}" for key, value in brief.facts().items())
    return (
        f"FATOS:\n{facts}\n\n"
        "Escreva a mensagem de contato para este cliente, usando apenas os FATOS acima."
    )


class LLMComposer(Composer):
    name = "llm"

    def __init__(
        self,
        client: LLMClient | None = None,
        fallback: Composer | None = None,
        system_prompt: str = SYSTEM_PROMPT,
    ) -> None:
        self.client = client or get_client()
        self.fallback = fallback if fallback is not None else TemplateComposer()
        self.system_prompt = system_prompt
        self.failures: list[str] = []

    def compose(self, brief: Brief) -> OutboundMessage:
        try:
            completion = self.client.complete(self.system_prompt, build_user_prompt(brief))
        except LLMError as error:
            self.failures.append(str(error))
            message = self.fallback.compose(brief)
            message.composer = f"{self.name}:fallback"
            return message

        text = completion.text.strip().strip('"')
        if not text:
            message = self.fallback.compose(brief)
            message.composer = f"{self.name}:fallback"
            return message

        return OutboundMessage(
            text=text,
            composer=self.name,
            stage=brief.stage,
            channel=brief.channel,
            latency_ms=completion.latency_ms,
            facts=brief.facts(),
        )


COMPOSERS: dict[str, type[Composer]] = {"template": TemplateComposer, "llm": LLMComposer}


def get_composer(name: str = "template") -> Composer:
    if name not in COMPOSERS:
        raise ValueError(f"Unknown composer: {name!r}. Available: {', '.join(COMPOSERS)}")
    return COMPOSERS[name]()
