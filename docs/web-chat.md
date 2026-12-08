# The embeddable web chat channel

A chat widget that drops into any page with one `<script>` tag and talks to the responsive
agent. It is the first real channel the system has — until now the agent could only be
reached from a Python process — and it is now one implementation of an explicit contract:
what any channel owes the system, and what it must never decide, is in
[`docs/channels.md`](./channels.md).

## What it looks like

Captured from `make serve ARGS="--seed-demo"` against the fixture receivables in
`channels/outbound.py` — no real customer data is involved.

| Seeded thread | Answer from the knowledge base | Escalation to a person |
|---|---|---|
| ![The widget on open, showing the greeting and a scheduled contact waiting in the mailbox](./images/chat-seeded-thread.png) | ![A customer question answered from the knowledge base, with the source file named under the reply](./images/chat-rag-answer.png) | ![A disputed amount handed to a human, with the composer disabled](./images/chat-escalation.png) |

The customer's own messages sit on the right; everything the system says sits on the left,
with the delivery ticks under it. The middle shot is the key-less extractive responder, so
it quotes whole passages — `docs/llm-responder.md` explains why that fallback exists and
what the generated arm does instead. The right-hand shot is the end of the thread: once a
conversation is escalated the composer is disabled rather than silently ignored.

## It is an adapter, not a second agent

Every message becomes a `message_received` event submitted to the **orchestrator**, which
routes it to the responsive agent. The channel never calls the agent directly.

```
browser → POST /chat/sessions/{id}/messages → ChatChannel
                                                   ↓ message_received
                                              Orchestrator ── opt-out check (before any agent)
                                                   ↓
                                              ResponsiveAgent → reply_sent | escalated_to_human
                                                   ↓
                                              ChatReply → JSON → widget
```

That indirection is the design, not ceremony. Routing through the orchestrator means the
web chat inherits the global rules for free: responsive priority, the cascade guard, the
audit trail, and an opt-out enforced *before any agent sees the event*. A channel that
called the agent directly would pass its own tests and quietly opt out of all four — and
the compliance story would be true of the demo and false of the product. It also means
WhatsApp is another adapter over the same contract rather than a second copy of the
conversation logic.

`test_a_message_goes_through_the_orchestrator` is the guard: it asserts the reply carries
the events the run produced, which is only true if the orchestrator ran.

## Identity: the browser is never believed

If the page could name the customer, anyone could name any customer. So:

- The host application's **backend** mints a token with `issue_token(customer_id)`, signed
  with HMAC-SHA256 under a key derived for that purpose from `ANONYMIZATION_SALT`
  (`derive_key("session-token")`). The browser never sees the secret and cannot mint one.
- The widget presents the token; `verify_token` checks the signature with
  `hmac.compare_digest` and the expiry. A plain `==` leaks the signature one byte at a
  time to anyone willing to measure.
- **Without a token the session is anonymous**, and that is a supported mode rather than a
  degraded one. The knowledge base is policy, FAQ and instalment tables — none of it
  customer-specific — so an anonymous visitor asking *"quais são os juros por atraso?"*
  gets a correct answer and nobody's data. Anonymous ids are random, never derived from an
  IP or a fingerprint: an id that could be recomputed from the visitor would not be
  anonymous.

Starting from `ANONYMIZATION_SALT` rather than adding a second secret is deliberate, and
so is not using it directly. There is one secret to manage, never committed, and rotating
it invalidates everything that came before — a second would double what can go wrong for
no gain in isolation. But the salt itself is never a key: `src/collection/crypto.py`
derives one per purpose, so the signature on a token and the pseudonym standing in for a
customer do not share a key, and a leak from either is not a leak from both. The purpose
is length-framed rather than joined on a separator, so `("a:b",)` and `("a", "b")` cannot
derive the same key. `test_the_signature_is_not_the_raw_salt` pins it.

## Limits, and what each one is for

| Limit | Value | Why |
|---|---|---|
| Session TTL | 30 min idle | Long enough to read and reply; an abandoned tab stops holding a customer id |
| Turns | 40 | A thread this long needed a person well before it got here |
| Rate | 20 msg/min per session | A public endpoint gets hammered |
| Message | 1000 chars | Longer is a paste or a probe, not a question |

## Handing a thread to a person

When the agent escalates, the thread stops being its own: `state` becomes `escalated` and
`holder` moves from `agent` to `queue`. The queue is the backlog — escalated threads
nobody has taken — and `collection conversations queue` (`make queue`) is how a person
reads it, oldest first.

| `holder` | Meaning |
|---|---|
| `agent` | The agent is answering. Every open thread |
| `queue` | Escalated, not yet taken |
| an email | That operator has it |

The three never collide, because an address contains an `@` and neither constant does.
`collection conversations claim <id> --user <email>` takes a thread, and refuses one
someone else already holds, naming them. The email must belong to an active
`internal_users` row for the tenant — identity, not authentication: that table is still
schema-only, and what it decides about hashing and roles lands with the console.

`collection conversations resolve <id>` is the exit, and the only path that closes an
escalated thread. The holder stays on the closed row, because the question a finished
thread answers is who dealt with this customer. Closing is also what starts the retention
clock, so an escalation nobody resolved keeps its transcript — which is the right way
round.

## Closing a thread, and the threads nothing closes

A conversation is closed when the session holding it expires. That covers a visitor who
walks away from an open widget, and nothing else: the sweep runs over the sessions one
process holds, so a process that is restarted, killed, or that crashes mid-request leaves
every thread it was tracking `OPEN` with nothing anywhere that will ever close it. Those
rows accumulate, and `OPEN` stops being a fact about now.

`collection conversations sweep` (`make sweep`) is the second half, and it reads the
record rather than a process. A tenant's open threads with no turn for longer than the
window are closed; `--dry-run` reports them and writes nothing. It is meant for a
schedule.

The two halves measure different things on purpose. A session knows its `last_seen_at`,
which advances on any activity — a transcript redraw included. From the rows the most
recent thing visible is the last turn, so a thread that is open but silent is
indistinguishable from one that was abandoned. The window is therefore a day rather than
the session TTL's half hour: wide enough that no live thread can fall inside it, which is
what makes the sweep safe to run against a serving database.

Escalated threads are never swept. They are open because a person has not answered them
yet — a backlog to work, not a leak to clean up.

## Status codes the widget acts on

A widget on someone else's page has only the status code to distinguish "try again" from
"start over":

| Code | Meaning | Widget does |
|---|---|---|
| 401 | Token did not verify | Host must mint a new one |
| 404 | Session unknown or expired | Tells the customer to reload |
| 409 | Turn cap reached, a person has it | Closes the thread |
| 422 | Empty or overlong message | Says so without a round trip |
| 429 | Rate limited | Backs off, keeps the session |
| 429 + `Retry-After` | The visitor's daily LLM budget is spent | Says to come back tomorrow |

## Daily LLM budget per visitor

Each browser gets a `tcc_visitor` cookie (random, `HttpOnly`, one year) the first time it
opens a conversation. Every LLM call made while answering it is charged to that visitor, in
tokens (input plus output, tool rounds included). Once a visitor has spent
`CHAT_DAILY_TOKENS_PER_VISITOR` (default 100 000, a few dozen answers; `0` turns it off),
their messages get 429 with a `Retry-After` up to the next UTC midnight.

It is a cookie and not the IP because people on one network share an address. The cookie
is not a security boundary: a client that drops it starts fresh, so the session's turn cap
and rate limit still bound what one conversation can spend. The counts live in the API's
memory, so a restart forgives the day. A widget embedded on another origin sends no cookie,
so there each conversation is its own visitor.

## The widget

One file, no build step, no dependencies — `src/collection/web/widget.js`, served from
`/chat/widget.js`.

```html
<script src="https://host/chat/widget.js" data-api="https://host" defer></script>
```

| Attribute | Default | |
|---|---|---|
| `data-api` | same origin | Where the API lives |
| `data-token` | none | Signed identity token from your backend |
| `data-title` | `Atendimento` | Header text |
| `data-accent` | `#1d4ed8` | Accent colour |
| `data-open` | `false` | Open on load |

Two constraints shaped it:

**No framework.** This gets pasted into someone else's page. A widget that needs a bundler,
or a version of React that disagrees with the host's, is a widget that does not get
embedded.

**Shadow DOM.** Everything renders inside a shadow root, so the host page's CSS cannot
reach in and the widget's cannot leak out. Widgets that skip this look fine in the demo and
break on the first real site with a global `button { }` rule — which is why
`/app/chat` sets exactly that rule, as a visible check that the isolation holds.

**Replies are inserted as text nodes, never as HTML.** The reply is generated text quoting
a knowledge base; treating it as markup would hand whoever can influence either one a
script tag on the host's page.

## What the thread carries

Beyond typed text, three things the WhatsApp integration was supposed to bring:

- **Voice notes.** Hold the microphone button and the clip is uploaded to
  `POST /chat/sessions/{id}/audio`. The channel probes it, then hands the
  orchestrator an `audio_received` event pointing at the file — it does **not** transcribe.
  Recognition, the `MIN_CONFIDENCE` escalation and the read-back of a spoken figure all
  stay in the agent, where [`docs/voice.md`](./voice.md) argues they belong.
- **Delivery status.** Each agent message carries a delivery id; the widget reports
  `entregue` when it renders the bubble and `lida` when the bubble is actually on screen,
  and the server marks `respondida` when the customer's next turn arrives. Only the
  owning session may report on a record, and a report that would move a message *down* the
  ladder is refused. They are claims from a client, not receipts from a carrier —
  [`docs/channels.md`](./channels.md) is precise about the difference.
- **Threads the system starts.** `seed()` puts a scheduled contact in the customer's
  mailbox, routed through an orchestrator so opt-out suppression is the orchestrator's
  rule rather than a second copy of it. `open()` drains the mailbox into the thread after
  the greeting — and checks opt-out *again* at that moment, because a customer can opt out
  between the seed and the widget opening.

  Two commands exercise this, and they are not the same thing. `make contacts` runs the
  whole path in one process — proactive agent, rules, composition, compliance check,
  mailbox —
  and **prints what happened to each receivable**; the mailbox it fills is its own and
  disappears with the process. `make serve ARGS="--seed-demo"` runs that same path at
  startup against the channel the server is about to serve, so the scheduled message is
  genuinely waiting when the widget opens. The demo page identifies itself as the seeded
  customer in that mode, since an anonymous session has a random id and so an empty
  mailbox.

## Transparency

The thread opens by saying it is automated, before the customer types anything. An
automated collection contact passing itself off as a person is the kind of thing CDC
art. 42 exists to prevent, and the widget header repeats it for the length of the
conversation.

Opt-out works mid-conversation: *"parem de me mandar mensagem"* is recognised, recorded on
the channel and propagated to the orchestrator, so every later outbound event for that
customer is suppressed — including proactive ones arriving through a different channel.
A customer who has opted out and then writes in is still answered: opt-out stops outbound
collection, it does not refuse service.

## Running it

```bash
make serve          # http://127.0.0.1:8000/ -> acknowledge the disclaimer -> /app/chat
```

The page used to live at `/chat/demo`, which now redirects to `/app/chat`. Like every
`/app/...` page it is gated: a browser that has not acknowledged the landing page's
disclaimer is sent to `/` first, and returned to the chat once it has.

To serve a real tenant instead of the in-memory demo, run `make up && make migrate &&
make seed` once and set `DEFAULT_TENANT_SLUG=desenvolvimento` (or the `tenant_key` it
prints in `DEFAULT_TENANT_KEY`); `make dev` does this for you. The chat then answers from
that tenant's published knowledge and keeps its conversations as rows.

With `ANTHROPIC_API_KEY` set the chat answers with the LLM responder; without it, the
template. That fallback is why the demo works on a fresh clone — and why the default
matters: a templated answer quotes whole passages, so a customer asking about interest
gets the entire FAQ in one bubble.

CORS is open (`*`) by default, because an anonymous FAQ chat has nothing to leak. **A
deployment that issues identity tokens should narrow `CHAT_ALLOWED_ORIGINS` to its own
domains.**

## Known limitations

**~~Single turn.~~** Resolved: the channel now puts the session transcript on the
`message_received` event and the agent resolves follow-ups against it — see
[`docs/multi-turn.md`](./multi-turn.md). The greeting is dropped on the way, since nobody
typed it.

**~~Sessions are in-memory.~~** Resolved for a tenant that is served from the record.
`DatabaseSessionStore` is the same contract on rows: the thread is a `conversations` row,
every turn is a `turns` row, and the session id *is* the conversation id — so a restarted
process can be handed one and find the thread again, with the transcript the audit trail
needs. Set `DEFAULT_TENANT_SLUG` (or `DEFAULT_TENANT_KEY`) to name a tenant and the chat
serves that tenant from the database; leave it empty, as a fresh clone does, and the
in-memory `SessionStore` still backs the demo so the widget runs with nothing started.

Two things stay in memory on purpose, and both are about the live process rather than the
conversation: the rate-limit counter, which is per process by the same argument that made
it per session, and the mailbox a proactive thread is seeded into.

**~~No delivery guarantees.~~** Half resolved, and the half that remains is the important
one. There *are* read receipts now — `enviada / entregue / lida / respondida`, with the
widget reporting the middle two and the server observing the last — but `entregue` and
`lida` are **client-reported claims, not carrier receipts**: a browser can lie, be
scripted, or simply never report, and nothing is inferred on a timer. See
[`docs/channels.md`](./channels.md) for what each rung does and does not prove.

**There is still no push.** HTTP request/response only, and no typing indicator from the
server. A thread the proactive agent starts is **seeded, not delivered**: the message sits
in a per-customer mailbox and appears after the greeting when the widget next opens, so a
customer who never opens it never receives it. SSE or polling against the same channel
contract is named future work.
