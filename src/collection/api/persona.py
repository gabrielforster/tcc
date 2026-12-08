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

import numpy as np
import pandas as pd
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from collection.agents.events import Event, EventType
from collection.api import pages
from collection.api.queue import TASK, demo_book, demo_tables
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


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n != 1 else ''}"


def describe(persona: Persona) -> str:
    """Segment, size and state, in the words the pages use."""
    c = persona.customer
    return (
        f"{CATEGORY.get(c.get('segment'), c.get('segment'))}, "
        f"porte {CATEGORY.get(c.get('size_tier'), c.get('size_tier'))}, {c.get('state')}"
    )


def notice_html(persona: Persona, channel_word: str, priority: str = "") -> str:
    """The header the chat and call pages show while a persona is on. Values are escaped."""
    facts = [
        f"Fatura {persona.invoice_id[:12]}…",
        brl(persona.amount),
        f"{_plural(persona.days_late, 'dia')} em atraso",
        describe(persona),
    ]
    if priority:
        facts.append(priority)
    if persona.opted_out:
        extra = (
            "Este cliente pediu para não ser contatado: o agente proativo não envia "
            "mensagem, e a conversa começa só com a saudação."
        )
    else:
        extra = (
            f"O agente proativo já escreveu o contato desta fatura; ele aparece na {channel_word}"
            " logo depois da saudação."
        )
    return (
        '<div class="notice persona" role="note">'
        f"<p><strong>Você está no lugar do cliente {html.escape(persona.customer_id)}.</strong></p>"
        f'<p class="facts">{" · ".join(html.escape(f) for f in facts)}</p>'
        f'<p class="extra">{html.escape(extra)}</p>'
        "</div>"
    )


FEATURED = 6


def featured(as_of: date | None = None, count: int = FEATURED) -> list[Persona]:
    """A few customers of today's queue, spread from the newest debt to the oldest."""
    invoices, _ = demo_book(as_of or date.today())
    customers = demo_tables(as_of or date.today())["customers"].set_index("customer_id")
    rows = invoices.sort_values(["days_late", "invoice_id"]).drop_duplicates("customer_id")
    reachable = rows[[not bool(customers.at[c, "opt_out"]) for c in rows["customer_id"]]]
    if reachable.empty:
        return []
    picks = dict.fromkeys(np.linspace(0, len(reachable) - 1, count).round().astype(int))
    found = (find(str(reachable.iloc[i]["invoice_id"]), as_of) for i in picks)
    return [persona for persona in found if persona is not None]


def queue_positions(registry: "ModelRegistry") -> tuple[dict[str, int], int]:
    """Each invoice's place in today's queue; empty while no model is published."""
    from collection.api.preview import book_ranking

    try:
        ranking = book_ranking(registry.get(TASK))
    except (HTTPException, InvalidBatch):
        return {}, 0
    return {r.invoice_id: r.priority for r in ranking}, len(ranking)


def initials(customer_id: str) -> str:
    """Two characters of the pseudonym, for the avatar."""
    return customer_id.removeprefix("cus_")[:2].upper()


def _picker_item(persona: Persona, position: int | None, total: int) -> str:
    place = f'<span class="place">{position}º de {total} na fila</span>' if position else ""
    kind = describe(persona)
    return (
        f'<li><a href="/app/chat/cliente/{html.escape(persona.invoice_id)}">'
        '<span class="avatar" aria-hidden="true">'
        f"{html.escape(initials(persona.customer_id))}</span>"
        f'<span class="who"><b>{html.escape(persona.customer_id[:12])}…</b>'
        f"<small>{html.escape(kind[:1].upper() + kind[1:])}</small></span>"
        f'<span class="owed"><b class="num">{html.escape(brl(persona.amount))}</b>'
        f'<small class="late">{_plural(persona.days_late, "dia")} de atraso</small></span>'
        f"{place}</a></li>"
    )


def identity(persona: Persona | None, place: str = "") -> str:
    """The conversation's app bar: who the visitor is speaking as."""
    if persona is None:
        return (
            '<div class="id"><span class="avatar" aria-hidden="true">?</span>'
            "<span><b>Visitante</b><small>sem identificação</small></span></div>"
        )
    owed = (
        f"{html.escape(brl(persona.amount))} · "
        f'<span class="late">{_plural(persona.days_late, "dia")} de atraso</span>'
    )
    if place:
        owed += f" · {html.escape(place)}"
    return (
        f'<div class="id"><span class="avatar" aria-hidden="true">'
        f"{html.escape(initials(persona.customer_id))}</span>"
        f"<span><b>{html.escape(persona.customer_id)}</b><small>{owed}</small></span></div>"
    )


CUSTOMER_PROMPTS = (
    "Quanto eu devo hoje?",
    "Posso parcelar em 6 vezes?",
    "Tem desconto para pagar à vista?",
    "Me manda a segunda via do boleto",
    "Já paguei essa fatura",
    "Esse valor está errado",
    "Parem de me mandar mensagem",
)
VISITOR_PROMPTS = (
    "Quais são os juros e a multa por atraso?",
    "Quais formas de pagamento vocês aceitam?",
    "Posso parcelar em 6 vezes?",
    "Como emito a segunda via do boleto?",
    "Meu nome foi negativado, como resolvo?",
    "Paguei mas continuo recebendo cobrança",
)


def _prompts(prompts: tuple[str, ...]) -> str:
    return "".join(
        f'<button type="button" class="chip" data-prompt>{html.escape(p)}</button>' for p in prompts
    )


def details(bundle: dict, persona: Persona, assistants: bool = True, call: bool = True) -> dict:
    """The queue item as the details panel shows it: facts, score, explanation, contact."""
    from collection.api.preview import book_ranking, explain_row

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
                    **({"call": f"/app/call?cliente={persona.invoice_id}"} if call else {}),
                }
                if assistants
                else {}
            ),
        }
    )
    return result


def create_persona_router(
    registry: "ModelRegistry", chat: "ChatService | None", call_enabled: bool = True
) -> APIRouter:
    router = APIRouter()

    @router.get("/queue/{invoice_id}")
    def queue_item(invoice_id: str) -> dict:
        """One receivable of the demo queue, with its explanation and the agent's contact."""
        bundle = registry.get(TASK)
        persona = find(invoice_id)
        if persona is None:
            raise HTTPException(status_code=404, detail="No such open receivable in today's queue.")
        try:
            return details(bundle, persona, assistants=chat is not None, call=call_enabled)
        except InvalidBatch as error:
            raise HTTPException(status_code=500, detail=str(error)) from error

    if chat is not None:
        router.include_router(create_chat_pages(registry, chat))
    return router


def create_chat_pages(registry: "ModelRegistry", chat: "ChatService") -> APIRouter:
    """The customer picker and the conversation pages, as a queue customer or a visitor."""
    router = APIRouter(include_in_schema=False)

    @router.get("/app/chat", response_class=HTMLResponse)
    def chat_picker(request: Request) -> Response:
        if redirect := pages.gate(request):
            return redirect
        positions, total = queue_positions(registry)
        items = "".join(
            _picker_item(persona, positions.get(persona.invoice_id), total)
            for persona in featured()
        )
        return HTMLResponse(pages.render("chat.html", customers=items))

    def conversation(
        header: str, who: str, prompts: tuple[str, ...], token: str = ""
    ) -> HTMLResponse:
        page = pages.render(
            "conversa.html", persona=header, identity=who, prompts=_prompts(prompts), token=token
        )
        return HTMLResponse(page, headers={"Cache-Control": "no-store"})

    @router.get("/app/chat/visitante", response_class=HTMLResponse)
    def chat_anonymous(request: Request) -> Response:
        if redirect := pages.gate(request):
            return redirect
        header = (
            '<div class="notice persona" role="note">'
            "<p><strong>Você é um visitante sem identificação.</strong></p>"
            '<p class="extra">O agente não sabe quem você é, então responde só com a base de '
            "conhecimento: política de cobrança, perguntas frequentes e tabela de "
            "parcelamento.</p></div>"
        )
        return conversation(header, identity(None), VISITOR_PROMPTS)

    @router.get("/app/chat/cliente/{invoice_id}", response_class=HTMLResponse)
    def chat_as(request: Request, invoice_id: str) -> Response:
        if redirect := pages.gate(request):
            return redirect
        persona = find(invoice_id)
        if persona is None:
            return RedirectResponse("/app/chat", status_code=303)
        channel = chat.channel_for(None)
        if persona.opted_out:
            channel.opted_out.add(persona.customer_id)
        else:
            # The proactive path itself: policy gate, composer, compliance, then the mailbox
            # the page drains when it opens a session with this customer's token.
            outbound.run(channel, events=[persona.overdue_event()])
        positions, total = queue_positions(registry)
        position = positions.get(persona.invoice_id)
        place = f"{position}º de {total} na fila" if position else ""
        return conversation(
            notice_html(persona, "conversa", place),
            identity(persona, f"{position}º na fila" if position else ""),
            CUSTOMER_PROMPTS,
            token=issue_token(persona.customer_id),
        )

    return router
