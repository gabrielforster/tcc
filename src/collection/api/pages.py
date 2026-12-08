"""Shared parts of the public pages: banner, stylesheet and disclaimer gate.

The gate is an HttpOnly cookie, not localStorage, so the server can redirect before the page
loads; it stores only the acknowledgement.
"""

import re
from pathlib import Path
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import RedirectResponse

WEB_DIR = Path(__file__).resolve().parents[1] / "web"

BANNER_TEXT = "Dados sintéticos — nenhum dado de valores, ou pessoas, reais"

ACK_COOKIE = "aviso_lido"
ACK_MAX_AGE = 60 * 60 * 24 * 30

_BANNER = f'<div class="banner" role="note" aria-label="Aviso permanente">{BANNER_TEXT}</div>'
_MASTHEAD = (
    '<header class="masthead"><a class="brand" href="/">Cobrança assistida</a>'
    '<span class="brand-tag">TCC · Engenharia de Software · Católica SC</span></header>'
)


def render(name: str, **values: str) -> str:
    # Values are server-owned, never user input.
    html = (WEB_DIR / name).read_text(encoding="utf-8")
    shared = {
        "site_css": (WEB_DIR / "site.css").read_text(encoding="utf-8"),
        "banner": _BANNER,
        "masthead": _MASTHEAD,
        # Filled in only when a page is opened as a customer from the queue.
        "persona": "",
    }
    for key, value in {**shared, **values}.items():
        html = html.replace("{{" + key + "}}", value)
    return html


def keep_section(html: str, keep: str, drop: str | None = None) -> str:
    if drop:
        html = re.sub(rf"<!-- {drop} -->.*?<!-- /{drop} -->", "", html, flags=re.DOTALL)
    return html.replace(f"<!-- {keep} -->", "").replace(f"<!-- /{keep} -->", "")


def drop_section(html: str, name: str) -> str:
    return re.sub(rf"\s*<!-- {name} -->.*?<!-- /{name} -->", "", html, flags=re.DOTALL)


def acknowledged(request: Request) -> bool:
    return request.cookies.get(ACK_COOKIE) == "1"


def safe_next(path: str | None) -> str | None:
    # Restricted to /app/ so `next` cannot become an open redirect.
    if path and path.startswith("/app/") and not path.startswith("//") and "\\" not in path:
        return path
    return None


def gate(request: Request) -> RedirectResponse | None:
    # Relative: in production Caddy routes `/` back to the API.
    if acknowledged(request):
        return None
    return RedirectResponse(f"/app?next={quote(request.url.path)}", status_code=303)


def remember_acknowledgement(request: Request, response: RedirectResponse) -> None:
    # Behind Caddy the app sees plain HTTP; the proxy's header says what the browser used.
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    response.set_cookie(
        ACK_COOKIE,
        "1",
        max_age=ACK_MAX_AGE,
        path="/",
        httponly=True,
        samesite="lax",
        secure=scheme == "https",
    )
