import dataclasses
import re
from datetime import date

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sklearn.base import BaseEstimator, ClassifierMixin

from collection.agents.responsive import TemplateResponder
from collection.api import persona as persona_module
from collection.api.app import Loaded, ModelRegistry, create_app
from collection.api.chat import ChatService
from collection.api.pages import ACK_COOKIE
from collection.api.queue import demo_book
from collection.channels.voice_call import VoiceCallChannel
from collection.channels.web import ChatChannel
from collection.config import settings
from collection.outreach.brief import brl
from collection.voice.speak import ToneSynthesizer


class _ByLateRate(ClassifierMixin, BaseEstimator):
    def fit(self, x, y=None):
        self.classes_ = np.array([0, 1])
        return self

    def predict_proba(self, x):
        positive = 1.0 - np.clip(x["hist_late_rate"].to_numpy(dtype=float), 0.0, 1.0)
        return np.column_stack([1 - positive, positive])


def _bundle() -> dict:
    return {
        "pipeline": _ByLateRate().fit(None),
        "threshold": 0.6,
        "target": "target_payment_propensity",
        "task": "propensity",
        "source": "test",
        "champion": "late_rate_stub",
        "features": ["invoice_id", "customer_id", "amount", "hist_late_rate"],
    }


@pytest.fixture
def invoice_id() -> str:
    invoices, _ = demo_book(date.today())
    return str(invoices.iloc[0]["invoice_id"])


@pytest.fixture
def channel(index):
    return ChatChannel(retriever=index, responder=TemplateResponder())


@pytest.fixture
def client(channel):
    registry = ModelRegistry(loader=lambda: {"propensity": _bundle()})
    with TestClient(create_app(registry=registry, chat=ChatService(channel=channel))) as http:
        http.cookies.set(ACK_COOKIE, "1")
        yield http


def _page_token(page: str) -> str:
    return re.search(r'id="chat" data-token="([^"]+)"', page).group(1)


def test_a_queue_item_is_found_with_its_customer(invoice_id):
    found = persona_module.find(invoice_id)
    assert found is not None and found.invoice_id == invoice_id
    assert found.customer_id.startswith("cus_")
    assert 1 <= found.days_late <= 30
    assert persona_module.find("inv_nope") is None


def test_the_opening_is_the_proactive_agents_compliant_contact(invoice_id):
    found = persona_module.find(invoice_id)
    contact = persona_module.opening(
        dataclasses.replace(found, customer={"opt_out": False}), "chat"
    )
    assert contact.sendable
    assert brl(found.amount) in contact.text
    assert "mensagem automática" in contact.text and "SAIR" in contact.text


def test_a_customer_who_opted_out_gets_no_opening(invoice_id):
    found = dataclasses.replace(persona_module.find(invoice_id), customer={"opt_out": True})
    contact = persona_module.opening(found, "chat")
    assert contact.text is None and contact.reason == "opt_out"


def test_the_details_explain_the_item_and_link_to_both_channels(client, invoice_id):
    body = client.get(f"/queue/{invoice_id}").json()
    assert body["invoice"]["invoice_id"] == invoice_id
    assert body["customer"]["customer_id"].startswith("cus_")
    assert 1 <= body["priority"] <= body["total"]
    queue = {e["invoice_id"]: e for e in client.get("/queue").json()["entries"]}
    assert body["priority"] == queue[invoice_id]["priority"]
    assert body["probability"] == pytest.approx(queue[invoice_id]["probability"])
    assert body["links"] == {
        "chat": f"/app/chat/cliente/{invoice_id}",
        "call": f"/app/call?cliente={invoice_id}",
    }


def test_without_the_call_server_the_details_link_only_to_the_chat(
    channel, invoice_id, monkeypatch
):
    monkeypatch.setattr(settings, "call_enabled", False)
    registry = ModelRegistry(loader=lambda: {"propensity": _bundle()})
    with TestClient(create_app(registry=registry, chat=ChatService(channel=channel))) as http:
        links = http.get(f"/queue/{invoice_id}").json()["links"]
    assert links == {"chat": f"/app/chat/cliente/{invoice_id}"}


def test_the_details_refuse_an_unknown_item_and_a_missing_model(client, index):
    assert client.get("/queue/inv_nope").status_code == 404
    with TestClient(create_app(registry=ModelRegistry(loader=lambda: Loaded({})))) as http:
        assert http.get("/queue/inv_whatever").status_code == 404


def test_the_chat_opens_as_the_customer_with_the_agents_contact(client, invoice_id):
    found = persona_module.find(invoice_id)
    page = client.get(f"/app/chat/cliente/{invoice_id}")
    assert page.status_code == 200
    assert f"Você está no lugar do cliente {found.customer_id}" in page.text
    session = client.post("/chat/sessions", json={"token": _page_token(page.text)}).json()
    assert session["identified"]
    turns = client.get(f"/chat/sessions/{session['session_id']}").json()["turns"]
    assert any(brl(found.amount) in turn["text"] for turn in turns if turn["role"] == "agent")


def test_the_chat_as_an_opted_out_customer_carries_no_contact(client, invoice_id, monkeypatch):
    found = persona_module.find(invoice_id)
    opted_out = dataclasses.replace(found, customer={**found.customer, "opt_out": True})
    monkeypatch.setattr(persona_module, "find", lambda _id, as_of=None: opted_out)
    page = client.get(f"/app/chat/cliente/{invoice_id}")
    assert "pediu para não ser contatado" in page.text
    session = client.post("/chat/sessions", json={"token": _page_token(page.text)}).json()
    turns = client.get(f"/chat/sessions/{session['session_id']}").json()["turns"]
    assert not any(brl(found.amount) in turn["text"] for turn in turns)


def test_the_picker_offers_queue_customers_and_an_anonymous_visitor(client):
    page = client.get("/app/chat").text
    picks = re.findall(r'href="/app/chat/cliente/(inv_[^"]+)"', page)
    assert len(picks) == persona_module.FEATURED and len(set(picks)) == len(picks)
    queue = {e["invoice_id"] for e in client.get("/queue").json()["entries"]}
    assert set(picks) <= queue, "the same customers the queue shows"
    assert re.search(r"\d+º de \d+ na fila", page)
    assert 'href="/app/chat/visitante"' in page


def test_the_featured_customers_accept_contact_and_span_the_queue():
    picks = persona_module.featured()
    assert not any(p.opted_out for p in picks)
    assert len({p.customer_id for p in picks}) == len(picks)
    lateness = [p.days_late for p in picks]
    assert lateness == sorted(lateness) and lateness[0] < lateness[-1]


def test_the_picker_works_before_any_model_is_published(channel):
    app = create_app(registry=ModelRegistry(loader=lambda: {}), chat=ChatService(channel=channel))
    with TestClient(app) as http:
        http.cookies.set(ACK_COOKIE, "1")
        page = http.get("/app/chat")
    assert page.status_code == 200 and "/app/chat/cliente/inv_" in page.text
    assert not re.search(r"\d+º de \d+ na fila", page.text)


def test_the_conversation_offers_ready_messages(client, invoice_id):
    as_customer = client.get(f"/app/chat/cliente/{invoice_id}").text
    assert "data-prompt>Quanto eu devo hoje?</button>" in as_customer
    visitor = client.get("/app/chat/visitante").text
    assert 'id="chat" data-token=""' in visitor
    assert "data-prompt>Quais são os juros e a multa por atraso?</button>" in visitor
    assert "Quanto eu devo hoje?" not in visitor, "a visitor has no debt to ask about"


def test_the_conversation_renders_text_not_html(client, invoice_id):
    page = client.get(f"/app/chat/cliente/{invoice_id}").text
    script = page[page.index("<script>") :]
    assert "textContent" in script and "innerHTML" not in script


def test_the_persona_pages_are_gated_and_unknown_items_go_back_to_the_queue(client):
    assert (
        client.get("/app/chat/cliente/inv_nope", follow_redirects=False)
        .headers["location"]
        .endswith("/app/chat")
    )
    client.cookies.clear()
    response = client.get("/app/chat/cliente/inv_nope", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/app?next=")


def test_the_queue_page_opens_the_details_and_offers_both_channels(client):
    page = client.get("/app/fila").text
    assert 'fetch("/queue/" + encodeURIComponent(invoiceId)' in page
    assert "Conversar no chat como este cliente" in page
    assert "Ligar como este cliente" in page


def test_the_call_is_made_as_the_customer_with_the_agents_contact(index, tmp_path, monkeypatch):
    pytest.importorskip("livekit.api")
    from collection.api import call as call_api

    invoices, _ = demo_book(date.today())
    invoice_id = str(invoices.iloc[0]["invoice_id"])
    found = persona_module.find(invoice_id)
    calls = []

    async def fake_run(self):
        calls.append(self.channel.start(self.customer_token))

    monkeypatch.setattr(call_api.CallAgent, "run", fake_run)
    channel = VoiceCallChannel(
        retriever=index, responder=TemplateResponder(), audio_dir=tmp_path / "calls"
    )
    app = call_api.create_call_app(channel=channel, synthesizer=ToneSynthesizer())
    with TestClient(app) as http:
        http.cookies.set(ACK_COOKIE, "1")
        page = http.get(f"/app/call?cliente={invoice_id}").text
        assert f'data-cliente="{invoice_id}"' in page
        assert f"Você está no lugar do cliente {found.customer_id}" in page
        assert 'data-cliente="' not in http.get("/app/call?cliente=inv_nope").text
        assert http.post("/call/start", json={"invoice_id": "inv_nope"}).status_code == 404
        assert http.post("/call/start", json={"invoice_id": invoice_id}).status_code == 201

    [call] = calls
    assert call.customer_id == found.customer_id
    assert any(brl(found.amount) in line for line in call.opening)
