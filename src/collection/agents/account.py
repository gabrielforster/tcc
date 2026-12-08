"""A customer's open receivables and the figures the agent may quote about them.

Every number the agent says about a debt comes from here: the updated value (multa and
juros per knowledge/faq.md), the cash discount and the instalment plans of
knowledge/tabela-de-parcelamento.csv, capped by knowledge/limites-de-alcada.md.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date

from collection.data.sources.synthetic import delinquency_stage
from collection.outreach.brief import MIN_INSTALMENT_BRL, Terms, load_terms

# knowledge/faq.md: multa de 2% e juros de 1% ao mês, pro rata die.
LATE_FEE_PERCENT = 2.0
LATE_INTEREST_PERCENT_PER_MONTH = 1.0
# knowledge/limites-de-alcada.md: what the automatic service may grant without a person.
MAX_AUTOMATIC_DISCOUNT_PERCENT = 20.0
MAX_AUTOMATIC_INSTALMENTS = 12


def cents(value: float) -> float:
    return round(value + 1e-9, 2)


@dataclass(frozen=True)
class Debt:
    invoice_id: str
    amount: float
    due_date: date
    days_late: int
    payment_method: str = "boleto"

    @property
    def overdue(self) -> bool:
        return self.days_late > 0

    @property
    def late_fee(self) -> float:
        return cents(self.amount * LATE_FEE_PERCENT / 100) if self.overdue else 0.0

    @property
    def interest(self) -> float:
        if not self.overdue:
            return 0.0
        return cents(self.amount * LATE_INTEREST_PERCENT_PER_MONTH / 100 * self.days_late / 30)

    @property
    def updated(self) -> float:
        return cents(self.amount + self.late_fee + self.interest)

    @property
    def terms(self) -> Terms | None:
        return load_terms().get(delinquency_stage(self.days_late))

    @property
    def discount_percent(self) -> float:
        terms = self.terms
        return min(terms.discount_percent, MAX_AUTOMATIC_DISCOUNT_PERCENT) if terms else 0.0

    @property
    def cash_price(self) -> float:
        return cents(self.updated * (1 - self.discount_percent / 100))

    @property
    def max_instalments(self) -> int:
        terms = self.terms
        return min(terms.max_instalments, MAX_AUTOMATIC_INSTALMENTS) if terms else 1

    @property
    def min_down_payment(self) -> float:
        terms = self.terms
        return cents(self.updated * terms.entrada_percent / 100) if terms else 0.0


@dataclass(frozen=True)
class Plan:
    invoice_id: str
    instalments: int
    down_payment: float
    instalment: float
    monthly_interest_percent: float
    total: float


class PlanError(ValueError):
    """A plan the automatic service cannot offer; the message says why, for the customer."""


def instalment_plan(debt: Debt, instalments: int, down_payment: float | None = None) -> Plan:
    terms = debt.terms
    if terms is None:
        raise PlanError("Esta fatura ainda não venceu; não há parcelamento de atraso para ela.")
    if instalments < 1:
        raise PlanError("O número de parcelas precisa ser pelo menos 1.")
    if instalments > debt.max_instalments:
        raise PlanError(
            f"Esta fatura pode ser parcelada em até {debt.max_instalments} vezes "
            "pelo atendimento automático."
        )
    down = debt.min_down_payment if down_payment is None else cents(down_payment)
    if down < debt.min_down_payment:
        raise PlanError(
            f"A entrada mínima desta fatura é de {terms.entrada_percent:g}% do valor atualizado."
        )
    if down >= debt.updated:
        raise PlanError("A entrada cobre o valor todo; nesse caso o pagamento à vista sai melhor.")
    financed = debt.updated - down
    rate = terms.interest_percent / 100
    # Price table: fixed instalments over the financed balance.
    each = financed * rate / (1 - (1 + rate) ** -instalments) if rate else financed / instalments
    each = cents(each)
    if each < MIN_INSTALMENT_BRL:
        raise PlanError(f"Cada parcela precisa ser de pelo menos R$ {MIN_INSTALMENT_BRL:.2f}.")
    return Plan(
        invoice_id=debt.invoice_id,
        instalments=instalments,
        down_payment=down,
        instalment=each,
        monthly_interest_percent=terms.interest_percent,
        total=cents(down + each * instalments),
    )


@dataclass
class Account:
    customer_id: str
    debts: list[Debt] = field(default_factory=list)

    def debt(self, invoice_id: str | None, contact: str | None = None) -> Debt:
        """The named invoice; with none named, the one the conversation's contact was about,
        else the only overdue one or the most overdue."""
        if invoice_id:
            for debt in self.debts:
                if debt.invoice_id == invoice_id or debt.invoice_id.startswith(invoice_id):
                    return debt
            raise PlanError("Não encontrei essa fatura entre as suas pendências.")
        # "Tem desconto?" after a contact about one invoice means that invoice, not another.
        for debt in self.debts:
            if debt.invoice_id == contact:
                return debt
        overdue = [debt for debt in self.debts if debt.overdue]
        if not overdue:
            raise PlanError("Não há fatura vencida em aberto no seu nome.")
        return max(overdue, key=lambda debt: debt.days_late)


class AccountBook(ABC):
    @abstractmethod
    def lookup(self, customer_id: str) -> Account | None: ...


class InMemoryAccountBook(AccountBook):
    def __init__(self, accounts: dict[str, list[Debt]] | None = None) -> None:
        self.accounts = accounts or {}

    def lookup(self, customer_id: str) -> Account | None:
        debts = self.accounts.get(customer_id)
        return Account(customer_id, list(debts)) if debts is not None else None


class DemoAccountBook(AccountBook):
    """Today's demo book, the same one the contact queue and the personas come from."""

    def __init__(self, as_of: date | None = None) -> None:
        self.as_of = as_of

    def lookup(self, customer_id: str) -> Account | None:
        import pandas as pd

        from collection.api.queue import demo_tables

        invoices = demo_tables(self.as_of or date.today())["invoices"]
        rows = invoices[(invoices["customer_id"] == customer_id) & (invoices["status"] == "open")]
        if rows.empty:
            return None
        return Account(
            customer_id,
            [
                Debt(
                    invoice_id=str(row.invoice_id),
                    amount=round(float(row.amount), 2),
                    due_date=pd.Timestamp(row.due_date).date(),
                    days_late=max(0, int(row.days_late)),
                    payment_method=str(row.payment_method),
                )
                for row in rows.itertuples()
            ],
        )
