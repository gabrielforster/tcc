"""Landing page, disclaimer acknowledgement and the gated demo pages."""

from urllib.parse import parse_qs

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from collection.api import pages
from collection.channels.outbound import SEED_DEMO_CUSTOMER
from collection.channels.session import issue_token
from collection.config import settings


def create_landing_router(chat_enabled: bool) -> APIRouter:
    router = APIRouter(include_in_schema=False)

    @router.get("/", response_class=HTMLResponse)
    def landing(request: Request, next_: str | None = Query(None, alias="next")) -> HTMLResponse:
        html = pages.render(
            "landing.html",
            retention_days=str(settings.transcript_retention_days),
            next=pages.safe_next(next_) or "",
        )
        if pages.acknowledged(request):
            html = pages.keep_section(html, keep="picker", drop="gate")
        else:
            html = pages.keep_section(html, keep="gate", drop="picker")
        # Body depends on the cookie; never cache the picker for an unacknowledged visitor.
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "Vary": "Cookie"})

    @router.post("/aviso")
    async def acknowledge(request: Request) -> RedirectResponse:
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        target = pages.safe_next((form.get("next") or [None])[0]) or "/#demos"
        response = RedirectResponse(target, status_code=303)
        pages.remember_acknowledgement(request, response)
        return response

    if chat_enabled:

        @router.get("/app/chat", response_class=HTMLResponse)
        def chat_page(request: Request) -> Response:
            if redirect := pages.gate(request):
                return redirect
            html = pages.render("demo.html")
            if settings.chat_seed_demo:
                # Anonymous sessions have empty mailboxes; serve the seeded customer's token.
                html = html.replace(
                    'data-api=""',
                    f'data-api="" data-token="{issue_token(SEED_DEMO_CUSTOMER)}"',
                    1,
                )
            return HTMLResponse(html)

    @router.get("/app/fila", response_class=HTMLResponse)
    def queue_page(request: Request) -> Response:
        if redirect := pages.gate(request):
            return redirect
        return HTMLResponse(pages.render("fila.html"))

    @router.get("/app/modelo", response_class=HTMLResponse)
    def model_page(request: Request) -> Response:
        if redirect := pages.gate(request):
            return redirect
        return HTMLResponse(pages.render("modelo.html"))

    @router.get("/app/call")
    def call_page() -> RedirectResponse:
        # Local only; in production Caddy routes /app/call to the call server.
        return RedirectResponse(f"{settings.call_public_url}/app/call", status_code=307)

    return router
