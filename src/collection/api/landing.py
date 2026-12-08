"""Landing page, disclaimer acknowledgement and the gated demo pages."""

import html as markup
from datetime import date
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from collection.api import pages
from collection.api.ranking import InvalidBatch
from collection.channels.outbound import SEED_DEMO_CUSTOMER
from collection.channels.session import issue_token
from collection.config import settings
from collection.outreach.brief import brl

if TYPE_CHECKING:
    from collection.api.app import ModelRegistry

FONTS = pages.WEB_DIR / "fonts"
PREVIEW_ROWS = 3

_CURRENT = 'aria-current="page"'

# The model page serves both models from one template; only the words differ.
MODEL_PAGES: dict[str, dict[str, str]] = {
    "propensity": {
        "task": "propensity",
        "title": "Como o modelo decide",
        "lead": (
            "Descreva uma fatura e o histórico do cliente. O modelo de propensão a pagamento "
            "publicado calcula a chance de a fatura ser paga em até 30 dias depois do vencimento, "
            "e a página mostra cada etapa por dentro: as features que o treino usa, o vetor que o "
            "modelo recebe, a probabilidade contra o limiar e o que pesou para cada lado."
        ),
        "outcome": "chance de pagar em 30 dias",
        "legend_down": "← contra pagar",
        "legend_up": "a favor de pagar →",
        "book": "entre as faturas de hoje",
        "current_propensity": _CURRENT,
        "current_default": "",
    },
    "default": {
        "task": "default",
        "title": "Como o modelo de inadimplência decide",
        "lead": (
            "Descreva uma fatura que ainda vai vencer e o histórico do cliente. O modelo de "
            "inadimplência publicado calcula a chance de a fatura ficar mais de 60 dias sem "
            "pagamento depois do vencimento, olhando só o que se sabia na emissão, e a página "
            "mostra cada etapa por dentro: as features, o vetor que o modelo recebe, a "
            "probabilidade contra o limiar e o que pesou para cada lado."
        ),
        "outcome": "chance de inadimplência (mais de 60 dias)",
        "legend_down": "← reduz o risco",
        "legend_up": "aumenta o risco →",
        "book": "entre as faturas a vencer",
        "current_propensity": "",
        "current_default": _CURRENT,
    },
}


def queue_preview(registry: "ModelRegistry | None", rows: int = PREVIEW_ROWS) -> str:
    """The head of today's queue as the landing page shows it; empty without a model."""
    from collection.api.preview import book_ranking
    from collection.api.queue import TASK, demo_book

    if registry is None:
        return ""
    try:
        ranking = book_ranking(registry.get(TASK))
    except (HTTPException, InvalidBatch):
        return ""
    invoices, _ = demo_book(date.today())
    facts = invoices.set_index("invoice_id")
    items = []
    for row in sorted(ranking, key=lambda r: r.priority)[:rows]:
        amount = float(facts.at[row.invoice_id, "amount"])
        days = int(facts.at[row.invoice_id, "days_late"])
        share = round(row.probability * 100)
        items.append(
            "<li>"
            f'<span class="rank num">{row.priority}</span>'
            f'<span class="who">{markup.escape(str(row.customer_id)[:12])}…'
            f"<small>{markup.escape(brl(amount))} · "
            f'<span class="late">{days} {"dia" if days == 1 else "dias"}</span></small></span>'
            f'<span class="p"><span class="num">{share}%</span>'
            f'<span class="bar"><i style="width: {share}%"></i></span></span>'
            "</li>"
        )
    return (
        f'<ol class="queue">{"".join(items)}</ol>'
        f'<p class="foot">{len(ranking)} faturas vencidas na fila de hoje, ordenadas pela chance '
        "de pagar em 30 dias.</p>"
    )


def _sections(html: str, chat_enabled: bool, call_enabled: bool) -> str:
    html = pages.keep_section(html, "chat") if chat_enabled else pages.drop_section(html, "chat")
    if chat_enabled and call_enabled:
        return pages.keep_section(html, "call")
    return pages.drop_section(html, "call")


def create_landing_router(
    chat_enabled: bool, call_enabled: bool = True, registry: "ModelRegistry | None" = None
) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    fonts = {path.name for path in FONTS.glob("*.woff2")}

    @router.get("/static/fonts/{name}")
    def font(name: str) -> FileResponse:
        if name not in fonts:
            raise HTTPException(status_code=404)
        return FileResponse(
            FONTS / name,
            media_type="font/woff2",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    @router.get("/", response_class=HTMLResponse)
    def landing() -> HTMLResponse:
        preview = queue_preview(registry)
        html = pages.render("landing.html", queue=preview)
        html = pages.keep_section(html, "ranked") if preview else pages.drop_section(html, "ranked")
        return HTMLResponse(_sections(html, chat_enabled, call_enabled))

    @router.get("/app", response_class=HTMLResponse)
    def models_hub(request: Request, next_: str | None = Query(None, alias="next")) -> HTMLResponse:
        target = pages.safe_next(next_)
        html = pages.render(
            "modelos.html",
            retention_days=str(settings.transcript_retention_days),
            next=target or "",
            ack_label="Li o aviso, continuar" if target else "Li o aviso, ver os modelos",
        )
        if pages.acknowledged(request):
            html = pages.keep_section(html, keep="picker", drop="gate")
        else:
            html = pages.keep_section(html, keep="gate", drop="picker")
        html = _sections(html, chat_enabled, call_enabled)
        # Body depends on the cookie; never cache the picker for an unacknowledged visitor.
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "Vary": "Cookie"})

    @router.post("/aviso")
    async def acknowledge(request: Request) -> RedirectResponse:
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        target = pages.safe_next((form.get("next") or [None])[0]) or "/app#demos"
        response = RedirectResponse(target, status_code=303)
        pages.remember_acknowledgement(request, response)
        return response

    if chat_enabled:

        @router.get("/app/chat/widget", response_class=HTMLResponse)
        def widget_page(request: Request) -> Response:
            if redirect := pages.gate(request):
                return redirect
            html = pages.render("widget.html")
            if settings.chat_seed_demo:
                # Anonymous sessions have empty mailboxes; serve the seeded customer's token.
                html = html.replace(
                    'data-api=""',
                    f'data-api="" data-token="{issue_token(SEED_DEMO_CUSTOMER)}"',
                    1,
                )
            return HTMLResponse(_sections(html, chat_enabled, call_enabled))

    @router.get("/app/fila", response_class=HTMLResponse)
    def queue_page(request: Request) -> Response:
        if redirect := pages.gate(request):
            return redirect
        return HTMLResponse(pages.render("fila.html"))

    @router.get("/app/modelo", response_class=HTMLResponse)
    def model_page(request: Request) -> Response:
        if redirect := pages.gate(request):
            return redirect
        return HTMLResponse(pages.render("modelo.html", **MODEL_PAGES["propensity"]))

    @router.get("/app/modelo/inadimplencia", response_class=HTMLResponse)
    def default_model_page(request: Request) -> Response:
        if redirect := pages.gate(request):
            return redirect
        return HTMLResponse(pages.render("modelo.html", **MODEL_PAGES["default"]))

    if chat_enabled and call_enabled:

        @router.get("/app/call")
        def call_page() -> RedirectResponse:
            # Local only; where the call is deployed, Caddy routes /app/call to its server.
            return RedirectResponse(f"{settings.call_public_url}/app/call", status_code=307)

    return router
