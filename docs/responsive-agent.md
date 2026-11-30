# Responsive agent

Answers an inbound customer message, grounded in the retrieved knowledge base.

## Flow

1. **Classify** — intent plus a confidence margin.
2. **Decide whether to escalate** — *before* answering.
3. **Retrieve** — the passages bearing on the question.
4. **Compose** — an answer from those passages, citing them.

Escalation is checked before answering because the cases that need a person — a disputed
debt, a message nobody understood — are exactly where a confident automated answer does the
most damage.

## Intents

The five the schedule names, plus two that the channel forces on you:

| Intent | Example |
|---|---|
| `debt_inquiry` | "quanto eu to devendo?" |
| `second_copy` | "me manda a segunda via" |
| `negotiation` | "consigo parcelar em 6 vezes?" |
| `dispute` | "eu nunca contratei esse servico" |
| `payment_claim` | "ja paguei semana passada" |
| `opt_out` | "parem de me mandar mensagem" |
| `small_talk` | "bom dia, tudo bem?" |

`small_talk` was not planned. Without it, *"bom dia, tudo bem com você?"* classified as
**negotiation**, because the cue *"não tenho como pagar tudo agora"* shares the word "tudo"
and a good deal of character n-gram overlap. Greetings are a real category in any customer
channel, so the fix is an intent rather than a special case.

`unknown` is a routing decision, not a failure: an unclassified message goes to a person
instead of getting a confident wrong answer.

### Confidence is a margin, not a probability

It is the gap between the best and second-best intent score — the right shape for the
decision being made ("is this *this* intent rather than that one"), and it must not be
reported as a calibrated probability, because it is not one.

## The classifier is a baseline, on purpose

It is lexical: cue phrases scored with the same character n-gram similarity as retrieval.
Two reasons rather than one:

- the agent runs end to end with **no API key**, so the pipeline is testable and reviewable
  before any model is wired in;
- it gives the LLM classifier something to be measured **against**. "The LLM classified
  91%" is not a result; "91% against a lexical baseline at 91.3% on the same messages" is —
  and if the LLM cannot beat this, that is worth knowing before it goes into the paper.

Measured on 23 labelled messages (`knowledge/messages.json`):

| metric | value |
|---|---|
| accuracy | **0.913** |
| dispute · opt_out · payment_claim · second_copy | 1.00 |
| debt_inquiry | 0.75 |
| negotiation | 0.75 |

## Escalation rules

| Trigger | Reason |
|---|---|
| Intent is `dispute` | Always a human — per `knowledge/limites-de-alcada.md` |
| Nothing relevant retrieved | `no_grounding` — a guess is worse than a handover |
| Three unclear messages in a row | `unclear_repeatedly` |
| Empty message | `empty_message` |

The unclear counter resets only when a message **is** understood. Resetting it
unconditionally cleared the count an unclear message had just incremented, so the rule
could never fire — a bug the tests caught.

## Generation is behind a seam

`TemplateResponder` quotes what was retrieved and cites the source. It **cannot
hallucinate, because it does not generate** — it can only answer awkwardly, which is
exactly the trade an LLM comparison will quantify.

`LLMResponder` implements the same `Responder` interface. Retrieval stays identical
across the two, so any measured difference is attributable to generation alone — which is
what makes the comparison worth reporting. It is built in
[`docs/llm-responder.md`](./llm-responder.md), together with the faithfulness measure that
scores both arms, and the results live in
[`docs/responder-comparison.md`](./responder-comparison.md).

Answering is multi-turn: the agent takes the thread and resolves a follow-up against it
before retrieving, and inherits the thread's intent when a message like "sim" carries
none. Both are in [`docs/multi-turn.md`](./multi-turn.md), including why the inheritance
rule is keyed on vocabulary rather than on classifier confidence.

## Tools: answering from the customer's account

The retrieval-only responders can explain the policy but cannot say what *this* customer
owes, so "qual o valor atualizado com juros e multas?" used to end in a handover. The web
chat now runs `ToolResponder` (`get_responder("agent")`), which lets the model call tools
against the customer's account before it answers:

| Tool | Does |
|---|---|
| `consultar_pendencias` | Open invoices: original value, due date, days late, multa, juros, updated value |
| `simular_pagamento_a_vista` | Cash price with the table's discount |
| `simular_parcelamento` | One plan, or every possible plan, under the table and the approval limits |
| `registrar_acordo` | Records an agreement the customer accepted → `agreement_recorded` |
| `registrar_promessa_de_pagamento` | Records a promised date → `payment_promised` |
| `informar_pagamento_realizado` | "Já paguei": suspends collection, asks for proof → `payment_reported` |
| `enviar_segunda_via` | Boleto with the updated value, or the agreement's first payment → `second_copy_requested` |
| `registrar_opt_out` | Paraphrased opt-out → `opt_out_requested` |
| `encaminhar_para_humano` | The cases of `limites-de-alcada.md`, or the customer asks for a person |

The figures come from `collection.agents.account`, never from the model: multa of 2% and
juros of 1% a month pro rata (the FAQ), the discount, down payment and instalment count of
`tabela-de-parcelamento.csv`, capped at 20% and 12 instalments (`limites-de-alcada.md`),
and the R$ 50 instalment floor. A plan outside those limits comes back to the model as an
error it explains to the customer, so it cannot promise what the policy does not allow.

With a tool-using responder the lexical unclear counter and the canned small-talk reply
are skipped: the model asks what the customer needs instead of handing a vague message to
a person. Two rules stay deterministic and never reach the model: a lexically detected
dispute goes to a person, and the `SAIR` keyword opts out. Without a key, or when the
provider fails, the agent falls back to the template exactly as before.

## Latency

Measured on every reply and carried in the `reply_sent` event. The lexical path answers in
roughly 2 ms; the schedule's 5-second target applies to the full LLM path, and this number
is the floor it will be measured against, not evidence the target is met.
