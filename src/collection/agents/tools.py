"""The tools the LLM may call while answering one message.

Read tools compute from the customer's account; action tools record what the customer
asked for and leave an `Action` the agent turns into an event. Every limit of the approval
policy is enforced here, so a model that asks for 18 instalments gets an error back, not a
promise it cannot keep.
"""

import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from collection.agents.account import (
    LATE_FEE_PERCENT,
    LATE_INTEREST_PERCENT_PER_MONTH,
    Account,
    Debt,
    Plan,
    PlanError,
    instalment_plan,
)
from collection.agents.events import EventType
from collection.outreach.brief import brl

# A promised or agreed payment date further out than this is a renegotiation for a person.
MAX_PAYMENT_DAYS_AHEAD = 30

ESCALATION_REASONS = (
    "contestacao",
    "desconto_acima_da_alcada",
    "prazo_acima_da_alcada",
    "vulnerabilidade",
    "falecimento",
    "processo_judicial",
    "pedido_do_cliente",
)

_INVOICE = {
    "fatura": {
        "type": "string",
        "description": (
            "Número da fatura (pode ser o início dele). Omita quando o cliente falar da fatura "
            "do contato desta conversa (`fatura_do_contato` em consultar_pendencias); sem "
            "contato, omitido vale a fatura mais atrasada."
        ),
    }
}
_DATE = {"type": "string", "description": "Data no formato AAAA-MM-DD."}


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    required: tuple[str, ...] = ()

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": self.parameters,
            "required": list(self.required),
            "additionalProperties": False,
        }


TOOLS = (
    Tool(
        "consultar_pendencias",
        "Lista as faturas em aberto do cliente com valor original, vencimento, dias de atraso, "
        "multa, juros e valor atualizado. Use para qualquer pergunta sobre quanto o cliente deve.",
        {},
    ),
    Tool(
        "simular_pagamento_a_vista",
        "Valor para quitar a fatura à vista hoje, com o desconto que o atendimento pode dar.",
        _INVOICE,
    ),
    Tool(
        "simular_parcelamento",
        "Simula o parcelamento de uma fatura vencida. Sem `parcelas`, devolve todas as opções "
        "possíveis; com `parcelas`, devolve aquele plano ou o motivo de ele não ser possível.",
        {
            **_INVOICE,
            "parcelas": {"type": "integer", "description": "Número de parcelas após a entrada."},
            "entrada": {"type": "number", "description": "Entrada em reais, se o cliente propôs."},
        },
    ),
    Tool(
        "registrar_acordo",
        "Registra o acordo que o cliente ACEITOU explicitamente nesta conversa, depois de ver os "
        "valores. Nunca registre sem a confirmação do cliente.",
        {
            **_INVOICE,
            "forma": {"type": "string", "enum": ["a_vista", "parcelado"]},
            "parcelas": {"type": "integer", "description": "Obrigatório se parcelado."},
            "entrada": {"type": "number"},
            "data_pagamento": {**_DATE, "description": "Data do pagamento ou da entrada."},
        },
        ("forma", "data_pagamento"),
    ),
    Tool(
        "registrar_promessa_de_pagamento",
        "Registra que o cliente prometeu pagar o valor atualizado numa data, sem acordo.",
        {**_INVOICE, "data_pagamento": _DATE},
        ("data_pagamento",),
    ),
    Tool(
        "informar_pagamento_realizado",
        "O cliente diz que já pagou: suspende a cobrança enquanto a baixa é conferida.",
        {**_INVOICE, "data_pagamento": _DATE},
    ),
    Tool(
        "enviar_segunda_via",
        "Emite a segunda via da fatura com o valor atualizado e vencimento no próximo dia útil.",
        _INVOICE,
    ),
    Tool(
        "registrar_opt_out",
        "O cliente pediu para não receber mais mensagens de cobrança.",
        {},
    ),
    Tool(
        "encaminhar_para_humano",
        "Transfere a conversa para uma pessoa da equipe. Use só nos casos do motivo: o cliente "
        "contesta a dívida ou o valor; pede desconto ou prazo acima do que as simulações "
        "permitem; relata vulnerabilidade, falecimento do titular ou processo judicial; ou pede "
        "expressamente para falar com uma pessoa.",
        {
            "motivo": {"type": "string", "enum": list(ESCALATION_REASONS)},
            "detalhe": {"type": "string", "description": "Uma frase sobre o caso, para a equipe."},
        },
        ("motivo",),
    ),
)


@dataclass(frozen=True)
class Action:
    """Something the customer asked for that outlives the reply; the agent emits it as an event."""

    type: EventType
    payload: dict[str, Any]


def _day(value: date) -> str:
    return value.strftime("%d/%m/%Y")


def next_business_day(today: date) -> date:
    day = today + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def _debt_facts(debt: Debt) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "fatura": debt.invoice_id,
        "valor_original": brl(debt.amount),
        "vencimento": _day(debt.due_date),
        "dias_de_atraso": debt.days_late,
    }
    if debt.overdue:
        facts |= {
            "multa": f"{brl(debt.late_fee)} ({LATE_FEE_PERCENT:g}%)",
            "juros": (
                f"{brl(debt.interest)} ({LATE_INTEREST_PERCENT_PER_MONTH:g}% ao mês, "
                f"{debt.days_late} dias)"
            ),
            "valor_atualizado": brl(debt.updated),
        }
    else:
        facts["situacao"] = "a vencer, sem encargos"
    return facts


def _plan_facts(plan: Plan) -> dict[str, Any]:
    return {
        "fatura": plan.invoice_id,
        "entrada": brl(plan.down_payment),
        "parcelas": plan.instalments,
        "valor_da_parcela": brl(plan.instalment),
        "juros_do_parcelamento": f"{plan.monthly_interest_percent:g}% ao mês",
        "total": brl(plan.total),
    }


@dataclass
class Toolbox:
    account: Account | None
    # The invoice the proactive contact that opened this conversation was about.
    contact_invoice: str | None = None
    today: date = field(default_factory=date.today)
    # Agreements recorded earlier in the conversation, by invoice.
    agreements: dict[str, dict[str, Any]] = field(default_factory=dict)
    actions: list[Action] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)

    @property
    def tools(self) -> tuple[Tool, ...]:
        return TOOLS

    def call(self, name: str, arguments: dict[str, Any] | None) -> str:
        """Run one tool; the result is JSON text for the model, errors included."""
        self.calls.append(name)
        handler = getattr(self, f"_{name}", None)
        if handler is None or name not in {tool.name for tool in TOOLS}:
            return json.dumps({"erro": f"Ferramenta desconhecida: {name}"}, ensure_ascii=False)
        try:
            result = handler(**(arguments or {}))
        except PlanError as error:
            result = {"erro": str(error)}
        except (TypeError, ValueError) as error:
            result = {"erro": f"Argumentos inválidos: {error}"}
        return json.dumps(result, ensure_ascii=False)

    def escalated(self) -> Action | None:
        return next((a for a in self.actions if a.type is EventType.ESCALATED_TO_HUMAN), None)

    def _account(self) -> Account:
        if self.account is None:
            raise PlanError(
                "Cliente não identificado nesta conversa: não há como consultar a conta. "
                "Peça que ele use o link enviado na mensagem de cobrança."
            )
        return self.account

    def _debt(self, fatura: str | None) -> Debt:
        return self._account().debt(fatura, contact=self.contact_invoice)

    def _payment_date(self, value: str) -> date:
        day = date.fromisoformat(value)
        if day < self.today:
            raise PlanError("A data de pagamento não pode estar no passado.")
        if day > self.today + timedelta(days=MAX_PAYMENT_DAYS_AHEAD):
            raise PlanError(
                f"O atendimento automático aceita datas em até {MAX_PAYMENT_DAYS_AHEAD} dias. "
                "Para um prazo maior, encaminhe para uma pessoa (prazo_acima_da_alcada)."
            )
        return day

    def _consultar_pendencias(self) -> dict[str, Any]:
        account = self._account()
        overdue = [debt for debt in account.debts if debt.overdue]
        facts: dict[str, Any] = {
            "data_de_referencia": _day(self.today),
            "faturas": [_debt_facts(debt) for debt in account.debts],
            "total_vencido_atualizado": brl(sum(debt.updated for debt in overdue)),
        }
        if any(debt.invoice_id == self.contact_invoice for debt in account.debts):
            facts["fatura_do_contato"] = self.contact_invoice
        if self.agreements:
            facts["acordos_registrados"] = list(self.agreements.values())
        return facts

    def _simular_pagamento_a_vista(self, fatura: str | None = None) -> dict[str, Any]:
        debt = self._debt(fatura)
        return {
            "fatura": debt.invoice_id,
            "valor_atualizado": brl(debt.updated),
            "desconto": f"{debt.discount_percent:g}%",
            "valor_a_vista": brl(debt.cash_price),
            "valido_para_pagamento_ate": _day(next_business_day(self.today)),
        }

    def _simular_parcelamento(
        self, fatura: str | None = None, parcelas: int | None = None, entrada: float | None = None
    ) -> dict[str, Any]:
        debt = self._debt(fatura)
        if parcelas is not None:
            return _plan_facts(instalment_plan(debt, int(parcelas), entrada))
        options = []
        for n in range(1, debt.max_instalments + 1):
            try:
                options.append(_plan_facts(instalment_plan(debt, n, entrada)))
            except PlanError:
                break
        if not options:
            raise PlanError("Não há parcelamento possível para essa fatura com essa entrada.")
        return {
            "fatura": debt.invoice_id,
            "valor_atualizado": brl(debt.updated),
            "entrada_minima": brl(debt.min_down_payment),
            "opcoes": options,
        }

    def _registrar_acordo(
        self,
        forma: str,
        data_pagamento: str,
        fatura: str | None = None,
        parcelas: int | None = None,
        entrada: float | None = None,
    ) -> dict[str, Any]:
        debt = self._debt(fatura)
        day = self._payment_date(data_pagamento)
        if forma == "a_vista":
            terms: dict[str, Any] = {"forma": "à vista", "valor": brl(debt.cash_price)}
        elif forma == "parcelado":
            if not parcelas:
                raise PlanError("Informe o número de parcelas do acordo.")
            plan = instalment_plan(debt, int(parcelas), entrada)
            terms = {"forma": "parcelado", **_plan_facts(plan)}
        else:
            raise PlanError("A forma do acordo é a_vista ou parcelado.")
        terms |= {"fatura": debt.invoice_id, "data_pagamento": _day(day)}
        self.agreements[debt.invoice_id] = dict(terms)
        self.actions.append(Action(EventType.AGREEMENT_RECORDED, dict(terms)))
        return {
            "registrado": True,
            **terms,
            "proximo_passo": "O boleto do acordo é enviado nesta conversa.",
        }

    def _registrar_promessa_de_pagamento(
        self, data_pagamento: str, fatura: str | None = None
    ) -> dict[str, Any]:
        debt = self._debt(fatura)
        day = self._payment_date(data_pagamento)
        self.actions.append(
            Action(
                EventType.PAYMENT_PROMISED,
                {"fatura": debt.invoice_id, "data_pagamento": day.isoformat()},
            )
        )
        return {
            "registrado": True,
            "fatura": debt.invoice_id,
            "data_pagamento": _day(day),
            "valor_atualizado_hoje": brl(debt.updated),
            "observacao": "Os juros continuam correndo até a data do pagamento.",
        }

    def _informar_pagamento_realizado(
        self, fatura: str | None = None, data_pagamento: str | None = None
    ) -> dict[str, Any]:
        debt = self._debt(fatura)
        self.actions.append(
            Action(
                EventType.PAYMENT_REPORTED,
                {"fatura": debt.invoice_id, "data_pagamento": data_pagamento},
            )
        )
        return {
            "registrado": True,
            "fatura": debt.invoice_id,
            "cobranca_suspensa": True,
            "proximo_passo": (
                "Pedir o comprovante nesta conversa. Boleto pode levar até 2 dias úteis para "
                "aparecer no sistema; Pix é confirmado na hora."
            ),
        }

    def _enviar_segunda_via(self, fatura: str | None = None) -> dict[str, Any]:
        debt = self._debt(fatura)
        agreed = self.agreements.get(debt.invoice_id)
        if agreed is not None:
            # With an agreement, the boleto is the agreement's first payment, not the full debt.
            value = agreed.get("entrada") or agreed.get("valor")
            self.actions.append(
                Action(
                    EventType.SECOND_COPY_REQUESTED,
                    {"fatura": debt.invoice_id, "acordo": True, "valor": value},
                )
            )
            return {
                "emitida": True,
                "fatura": debt.invoice_id,
                "boleto_do_acordo": True,
                "valor": value,
                "vencimento": agreed["data_pagamento"],
                "entrega": "O boleto é enviado nesta conversa.",
            }
        due = next_business_day(self.today)
        self.actions.append(
            Action(
                EventType.SECOND_COPY_REQUESTED,
                {"fatura": debt.invoice_id, "vencimento": due.isoformat(), "valor": debt.updated},
            )
        )
        return {
            "emitida": True,
            "fatura": debt.invoice_id,
            "valor": brl(debt.updated),
            "novo_vencimento": _day(due),
            "entrega": "O boleto atualizado é enviado nesta conversa.",
        }

    def _registrar_opt_out(self) -> dict[str, Any]:
        self.actions.append(Action(EventType.OPT_OUT_REQUESTED, {"source": "responsive_agent"}))
        return {"registrado": True}

    def _encaminhar_para_humano(self, motivo: str, detalhe: str = "") -> dict[str, Any]:
        if motivo not in ESCALATION_REASONS:
            raise PlanError(f"Motivo inválido: {motivo}")
        self.actions.append(
            Action(EventType.ESCALATED_TO_HUMAN, {"reason": motivo, "detail": detalhe})
        )
        return {"encaminhado": True}
