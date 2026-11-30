"""Demo contact queue: a synthetic open book ranked by the live propensity model."""

import uuid
from datetime import date
from functools import lru_cache
from typing import TYPE_CHECKING

import pandas as pd
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from collection.api.ranking import PASSTHROUGH, InvalidBatch, rank
from collection.data.anonymize import anonymize
from collection.data.sources.synthetic import SyntheticSource
from collection.domain.schema import PROPENSITY_WINDOW_DAYS
from collection.features.build import build_features

if TYPE_CHECKING:  # app.py includes this router, so it cannot be imported at runtime
    from collection.api.app import ModelRegistry

TASK = "propensity"
BOOK_CUSTOMERS = 200
BOOK_INVOICES = 3000
BOOK_SEED = 2026
# Pseudonym key for the demo book; belongs to no real tenant.
BOOK_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000f11a")


class QueueEntry(BaseModel):
    priority: int
    invoice_id: str | None
    customer_id: str | None
    amount: float
    days_late: int
    probability: float
    decision: bool


class QueueResponse(BaseModel):
    task: str
    model: str
    source: str
    threshold: float
    as_of: date
    scored: int
    entries: list[QueueEntry]


@lru_cache(maxsize=2)
def demo_tables(as_of: date) -> dict[str, pd.DataFrame]:
    """The anonymized demo book of `as_of`; the same seed gives the same ids in every process."""
    raw = SyntheticSource(
        n_customers=BOOK_CUSTOMERS, n_invoices=BOOK_INVOICES, seed=BOOK_SEED, as_of=as_of
    ).extract()
    return anonymize(raw, tenant=BOOK_TENANT)


@lru_cache(maxsize=2)
def demo_book(as_of: date) -> tuple[pd.DataFrame, pd.DataFrame]:
    tables = demo_tables(as_of)
    invoices = tables["invoices"]
    open_book = invoices[
        (invoices["status"] == "open")
        & (invoices["days_late"] > 0)
        & (invoices["days_late"] <= PROPENSITY_WINDOW_DAYS)
    ]
    features = build_features(TASK, tables, labelled=False)
    features = features[features["invoice_id"].isin(open_book["invoice_id"])]
    return open_book.reset_index(drop=True), features.reset_index(drop=True)


@lru_cache(maxsize=2)
def upcoming_book(as_of: date) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The demo's open invoices not yet due: the ones the default model ranks by risk."""
    tables = demo_tables(as_of)
    invoices = tables["invoices"]
    not_due = pd.to_datetime(invoices["due_date"]) > pd.Timestamp(as_of)
    upcoming = invoices[(invoices["status"] == "open") & not_due]
    features = build_features("default", tables, labelled=False)
    features = features[features["invoice_id"].isin(upcoming["invoice_id"])]
    return upcoming.reset_index(drop=True), features.reset_index(drop=True)


def create_queue_router(registry: "ModelRegistry") -> APIRouter:
    router = APIRouter()

    @router.get("/queue", response_model=QueueResponse)
    def queue() -> QueueResponse:
        """The demo's open book, ranked by the published propensity model."""
        bundle = registry.get(TASK)
        today = date.today()
        invoices, features = demo_book(today)
        # Bundles list the ids among their features; dedupe or scoring sees duplicate columns.
        wanted = dict.fromkeys((*PASSTHROUGH, *bundle["features"]))
        columns = [c for c in wanted if c in features.columns]
        try:
            ranked = rank(bundle, features[columns], TASK)
        except InvalidBatch as error:
            # Model trained by another code version: a server fault.
            raise HTTPException(status_code=500, detail=str(error)) from error

        facts = invoices.set_index("invoice_id")
        entries = sorted(
            (
                QueueEntry(
                    priority=row.priority,
                    invoice_id=row.invoice_id,
                    customer_id=row.customer_id,
                    amount=round(float(facts.at[row.invoice_id, "amount"]), 2),
                    days_late=int(facts.at[row.invoice_id, "days_late"]),
                    probability=row.probability,
                    decision=row.decision,
                )
                for row in ranked.results
            ),
            key=lambda entry: entry.priority,
        )
        return QueueResponse(
            task=TASK,
            model=ranked.model,
            source=ranked.source,
            threshold=ranked.threshold,
            as_of=today,
            scored=ranked.scored,
            entries=entries,
        )

    return router
