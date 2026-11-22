"""Synthetic real-parser HTTP workflow; confirmations are SIMULATED test actions."""

from dataclasses import fields, is_dataclass
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError
from test_xlsx_candidates import cell, fixture, item

from app.core.config import Settings
from app.main import create_app
from app.modules.hea.contracts import extraction
from app.modules.price_deviation.api.router import safe_json
from app.modules.price_deviation.contracts.commands import (
    ConfirmReview,
    CreateSession,
    Evaluate,
    Money,
    SaveReview,
    SelectSources,
)

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest.fixture
def http_flow(tmp_path, session_for):
    app = create_app(
        Settings(
            _env_file=None, upload_root=tmp_path / "runtime", api_docs_enabled=True
        )
    )
    with TestClient(app) as client:
        session_for(client)
        p = client.post("/api/hea/procurements", json={"name": "Synthetic PD"}).json()[
            "procurement_id"
        ]
        v = client.post(
            f"/api/hea/procurements/{p}/vendors", json={"name": "Synthetic vendor"}
        ).json()["vendor_id"]
        documents = []
        for role, price in (("OE", "100"), ("VENDOR_BID", "110.000000000000000001")):
            response = client.post(
                f"/api/documents/procurements/{p}",
                params={
                    "role": role,
                    **({"vendor_id": v} if role == "VENDOR_BID" else {}),
                },
                headers={"Content-Type": MIME, "X-Document-Filename": "synthetic.xlsx"},
                content=fixture(
                    item(price_xml=cell("F5", raw=price) + cell("G5", raw="0"))
                ),
            )
            assert response.status_code == 201
            documents.append(response.json()["document_id"])
        prefix = f"/api/price-deviation/procurements/{p}/sessions"
        created = client.post(
            prefix,
            json={
                "vendor_id": v,
                "oe_document_id": documents[0],
                "bid_document_id": documents[1],
            },
        )
        assert created.status_code == 201, created.text
        yield client, app, prefix, created.json()["record"], p, v


def select_http(client, prefix, record):
    runs = record["runs"]
    response = client.put(
        f"{prefix}/{record['session_id']}/selection",
        json={
            "expected_revision": record["revision"],
            "oe_document_id": runs[0]["document_id"],
            "bid_document_id": runs[1]["document_id"],
            "oe_group_id": runs[0]["candidates"]["groups"][0]["group_id"],
            "bid_group_id": runs[1]["candidates"]["groups"][0]["group_id"],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def body(record):
    pairs = []
    for oe, bid in zip(
        record["runs"][0]["candidates"]["components"],
        record["runs"][1]["candidates"]["components"],
        strict=True,
    ):
        pairs.append(
            {
                "oe_component_id": oe["candidate_id"],
                "bid_component_id": bid["candidate_id"],
                "category": oe["category"],
                "values": {
                    "oe_unit_price": oe["unit_price"]["numeric_value"],
                    "bid_unit_price": bid["unit_price"]["numeric_value"],
                },
            }
        )
    return {"expected_revision": record["revision"], "pairs": pairs}


def test_real_http_review_correction_confirmation_evaluation_and_decimal_strings(
    http_flow,
):
    client, app, prefix, record, p, _ = http_flow
    assert record["selection"] is None
    view = select_http(client, prefix, record)
    record = view["record"]
    assert sum(row["unpaired_oe_count"] for row in view["unpaired"]) == 2
    url = f"{prefix}/{record['session_id']}"
    # Source prices are zero for service: evaluator explicitly corrects positive OE.
    command = body(record)
    command["pairs"][1]["values"]["oe_unit_price"] = "100"
    saved = client.put(url + "/review", json=command)
    assert saved.status_code == 200, saved.text
    record = saved.json()["record"]
    before = client.post(
        url + "/evaluations", json={"expected_revision": record["revision"]}
    )
    assert before.status_code == 201
    assert before.json()["status"] == "NO_VALID_COMPONENTS"
    confirmed = client.post(
        url + "/confirm",
        json={
            "expected_revision": record["revision"],
            "selection": record["selection"],
            "pair_ids": [pair["pair_id"] for pair in record["pairs"]],
            "verified_issue_ids": [notice["issue_id"] for notice in record["notices"]]
            + [
                notice["issue_id"]
                for pair in record["pairs"]
                for notice in pair["notices"]
            ],
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    record = confirmed.json()["record"]
    result = client.post(
        url + "/evaluations", json={"expected_revision": record["revision"]}
    )
    assert result.status_code == 201, result.text
    value = result.json()
    assert value["status"] == "COMPLETE"
    assert [c["classification"] for c in value["result"]["calculated"]] == [
        "TIMPANG",
        "NOT_TIMPANG",
    ]
    assert client.get(url + f"/evaluations/{value['evaluation_id']}").json() == value
    # Check every Decimal path, including nested candidate/header/quantity evidence.
    state = app.state.pd_service.get(p, record["session_id"])

    def compare(raw, public):
        if isinstance(raw, Decimal):
            assert type(public) is str and public == str(raw)
        elif is_dataclass(raw):
            for field in fields(raw):
                compare(getattr(raw, field.name), public[field.name])
        elif isinstance(raw, tuple):
            for a, b in zip(raw, public, strict=True):
                compare(a, b)

    compare(state, client.get(url).json()["record"])
    assert safe_json(state) == client.get(url).json()["record"]


@pytest.mark.parametrize(
    "value", [1.1, 1, True, "NaN", "Infinity", "1,000", "x" * 1025]
)
def test_invalid_wire_values_never_enter_review(http_flow, value, caplog):
    client, _, prefix, record, _, _ = http_flow
    record = select_http(client, prefix, record)["record"]
    command = body(record)
    command["pairs"][0]["values"]["oe_unit_price"] = value
    response = client.put(f"{prefix}/{record['session_id']}/review", json=command)
    assert response.status_code == 422
    assert set(response.json()["error"]) == {"code", "message", "issues"}
    assert str(value) not in caplog.text
    assert (
        client.get(f"{prefix}/{record['session_id']}").json()["record"]["revision"]
        == record["revision"]
    )


def test_oversize_money_rejected_before_decimal_construction(monkeypatch):
    def forbidden(*args):
        pytest.fail("Decimal constructor reached before wire length rejection")

    monkeypatch.setattr(extraction, "Decimal", forbidden)
    with pytest.raises(ValidationError):
        TypeAdapter(Money).validate_python("9" * 1025)


def test_pair_count_rejected_before_item_materialization():
    class Poison:
        def __getattribute__(self, name):
            pytest.fail("Oversize pair array item was examined")

    with pytest.raises(ValidationError):
        SaveReview.model_validate(
            {"expected_revision": 1, "pairs": [Poison()] * 20_001}
        )


def test_openapi_pd_routes_bounded_string_contracts_and_no_status_input(http_flow):
    client, _, _, _, _, _ = http_flow
    schema = client.get("/api/openapi.json").json()
    paths = [
        path
        for path in schema["paths"]
        if path.startswith("/api/price-deviation/procurements/")
    ]
    assert len(paths) == 7
    models = schema["components"]["schemas"]
    money = models["PairValues"]["properties"]["oe_unit_price"]["anyOf"][0]
    assert money["type"] == "string" and money["maxLength"] == 1024
    assert models["SaveReview"]["properties"]["pairs"]["maxItems"] == 20_000
    assert models["ReviewedPair"]["additionalProperties"] is False
    assert "review_status" not in models["ReviewedPair"]["properties"]


def test_cross_procurement_session_is_not_visible(http_flow):
    client, _, _, record, _, _ = http_flow
    response = client.get(
        f"/api/price-deviation/procurements/{uuid4()}/sessions/{record['session_id']}"
    )
    assert response.status_code == 404


def test_body_cap_depth_and_invalid_errors_are_safe(http_flow, caplog):
    client, _, prefix, _, _, _ = http_flow
    for content, status in (
        (b" " * (8 * 1024 * 1024 + 1), 413),
        (b"[" * 33 + b"0" + b"]" * 33, 422),
        (b'{"SECRET_SENTINEL": "unterminated', 422),
    ):
        response = client.post(prefix, content=content, headers={"Content-Length": "1"})
        assert response.status_code == status
        assert "SECRET_SENTINEL" not in response.text + caplog.text


def test_owned_sources_groups_revisions_acknowledgements_and_instance_isolation(
    http_flow, session_for
):
    client, app, prefix, initial, p, v = http_flow
    url = f"{prefix}/{initial['session_id']}"
    foreign = client.post(
        f"/api/hea/procurements/{p}/vendors", json={"name": "Other vendor"}
    ).json()["vendor_id"]
    response = client.post(
        prefix,
        json={
            "vendor_id": foreign,
            "oe_document_id": initial["runs"][0]["document_id"],
            "bid_document_id": initial["runs"][1]["document_id"],
        },
    )
    assert response.status_code == 409
    inverted = client.post(
        prefix,
        json={
            "vendor_id": v,
            "oe_document_id": initial["runs"][1]["document_id"],
            "bid_document_id": initial["runs"][0]["document_id"],
        },
    )
    assert inverted.status_code == 409
    selected = select_http(client, prefix, initial)["record"]
    invalid = dict(
        selected["selection"],
        expected_revision=selected["revision"],
        oe_group_id="foreign-group",
    )
    assert client.put(url + "/selection", json=invalid).status_code == 409
    assert client.get(url).json()["record"] == selected
    saved = client.put(url + "/review", json=body(selected)).json()["record"]
    confirmation = {
        "expected_revision": saved["revision"],
        "selection": saved["selection"],
        "pair_ids": [saved["pairs"][0]["pair_id"]] * 2,
        "verified_issue_ids": [],
    }
    assert client.post(url + "/confirm", json=confirmation).status_code == 422
    confirmation["pair_ids"] = []
    confirmation["verified_issue_ids"] = [str(uuid4())]
    assert client.post(url + "/confirm", json=confirmation).status_code == 422
    confirmation["verified_issue_ids"] = []
    confirmation["expected_revision"] = True
    assert client.post(url + "/confirm", json=confirmation).status_code == 422
    assert client.get(url).json()["record"] == saved
    # An independent application cannot see this session or uploaded IDs.
    with TestClient(create_app(Settings(_env_file=None))) as other:
        session_for(other)
        assert other.get(url).status_code == 404
    assert app.state.pd_service.repository.get(initial["session_id"]) is not None


def test_two_vendors_can_share_oe_with_isolated_sessions(http_flow):
    client, _, prefix, initial, p, _ = http_flow
    vendor = client.post(
        f"/api/hea/procurements/{p}/vendors", json={"name": "Second synthetic vendor"}
    ).json()["vendor_id"]
    uploaded = client.post(
        f"/api/documents/procurements/{p}",
        params={"role": "VENDOR_BID", "vendor_id": vendor},
        headers={"Content-Type": MIME, "X-Document-Filename": "second.xlsx"},
        content=fixture(item()),
    ).json()
    response = client.post(
        prefix,
        json={
            "vendor_id": vendor,
            "oe_document_id": initial["runs"][0]["document_id"],
            "bid_document_id": uploaded["document_id"],
        },
    )
    assert response.status_code == 201
    second = response.json()["record"]
    assert second["vendor_id"] != initial["vendor_id"]
    assert second["session_id"] != initial["session_id"]
    assert second["runs"][0]["document_id"] == initial["runs"][0]["document_id"]
    assert client.get(f"{prefix}/{initial['session_id']}").json()["record"] == initial


def test_numeric_literal_capacity_rejects_without_state_mutation(http_flow):
    client, _, prefix, initial, _, _ = http_flow
    url = f"{prefix}/{initial['session_id']}"
    response = client.post(
        url + "/evaluations", content=b'{"expected_revision":' + b"1" * 4301 + b"}"
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "JSON_NUMBER_CAPACITY_EXCEEDED"
    assert client.get(url).json()["record"] == initial


def test_documented_commands_are_bounded_public_intents():
    import json

    examples = json.loads(
        (
            Path(__file__).parents[1] / "examples" / "price_deviation_requests.json"
        ).read_text()
    )
    models = {
        "create_session": CreateSession,
        "select_sources": SelectSources,
        "save_review": SaveReview,
        "confirm_review": ConfirmReview,
        "evaluate": Evaluate,
    }
    assert examples.keys() == models.keys()
    for name, command in examples.items():
        models[name].model_validate(command)


def test_source_cleanup_during_parse_prevents_new_session_publication(
    http_flow, monkeypatch
):
    client, app, prefix, initial, p, v = http_flow
    service = app.state.pd_service
    parser = service.parser.parse

    def cleanup_after_parse(document_id, content):
        result = parser(document_id, content)
        service.documents.cleanup(p, document_id)
        return result

    monkeypatch.setattr(service.parser, "parse", cleanup_after_parse)
    response = client.post(
        prefix,
        json={
            "vendor_id": v,
            "oe_document_id": initial["runs"][0]["document_id"],
            "bid_document_id": initial["runs"][1]["document_id"],
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "DOCUMENT_CONTENT_UNAVAILABLE"
    assert len(service.repository._records) == 1
    existing = client.get(f"{prefix}/{initial['session_id']}").json()
    assert existing["record"] == initial
    assert all(
        source["storage_state"] == "CLEANED"
        for source in existing["source_availability"]
    )
