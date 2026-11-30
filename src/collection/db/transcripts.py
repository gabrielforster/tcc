"""Writing a turn and the evidence behind it as one thing."""

from collections.abc import Sequence
from typing import Any

from collection.db.models import Conversation, Turn, TurnRetrieval
from collection.db.repository import TenantScope
from collection.rag.index import Retrieved


def record_turn(
    scope: TenantScope,
    conversation: Conversation,
    *,
    role: str,
    text: str,
    passages: Sequence[Retrieved] = (),
    **fields: Any,
) -> Turn:
    """Stage a turn and one `TurnRetrieval` per passage, ranked from 1 in the given order."""
    uncitable = [p for p in passages if p.chunk_id is None or p.version_id is None]
    if uncitable:
        raise ValueError(
            f"{len(uncitable)} passage(s) carry no chunk_id/version_id and cannot be recorded; "
            "only the database retriever's results can be cited"
        )

    with scope.session.begin_nested():
        turn = Turn(conversation_id=conversation.id, role=role, text=text, **fields)
        scope.add(turn)
        scope.session.flush()
        for rank, passage in enumerate(passages, start=1):
            scope.add(
                TurnRetrieval(
                    turn_id=turn.id,
                    version_id=passage.version_id,
                    chunk_id=passage.chunk_id,
                    score=passage.score,
                    rank=rank,
                )
            )
    return turn
