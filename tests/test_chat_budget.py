import pytest
from fastapi.testclient import TestClient

from collection.api.app import ModelRegistry, create_app
from collection.api.chat import VISITOR_COOKIE, ChatService
from collection.channels.web import ChatChannel
from collection.llm.budget import DAY_SECONDS, BudgetExceeded, TokenBudget, charge
from collection.llm.client import ScriptedClient, ToolTurn
from collection.llm.responder import ToolResponder

QUESTION = "quais sao os juros e a multa por atraso?"


def answer(tokens: int) -> ToolTurn:
    return ToolTurn(text="Juros de 1% ao mês e multa de 2%.", input_tokens=tokens)


def chat(index, budget: TokenBudget, replies: int = 10, tokens: int = 600) -> TestClient:
    client = ScriptedClient(replies=[answer(tokens) for _ in range(replies)])
    channel = ChatChannel(retriever=index, responder=ToolResponder(client=client))
    service = ChatService(channel=channel, budget=budget)
    return TestClient(create_app(registry=ModelRegistry(), chat=service))


def say(http: TestClient, text: str = QUESTION):
    session = http.post("/chat/sessions", json={"token": None}).json()["session_id"]
    return http.post(f"/chat/sessions/{session}/messages", json={"text": text})


def test_a_visitor_is_refused_once_their_tokens_for_the_day_are_spent(index):
    with chat(index, TokenBudget(daily_tokens=1000)) as http:
        assert say(http).status_code == 200
        assert say(http).status_code == 200, "600 spent is under 1000: one more goes through"
        refused = say(http)
    assert refused.status_code == 429
    assert "limite diário" in refused.json()["detail"]
    assert 0 < int(refused.headers["Retry-After"]) <= DAY_SECONDS


def test_the_budget_follows_the_cookie_across_conversations_not_the_session(index):
    budget = TokenBudget(daily_tokens=500)
    with chat(index, budget) as http:
        assert say(http).status_code == 200
        assert say(http).status_code == 429, "a new conversation is the same visitor"

    with chat(index, budget) as stranger:
        assert say(stranger).status_code == 200, "another browser has its own budget"


def test_the_visitor_cookie_is_minted_once_and_kept(index):
    with chat(index, TokenBudget(daily_tokens=0)) as http:
        first = http.post("/chat/sessions", json={"token": None})
        visitor = first.cookies[VISITOR_COOKIE]
        second = http.post("/chat/sessions", json={"token": None})
    assert "httponly" in first.headers["set-cookie"].lower()
    assert VISITOR_COOKIE not in second.cookies, "a known visitor is not re-minted"
    assert http.cookies[VISITOR_COOKIE] == visitor


def test_a_forged_cookie_value_is_replaced(index):
    with chat(index, TokenBudget(daily_tokens=0)) as http:
        http.cookies.set(VISITOR_COOKIE, "../../not-an-id")
        opened = http.post("/chat/sessions", json={"token": None})
    assert opened.cookies[VISITOR_COOKIE] != "../../not-an-id"


def test_a_zero_budget_is_no_limit(index):
    with chat(index, TokenBudget(daily_tokens=0), tokens=10_000) as http:
        assert all(say(http).status_code == 200 for _ in range(3))


def test_the_budget_resets_at_the_next_utc_day():
    now = [DAY_SECONDS * 100 + 10]
    budget = TokenBudget(daily_tokens=100, clock=lambda: now[0])
    budget.charge("v", 100)
    with pytest.raises(BudgetExceeded) as refused:
        budget.check("v")
    assert refused.value.retry_after == DAY_SECONDS - 10 + 1

    now[0] += DAY_SECONDS
    budget.check("v")
    assert budget.spent("v") == 0


def test_charging_outside_a_chat_request_is_a_no_op():
    budget = TokenBudget(daily_tokens=100)
    charge(500)
    with budget.spending("v"):
        charge(40)
    charge(500)
    assert budget.spent("v") == 40
