"""A receivable from the demo contact queue, taken on as a persona in the chat or the call.

The demo book is generated from a fixed seed for each day, so the API and the call server,
two processes, find the same customer for the same invoice id without sharing state.

What the persona carries into a conversation is the proactive agent's own contact: the
policy gate, the composer and the compliance check run on its receivable, as they would on
a real overdue invoice. A customer who opted out gets no contact, and the page says so.
"""

import html
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

import pandas as pd
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from collection.agents.events import Event, EventType
from collection.api import pages
from collection.api.queue import TASK, demo_tables
from collection.api.ranking import InvalidBatch
from collection.channels import outbound
from collection.channels.session import issue_token
from collection.outreach.brief import Brief, brl
from collection.outreach.compliance import check
from collection.outreach.compose import TemplateComposer

if TYPE_CHECKING:
    from collection.api.app import ModelRegistry
    from collection.api.chat import ChatService

CATEGORY = {
    "retail": "varejo",
    "wholesale": "atacado",
    "services": "serviços",
    "small": "pequeno",
    "medium": "médio",
    "large": "grande",
    "whatsapp": "WhatsApp",
    "phone": "telefone",
    "email": "e-mail",
    "sms": "SMS",
    "boleto": "boleto",
    "pix": "Pix",
    "card": "cartão",
    "transfer": "transferência",
}


@dataclass(frozen=True)
class Persona:
    invoice_id: str
    customer_id: str
    amount: float
    days_late: int
    issue_date: date
    due_date: date
    payment_method: str
    customer: dict

    @property
    def opted_out(self) -> bool:
        return bool(self.customer.get("opt_out"))

    def brief(self, channel: str) -> Brief:
        return Brief(
            customer_id=self.customer_id,
            invoice_id=self.invoice_id,
            amount=self.amount,
            days_late=self.days_late,
            due_date=self.due_date,
            channel=channel,
        )

    def overdue_event(self) -> Event:
        return Event(
            type=EventType.OVERDUE_DETECTED,
            customer_id=self.customer_id,
            invoice_id=self.invoice_id,
            payload={"days_late": self.days_late, "amount": self.amount},
        )


def _date(value) -> date:
    return pd.Timestamp(value).date()


def find(invoice_id: str, as_of: date | None = None) -> Persona | None:
    """The open receivable `invoice_id` of today's demo book, or None if it is not there."""
    tables = demo_tables(as_of or date.today())
    invoices = tables["invoices"]
    match = invoices[(invoices["invoice_id"] == invoice_id) & (invoices["status"] == "open")]
    if match.empty:
        return None
    row = match.iloc[0]
    customers = tables["customers"]
    customer = customers[customers["customer_id"] == row["customer_id"]].iloc[0].to_dict()
    return Persona(
        invoice_id=str(row["invoice_id"]),
        customer_id=str(row["customer_id"]),
        amount=round(float(row["amount"]), 2),
        days_late=int(row["days_late"]),
        issue_date=_date(row["issue_date"]),
        due_date=_date(row["due_date"]),
        payment_method=str(row["payment_method"]),
        customer={k: (bool(v) if k == "opt_out" else v) for k, v in customer.items()},
    )


@dataclass(frozen=True)
class Opening:
    text: str | None
    sendable: bool
    reason: str | None


def opening(persona: Persona, channel: str) -> Opening:
    """The proactive agent's contact for this receivable on `channel`, checked for compliance."""
    if persona.opted_out:
        return Opening(None, False, "opt_out")
    brief = persona.brief(channel)
    message = TemplateComposer().compose(brief)
    compliance = check(message, brief)
    if not compliance.sendable:
        return Opening(message.text, False, "; ".join(compliance.violations))
    return Opening(message.text, True, None)


def notice_html(persona: Persona, channel_word: str) -> str:
    """The banner the chat and call pages show while a persona is on. Values are escaped."""
    c = persona.customer
    facts = (
        f"Fatura {persona.invoice_id[:12]}…, {brl(persona.amount)}, "
        f"{persona.days_late} dia{'s' if persona.days_late != 1 else ''} em atraso · "
        f"{CATEGORY.get(c.get('segment'), c.get('segment'))}, "
        f"porte {CATEGORY.get(c.get('size_tier'), c.get('size_tier'))}, {c.get('state')}"
    )
    if persona.opted_out:
        extra = (
            " Este cliente pediu para não ser contatado: o agente proativo não envia "
            "mensagem, e a conversa começa só com a saudação."
        )
    else:
        extra = (
            f" O agente proativo já escreveu o contato desta fatura; ele aparece na {channel_word}"
            " logo depois da saudação."
        )
    return (
        '<div class="notice persona" role="note">'
        f"<p><strong>Você está no lugar do cliente {html.escape(persona.customer_id)}.</strong> "
        f"{html.escape(facts)}.{html.escape(extra)}</p>"
        '<p><a href="/app/fila">← Voltar à fila</a></p>'
        "</div>"
    )


def details(bundle: dict, persona: Persona, assistants: bool = True) -> dict:
    """The queue item as the details panel shows it: facts, score, explanation, contact."""
    from collection.api.preview import book_ranking, explain_row
    from collection.api.queue import demo_book

    _, book = demo_book(date.today())
    result = explain_row(bundle, book[book["invoice_id"] == persona.invoice_id])
    ranking = book_ranking(bundle)
    priority = next(r.priority for r in ranking if r.invoice_id == persona.invoice_id)
    contact = opening(persona, "chat")
    c = persona.customer
    result.update(
        {
            "invoice": {
                "invoice_id": persona.invoice_id,
                "amount": persona.amount,
                "days_late": persona.days_late,
                "issue_date": persona.issue_date.isoformat(),
                "due_date": persona.due_date.isoformat(),
                "payment_method": persona.payment_method,
            },
            "customer": {
                "customer_id": persona.customer_id,
                "segment": c.get("segment"),
                "size_tier": c.get("size_tier"),
                "state": c.get("state"),
                "preferred_channel": c.get("preferred_channel"),
                "credit_limit": float(c.get("credit_limit") or 0),
                "customer_since": str(c.get("signup_date")),
                "opt_out": persona.opted_out,
            },
            "priority": priority,
            "total": len(ranking),
            "contact": {
                "text": contact.text,
                "sendable": contact.sendable,
                "reason": contact.reason,
            },
            # Empty when the chat and the call are not deployed.
            "links": (
                {
                    "chat": f"/app/chat/cliente/{persona.invoice_id}",
                    "call": f"/app/call?cliente={persona.invoice_id}",
                }
                if assistants
                else {}
            ),
        }
    )
    return result


def create_persona_router(registry: "ModelRegistry", chat: "ChatService | None") -> APIRouter:
    router = APIRouter()

    @router.get("/queue/{invoice_id}")
    def queue_item(invoice_id: str) -> dict:
        """One receivable of the demo queue, with its explanation and the agent's contact."""
        bundle = registry.get(TASK)
        persona = find(invoice_id)
        if persona is None:
            raise HTTPException(status_code=404, detail="No such open receivable in today's queue.")
        try:
            return details(bundle, persona, assistants=chat is not None)
        except InvalidBatch as error:
            raise HTTPException(status_code=500, detail=str(error)) from error

    if chat is None:
        return router

    @router.get(
        "/app/chat/cliente/{invoice_id}", response_class=HTMLResponse, include_in_schema=False
    )
    def chat_as(request: Request, invoice_id: str) -> Response:
        if redirect := pages.gate(request):
            return redirect
        persona = find(invoice_id)
        if persona is None:
            return RedirectResponse("/app/fila", status_code=303)
        channel = chat.channel_for(None)
        if persona.opted_out:
            channel.opted_out.add(persona.customer_id)
        else:
            # The proactive path itself: policy gate, composer, compliance, then the mailbox
            # the widget drains when it opens with this customer's token.
            outbound.run(channel, events=[persona.overdue_event()])
        html_page = pages.render("demo.html", persona=notice_html(persona, "conversa"))
        html_page = html_page.replace(
            'data-api=""', f'data-api="" data-token="{issue_token(persona.customer_id)}"', 1
        )
        return HTMLResponse(html_page, headers={"Cache-Control": "no-store"})

    return router
