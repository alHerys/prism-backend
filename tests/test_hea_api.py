import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.modules.hea.contracts.commands import (
    ConfirmPreferencesCommand,
    ConfirmReviewCommand,
    CreateNamedResource,
    EvaluateCommand,
    SavePreferencesCommand,
    SaveReviewCommand,
)
from app.modules.hea.contracts.ports import FormA5Extractor


class FakeA5Extractor:
    """Test-only contract double. No PDF parsing, network or internal document."""

    def __init__(self, factory):
        self.factory = factory

    async def extract(self, *, document_id: str, pdf_content: bytes):
        assert pdf_content == b"independent synthetic test content"
        return self.factory(document_id)


@pytest.fixture
def api_flow(payload_factory, session_for):
    app = create_app(Settings(_env_file=None, api_docs_enabled=True))
    with TestClient(app) as client:
        session_for(client)
        p_response = client.post(
            "/api/hea/procurements", json={"name": "Synthetic procurement"}
        )
        assert p_response.status_code == 201
        p = p_response.json()["procurement_id"]
        v_response = client.post(
            f"/api/hea/procurements/{p}/vendors", json={"name": "Synthetic vendor"}
        )
        assert v_response.status_code == 201
        v = v_response.json()["vendor_id"]
        service = app.state.hea_service
        reference = service.allocate_document(p, v)
        extractor: FormA5Extractor = FakeA5Extractor(payload_factory)
        payload = asyncio.run(
            extractor.extract(
                document_id=reference.source_document_id,
                pdf_content=b"independent synthetic test content",
            )
        )
        service.register_candidate(p, reference.source_document_id, payload)
        yield client, service, p, v, reference.source_document_id


def preference_body(barang="0.4", jasa="0.1", revision=0):
    return {
        "expected_revision": revision,
        "values": {"preferensi_barang": barang, "preferensi_jasa": jasa},
    }


def evaluation_body(d, revision=1, pref_revision=1):
    return {
        "expected_preferences_revision": pref_revision,
        "documents": [{"document_id": d, "expected_revision": revision}],
    }


def ready(client, p, d):
    assert (
        client.put(
            f"/api/hea/procurements/{p}/preferences", json=preference_body()
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/hea/procurements/{p}/preferences/confirm",
            json={"expected_revision": 1},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/hea/procurements/{p}/documents/{d}/confirm",
            json={"expected_revision": 1, "verified_issue_ids": []},
        ).status_code
        == 200
    )


def test_full_http_flow_preserves_decimal_strings_source_and_old_results(api_flow):
    client, _, p, v, d = api_flow
    review_url = f"/api/hea/procurements/{p}/documents/{d}/review"
    response = client.get(review_url)
    assert response.status_code == 200
    initial = response.json()
    record = initial["record"]
    assert record["review_status"] == "REVIEW_REQUIRED"
    assert record["values"]["hpb"] == "120.00"
    assert record["candidate"]["payload"]["hpb"]["source"]["document_id"] == d
    assert initial["validation_issues"] == []
    ready(client, p, d)
    response = client.post(
        f"/api/hea/procurements/{p}/evaluations", json=evaluation_body(d)
    )
    assert response.status_code == 201
    old = response.json()
    assert old["result"]["status"] == "COMPLETE"
    result = old["result"]["leaderboard"][0]
    assert result["rank"] == 1 and result["tied"] is False
    assert result["calculation"]["hea"] == "307"
    assert result["calculation"]["hea_display"] == "307"
    assert result["calculation"]["form"]["hpb"] == "120.00"
    assert result["calculation"]["form"]["vendor_id"] == v
    assert result["calculation"]["preferences"]["preferensi_barang"] == "0.4"
    assert result["calculation"]["policy"]["policy_id"] == "hea-sample-v1"
    assert result["calculation"]["policy"]["min_tkdn_barang"] == "0.25"
    values = {**record["values"], "knb": "8"}
    saved = client.put(review_url, json={"expected_revision": 1, "values": values})
    assert saved.status_code == 200
    assert saved.json()["record"]["review_status"] == "REVIEW_REQUIRED"
    assert saved.json()["record"]["history"][1]["corrections"] == [
        {"field": "knb", "before": "7", "after": "8"}
    ]
    assert (
        client.post(
            f"/api/hea/procurements/{p}/documents/{d}/confirm",
            json={"expected_revision": 2, "verified_issue_ids": []},
        ).status_code
        == 200
    )
    new = client.post(
        f"/api/hea/procurements/{p}/evaluations", json=evaluation_body(d, revision=2)
    )
    assert new.json()["result"]["leaderboard"][0]["calculation"]["hea"] == "308"
    old_url = f"/api/hea/procurements/{p}/evaluations/{old['result']['evaluation_id']}"
    assert client.get(old_url).json() == old
    overview = client.get(f"/api/hea/procurements/{p}").json()
    assert overview["documents"][0]["revision"] == 2
    assert overview["documents"][0]["candidate_available"] is True
    assert len(overview["evaluations"]) == 2


def test_unconfirmed_preferences_block_and_unconfirmed_document_is_excluded(api_flow):
    client, _, p, _, d = api_flow
    url = f"/api/hea/procurements/{p}/evaluations"
    absent = client.post(url, json=evaluation_body(d, pref_revision=0))
    assert absent.status_code == 409
    assert absent.json()["error"]["code"] == "PREFERENCES_REQUIRED"
    client.put(f"/api/hea/procurements/{p}/preferences", json=preference_body())
    assert (
        client.post(url, json=evaluation_body(d)).json()["error"]["code"]
        == "PREFERENCE_CONFIRMATION_REQUIRED"
    )
    client.post(
        f"/api/hea/procurements/{p}/preferences/confirm", json={"expected_revision": 1}
    )
    response = client.post(url, json=evaluation_body(d))
    assert response.status_code == 201
    assert response.json()["result"]["status"] == "NO_VALID_VENDORS"
    assert response.json()["result"]["leaderboard"] == []
    assert response.json()["result"]["excluded_vendors"][0]["issues"] == [
        {"code": "CONFIRMATION_REQUIRED", "field": "review_status"}
    ]


def test_api_partial_explicit_selection_and_duplicate_vendor(api_flow, payload_factory):
    client, service, p, v, d = api_flow
    ready(client, p, d)
    alternate = service.allocate_document(p, v)
    service.register_candidate(
        p, alternate.source_document_id, payload_factory(alternate.source_document_id)
    )
    other_v = service.create_vendor(p, "Other")
    other = service.allocate_document(p, other_v.vendor_id)
    service.register_candidate(
        p, other.source_document_id, payload_factory(other.source_document_id)
    )
    body = evaluation_body(d)
    body["documents"].append(
        {"document_id": other.source_document_id, "expected_revision": 1}
    )
    response = client.post(f"/api/hea/procurements/{p}/evaluations", json=body)
    assert response.status_code == 201
    assert response.json()["result"]["status"] == "PARTIAL"
    assert (
        response.json()["result"]["leaderboard"][0]["calculation"]["form"][
            "source_document_id"
        ]
        == d
    )
    body["documents"][1]["document_id"] = alternate.source_document_id
    rejected = client.post(f"/api/hea/procurements/{p}/evaluations", json=body)
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "DUPLICATE_VENDOR"


def test_api_ambiguous_missing_and_warning_confirmation(api_flow, payload_factory):
    client, service, p, v, _ = api_flow
    d = service.allocate_document(p, v).source_document_id
    service.register_candidate(
        p,
        d,
        payload_factory(
            d,
            hpb={"extraction_status": "AMBIGUOUS"},
            knb={"extraction_status": "MISSING", "normalized_value": None},
        ),
        subtotal_sources=(None,),
    )
    url = f"/api/hea/procurements/{p}/documents/{d}"
    review = client.get(url + "/review").json()
    assert review["record"]["values"]["knb"] is None
    assert review["validation_issues"] == [
        {"code": "REQUIRED_FIELD_MISSING", "field": "knb"}
    ]
    ids = [n["issue_id"] for n in review["record"]["notices"]]
    assert (
        client.post(
            url + "/confirm", json={"expected_revision": 1, "verified_issue_ids": ids}
        ).status_code
        == 422
    )
    values = {**review["record"]["values"], "knb": "0"}
    assert (
        client.put(
            url + "/review", json={"expected_revision": 1, "values": values}
        ).status_code
        == 200
    )
    assert (
        client.post(
            url + "/confirm", json={"expected_revision": 2, "verified_issue_ids": []}
        ).json()["error"]["code"]
        == "REVIEW_VERIFICATION_REQUIRED"
    )
    confirmed = client.post(
        url + "/confirm", json={"expected_revision": 2, "verified_issue_ids": ids}
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["record"]["verified_issue_ids"] == ids


@pytest.mark.parametrize("bad", [120, 120.0, True, "NaN", "Infinity", "1_000", " 120 "])
def test_numeric_json_or_non_decimal_input_is_rejected_without_reflection(
    api_flow, bad, caplog
):
    client, _, p, _, d = api_flow
    url = f"/api/hea/procurements/{p}/documents/{d}/review"
    values = client.get(url).json()["record"]["values"]
    values["hpb"] = bad
    response = client.put(url, json={"expected_revision": 1, "values": values})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "REQUEST_VALIDATION_FAILED"
    assert all(set(i) == {"code", "field"} for i in error["issues"])
    assert "input" not in response.text and "ctx" not in response.text
    assert client.get(url).json()["record"]["revision"] == 1
    assert "Fictional evidence" not in caplog.text


@pytest.mark.parametrize(
    "extra",
    [
        "review_status",
        "confirmation_status",
        "vendor_id",
        "source_document_id",
        "payload",
        "procurement_id",
    ],
)
def test_no_authoritative_fields_can_be_injected(api_flow, extra):
    client, _, p, _, d = api_flow
    response = client.post(
        f"/api/hea/procurements/{p}/documents/{d}/confirm",
        json={"expected_revision": 1, "verified_issue_ids": [], extra: "CONFIRMED"},
    )
    assert response.status_code == 422
    assert (
        client.get(f"/api/hea/procurements/{p}/documents/{d}/review").json()["record"][
            "review_status"
        ]
        == "REVIEW_REQUIRED"
    )


@pytest.mark.parametrize("revision", [True, 1.0, "1", 0, -1])
def test_revision_is_strict_positive_integer(api_flow, revision):
    client, _, p, _, d = api_flow
    response = client.post(
        f"/api/hea/procurements/{p}/documents/{d}/confirm",
        json={"expected_revision": revision, "verified_issue_ids": []},
    )
    assert response.status_code == 422


def test_stale_edit_returns_safe_conflict(api_flow):
    client, _, p, _, d = api_flow
    url = f"/api/hea/procurements/{p}/documents/{d}/review"
    values = client.get(url).json()["record"]["values"]
    client.put(url, json={"expected_revision": 1, "values": {**values, "knb": "8"}})
    response = client.put(
        url, json={"expected_revision": 1, "values": {**values, "knb": "9"}}
    )
    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "code": "REVIEW_REVISION_CONFLICT",
            "message": "Review revision has changed.",
            "issues": [],
        }
    }
    assert client.get(url).json()["record"]["values"]["knb"] == "8"


def test_financial_error_does_not_reflect_rejected_amount(api_flow):
    client, _, p, _, d = api_flow
    url = f"/api/hea/procurements/{p}/documents/{d}/review"
    values = client.get(url).json()["record"]["values"]
    response = client.put(
        url,
        json={"expected_revision": 1, "values": {**values, "hpb": "-987654321.123"}},
    )
    assert response.status_code == 422
    assert "987654321" not in response.text
    assert response.json()["error"]["issues"] == [
        {"code": "NEGATIVE_AMOUNT_PROVISIONAL", "field": "hpb"}
    ]


def test_unknown_field_and_malformed_json_are_sanitized(api_flow):
    client, _, p, _, _ = api_flow
    response = client.post(
        "/api/hea/procurements",
        json={"name": "Okay", "secret-payload-key": "secret-value"},
    )
    assert response.status_code == 422
    assert "secret" not in response.text
    response = client.put(
        f"/api/hea/procurements/{p}/preferences",
        content='{"private-data":',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert "private-data" not in response.text


def test_foreign_resources_and_missing_ingress_endpoint(api_flow):
    client, service, p, _, d = api_flow
    other = service.create_procurement("Other").procurement_id
    assert (
        client.get(f"/api/hea/procurements/{other}/documents/{d}/review").status_code
        == 404
    )
    response = client.post(
        f"/api/hea/procurements/{p}/documents/{d}/candidate", json={}
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert client.get(f"/api/hea/procurements/{uuid4()}").status_code == 404


def test_app_instances_do_not_share_state(api_flow, session_for):
    _, _, p, _, _ = api_flow
    with TestClient(create_app(Settings(_env_file=None))) as other:
        session_for(other)
        assert other.get(f"/api/hea/procurements/{p}").status_code == 404


@pytest.mark.parametrize("method", ["GET", "POST", "PUT"])
def test_cors_allows_only_required_methods(method, session_for):
    with TestClient(create_app(Settings(_env_file=None))) as client:
        session_for(client)
        response = client.options(
            "/api/hea/procurements",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": "Content-Type",
            },
        )
    assert response.status_code == 200
    assert response.headers["access-control-allow-methods"] == "GET, POST, PUT"
    assert "access-control-allow-credentials" not in response.headers


@pytest.mark.parametrize(
    "method,header", [("DELETE", "Content-Type"), ("POST", "Authorization")]
)
def test_cors_rejects_unneeded_methods_and_headers(method, header, session_for):
    with TestClient(create_app(Settings(_env_file=None))) as client:
        session_for(client)
        response = client.options(
            "/api/hea/procurements",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": header,
            },
        )
    assert response.status_code == 400


def test_openapi_contains_contracts_and_no_upload_or_candidate_endpoint(api_flow):
    client, _, _, _, _ = api_flow
    schema = client.get("/api/openapi.json").json()
    hea_paths = {
        path
        for path in schema["paths"]
        # The in-memory baseline routes; the stored HEA lists are tested apart.
        if path.startswith("/api/hea/procurements") or path == "/api/health"
    }
    assert len(hea_paths) == 11  # health + ten HEA paths including extraction
    assert "ConfirmReviewCommand" in schema["components"]["schemas"]
    for operations in schema["paths"].values():
        for operation in operations.values():
            if "422" in operation["responses"]:
                assert operation["responses"]["422"]["content"]["application/json"][
                    "schema"
                ]["$ref"].endswith("/ErrorResponse")
    assert all(
        "upload" not in path and "candidate" not in path for path in schema["paths"]
    )


def test_documented_synthetic_requests_satisfy_public_contracts():
    examples = json.loads(
        (Path(__file__).parents[1] / "examples/hea_review_requests.json").read_text()
    )
    models = {
        "create_procurement": CreateNamedResource,
        "create_vendor": CreateNamedResource,
        "save_review": SaveReviewCommand,
        "confirm_review_without_notices": ConfirmReviewCommand,
        "save_preferences": SavePreferencesCommand,
        "confirm_preferences": ConfirmPreferencesCommand,
        "evaluate": EvaluateCommand,
    }
    extract = examples.pop("extract_uploaded_form_a5")
    assert extract["method"] == "POST" and extract["body"] is None
    assert extract["path"] == (
        "/api/hea/procurements/PROCUREMENT_UUID/documents/UPLOADED_FORM_A5_UUID/extract"
    )
    assert "REVIEW_REQUIRED" in extract["requires"]
    assert examples.keys() == models.keys()
    for name, model in models.items():
        model.model_validate(examples[name])
