import numpy as np
import pytest
from fastapi.testclient import TestClient
from sklearn.pipeline import Pipeline

from collection.agents.responsive import TemplateResponder
from collection.api.app import Loaded, ModelRegistry, create_app
from collection.api.chat import ChatService
from collection.api.pages import ACK_COOKIE
from collection.api.preview import (
    FEATURE_INFO,
    INVOICE_ID,
    PreviewRequest,
    preview_features,
)
from collection.channels.web import ChatChannel
from collection.data.anonymize import anonymize
from collection.data.sources.synthetic import CONTACT_COST
from collection.features.build import build_splits
from collection.features.preprocess import NON_FEATURES, build_preprocessor

xgboost = pytest.importorskip("xgboost")
pytest.importorskip("shap")

REQUEST = {
    "customer": {
        "credit_limit": 20000,
        "customer_since": "2021-05",
        "preferred_channel": "whatsapp",
    },
    "invoice": {"amount": 3200, "issue_date": "2026-11-01", "due_date": "2026-12-01"},
    "history": {
        "invoices": [
            {"amount": 3000, "days_late": 0},
            {"amount": 2800, "days_late": 12},
            {"amount": 3100, "days_late": 3},
        ],
        "contacts": 4,
        "replies": 3,
        "agreements": 1,
        "broken_agreements": 0,
    },
}


def _champion(task, dataset, tenant_id):
    splits = build_splits(task, anonymize(dataset, tenant=tenant_id))
    x = splits.train.drop(columns=[splits.target])
    pipeline = Pipeline(
        [
            ("preprocess", build_preprocessor(splits)),
            ("model", xgboost.XGBClassifier(n_estimators=25, max_depth=3, random_state=0)),
        ]
    ).fit(x, splits.train[splits.target])
    return {
        "pipeline": pipeline,
        "threshold": 0.4,
        "target": splits.target,
        "task": task,
        "source": "test",
        "champion": f"xgboost_{task}_test",
        "features": list(x.columns),
    }


@pytest.fixture(scope="module")
def bundle(dataset, tenant_id):
    """A real, small champion: the same preprocessor and feature list training publishes."""
    return _champion("propensity", dataset, tenant_id)


@pytest.fixture(scope="module")
def default_bundle(dataset, tenant_id):
    return _champion("default", dataset, tenant_id)


def _client(index, registry: ModelRegistry) -> TestClient:
    channel = ChatChannel(retriever=index, responder=TemplateResponder())
    return TestClient(create_app(registry=registry, chat=ChatService(channel=channel)))


@pytest.fixture(scope="module")
def client(index, bundle, default_bundle):
    loaded = {"propensity": bundle, "default": default_bundle}
    with _client(index, ModelRegistry(loader=lambda: loaded)) as http:
        yield http


def test_the_form_becomes_the_features_training_would_compute():
    row = preview_features(PreviewRequest.model_validate(REQUEST)).iloc[0]
    assert row["invoice_id"] == INVOICE_ID
    assert row["amount_to_limit_ratio"] == pytest.approx(3200 / 20000)
    assert row["term_days"] == 30
    assert row["hist_invoice_count"] == 3
    assert row["hist_avg_days_late"] == pytest.approx(5.0)
    assert row["hist_max_days_late"] == 12
    assert row["hist_late_rate"] == pytest.approx(2 / 3)
    assert row["hist_default_rate"] == 0
    assert row["hist_contact_count"] == 4
    assert row["hist_response_rate"] == pytest.approx(0.75)
    assert row["hist_contact_cost"] == pytest.approx(4 * CONTACT_COST["whatsapp"])
    assert row["hist_agreement_count"] == 1


def test_a_customer_with_no_history_still_gets_features():
    """Empty contact and agreement tables used to fail the merge on mismatched id dtypes."""
    request = PreviewRequest.model_validate({"invoice": REQUEST["invoice"]})
    row = preview_features(request).iloc[0]
    assert row["hist_invoice_count"] == 0
    assert row["hist_contact_count"] == 0


def test_the_preview_scores_with_the_published_pipeline(client, bundle):
    body = client.post("/preview", json=REQUEST).json()
    row = preview_features(PreviewRequest.model_validate(REQUEST))
    expected = bundle["pipeline"].predict_proba(row[bundle["features"]])[0, 1]
    assert body["probability"] == pytest.approx(expected, abs=1e-6)
    assert body["decision"] == (body["probability"] >= bundle["threshold"])
    assert body["model"] == "xgboost_propensity_test"
    model_features = [c for c in bundle["features"] if c not in NON_FEATURES]
    assert [f["name"] for f in body["features"]] == model_features
    assert all(f["name"] in FEATURE_INFO for f in body["features"])


def test_the_contributions_add_up_to_the_probability(client):
    body = client.post("/preview", json=REQUEST).json()
    c = body["contributions"]
    assert c["method"].startswith("SHAP")
    assert c["unit"] == "log-odds"
    logit = c["base"] + sum(item["value"] for item in c["items"])
    assert 1 / (1 + np.exp(-logit)) == pytest.approx(body["probability"], abs=1e-3)
    names = [item["feature"] for item in c["items"]]
    assert len(names) == len(set(names)), "one-hot columns are summed back into their feature"


def test_the_encoded_vector_lights_one_column_per_category(client):
    body = client.post("/preview", json=REQUEST).json()
    assert len(body["encoded"]) == body["counts"]["encoded"]
    segment = [e for e in body["encoded"] if e["feature"] == "segment"]
    assert segment and all(e["kind"] == "onehot" for e in segment)
    assert [e["category"] for e in segment if e["value"] == 1] == ["retail"]


def test_the_preview_says_where_it_would_sit_in_the_queue(client):
    queue = client.post("/preview", json=REQUEST).json()["queue"]
    assert 1 <= queue["position"] <= queue["total"]


@pytest.mark.parametrize(
    "change",
    [
        {"invoice": {"amount": 100, "issue_date": "2026-12-01", "due_date": "2026-11-01"}},
        {"history": {"contacts": 1, "replies": 2}},
        {"history": {"agreements": 0, "broken_agreements": 1}},
        {"history": {"invoices": [{"amount": 10, "days_late": 0}] * 25}},
    ],
)
def test_impossible_inputs_are_refused(client, change):
    assert client.post("/preview", json={**REQUEST, **change}).status_code == 422


def test_the_preview_says_when_nothing_is_trained(index):
    with _client(index, ModelRegistry(loader=lambda: Loaded({}))) as http:
        assert http.post("/preview", json=REQUEST).status_code == 404


def test_the_page_is_gated_and_wired_to_the_endpoint(client):
    client.cookies.clear()
    assert client.get("/app/modelo", follow_redirects=False).status_code == 303
    client.cookies.set(ACK_COOKIE, "1")
    page = client.get("/app/modelo").text
    assert 'fetch("/preview"' in page
    assert "Nenhum modelo treinado ainda" in page
    # The result stays on screen while the form is edited, on a phone as on a wide screen.
    assert 'id="live"' in page and 'aria-label="Resultado ao vivo"' in page
    assert 'href="/app/modelo"' in client.get("/app").text


def test_the_contributions_do_not_need_the_shap_package(client, monkeypatch):
    """The image leaves `shap` out; the booster's own TreeSHAP must still explain the score."""
    import sys

    monkeypatch.setitem(sys.modules, "shap", None)
    c = client.post("/preview", json=REQUEST).json()["contributions"]
    assert c is not None and c["unit"] == "log-odds"
    assert "XGBoost" in c["method"]


DEFAULT_REQUEST = {**REQUEST, "task": "default"}


def test_both_models_take_the_same_feature_columns(bundle, default_bundle):
    """Why one form serves both pages."""
    assert default_bundle["features"] == bundle["features"]


def test_the_default_preview_counts_history_up_to_the_issue_date():
    """The default model scores at issue, so the form's contacts must land before it."""
    row = preview_features(PreviewRequest.model_validate(DEFAULT_REQUEST)).iloc[0]
    assert row["hist_contact_count"] == 4
    assert row["hist_agreement_count"] == 1
    assert row["hist_invoice_count"] == 3
    # Issued 2026-11, customer since 2021-05; propensity would count to the due month, 2026-12.
    assert row["months_since_signup"] == 66


def test_the_default_preview_scores_with_the_default_model(client, default_bundle):
    body = client.post("/preview", json=DEFAULT_REQUEST).json()
    row = preview_features(PreviewRequest.model_validate(DEFAULT_REQUEST))
    expected = default_bundle["pipeline"].predict_proba(row[default_bundle["features"]])[0, 1]
    assert body["task"] == "default"
    assert body["model"] == "xgboost_default_test"
    assert body["probability"] == pytest.approx(expected, abs=1e-6)
    derived = {f["name"]: f["derived"] for f in body["features"]}
    assert derived["hist_contact_count"] == "contagem antes da emissão"
    assert 1 <= body["queue"]["position"] <= body["queue"]["total"]


def test_the_default_book_is_open_invoices_not_yet_due():
    from datetime import date

    import pandas as pd

    from collection.api.queue import upcoming_book

    today = date.today()
    invoices, features = upcoming_book(today)
    assert len(invoices) > 0
    assert (invoices["status"] == "open").all()
    assert (pd.to_datetime(invoices["due_date"]) > pd.Timestamp(today)).all()
    assert set(features["invoice_id"]) == set(invoices["invoice_id"])


def test_the_default_preview_says_when_only_propensity_is_trained(index, bundle):
    with _client(index, ModelRegistry(loader=lambda: {"propensity": bundle})) as http:
        assert http.post("/preview", json=DEFAULT_REQUEST).status_code == 404
        assert http.post("/preview", json=REQUEST).status_code == 200


def test_an_unknown_task_is_refused(client):
    assert client.post("/preview", json={**REQUEST, "task": "churn"}).status_code == 422


def test_the_default_page_is_gated_and_names_its_model(client):
    client.cookies.clear()
    assert client.get("/app/modelo/inadimplencia", follow_redirects=False).status_code == 303
    client.cookies.set(ACK_COOKIE, "1")
    page = client.get("/app/modelo/inadimplencia").text
    assert 'data-task="default"' in page
    assert "Como o modelo de inadimplência decide" in page
    assert '<a href="/app/modelo/inadimplencia" aria-current="page">' in page
    assert "{{" not in page
    propensity = client.get("/app/modelo").text
    assert 'data-task="propensity"' in propensity
    assert '<a href="/app/modelo" aria-current="page">' in propensity
    assert "{{" not in propensity
    assert 'href="/app/modelo/inadimplencia"' in client.get("/app").text
