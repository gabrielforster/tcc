"""One receivable, typed in by a visitor, scored and shown stage by stage, by either model.

The features come from `build_features`, the function training uses, run over a tiny
dataset assembled from the form: one customer, the receivable, and the past invoices,
contacts and agreements the visitor describes. Building them any other way would let the
page show a feature vector the model was never trained on.

Every stage the published pipeline runs is returned, so the page can show it: the feature
row, the encoded vector the preprocessor feeds the model, the probability against the
tuned threshold, what each feature contributed, and where the receivable would sit in the
demo book.

Both models take the same feature columns; what differs is the reference date the history is
counted up to (the due date for propensity, the issue date for default, which is scored before
the invoice falls due) and the book it is compared with.
"""

import logging
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import pandas as pd
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator

from collection.api.queue import TASK, demo_book, upcoming_book
from collection.api.ranking import PASSTHROUGH, InvalidBatch, rank
from collection.data.sources.synthetic import CONTACT_COST, STATES
from collection.features.build import build_features
from collection.features.preprocess import NON_FEATURES

if TYPE_CHECKING:  # app.py includes this router, so it cannot be imported at runtime
    from collection.api.app import ModelRegistry

logger = logging.getLogger(__name__)

CUSTOMER_ID = "cus_preview"
INVOICE_ID = "inv_preview"
MAX_PAST_INVOICES = 24
#: How far apart the past invoices are placed. The form asks for what happened on each
#: one, not when; a monthly cadence is what the synthetic book uses.
CADENCE_DAYS = 30

Task = Literal["propensity", "default"]

# What each feature is, in the words the page shows. `derived` says how it was computed
# from the form, for the features the visitor does not type directly.
FEATURE_INFO: dict[str, tuple[str, str, str | None]] = {
    "amount": ("Valor da fatura", "fatura", None),
    "amount_to_limit_ratio": ("Valor ÷ limite de crédito", "fatura", "valor / limite"),
    "credit_limit": ("Limite de crédito", "cliente", None),
    "term_days": ("Prazo (dias)", "fatura", "vencimento − emissão"),
    "due_month": ("Mês do vencimento", "fatura", "do vencimento"),
    "due_weekday": ("Dia da semana do vencimento", "fatura", "do vencimento (0 = segunda)"),
    "due_quarter": ("Trimestre do vencimento", "fatura", "do vencimento"),
    "months_since_signup": ("Meses como cliente", "cliente", "vencimento − cadastro"),
    "segment": ("Segmento", "cliente", None),
    "size_tier": ("Porte", "cliente", None),
    "state": ("UF", "cliente", None),
    "preferred_channel": ("Canal preferido", "cliente", None),
    "payment_method": ("Forma de pagamento", "fatura", None),
    "opt_out": ("Pediu para não ser contatado", "cliente", None),
    "hist_invoice_count": ("Faturas anteriores", "histórico", "contagem"),
    "hist_avg_days_late": ("Atraso médio (dias)", "histórico", "média das anteriores"),
    "hist_max_days_late": ("Maior atraso (dias)", "histórico", "máximo das anteriores"),
    "hist_late_rate": ("Taxa de atraso", "histórico", "anteriores com atraso / total"),
    "hist_default_rate": ("Taxa de inadimplência", "histórico", "anteriores inadimplidas / total"),
    "hist_avg_amount": ("Valor médio anterior", "histórico", "média das anteriores"),
    "hist_recent_days_late": ("Atraso nas 3 últimas", "histórico", "média das 3 mais recentes"),
    "hist_days_late_trend": ("Tendência do atraso", "histórico", "3 últimas − média geral"),
    "hist_days_since_prev_invoice": (
        "Dias desde a fatura anterior",
        "histórico",
        "entre vencimentos",
    ),
    "hist_contact_count": ("Contatos anteriores", "histórico", "contagem antes do vencimento"),
    "hist_response_rate": ("Taxa de resposta", "histórico", "respondidos / contatos"),
    "hist_contact_cost": ("Custo dos contatos (R$)", "histórico", "contatos × custo do canal"),
    "hist_agreement_count": ("Acordos anteriores", "histórico", "contagem"),
    "hist_broken_agreements": ("Acordos quebrados", "histórico", "contagem"),
}

# The default model counts history up to the issue date, so these derivations read differently.
DERIVED_BY_TASK: dict[str, dict[str, str]] = {
    "default": {
        "months_since_signup": "emissão − cadastro",
        "hist_days_since_prev_invoice": "entre emissões",
        "hist_contact_count": "contagem antes da emissão",
    },
}


class PreviewCustomer(BaseModel):
    state: Literal[tuple(STATES)] = "SC"  # type: ignore[valid-type]
    segment: Literal["retail", "wholesale", "services"] = "retail"
    size_tier: Literal["small", "medium", "large"] = "small"
    preferred_channel: Literal["whatsapp", "phone", "email", "sms"] = "whatsapp"
    credit_limit: float = Field(default=15000.0, gt=0, le=10_000_000)
    opt_out: bool = False
    customer_since: str = Field(default="2022-01", pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


class PreviewInvoice(BaseModel):
    amount: float = Field(gt=0, le=10_000_000)
    issue_date: date
    due_date: date
    payment_method: Literal["boleto", "pix", "card", "transfer"] = "boleto"

    @model_validator(mode="after")
    def _due_after_issue(self) -> "PreviewInvoice":
        if self.due_date < self.issue_date:
            raise ValueError("due_date must not be before issue_date")
        if (self.due_date - self.issue_date).days > 365:
            raise ValueError("the term must be at most 365 days")
        return self


class PastInvoice(BaseModel):
    amount: float = Field(gt=0, le=10_000_000)
    days_late: int = Field(ge=0, le=365)
    defaulted: bool = False


class PreviewHistory(BaseModel):
    invoices: list[PastInvoice] = Field(default_factory=list, max_length=MAX_PAST_INVOICES)
    contacts: int = Field(default=0, ge=0, le=200)
    replies: int = Field(default=0, ge=0, le=200)
    agreements: int = Field(default=0, ge=0, le=20)
    broken_agreements: int = Field(default=0, ge=0, le=20)

    @model_validator(mode="after")
    def _counts_fit(self) -> "PreviewHistory":
        if self.replies > self.contacts:
            raise ValueError("replies cannot exceed contacts")
        if self.broken_agreements > self.agreements:
            raise ValueError("broken_agreements cannot exceed agreements")
        return self


class PreviewRequest(BaseModel):
    task: Task = TASK
    customer: PreviewCustomer = Field(default_factory=PreviewCustomer)
    invoice: PreviewInvoice
    history: PreviewHistory = Field(default_factory=PreviewHistory)


def preview_tables(request: PreviewRequest) -> dict[str, pd.DataFrame]:
    """The form as the four tables ingestion produces, already in their anonymized shape."""
    c, inv, h = request.customer, request.invoice, request.history
    term = timedelta(days=(inv.due_date - inv.issue_date).days)

    customers = pd.DataFrame(
        [
            {
                "customer_id": CUSTOMER_ID,
                "state": c.state,
                "signup_date": c.customer_since,
                "segment": c.segment,
                "size_tier": c.size_tier,
                "credit_limit": c.credit_limit,
                "preferred_channel": c.preferred_channel,
                "opt_out": c.opt_out,
            }
        ]
    )

    rows = []
    n = len(h.invoices)
    for k, past in enumerate(h.invoices):
        issue = inv.issue_date - timedelta(days=CADENCE_DAYS * (n - k))
        due = issue + term
        paid = None if past.defaulted else due + timedelta(days=past.days_late)
        late = "paid_late" if past.days_late > 0 else "paid"
        status = "defaulted" if past.defaulted else late
        rows.append(
            {
                "invoice_id": f"inv_past_{k:02d}",
                "customer_id": CUSTOMER_ID,
                "amount": past.amount,
                "issue_date": issue,
                "due_date": due,
                "payment_date": paid,
                "payment_method": inv.payment_method,
                "days_late": past.days_late,
                "status": status,
            }
        )
    rows.append(
        {
            "invoice_id": INVOICE_ID,
            "customer_id": CUSTOMER_ID,
            "amount": inv.amount,
            "issue_date": inv.issue_date,
            "due_date": inv.due_date,
            "payment_date": None,
            "payment_method": inv.payment_method,
            "days_late": 0,
            "status": "open",
        }
    )
    invoices = pd.DataFrame(rows)

    # Contacts and agreements are placed before the reference date, where the features look:
    # the due date for propensity, the issue date for default.
    reference = inv.issue_date if request.task == "default" else inv.due_date
    start = inv.issue_date - timedelta(days=CADENCE_DAYS * max(n, 1))
    span_days = max((reference - start).days - 1, 1)

    def spread(count: int) -> list[pd.Timestamp]:
        return [
            pd.Timestamp(start) + pd.Timedelta(days=span_days * (i + 1) / (count + 1))
            for i in range(count)
        ]

    events = pd.DataFrame(
        [
            {
                "event_id": f"evt_{i:03d}",
                "invoice_id": INVOICE_ID,
                "customer_id": CUSTOMER_ID,
                "event_time": when,
                "channel": c.preferred_channel,
                "kind": "collection",
                "delinquency_stage": "pre_due",
                "outcome": "replied" if i < h.replies else "no_answer",
                "contact_cost": CONTACT_COST[c.preferred_channel],
            }
            for i, when in enumerate(spread(h.contacts))
        ],
        columns=[
            "event_id",
            "invoice_id",
            "customer_id",
            "event_time",
            "channel",
            "kind",
            "delinquency_stage",
            "outcome",
            "contact_cost",
        ],
    )
    agreements = pd.DataFrame(
        [
            {
                "agreement_id": f"agr_{i:02d}",
                "customer_id": CUSTOMER_ID,
                "invoice_id": INVOICE_ID,
                "agreement_date": when.date(),
                "agreement_amount": inv.amount,
                "installments": 2,
                "status": "broken" if i < h.broken_agreements else "fulfilled",
            }
            for i, when in enumerate(spread(h.agreements))
        ],
        columns=[
            "agreement_id",
            "customer_id",
            "invoice_id",
            "agreement_date",
            "agreement_amount",
            "installments",
            "status",
        ],
    )
    tables = {
        "customers": customers,
        "invoices": invoices,
        "collection_events": events,
        "agreements": agreements,
    }
    # An empty table infers `object` ids, and merge_asof refuses to join that with the
    # string ids of a filled one.
    for table in tables.values():
        for key in ("customer_id", "invoice_id"):
            if key in table.columns:
                table[key] = table[key].astype(str)
    return tables


def preview_features(request: PreviewRequest) -> pd.DataFrame:
    features = build_features(request.task, preview_tables(request), labelled=False)
    return features[features["invoice_id"] == INVOICE_ID].reset_index(drop=True)


def _plain(value: Any) -> Any:
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        return None if np.isnan(value) else round(float(value), 4)
    if isinstance(value, pd.Timestamp):
        return value.date().isoformat()
    return value


def _encoded(pipeline, row: pd.DataFrame) -> tuple[list[dict], np.ndarray] | None:
    """The vector the preprocessor hands the model, each column traced to its feature."""
    steps = getattr(pipeline, "named_steps", {})
    preprocess = steps.get("preprocess")
    if preprocess is None or not hasattr(preprocess, "transformers_"):
        return None
    vector = np.asarray(preprocess.transform(row), dtype=float)[0]
    columns: list[dict] = []
    for name, transformer, source in preprocess.transformers_:
        if name == "remainder" or transformer == "drop":
            continue
        source = list(source)
        if name == "cat":
            encoder = transformer.named_steps["onehot"]
            for feature, categories in zip(source, encoder.categories_, strict=True):
                for category in categories:
                    columns.append(
                        {"feature": feature, "kind": "onehot", "category": _plain(category)}
                    )
        else:
            kind = "numeric" if name == "num" else "boolean"
            columns.extend({"feature": feature, "kind": kind} for feature in source)
    if len(columns) != len(vector):
        return None
    for column, value in zip(columns, vector, strict=True):
        column["value"] = round(float(value), 4)
    return columns, vector


def _contributions(pipeline, columns: list[dict], vector: np.ndarray) -> dict | None:
    """What each feature pushed the score by, summed back over its encoded columns."""
    model = pipeline.named_steps.get("model")
    if model is None:
        return None
    values, base, method = _native_tree_shap(model, vector)
    if values is not None:
        return _summed(columns, values, base, method)
    try:
        import shap

        explainer = shap.TreeExplainer(model)
        raw = np.asarray(explainer.shap_values(vector.reshape(1, -1)))
        expected = np.asarray(explainer.expected_value, dtype=float).reshape(-1)
        if raw.ndim == 3:  # one matrix per class: keep the positive class
            raw = raw[..., -1] if raw.shape[-1] == 2 else raw[0]
        values = raw.reshape(-1)
        base = float(expected[-1])
        method = "SHAP (TreeExplainer)"
    except Exception:
        values = None
    if values is None and hasattr(model, "coef_"):
        # A linear model on standardized inputs: coefficient × value is the exact push
        # away from the average customer for numeric columns.
        values = np.asarray(model.coef_, dtype=float).reshape(-1) * vector
        method = "coeficiente × valor"
    if values is None:
        return None
    return _summed(columns, values, base, method)


def _native_tree_shap(model, vector: np.ndarray) -> tuple[np.ndarray | None, float | None, str]:
    """TreeSHAP from the booster itself. The image leaves the `shap` package out (numba and
    llvmlite are large), and XGBoost and LightGBM compute the same values natively; the last
    column is the starting point, in log-odds."""
    row = vector.reshape(1, -1)
    try:
        if hasattr(model, "get_booster"):
            import xgboost

            raw = model.get_booster().predict(xgboost.DMatrix(row), pred_contribs=True)
            raw = np.asarray(raw, dtype=float).reshape(-1)
            return raw[:-1], float(raw[-1]), "SHAP (TreeSHAP do XGBoost)"
        if hasattr(model, "booster_"):
            raw = np.asarray(model.predict(row, pred_contrib=True), dtype=float).reshape(-1)
            return raw[:-1], float(raw[-1]), "SHAP (TreeSHAP do LightGBM)"
    except Exception:  # the caller falls back to the shap package, then to coefficients
        logger.debug("native TreeSHAP failed", exc_info=True)
    return None, None, ""


def _summed(
    columns: list[dict], values: np.ndarray, base: float | None, method: str
) -> dict | None:
    if len(values) != len(columns):
        return None
    totals: dict[str, float] = {}
    for column, value in zip(columns, values, strict=True):
        totals[column["feature"]] = totals.get(column["feature"], 0.0) + float(value)
    items = [
        {"feature": feature, "label": FEATURE_INFO.get(feature, (feature,))[0], "value": v}
        for feature, v in totals.items()
    ]
    items.sort(key=lambda item: abs(item["value"]), reverse=True)
    for item in items:
        item["value"] = round(item["value"], 4)
    return {"method": method, "items": items, "base": base, "total": float(values.sum())}


def _scale(contributions: dict | None, probability: float) -> None:
    """Name the unit the contributions add up in, by checking which one reproduces `probability`.

    Boosted trees explain the log-odds, forests the probability itself. The page converts
    the starting point into a probability only when the arithmetic closes.
    """
    if not contributions or contributions["base"] is None:
        if contributions:
            contributions["unit"] = None
        return
    end = contributions["base"] + contributions.pop("total")
    as_probability = 1.0 / (1.0 + np.exp(-end))
    if abs(as_probability - probability) < 1e-3:
        contributions["unit"] = "log-odds"
        contributions["base_probability"] = round(1.0 / (1.0 + np.exp(-contributions["base"])), 4)
    elif abs(end - probability) < 1e-3:
        contributions["unit"] = "probability"
        contributions["base_probability"] = round(contributions["base"], 4)
    else:
        contributions["unit"] = None
    contributions["base"] = round(contributions["base"], 4)


def explain_row(bundle: dict[str, Any], row: pd.DataFrame, task: Task = TASK) -> dict[str, Any]:
    """Every stage the published pipeline runs on one feature row (a one-row frame)."""
    row = row.reset_index(drop=True)
    wanted = dict.fromkeys((*PASSTHROUGH, *bundle["features"]))
    columns = [c for c in wanted if c in row.columns]
    ranked = rank(bundle, row[columns], task)
    derived_here = DERIVED_BY_TASK.get(task, {})
    probability = ranked.results[0].probability

    model_features = [c for c in bundle["features"] if c not in NON_FEATURES]
    feature_rows = []
    for name in model_features:
        label, group, derived = FEATURE_INFO.get(name, (name, "outro", None))
        derived = derived_here.get(name, derived)
        feature_rows.append(
            {
                "name": name,
                "label": label,
                "group": group,
                "value": _plain(row.at[0, name]) if name in row.columns else None,
                "derived": derived,
            }
        )

    encoded = _encoded(bundle["pipeline"], row[columns])
    contributions = _contributions(bundle["pipeline"], *encoded) if encoded else None
    if contributions and "total" in contributions:
        _scale(contributions, probability)

    return {
        "task": task,
        "model": ranked.model,
        "threshold": ranked.threshold,
        "probability": probability,
        "decision": ranked.results[0].decision,
        "features": feature_rows,
        "encoded": encoded[0] if encoded else None,
        "contributions": contributions,
        "counts": {
            "features": len(model_features),
            "encoded": len(encoded[0]) if encoded else None,
        },
    }


def book_ranking(bundle: dict[str, Any], as_of: date | None = None, task: Task = TASK) -> list:
    """Today's demo book ranked by `bundle`. For propensity, the overdue invoices `/queue`
    shows; for default, the open invoices not yet due."""
    load = upcoming_book if task == "default" else demo_book
    _, book = load(as_of or date.today())
    wanted = dict.fromkeys((*PASSTHROUGH, *bundle["features"]))
    columns = [c for c in wanted if c in book.columns]
    return rank(bundle, book[columns], task).results


def book_scores(
    bundle: dict[str, Any], as_of: date | None = None, task: Task = TASK
) -> dict[str, float]:
    """Today's demo book scored by `bundle`, by invoice id."""
    return {r.invoice_id: r.probability for r in book_ranking(bundle, as_of, task)}


def preview(bundle: dict[str, Any], request: PreviewRequest) -> dict[str, Any]:
    result = explain_row(bundle, preview_features(request), request.task)
    # Where it would land among today's book, ranked by the same model: the highest
    # probability comes first, which is the likeliest payer or the likeliest default.
    scores = list(book_scores(bundle, task=request.task).values())
    position = 1 + sum(score > result["probability"] for score in scores)
    result["queue"] = {"position": position, "total": len(scores) + 1}
    result["counts"]["past_invoices"] = len(request.history.invoices)
    return result


def create_preview_router(registry: "ModelRegistry") -> APIRouter:
    router = APIRouter()

    @router.post("/preview")
    def preview_endpoint(request: PreviewRequest) -> dict[str, Any]:
        """Score one receivable described in the form and return every stage of the model."""
        bundle = registry.get(request.task)
        try:
            return preview(bundle, request)
        except InvalidBatch as error:
            raise HTTPException(status_code=500, detail=str(error)) from error

    return router
