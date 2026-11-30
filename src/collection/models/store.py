"""Where a trained model lives: an object for the weights, a row for what the app asks."""

import io
import json
import uuid
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

import joblib
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from collection.db.models.platform_model import PlatformModel
from collection.db.session import unit_of_work
from collection.storage.objects import ObjectStore

if TYPE_CHECKING:  # train.py publishes through this module, so it cannot be imported here
    from collection.models.train import FittedTask


def bundle_of(fitted: "FittedTask") -> dict[str, Any]:
    """The serialized contract: what the serving layer validates incoming payloads against."""
    result = fitted.result
    return {
        "pipeline": fitted.pipeline,
        "threshold": result.threshold,
        "target": result.target,
        "task": result.task,
        "source": result.source,
        "champion": result.champion,
        "features": result.feature_columns,
    }


def metrics_of(fitted: "FittedTask") -> dict[str, Any]:
    payload = asdict(fitted.result)
    payload["test"] = asdict(fitted.result.test)
    payload["trained_on"] = {
        "tenant_id": None if fitted.tenant_id is None else str(fitted.tenant_id),
        "source": fitted.result.source,
        "rows": sum(fitted.result.split_sizes.values()),
    }
    # Round-tripped so what goes in the JSONB column is exactly what the object holds.
    return json.loads(json.dumps(payload, default=str))


def publish(fitted: "FittedTask", *, session: Session | None = None) -> PlatformModel:
    """Store the model and its metrics and record a new version."""
    if session is not None:
        return _publish(fitted, session)
    with unit_of_work(platform=True) as own:
        row = _publish(fitted, own)
        own.flush()
        own.expunge(row)
        return row


def _publish(fitted: "FittedTask", session: Session) -> PlatformModel:
    kind = fitted.result.task
    version = (
        session.scalar(select(func.max(PlatformModel.version)).where(PlatformModel.kind == kind))
        or 0
    ) + 1
    store = ObjectStore(session=session)
    stem = f"{kind}-v{version}-{uuid.uuid4().hex[:8]}"
    weights = io.BytesIO()
    joblib.dump(bundle_of(fitted), weights)
    artifact = store.put(
        f"{stem}.joblib",
        weights.getvalue(),
        kind="models",
        content_type="application/octet-stream",
    )
    metrics = metrics_of(fitted)
    store.put(
        f"{stem}.json",
        json.dumps(metrics, indent=2).encode(),
        kind="metrics",
        content_type="application/json",
    )
    row = PlatformModel(kind=kind, version=version, metrics=metrics, artifact_key=artifact.key)
    session.add(row)
    session.flush()
    session.refresh(row)
    return row


def latest_model(session: Session, kind: str) -> PlatformModel | None:
    return session.scalars(
        select(PlatformModel)
        .where(PlatformModel.kind == kind)
        .order_by(PlatformModel.version.desc())
        .limit(1)
    ).first()


def read_bundle(row: PlatformModel) -> dict[str, Any]:
    """Unpickles: safe only because the platform prefix is never written by a tenant."""
    return joblib.load(io.BytesIO(ObjectStore().get(row.artifact_key)))


def load_bundle(session: Session, kind: str) -> dict[str, Any] | None:
    row = latest_model(session, kind)
    return None if row is None else read_bundle(row)


def evaluate_task(task: str, *, session: Session | None = None) -> dict:
    if session is None:
        with unit_of_work(platform=True) as own:
            return evaluate_task(task, session=own)
    row = latest_model(session, task)
    if row is None:
        raise FileNotFoundError(f"No metrics for '{task}'. Run `collection train` first.")
    return row.metrics
