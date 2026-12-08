"""Conversation sessions: signed identity tokens, TTL, turn cap and rate limit."""

import hashlib
import hmac
import secrets
import time
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock, RLock
from typing import TYPE_CHECKING, Any

from collection.crypto import derive_key

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from sqlalchemy.orm import Session as SQLSession

    from collection.db.models.conversation import Conversation
    from collection.db.models.conversation import Turn as TurnRow
    from collection.db.models.customer import Customer
    from collection.db.models.tenant import Tenant
    from collection.db.repository import TenantScope

SESSION_TTL_SECONDS = 30 * 60
MAX_TURNS = 40
RATE_LIMIT_PER_MINUTE = 20
MAX_MESSAGE_CHARS = 1000
ANONYMOUS_PREFIX = "anon_"
# Persisted on the turn's row but never shown in the transcript.
EVIDENCE_FIELDS = frozenset(
    {"passages", "confidence", "responder", "latency_ms", "escalation_reason"}
)

_TOKEN_SEPARATOR = "."  # noqa: S105  a delimiter inside the token, not a credential


class SessionError(RuntimeError):
    pass


class TokenError(SessionError):
    pass


class SessionNotFound(SessionError):
    pass


class RateLimited(SessionError):
    pass


class InvalidMessage(SessionError):
    pass


class ConversationEnded(SessionError):
    pass


class TenantNotServable(SessionError):
    pass


class UnknownTenant(SessionError):
    pass


def _signing_key() -> bytes:
    # Derived, so whoever can mint pseudonyms from the same salt cannot mint tokens.
    return derive_key("session-token")


def issue_token(customer_id: str, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    """Mint an identity token for a known customer. Server side only."""
    if not customer_id or _TOKEN_SEPARATOR in customer_id:
        raise TokenError(f"Invalid customer id for a token: {customer_id!r}")
    expires = int(time.time()) + ttl_seconds
    payload = f"{customer_id}{_TOKEN_SEPARATOR}{expires}"
    signature = hmac.new(_signing_key(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{payload}{_TOKEN_SEPARATOR}{signature}"


def verify_token(token: str) -> str:
    try:
        customer_id, expires, signature = token.split(_TOKEN_SEPARATOR)
    except ValueError as error:
        raise TokenError("Malformed token") from error

    payload = f"{customer_id}{_TOKEN_SEPARATOR}{expires}"
    expected = hmac.new(_signing_key(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expected, signature):
        raise TokenError("Bad signature")
    if int(expires) < time.time():
        raise TokenError("Token expired")
    return customer_id


@dataclass
class Turn:
    role: str
    text: str
    at: float = field(default_factory=time.time)
    intent: str | None = None
    escalated: bool = False
    delivery_id: str | None = None


@dataclass
class Session:
    session_id: str
    customer_id: str
    identified: bool
    created_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)
    transcript: list[Turn] = field(default_factory=list)
    escalated: bool = False
    greeting_delivery_id: str | None = None
    # The invoice of the proactive contact delivered into this conversation, if any.
    contact_invoice: str | None = None
    _hits: deque[float] = field(default_factory=deque, repr=False)

    @property
    def turns(self) -> int:
        return sum(1 for turn in self.transcript if turn.role == "customer")

    def expired(self, now: float | None = None) -> bool:
        return (now or time.time()) - self.last_seen_at > SESSION_TTL_SECONDS

    def record(self, role: str, text: str, **extra: object) -> Turn:
        shown = {key: value for key, value in extra.items() if key not in EVIDENCE_FIELDS}
        turn = Turn(role=role, text=text, **shown)  # type: ignore[arg-type]
        self.transcript.append(turn)
        self.last_seen_at = turn.at
        return turn

    def amend(self, turn: Turn) -> None:
        pass

    def check_rate(self, now: float | None = None) -> None:
        now = now or time.time()
        while self._hits and now - self._hits[0] > 60:
            self._hits.popleft()
        if len(self._hits) >= RATE_LIMIT_PER_MINUTE:
            raise RateLimited("Too many messages. Wait a moment before sending another.")
        self._hits.append(now)


class SessionStore:
    def __init__(self, ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
        self.ttl_seconds = ttl_seconds
        self._sessions: dict[str, Session] = {}
        self._lock = Lock()

    @property
    def servable(self) -> bool:
        return True

    def open(self, token: str | None = None) -> Session:
        if token:
            customer_id, identified = verify_token(token), True
        else:
            customer_id, identified = f"{ANONYMOUS_PREFIX}{secrets.token_hex(8)}", False

        session = Session(
            session_id=secrets.token_urlsafe(24),
            customer_id=customer_id,
            identified=identified,
        )
        with self._lock:
            self._sweep()
            self._sessions[session.session_id] = session
        return session

    def get(self, session_id: str) -> Session:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise SessionNotFound("Unknown session. Start a new conversation.")
            if session.expired():
                del self._sessions[session_id]
                raise SessionNotFound("This conversation expired. Start a new one.")
        if session.turns >= MAX_TURNS:
            raise ConversationEnded("This conversation is being transferred to a person.")
        return session

    def close(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)

    def _sweep(self) -> None:
        now = time.time()
        for session_id in [s for s, v in self._sessions.items() if v.expired(now)]:
            del self._sessions[session_id]

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)


def resolve_tenant(tenant_key: str, session: "SQLSession | None" = None) -> "Tenant":
    from sqlalchemy import select

    from collection.db.models.tenant import Tenant
    from collection.db.session import unit_of_work

    def found(where: "SQLSession") -> "Tenant":
        tenant = where.scalars(select(Tenant).where(Tenant.tenant_key == tenant_key)).first()
        if tenant is None:
            raise UnknownTenant("No tenant answers to that key.")
        return tenant

    if not tenant_key:
        raise UnknownTenant("No tenant key was given.")
    if session is not None:
        return found(session)
    with unit_of_work(platform=True) as platform:
        return found(platform)


def tenant_key_for_slug(slug: str, session: "SQLSession | None" = None) -> str:
    from sqlalchemy import select

    from collection.db.models.tenant import Tenant
    from collection.db.session import unit_of_work

    def found(where: "SQLSession") -> str:
        tenant = where.scalars(select(Tenant).where(Tenant.slug == slug)).first()
        if tenant is None:
            raise UnknownTenant(f"No tenant has the slug {slug!r}; run `collection tenant seed`.")
        return tenant.tenant_key

    if not slug:
        raise UnknownTenant("No tenant slug was given.")
    if session is not None:
        return found(session)
    with unit_of_work(platform=True) as platform:
        return found(platform)


class DatabaseSession(Session):
    def __init__(
        self, store: "DatabaseSessionStore", conversation: "Conversation", **fields: Any
    ) -> None:
        super().__init__(**fields)
        self.store = store
        self.conversation = conversation
        # Keyed by id(turn); safe because the transcript keeps every turn alive.
        self.rows: dict[int, TurnRow] = {}

    def record(self, role: str, text: str, **extra: object) -> Turn:
        turn = super().record(role, text, **extra)
        self.rows[id(turn)] = self.store.write_turn(self, turn, **extra)
        return turn

    def amend(self, turn: Turn) -> None:
        self.store.amend_turn(self, turn)

    def restore(self, turn: Turn, row: "TurnRow") -> None:
        self.transcript.append(turn)
        self.rows[id(turn)] = row


class DatabaseSessionStore:
    """`SessionStore` on rows. Each method is one short transaction, never held across the
    orchestrator, because `DatabaseDeliveryLog` holds FOR UPDATE locks until commit."""

    def __init__(
        self,
        scope: "TenantScope",
        channel: str = "chat",
        ttl_seconds: int = SESSION_TTL_SECONDS,
    ) -> None:
        self._scope = scope
        self._channel = channel
        self.ttl_seconds = ttl_seconds
        self._sessions: dict[str, DatabaseSession] = {}
        # SQLAlchemy sessions are not thread-safe and FastAPI runs sync endpoints in a pool.
        self.lock = RLock()
        self._depth = 0
        self._on_commit: list[Callable[[], None]] = []

    @contextmanager
    def unit(self) -> "Iterator[TenantScope]":
        """One short unit of work. A nested `with` joins the outer transaction."""
        with self.lock:
            self._depth += 1
            try:
                yield self._scope
                if self._depth == 1:
                    self._scope.session.commit()
                    pending, self._on_commit = self._on_commit, []
                    for action in pending:
                        action()
            except Exception:
                if self._depth == 1:
                    self._scope.session.rollback()
                    self._on_commit.clear()
                raise
            finally:
                self._depth -= 1

    @property
    def servable(self) -> bool:
        # Not cached, so a suspension applies on the next open. Spec 6.2 gates only at open.
        with self.unit() as scope:
            return self._tenant(scope).servable

    def _tenant(self, scope: "TenantScope") -> "Tenant":
        from collection.db.models.tenant import Tenant

        # populate_existing: the identity map would return the state first seen.
        tenant = scope.session.get(Tenant, scope.tenant_id, populate_existing=True)
        if tenant is None:
            raise UnknownTenant("This channel serves a tenant that no longer exists.")
        return tenant

    def open(self, token: str | None = None) -> DatabaseSession:
        if token:
            customer_id, identified = verify_token(token), True
        else:
            customer_id, identified = f"{ANONYMOUS_PREFIX}{secrets.token_hex(8)}", False

        with self.unit() as scope:
            if not self._tenant(scope).servable:
                raise TenantNotServable("This channel is not open for conversations yet.")
            self._sweep()
            conversation = self._new_conversation(scope, customer_id)
            session = DatabaseSession(
                store=self,
                conversation=conversation,
                session_id=str(conversation.id),
                customer_id=customer_id,
                identified=identified,
            )
            self._read_transcript(session)
            self._track(session)
        return session

    def get(self, session_id: str) -> DatabaseSession:
        expired = False
        with self.unit():
            session = self._sessions.get(session_id)
            if session is None:
                session = self._read_session(session_id)
            if session.expired():
                # Commit the close before refusing, or conversation_for would reuse it.
                self._close(session.conversation)
                self._forget(session_id)
                expired = True
            else:
                self._track(session)
        if expired:
            raise SessionNotFound("This conversation expired. Start a new one.")
        if session.turns >= MAX_TURNS:
            raise ConversationEnded("This conversation is being transferred to a person.")
        return session

    def close(self, session_id: str) -> None:
        with self.unit():
            session = self._sessions.get(session_id)
            conversation = (
                session.conversation if session is not None else self._conversation(session_id)
            )
            if conversation is not None:
                self._close(conversation)
            self._forget(session_id)

    def __len__(self) -> int:
        with self.lock:
            return len(self._sessions)

    def write_turn(self, session: DatabaseSession, turn: Turn, **extra: object) -> "TurnRow":
        from collection.channels.handover import QUEUE
        from collection.db.models.conversation import ConversationState
        from collection.db.transcripts import record_turn

        with self.unit() as scope:
            row = record_turn(
                scope,
                session.conversation,
                role=turn.role,
                text=turn.text,
                passages=list(extra.get("passages") or ()),  # type: ignore[arg-type]
                intent=_intent(turn.intent),
                confidence=extra.get("confidence"),
                responder=extra.get("responder") or None,
                latency_ms=_milliseconds(extra.get("latency_ms")),
            )
            if turn.escalated:
                session.conversation.state = ConversationState.ESCALATED
                session.conversation.holder = QUEUE
                session.conversation.escalation_reason = extra.get("escalation_reason")  # type: ignore[assignment]
            self._link_delivery(scope, turn, row)
            scope.session.flush()
        return row

    def amend_turn(self, session: DatabaseSession, turn: Turn) -> None:
        with self.unit() as scope:
            row = session.rows.get(id(turn))
            if row is None:
                return
            row.text = turn.text
            row.intent = _intent(turn.intent)
            self._link_delivery(scope, turn, row)
            scope.session.flush()

    def conversation_for(self, customer_id: str) -> "Conversation":
        """The thread a seeded message belongs to: the live open one, else a new one."""
        from collection.db.models.conversation import Conversation, ConversationState

        with self.unit() as scope:
            customer = self._customer(scope, customer_id)
            open_threads = scope.all(
                Conversation,
                Conversation.customer_id == customer.id,
                Conversation.state == ConversationState.OPEN,
            )
            latest = max(open_threads, key=lambda row: row.opened_at, default=None)
            if latest is not None:
                if self._last_seen(scope, latest) + self.ttl_seconds >= time.time():
                    return latest
                self._close(latest)
            return self._new_conversation(scope, customer_id)

    def _new_conversation(self, scope: "TenantScope", customer_id: str) -> "Conversation":
        from collection.db.models.conversation import Conversation

        customer = self._customer(scope, customer_id)
        conversation = Conversation(customer_id=customer.id, channel=self._channel)
        scope.add(conversation)
        scope.session.flush()
        return conversation

    def conversation_of(self, owner: str) -> "Conversation":
        # `owner` is a session id (a conversation uuid) or, for a seeded message, a customer id.
        with self.lock:
            session = self._sessions.get(owner)
            if session is not None:
                return session.conversation
            conversation = self._conversation(owner)
            if conversation is not None:
                return conversation
            return self.conversation_for(owner)

    def _customer(self, scope: "TenantScope", external_id: str) -> "Customer":
        from collection.data.anonymize import pseudonym
        from collection.db.models.customer import Customer

        existing = scope.all(Customer, Customer.external_id == external_id)
        if existing:
            return existing[0]
        customer = Customer(
            external_id=external_id,
            pseudonym=pseudonym(external_id, "cus_", tenant=scope.tenant_id),
        )
        scope.add(customer)
        scope.session.flush()
        return customer

    def _conversation(self, session_id: str) -> "Conversation | None":
        from collection.db.models.conversation import Conversation

        try:
            key = uuid.UUID(session_id)
        except (ValueError, AttributeError, TypeError):
            return None
        return self._scope.get(Conversation, key)

    def _turns(self, scope: "TenantScope", conversation: "Conversation") -> "list[TurnRow]":
        from collection.db.models.conversation import Turn as TurnRow

        rows = scope.all(TurnRow, TurnRow.conversation_id == conversation.id)
        return sorted(rows, key=lambda row: row.created_at)

    def _last_seen(self, scope: "TenantScope", conversation: "Conversation") -> float:
        rows = self._turns(scope, conversation)
        return (rows[-1].created_at if rows else conversation.opened_at).timestamp()

    def _read_session(self, session_id: str) -> DatabaseSession:
        from collection.db.models.conversation import ConversationState
        from collection.db.models.customer import Customer

        conversation = self._conversation(session_id)
        if conversation is None or conversation.state is ConversationState.CLOSED:
            raise SessionNotFound("Unknown session. Start a new conversation.")
        customer = self._scope.get(Customer, conversation.customer_id)
        external_id = customer.external_id if customer is not None else ""
        session = DatabaseSession(
            store=self,
            conversation=conversation,
            session_id=str(conversation.id),
            customer_id=external_id,
            identified=not external_id.startswith(ANONYMOUS_PREFIX),
        )
        self._read_transcript(session)
        return session

    def _read_transcript(self, session: DatabaseSession) -> None:
        from collection.db.models.conversation import ConversationState
        from collection.db.models.delivery import Delivery

        rows = self._turns(self._scope, session.conversation)
        deliveries = {
            row.turn_id: str(row.id)
            for row in self._scope.all(
                Delivery, Delivery.conversation_id == session.conversation.id
            )
            if row.turn_id is not None
        }
        for row in rows:
            turn = Turn(
                role=row.role,
                text=row.text,
                at=row.created_at.timestamp(),
                intent=row.intent.value if row.intent is not None else None,
                delivery_id=deliveries.get(row.id),
            )
            session.restore(turn, row)
        if rows:
            session.last_seen_at = rows[-1].created_at.timestamp()
        session.escalated = session.conversation.state is ConversationState.ESCALATED

    def _link_delivery(self, scope: "TenantScope", turn: Turn, row: "TurnRow") -> None:
        from collection.db.models.delivery import Delivery

        if not turn.delivery_id:
            return
        try:
            key = uuid.UUID(turn.delivery_id)
        except (ValueError, AttributeError, TypeError):
            return
        delivery = scope.get(Delivery, key)
        if delivery is not None:
            delivery.turn_id = row.id

    # `_sessions` changes only after commit, so it never claims rows that rolled back.
    def _track(self, session: DatabaseSession) -> None:
        session_id = session.session_id
        self._on_commit.append(lambda: self._sessions.__setitem__(session_id, session))

    def _forget(self, session_id: str) -> None:
        self._on_commit.append(lambda: self._sessions.pop(session_id, None))

    def _sweep(self) -> None:
        now = time.time()
        for session_id, session in list(self._sessions.items()):
            if session.expired(now):
                self._close(session.conversation)
                self._forget(session_id)

    def _close(self, conversation: "Conversation") -> None:
        from collection.db.models.conversation import ConversationState

        if conversation.state is ConversationState.OPEN:
            conversation.state = ConversationState.CLOSED
        conversation.closed_at = datetime.now(UTC)


def _intent(value: object) -> object:
    from collection.domain.intent import Intent

    try:
        return Intent(value) if value else None
    except ValueError:
        return None


def _milliseconds(value: object) -> int | None:
    return round(float(value)) if isinstance(value, int | float) else None


def clean_message(raw: str) -> str:
    text = " ".join(str(raw).split())
    if not text:
        raise InvalidMessage("Empty message.")
    if len(text) > MAX_MESSAGE_CHARS:
        raise InvalidMessage(f"Message too long (limit {MAX_MESSAGE_CHARS} characters).")
    return text
