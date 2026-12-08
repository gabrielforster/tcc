"""Daily LLM token budget per chat visitor.

The chat endpoint opens `spending(visitor)` around a message; the responders `charge` every
LLM call's tokens to whoever is spending. Counts are in memory: the API is one process, and a
restart forgiving the day's spend is acceptable for a demo.
"""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock

DAY_SECONDS = 24 * 60 * 60


class BudgetExceeded(RuntimeError):
    def __init__(self, retry_after: int) -> None:
        super().__init__("Você atingiu o limite diário de uso do assistente. Tente de novo amanhã.")
        self.retry_after = retry_after


@dataclass
class TokenBudget:
    # 0 turns the limit off.
    daily_tokens: int
    clock: Callable[[], float] = time.time
    _day: int = field(default=-1, init=False)
    _spent: dict[str, int] = field(default_factory=dict, init=False)
    _lock: Lock = field(default_factory=Lock, init=False)

    def _roll(self) -> float:
        # Days are UTC, so the budget resets at 21h in Brasília.
        now = self.clock()
        day = int(now // DAY_SECONDS)
        if day != self._day:
            self._day = day
            self._spent.clear()
        return now

    def spent(self, visitor: str) -> int:
        with self._lock:
            self._roll()
            return self._spent.get(visitor, 0)

    def check(self, visitor: str) -> None:
        if self.daily_tokens <= 0:
            return
        with self._lock:
            now = self._roll()
            if self._spent.get(visitor, 0) >= self.daily_tokens:
                raise BudgetExceeded(retry_after=int(DAY_SECONDS - now % DAY_SECONDS) + 1)

    def charge(self, visitor: str, tokens: int) -> None:
        with self._lock:
            self._roll()
            self._spent[visitor] = self._spent.get(visitor, 0) + tokens

    @contextmanager
    def spending(self, visitor: str) -> Iterator[None]:
        token = _spender.set((self, visitor))
        try:
            yield
        finally:
            _spender.reset(token)


_spender: ContextVar[tuple[TokenBudget, str] | None] = ContextVar("llm_spender", default=None)


def charge(tokens: int) -> None:
    """Charge an LLM call to the visitor being served; outside a chat request, a no-op."""
    spender = _spender.get()
    if spender is not None and tokens > 0:
        budget, visitor = spender
        budget.charge(visitor, tokens)
