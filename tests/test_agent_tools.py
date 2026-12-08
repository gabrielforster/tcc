import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from collection.agents.account import Debt, InMemoryAccountBook, PlanError, instalment_plan
from collection.agents.events import Event, EventType
from collection.agents.responsive import ResponsiveAgent
from collection.agents.tools import Toolbox
from collection.channels.web import ChatChannel
from collection.config import settings
from collection.llm.client import (
    AnthropicClient,
    OpenAICompatibleClient,
    ScriptedClient,
    ToolCall,
    ToolTurn,
)
from collection.llm.responder import ToolResponder
from collection.rag.documents import load_customer_facing
from collection.rag.index import VectorIndex

TODAY = date(2026, 11, 30)
# The receivable of the screenshot that used to escalate: R$ 3.340,88, 17 days late.
SCREENSHOT = Debt("inv_abc123", 3340.88, TODAY - timedelta(days=17), 17)


@pytest.fixture(scope="module")
def index():
    return VectorIndex().add_documents(load_customer_facing(settings.dir_knowledge)).build()


def book(*debts: Debt) -> InMemoryAccountBook:
    return InMemoryAccountBook({"cus_1": list(debts or [SCREENSHOT])})


def calls(*names_and_args) -> ToolTurn:
    return ToolTurn(
        tool_calls=[
            ToolCall(id=f"call_{i}", name=name, arguments=args)
            for i, (name, args) in enumerate(names_and_args)
        ]
    )


def agent(index, *replies, accounts=None) -> tuple[ResponsiveAgent, ScriptedClient]:
    client = ScriptedClient(replies=list(replies))
    return (
        ResponsiveAgent(
            index=index, responder=ToolResponder(client=client), accounts=accounts or book()
        ),
        client,
    )


def message(text: str) -> Event:
    return Event(type=EventType.MESSAGE_RECEIVED, customer_id="cus_1", payload={"text": text})


def test_the_updated_value_adds_the_late_fee_and_pro_rata_interest():
    assert SCREENSHOT.late_fee == 66.82
    assert SCREENSHOT.interest == 18.93
    assert SCREENSHOT.updated == 3426.63
    assert SCREENSHOT.cash_price == 3083.97  # 10% off at 8 to 30 days


def test_a_debt_not_yet_due_carries_no_charges():
    debt = Debt("inv_x", 500.0, TODAY + timedelta(days=3), 0)
    assert (debt.late_fee, debt.interest, debt.updated) == (0.0, 0.0, 500.0)


def test_the_approval_limits_cap_discount_and_instalments():
    old = Debt("inv_old", 2000.0, TODAY - timedelta(days=200), 200)
    assert old.discount_percent == 20  # the table says 40
    assert old.max_instalments == 12  # the table says 18


def test_a_plan_outside_the_table_is_refused_with_the_reason():
    with pytest.raises(PlanError, match="até 6 vezes"):
        instalment_plan(SCREENSHOT, 7)
    with pytest.raises(PlanError, match="pelo menos R\\$ 50"):
        instalment_plan(Debt("inv_small", 120.0, TODAY - timedelta(days=10), 10), 6)
    with pytest.raises(PlanError, match="entrada mínima"):
        instalment_plan(SCREENSHOT, 3, down_payment=10)


def test_a_plan_has_the_minimum_down_payment_and_fixed_instalments():
    plan = instalment_plan(SCREENSHOT, 6)
    assert plan.down_payment == 342.66
    assert plan.instalment * 6 > SCREENSHOT.updated - plan.down_payment  # 1% a.m. on top


def test_the_toolbox_answers_errors_as_data_for_the_model():
    result = json.loads(Toolbox(account=None, today=TODAY).call("consultar_pendencias", {}))
    assert "não identificado" in result["erro"]
    box = Toolbox(account=book().lookup("cus_1"), today=TODAY)
    far = (TODAY + timedelta(days=90)).isoformat()
    result = json.loads(box.call("registrar_acordo", {"forma": "a_vista", "data_pagamento": far}))
    assert "30 dias" in result["erro"]
    assert box.actions == []
    assert "erro" in json.loads(box.call("rm_rf", {}))


def test_the_screenshot_question_is_answered_from_the_account_not_escalated(index):
    responsive, client = agent(
        index,
        calls(("consultar_pendencias", {})),
        "Hoje o valor atualizado é R$ 3.426,63: R$ 66,82 de multa e R$ 18,93 de juros.",
    )
    produced = responsive.handle(message("qual o valor atualizado com juros e multas?"))
    assert [e.type for e in produced] == [EventType.REPLY_SENT]
    assert "3.426,63" in produced[0].payload["text"]
    tool_result = client.conversations[1][-1]["results"][0][1]
    assert "R$ 3.426,63" in tool_result
    assert produced[0].payload["responder"] == "agent"


def test_an_accepted_agreement_is_recorded_alongside_the_reply(index):
    pay = (date.today() + timedelta(days=2)).isoformat()
    responsive, _ = agent(
        index,
        calls(("registrar_acordo", {"forma": "parcelado", "parcelas": 6, "data_pagamento": pay})),
        "Acordo registrado: entrada de R$ 342,66 e 6 parcelas.",
    )
    produced = responsive.handle(message("sim, pode registrar o parcelamento em 6x"))
    assert [e.type for e in produced] == [EventType.AGREEMENT_RECORDED, EventType.REPLY_SENT]
    assert produced[0].payload["parcelas"] == 6


def test_the_model_escalates_through_the_tool_with_its_reason(index):
    responsive, _ = agent(
        index,
        calls(("encaminhar_para_humano", {"motivo": "falecimento", "detalhe": "titular faleceu"})),
        "Sinto muito. Vou passar para uma pessoa da equipe.",
    )
    produced = responsive.handle(message("meu pai que era o titular faleceu mês passado"))
    assert produced[-1].type is EventType.ESCALATED_TO_HUMAN
    assert produced[-1].payload["reason"] == "falecimento"


def test_a_vague_message_is_not_counted_toward_escalation(index):
    replies = ["Posso ajudar com valores, segunda via ou parcelamento. O que prefere?"] * 4
    responsive, _ = agent(index, *replies)
    for _ in range(4):
        produced = responsive.handle(message("hmm sei la"))
        assert produced[-1].type is EventType.REPLY_SENT


def test_a_dispute_still_goes_to_a_person_without_asking_the_model(index):
    responsive, client = agent(index)
    produced = responsive.handle(message("nao reconheco essa divida"))
    assert produced[-1].payload["reason"] == "dispute"
    assert client.conversations == []


def test_the_advertised_keyword_opts_out_without_asking_the_model(index):
    responsive, client = agent(index)
    produced = responsive.handle(message("SAIR"))
    assert [e.type for e in produced] == [EventType.OPT_OUT_REQUESTED]
    assert client.conversations == []


def test_a_model_that_never_stops_calling_tools_is_handed_over(index):
    responsive, _ = agent(index, *[calls(("consultar_pendencias", {}))] * 10)
    produced = responsive.handle(message("quanto devo?"))
    assert produced[-1].type is EventType.ESCALATED_TO_HUMAN


def test_the_chat_answers_an_identified_customer_from_their_account(index):
    client = ScriptedClient(
        replies=[calls(("consultar_pendencias", {})), "O valor atualizado é R$ 3.426,63."]
    )
    from collection.channels.session import issue_token

    channel = ChatChannel(retriever=index, responder=ToolResponder(client=client), accounts=book())
    session, _ = channel.open(issue_token("cus_1"))
    reply = channel.send(session.session_id, "qual o valor atualizado com juros e multas?")
    assert not reply.escalated
    assert "3.426,63" in reply.text


def test_anthropic_threads_carry_tool_use_and_results():
    call = ToolCall(id="tu_1", name="consultar_pendencias", arguments={})
    assistant = AnthropicClient._message({"role": "assistant", "text": "", "tool_calls": [call]})
    assert assistant["content"] == [
        {"type": "tool_use", "id": "tu_1", "name": "consultar_pendencias", "input": {}}
    ]
    result = AnthropicClient._message({"role": "tool", "results": [("tu_1", "{}")]})
    assert result["role"] == "user"
    assert result["content"][0]["tool_use_id"] == "tu_1"


def test_openai_compatible_clients_parse_tool_calls():
    body = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "simular_parcelamento",
                                "arguments": '{"parcelas": 3}',
                            },
                        }
                    ],
                }
            }
        ]
    }
    response = SimpleNamespace(status_code=200, json=lambda: body, text="")
    sent = []
    session = SimpleNamespace(
        post=lambda url, json, headers, timeout: sent.append(json) or response
    )
    client = OpenAICompatibleClient(model="m", base_url="http://llm.test/v1", session=session)
    turn = client.converse("s", [{"role": "user", "content": "u"}], list(Toolbox(None).tools))
    assert turn.tool_calls == [ToolCall("c1", "simular_parcelamento", {"parcelas": 3})]
    assert sent[0]["tools"][0]["function"]["name"] == "consultar_pendencias"


def test_after_an_agreement_the_boleto_is_the_agreements_first_payment(index):
    pay = (date.today() + timedelta(days=1)).isoformat()
    responsive, client = agent(
        index,
        calls(("registrar_acordo", {"forma": "parcelado", "parcelas": 4, "data_pagamento": pay})),
        "Acordo registrado.",
        calls(("enviar_segunda_via", {})),
        "Segue o boleto da entrada.",
    )
    responsive.handle(message("pode registrar em 4x"))
    produced = responsive.handle(message("me manda o boleto"))
    assert produced[0].type is EventType.SECOND_COPY_REQUESTED
    assert produced[0].payload["valor"] == "R$ 342,66"


# The screenshot of 08/12: a contact about R$ 1.296,94 (1 day late) answered with the cash
# price of the customer's other invoice, R$ 165,37 at 5 days late, the most overdue one.
CONTACTED = Debt("inv_contacted", 1296.94, TODAY - timedelta(days=1), 1)
OLDER = Debt("inv_older", 165.37, TODAY - timedelta(days=5), 5)


def test_an_unnamed_invoice_is_the_one_the_contact_was_about():
    account = book(CONTACTED, OLDER).lookup("cus_1")
    assert account.debt(None).invoice_id == "inv_older", "no contact: the most overdue"
    assert account.debt(None, contact="inv_contacted").invoice_id == "inv_contacted"
    assert account.debt("inv_older", contact="inv_contacted").invoice_id == "inv_older"
    assert account.debt(None, contact="inv_paid").invoice_id == "inv_older", "no longer open"


def test_the_account_summary_names_the_contacts_invoice():
    toolbox = Toolbox(
        account=book(CONTACTED, OLDER).lookup("cus_1"), contact_invoice="inv_contacted"
    )
    facts = json.loads(toolbox.call("consultar_pendencias", {}))
    assert facts["fatura_do_contato"] == "inv_contacted"
    alone = Toolbox(account=book(CONTACTED, OLDER).lookup("cus_1"))
    assert "fatura_do_contato" not in json.loads(alone.call("consultar_pendencias", {}))


def test_the_chat_quotes_the_invoice_its_proactive_contact_was_about(index):
    from collection.channels.session import issue_token

    client = ScriptedClient(
        replies=[calls(("simular_pagamento_a_vista", {})), "Sim, há desconto à vista."]
    )
    channel = ChatChannel(
        retriever=index, responder=ToolResponder(client=client), accounts=book(CONTACTED, OLDER)
    )
    channel.seed(
        Event(
            type=EventType.CONTACT_SCHEDULED,
            customer_id="cus_1",
            invoice_id="inv_contacted",
            payload={"channel": "chat", "message": "Consta em aberto o valor de R$ 1.296,94."},
        )
    )
    session, _ = channel.open(issue_token("cus_1"))
    channel.send(session.session_id, "Tem desconto para pagar à vista?")

    ((_, result),) = client.conversations[-1][-1]["results"]
    assert json.loads(result)["fatura"] == "inv_contacted"
