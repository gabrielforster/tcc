import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sklearn.base import BaseEstimator, ClassifierMixin

from collection.agents.responsive import TemplateResponder
from collection.api import queue as queue_module
from collection.api.app import Loaded, ModelRegistry, create_app
from collection.api.chat import ChatService
from collection.api.pages import ACK_COOKIE, BANNER_TEXT
from collection.channels.web import ChatChannel
from collection.config import settings

FEATURES = ["amount", "hist_late_rate"]


class _ByLateRate(ClassifierMixin, BaseEstimator):
    def fit(self, x, y=None):
        self.classes_ = np.array([0, 1])
        return self

    def predict_proba(self, x):
        positive = 1.0 - np.clip(np.asarray(x, dtype=float)[:, 1], 0.0, 1.0)
        return np.column_stack([1 - positive, positive])


def _bundle() -> dict:
    return {
        "pipeline": _ByLateRate().fit(None),
        "threshold": 0.6,
        "target": "target_payment_propensity",
        "task": "propensity",
        "source": "test",
        "champion": "late_rate_stub",
        "features": FEATURES,
    }


def _client(index, registry: ModelRegistry) -> TestClient:
    channel = ChatChannel(retriever=index, responder=TemplateResponder())
    return TestClient(create_app(registry=registry, chat=ChatService(channel=channel)))


@pytest.fixture
def client(index):
    with _client(index, ModelRegistry(loader=lambda: {"propensity": _bundle()})) as http:
        yield http


@pytest.fixture
def acknowledged(client):
    client.cookies.set(ACK_COOKIE, "1")
    return client


GITHUB = "https://github.com/gabrielforster/tcc"


def test_the_landing_page_asks_what_to_see(client):
    page = client.get("/")
    assert page.status_code == 200
    assert BANNER_TEXT in page.text
    assert 'href="/app"' in page.text and 'href="/app/chat"' in page.text
    assert 'action="/aviso"' not in page.text, "the notice comes with the demos, not here"


def test_the_code_opens_in_a_new_tab(client):
    page = client.get("/").text
    link = page[page.index(f'href="{GITHUB}"') :].split(">", 1)[0]
    assert 'target="_blank"' in link and "noopener" in link


def test_the_models_hub_shows_the_disclaimer_and_hides_the_demos(client):
    page = client.get("/app")
    assert page.status_code == 200
    assert 'action="/aviso"' in page.text
    for path in ("/app/chat", "/app/call", "/app/fila"):
        assert f'href="{path}"' not in page.text
    assert "no-store" in page.headers["cache-control"]


def test_the_disclaimer_states_what_a_visitor_must_know(client):
    text = " ".join(client.get("/app").text.split())
    assert "Católica de Santa Catarina" in text and "Portfólio" in text
    assert "sintético" in text and "Não digite dados seus" in text
    assert f"até {settings.transcript_retention_days} dias" in text
    assert "gravada e transcrita" in text


def test_the_models_hub_leads_with_the_two_models(client):
    text = client.get("/app").text
    assert "Modelo 1 · Pagamento" in text and "Modelo 2 · Inadimplência" in text
    assert '<section class="sheet"' in text and '<body class="has-sheet">' in text
    assert 'href="/app/modelo"' not in text, "the models unlock only after the notice"


def test_after_the_notice_the_models_are_links_and_the_sheet_is_gone(acknowledged):
    text = acknowledged.get("/app").text
    assert 'href="/app/modelo"' in text and 'href="/app/modelo/inadimplencia"' in text
    assert '<section class="sheet"' not in text and '<body class="has-sheet">' not in text


def test_acknowledging_sets_a_cookie_and_shows_the_picker(client):
    response = client.post("/aviso", data={"next": ""}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/app#demos"
    cookie = response.headers["set-cookie"]
    assert f"{ACK_COOKIE}=1" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    page = client.get("/app").text
    for path in ("/app/chat", "/app/call", "/app/fila"):
        assert f'href="{path}"' in page
    assert 'action="/aviso"' not in page


def test_the_picker_does_not_link_to_grafana_or_the_wiki(acknowledged):
    for path in ("/", "/app"):
        page = acknowledged.get(path).text.lower()
        assert "grafana" not in page and "wiki" not in page


def test_the_cookie_is_secure_behind_https(client):
    response = client.post(
        "/aviso", data={}, headers={"X-Forwarded-Proto": "https"}, follow_redirects=False
    )
    assert "Secure" in response.headers["set-cookie"]


@pytest.mark.parametrize("path", ["/app/chat", "/app/chat/visitante", "/app/fila"])
def test_a_demo_page_sends_an_unacknowledged_visitor_to_the_disclaimer(client, path):
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == f"/app?next={path}"
    hub = client.get(response.headers["location"]).text
    assert f'name="next" value="{path}"' in hub
    assert "Li o aviso, continuar" in hub


def test_acknowledging_from_a_shared_link_returns_to_that_page(client):
    response = client.post("/aviso", data={"next": "/app/fila"}, follow_redirects=False)
    assert response.headers["location"] == "/app/fila"


@pytest.mark.parametrize("target", ["https://evil.test/", "//evil.test/app/x", "/docs"])
def test_the_return_address_cannot_leave_the_demo_pages(client, target):
    response = client.post("/aviso", data={"next": target}, follow_redirects=False)
    assert response.headers["location"] == "/app#demos"
    assert "evil" not in client.get(f"/app?next={target}").text


@pytest.mark.parametrize(
    "path", ["/", "/app", "/app/chat", "/app/chat/visitante", "/app/chat/widget", "/app/fila"]
)
def test_every_page_carries_the_banner(acknowledged, path):
    page = acknowledged.get(path)
    assert page.status_code == 200
    assert BANNER_TEXT in page.text


def test_the_old_widget_address_redirects_to_the_chat(client):
    response = client.get("/chat/demo", follow_redirects=False)
    assert response.status_code == 301
    assert response.headers["location"] == "/app/chat"


def test_the_api_points_the_call_page_at_the_call_server(client, monkeypatch):
    """Only reached in local runs: in production Caddy routes `/app/call` elsewhere."""
    monkeypatch.setattr(settings, "call_public_url", "http://call.local:8100")
    response = client.get("/app/call", follow_redirects=False)
    assert response.headers["location"] == "http://call.local:8100/app/call"


def test_the_api_paths_are_unchanged(client):
    assert client.get("/health").status_code == 200
    assert client.get("/chat/widget.js").status_code == 200
    assert client.post("/chat/sessions", json={"token": None}).status_code in (200, 201)


def test_the_queue_ranks_the_open_book_with_the_scoring_function(client):
    body = client.get("/queue").json()
    assert body["model"] == "late_rate_stub" and body["threshold"] == 0.6
    entries = body["entries"]
    assert entries and body["scored"] == len(entries)
    assert [e["priority"] for e in entries] == list(range(1, len(entries) + 1))
    probabilities = [e["probability"] for e in entries]
    assert probabilities == sorted(probabilities, reverse=True)
    assert all(e["decision"] == (e["probability"] >= 0.6) for e in entries)
    assert all(1 <= e["days_late"] <= 30 for e in entries)
    assert all(e["invoice_id"].startswith("inv_") for e in entries), "pseudonyms, not raw ids"


def test_the_queue_agrees_with_post_score_on_the_same_receivables(client):
    queue = client.get("/queue").json()
    _, features = queue_module.demo_book(pd.Timestamp(queue["as_of"]).date())
    rows = features[["invoice_id", *FEATURES]].to_dict(orient="records")
    scored = client.post("/score", json={"receivables": rows}).json()["results"]
    by_invoice = {r["invoice_id"]: (r["priority"], r["probability"]) for r in scored}
    assert {e["invoice_id"]: (e["priority"], e["probability"]) for e in queue["entries"]} == (
        by_invoice
    )


def test_the_queue_says_when_nothing_is_trained(index):
    with _client(index, ModelRegistry(loader=lambda: {})) as http:
        response = http.get("/queue")
    assert response.status_code == 404
    assert "collection train" in response.json()["detail"]


def test_the_queue_says_when_the_models_are_unreachable(index):
    registry = ModelRegistry(loader=lambda: Loaded({}, {"propensity": "OSError: bucket down"}))
    with _client(index, registry) as http:
        response = http.get("/queue")
    assert response.status_code == 503


def test_the_queue_page_handles_every_state(acknowledged):
    page = acknowledged.get("/app/fila").text
    assert 'fetch("/queue"' in page
    assert "Carregando a fila" in page
    assert "Nenhum modelo treinado ainda" in page
    assert "indisponível no momento" in page
    assert "Tentar de novo" in page


def test_the_queue_page_scores_an_added_contact_with_the_preview_model(acknowledged):
    page = acknowledged.get("/app/fila").text
    assert 'id="adicionar"' in page and "Incluir na fila" in page
    assert 'fetch("/preview"' in page
    assert "sessionStorage" in page, "added contacts stay in the visitor's tab, not the server"


class _ByLateRateNamed(_ByLateRate):
    def predict_proba(self, x):
        positive = 1.0 - np.clip(x["hist_late_rate"].to_numpy(dtype=float), 0.0, 1.0)
        return np.column_stack([1 - positive, positive])


def test_the_queue_ranks_a_bundle_that_lists_the_ids_among_its_features(index):
    """Trained bundles list the ids in `features`; this used to build duplicate columns and 500."""
    bundle = {
        **_bundle(),
        "pipeline": _ByLateRateNamed().fit(None),
        "features": ["invoice_id", "customer_id", *FEATURES],
    }
    with _client(index, ModelRegistry(loader=lambda: {"propensity": bundle})) as http:
        response = http.get("/queue")
    assert response.status_code == 200, response.text
    assert response.json()["entries"]


@pytest.fixture
def site_only(index, monkeypatch):
    """The production shape: the landing page and the models, no chat and no call."""
    monkeypatch.setattr(settings, "chat_enabled", False)
    with _client(index, ModelRegistry(loader=lambda: {"propensity": _bundle()})) as http:
        http.cookies.set(ACK_COOKIE, "1")
        yield http


def test_without_the_assistants_the_site_does_not_link_to_them(site_only):
    for path in ("/", "/app"):
        page = site_only.get(path).text
        assert 'href="/app/chat"' not in page and 'href="/app/call"' not in page
    page = site_only.get("/app").text
    assert 'href="/app/modelo"' in page and 'href="/app/fila"' in page
    site_only.cookies.clear()
    assert "gravada e transcrita" not in site_only.get("/app").text


def test_without_the_assistants_their_pages_are_gone(site_only):
    for path in ("/app/chat", "/app/chat/visitante", "/app/chat/widget", "/app/call"):
        assert site_only.get(path, follow_redirects=False).status_code == 404
    for path in ("/app/modelo", "/app/modelo/inadimplencia", "/app/fila"):
        assert site_only.get(path).status_code == 200


@pytest.fixture
def chat_without_call(index, monkeypatch):
    """Production: the chat is deployed, the voice call server is not."""
    monkeypatch.setattr(settings, "call_enabled", False)
    with _client(index, ModelRegistry(loader=lambda: {"propensity": _bundle()})) as http:
        http.cookies.set(ACK_COOKIE, "1")
        yield http


def test_with_the_chat_but_no_call_only_the_chat_is_offered(chat_without_call):
    for path in ("/", "/app", "/app/chat/widget"):
        page = chat_without_call.get(path).text
        assert 'href="/app/call"' not in page
    assert 'href="/app/chat"' in chat_without_call.get("/app").text
    assert chat_without_call.get("/app/call", follow_redirects=False).status_code == 404
    chat_without_call.cookies.clear()
    notice = chat_without_call.get("/app").text
    assert "gravada e transcrita" not in notice and "No chat as respostas" in notice


def test_the_fonts_are_served_and_nothing_else_is(client):
    font = client.get("/static/fonts/ibm-plex-sans.woff2")
    assert font.status_code == 200 and font.headers["content-type"] == "font/woff2"
    assert "immutable" in font.headers["cache-control"]
    for name in ("../site.css", "landing.html", "nope.woff2"):
        assert client.get(f"/static/fonts/{name}").status_code == 404


def test_the_landing_page_shows_the_head_of_todays_queue(client):
    page = client.get("/").text
    queue = client.get("/queue").json()
    head = page[page.index('<ol class="queue">') :]
    assert head.count("<li>") >= 1 and f"{queue['scored']} faturas vencidas" in page
    assert queue["entries"][0]["customer_id"][:12] in head


def test_the_landing_page_drops_the_queue_while_no_model_is_published(index):
    with _client(index, ModelRegistry(loader=lambda: {})) as http:
        page = http.get("/")
    assert page.status_code == 200
    assert 'class="queue"' not in page.text and "{{" not in page.text


def test_the_three_ways_in_come_before_the_previews(client):
    page = client.get("/").text
    menu = page[page.index('<ul class="pick">') : page.index("Por dentro")]
    for href in ('href="/app"', 'href="/app/chat"', f'href="{GITHUB}"'):
        assert href in menu
