"""Score a tenant's customers against the platform's current model."""

from datetime import UTC, datetime

from collection.data.ingest import load_interim
from collection.db.models.customer import Customer
from collection.db.models.platform_model import CustomerScore
from collection.db.repository import TenantScope
from collection.features.build import build_features
from collection.models.store import latest_model, read_bundle


def score_customers(scope: TenantScope, task: str) -> int:
    """Write one `CustomerScore` per scoreable customer and return how many."""
    model = latest_model(scope.session, task)
    if model is None:
        raise LookupError(f"No model for '{task}'. Run `collection train` first.")
    bundle = read_bundle(model)

    features = build_features(task, load_interim(scope))
    probability = bundle["pipeline"].predict_proba(features[bundle["features"]])[:, 1]
    per_customer = (
        features[["customer_id"]].assign(score=probability).groupby("customer_id")["score"].mean()
    )

    by_pseudonym = {c.pseudonym: c for c in scope.all(Customer)}
    scored = {str(key) for key in per_customer.index}
    # One unmatched pseudonym is ordinary; none matching means the frames used other keys.
    if scored and by_pseudonym and not scored & by_pseudonym.keys():
        raise LookupError(
            "None of the scored pseudonyms names one of this tenant's customers: the "
            "stored frames and the rows were anonymized under different keys. Re-run "
            "`collection ingest` to rewrite both."
        )

    for old in scope.all(CustomerScore, CustomerScore.platform_model_id == model.id):
        scope.session.delete(old)
    scope.session.flush()

    scored_at = datetime.now(UTC)
    written = 0
    for pseudonym, score in per_customer.items():
        customer = by_pseudonym.get(str(pseudonym))
        if customer is None:
            continue
        scope.add(
            CustomerScore(
                customer_id=customer.id,
                platform_model_id=model.id,
                score=float(score),
                scored_at=scored_at,
            )
        )
        written += 1
    scope.session.flush()
    return written
