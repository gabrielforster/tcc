"""Inference API: priority ranking, plus the chat and demo routers."""

import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.exc import SQLAlchemyError

from collection.api.chat import ChatService, create_router
from collection.api.landing import create_landing_router
from collection.api.persona import create_persona_router
from collection.api.preview import create_preview_router
from collection.api.queue import create_queue_router
from collection.api.ranking import InvalidBatch, rank
from collection.api.schemas import (
    HealthResponse,
    ModelInfo,
    ScoreRequest,
    ScoreResponse,
)
from collection.config import settings
from collection.db.session import unit_of_work
from collection.models.store import load_bundle
from collection.storage.objects import ObjectStoreError
from collection.telemetry import instrument_app

logger = logging.getLogger(__name__)

TASKS = ("propensity", "default")


@dataclass(frozen=True)
class Loaded:
    bundles: dict[str, dict[str, Any]] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)


def load_published() -> Loaded:
    bundles: dict[str, dict[str, Any]] = {}
    problems: dict[str, str] = {}
    try:
        with unit_of_work(platform=True) as session:
            for task in TASKS:
                try:
                    bundle = load_bundle(session, task)
                except Exception as exc:  # noqa: BLE001 - a bad pickle raises arbitrary errors
                    logger.warning("model '%s' could not be loaded: %s", task, exc)
                    problems[task] = f"{type(exc).__name__}: {exc}"
                    continue
                if bundle is not None:
                    bundles[task] = bundle
    except (SQLAlchemyError, ObjectStoreError) as exc:
        logger.warning("no models loaded: the record or object storage is unreachable: %s", exc)
        return Loaded(bundles, {task: f"{type(exc).__name__}: {exc}" for task in TASKS})
    return Loaded(bundles, problems)


class ModelRegistry:
    # A degraded load answers 503 and retries lazily, so an outage is not "nothing trained".
    RETRY_SECONDS = 5.0

    def __init__(self, loader: Callable[[], Loaded | dict[str, dict[str, Any]]] = load_published):
        self._loader = loader
        self._bundles: dict[str, dict[str, Any]] = {}
        self._problems: dict[str, str] = {}
        self._attempted_at = float("-inf")

    def load(self) -> None:
        self._attempted_at = time.monotonic()
        loaded = self._loader()
        if not isinstance(loaded, Loaded):
            loaded = Loaded(dict(loaded))
        self._bundles, self._problems = dict(loaded.bundles), dict(loaded.problems)

    @property
    def degraded(self) -> bool:
        return bool(self._problems)

    def get(self, task: str) -> dict[str, Any]:
        if (
            task not in self._bundles
            and self._problems
            and time.monotonic() - self._attempted_at >= self.RETRY_SECONDS
        ):
            self.load()
        if task not in self._bundles:
            if self._problems:
                raise HTTPException(
                    status_code=503,
                    detail=f"Models are still unavailable ({self._problems_text()}). "
                    "Try again in a moment.",
                )
            trained = ", ".join(self._bundles) or "none"
            raise HTTPException(
                status_code=404,
                detail=f"No model for task '{task}'. Trained: {trained}. Run `collection train`.",
            )
        return self._bundles[task]

    def _problems_text(self) -> str:
        return "; ".join(f"{task}: {why}" for task, why in sorted(self._problems.items()))

    @property
    def tasks(self) -> list[str]:
        return sorted(self._bundles)


def create_app(
    registry: ModelRegistry | None = None,
    chat: ChatService | None = None,
) -> FastAPI:
    registry = registry or ModelRegistry()
    chat = chat or ChatService()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        registry.load()
        if settings.chat_enabled:
            chat.load()
            if settings.chat_seed_demo:
                # Mailboxes are in-memory, so seeding must run in this process.
                from collection.channels.outbound import run as seed_contacts
                from collection.channels.outbound import summary_lines

                for line in summary_lines(seed_contacts(channel=chat.channel)):
                    # print, not logging: uvicorn leaves the root logger unconfigured.
                    print(line, flush=True)
        yield

    app = FastAPI(
        title="Collection API",
        description="Priority ranking for the active module, the web chat channel, and the "
        "public demo pages.",
        version="0.1.0",
        lifespan=lifespan,
    )

    instrument_app(app, "collection-api")

    if settings.chat_enabled:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.chat_origins,
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=["Content-Type"],
            # The widget tells a spent daily budget from the per-minute limit by it.
            expose_headers=["Retry-After"],
        )
        app.include_router(create_router(chat))
    app.include_router(
        create_landing_router(
            chat_enabled=settings.chat_enabled,
            call_enabled=settings.call_enabled,
            registry=registry,
        )
    )
    app.include_router(create_queue_router(registry))
    app.include_router(create_preview_router(registry))
    app.include_router(
        create_persona_router(
            registry,
            chat if settings.chat_enabled else None,
            call_enabled=settings.call_enabled,
        )
    )

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(
            status="degraded" if registry.degraded else "ok",
            models=registry.tasks,
            version=settings.app_version,
        )

    @app.get("/models/{task}", response_model=ModelInfo)
    def model_info(task: str) -> ModelInfo:
        bundle = registry.get(task)
        return ModelInfo(
            task=task,
            target=bundle["target"],
            champion=bundle["champion"],
            source=bundle["source"],
            threshold=bundle["threshold"],
            features=bundle["features"],
        )

    @app.post("/score", response_model=ScoreResponse)
    def score(request: ScoreRequest) -> ScoreResponse:
        bundle = registry.get(request.task)
        try:
            return rank(bundle, pd.DataFrame(request.receivables), request.task)
        except InvalidBatch as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    return app


app = create_app()
