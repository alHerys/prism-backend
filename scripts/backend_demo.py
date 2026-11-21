"""Repeatable synthetic HTTP demo. Every evaluator action is explicitly SIMULATED."""

import argparse
import hashlib
import json
import sys
import tempfile
import uuid
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.core.config import Settings
from app.main import create_app
from app.modules.accounts.infrastructure.tables import AccountRow
from examples.synthetic_documents import form_a5, workbook

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
SIMULATED = "SIMULATED selection, correction and confirmation; not evaluator approval"


def request(client, method, url, status=200, **kwargs):
    response = getattr(client, method)(url, **kwargs)
    assert response.status_code == status, (
        method,
        url,
        response.status_code,
        response.text,
    )
    return response.json()


def upload(client, procurement, vendor, role, content):
    pdf = role == "FORM_A5"
    parameters = {"role": role}
    if vendor is not None:
        parameters["vendor_id"] = vendor
    metadata = request(
        client,
        "post",
        f"/api/documents/procurements/{procurement}",
        201,
        params=parameters,
        headers={
            "Content-Type": "application/pdf" if pdf else XLSX,
            "X-Document-Filename": "independent-synthetic.pdf"
            if pdf
            else "independent-synthetic.xlsx",
        },
        content=content,
    )
    assert metadata["sha256"] == hashlib.sha256(content).hexdigest()
    return metadata


def demo_hea(client, p, vendors):
    documents, reviews, originals = [], [], []
    for index, (vendor, name) in enumerate(vendors):
        content = form_a5(name, goods=1200 if index == 0 else 2400)
        source = upload(client, p, vendor, "FORM_A5", content)
        url = f"/api/hea/procurements/{p}/documents/{source['document_id']}"
        review = request(client, "post", url + "/extract", 201)["record"]
        assert review["values"]["hpb"] == ("1200" if index == 0 else "2400")
        assert Decimal(review["values"]["tkdn_barang"]) == Decimal("0.8")
        assert review["review_status"] == "REVIEW_REQUIRED"
        if index == 0:
            values = {**review["values"], "knb": "101"}
            original_revision = review["revision"]
            review = request(
                client,
                "put",
                url + "/review",
                json={"expected_revision": original_revision, "values": values},
            )["record"]
            assert (
                request(
                    client,
                    "put",
                    url + "/review",
                    409,
                    json={"expected_revision": original_revision, "values": values},
                )["error"]["code"]
                == "REVIEW_REVISION_CONFLICT"
            )
            assert review["candidate"]["payload"]["knb"]["normalized_value"] == "100"
        documents.append(
            {
                "document_id": source["document_id"],
                "expected_revision": review["revision"],
            }
        )
        reviews.append((url, review))
        originals.append((source, content))
    evaluation = f"/api/hea/procurements/{p}/evaluations"
    command = {"expected_preferences_revision": 0, "documents": documents}
    assert (
        request(client, "post", evaluation, 409, json=command)["error"]["code"]
        == "PREFERENCES_REQUIRED"
    )
    preferences = {"preferensi_barang": "0.25", "preferensi_jasa": "0.075"}
    saved = request(
        client,
        "put",
        f"/api/hea/procurements/{p}/preferences",
        json={"expected_revision": 0, "values": preferences},
    )
    command["expected_preferences_revision"] = saved["revision"]
    assert (
        request(client, "post", evaluation, 409, json=command)["error"]["code"]
        == "PREFERENCE_CONFIRMATION_REQUIRED"
    )
    request(
        client,
        "post",
        f"/api/hea/procurements/{p}/preferences/confirm",
        json={"expected_revision": saved["revision"]},
    )
    unconfirmed = request(client, "post", evaluation, 201, json=command)
    assert unconfirmed["result"]["status"] == "NO_VALID_VENDORS"
    assert len(unconfirmed["result"]["excluded_vendors"]) == 2
    for url, review in reviews:
        request(
            client,
            "post",
            url + "/confirm",
            json={
                "expected_revision": review["revision"],
                "verified_issue_ids": [
                    notice["issue_id"] for notice in review["notices"]
                ],
            },
        )
    result = request(client, "post", evaluation, 201, json=command)
    leaderboard = result["result"]["leaderboard"]
    assert [
        (
            row["calculation"]["form"]["vendor_id"],
            row["rank"],
            row["calculation"]["hea_display"],
        )
        for row in leaderboard
    ] == [(vendors[0][0], 1, "2101"), (vendors[1][0], 2, "3100")]
    assert all(
        row["calculation"]["preferences"]["preferensi_barang"] == "0.25"
        for row in leaderboard
    )
    assert Decimal(leaderboard[0]["calculation"]["he_barang"]) == Decimal("1000")
    assert Decimal(leaderboard[0]["calculation"]["he_jasa"]) == Decimal("1000")
    # Later correction invalidates current confirmation while saved result stays exact.
    url, review = reviews[0]
    request(
        client,
        "put",
        url + "/review",
        json={
            "expected_revision": review["revision"],
            "values": {**review["values"], "knb": "102"},
        },
    )
    assert (
        request(client, "get", evaluation + "/" + result["result"]["evaluation_id"])
        == result
    )
    assert all(
        hashlib.sha256(content).hexdigest() == source["sha256"]
        for source, content in originals
    )
    return {
        "simulation": SIMULATED,
        "vendor_order": [name for _, name in vendors],
        "hea_displays": ["2101", "3100"],
        "saved_result_immutable": True,
        "source_hashes": [source["sha256"] for source, _ in originals],
        "preferences": preferences,
        "policy_id": result["result"]["policy"]["policy_id"],
    }


def demo_pd(client, p, vendors):
    oe_items = [
        ("A", "Synthetic pump", "2", "ea", "100", "100"),
        ("B", "Synthetic valve", "1", "ea", "100", "0"),
        ("C", "Synthetic cable", "1", "m", "100", "100"),
        ("Z", "Ambiguous synthetic support", "1", "ea", "100", "100"),
        ("Z", "Ambiguous synthetic support", "1", "ea", "100", "100"),
    ]
    bid_items = [
        ("B", "Synthetic valve", "2", "ea", "0", "100"),
        ("A", "Synthetic pump", "2", "ea", "110", "110.0001"),
        ("C", "Synthetic cable", "1", "m", None, "0"),
        *oe_items[3:],
    ]
    oe = upload(client, p, None, "OE", workbook(oe_items))
    prefix = f"/api/price-deviation/procurements/{p}/sessions"
    outputs = []
    for vendor, _ in vendors:
        bid = upload(client, p, vendor, "VENDOR_BID", workbook(bid_items))
        record = request(
            client,
            "post",
            prefix,
            201,
            json={
                "vendor_id": vendor,
                "oe_document_id": oe["document_id"],
                "bid_document_id": bid["document_id"],
            },
        )["record"]
        url = prefix + "/" + record["session_id"]
        # Explicit SIMULATED selection of the fixture's first named groups.
        selection = {
            "oe_document_id": oe["document_id"],
            "bid_document_id": bid["document_id"],
            "oe_group_id": record["runs"][0]["candidates"]["groups"][0]["group_id"],
            "bid_group_id": record["runs"][1]["candidates"]["groups"][0]["group_id"],
        }
        record = request(
            client,
            "put",
            url + "/selection",
            json={"expected_revision": record["revision"], **selection},
        )["record"]
        assert any(
            s["status"] == "AMBIGUOUS" for s in record["matching"]["suggestions"]
        )
        maps = [
            {
                (c["code"]["text"], c["category"]): c
                for c in run["candidates"]["components"]
                if c["group_id"] == group
            }
            for run, group in zip(
                record["runs"],
                (selection["oe_group_id"], selection["bid_group_id"]),
                strict=True,
            )
        ]
        pairs = []
        for code in ("A", "B", "C"):
            for category in ("MATERIAL", "SERVICE"):
                source, quote = maps[0][code, category], maps[1][code, category]
                pairs.append(
                    {
                        "oe_component_id": source["candidate_id"],
                        "bid_component_id": quote["candidate_id"],
                        "category": category,
                        "values": {
                            "oe_unit_price": source["unit_price"]["numeric_value"],
                            "bid_unit_price": quote["unit_price"]["numeric_value"],
                        },
                    }
                )
        record = request(
            client,
            "put",
            url + "/review",
            json={"expected_revision": record["revision"], "pairs": pairs},
        )["record"]
        acknowledgements = [n["issue_id"] for n in record["notices"]] + [
            n["issue_id"] for pair in record["pairs"] for n in pair["notices"]
        ]
        confirmation = {
            "expected_revision": record["revision"],
            "selection": selection,
            "pair_ids": [pair["pair_id"] for pair in record["pairs"]],
            "verified_issue_ids": acknowledgements,
        }
        assert (
            request(client, "post", url + "/confirm", 422, json=confirmation)["error"][
                "code"
            ]
            == "FINANCIAL_VALIDATION_FAILED"
        )
        confirmation["pair_ids"] = [
            pair["pair_id"]
            for pair in record["pairs"]
            if pair["history"][-1]["oe_unit_price"] != "0"
            and pair["history"][-1]["bid_unit_price"] is not None
        ]
        record = request(client, "post", url + "/confirm", json=confirmation)["record"]
        result = request(
            client,
            "post",
            url + "/evaluations",
            201,
            json={"expected_revision": record["revision"]},
        )
        assert result["status"] == "PARTIAL"
        assert [
            component["classification"] for component in result["result"]["calculated"]
        ] == ["NOT_TIMPANG", "TIMPANG", "NOT_TIMPANG", "NOT_TIMPANG"]
        assert (
            sum(count["component_unresolved_count"] for count in result["counts"]) == 10
        )
        assert len(result["unpaired"]) == 8 and len(result["exclusions"]) == 2
        assert (
            request(client, "get", url + "/evaluations/" + result["evaluation_id"])
            == result
        )
        outputs.append(
            {
                "vendor_id": vendor,
                "status": result["status"],
                "calculated": 4,
                "component_unresolved_count": 10,
                "pair_exclusions": 2,
                "unpaired_endpoints": 8,
                "selection": selection,
                "ambiguity_visible": True,
            }
        )
    assert (
        outputs[0]["selection"]["oe_document_id"]
        == outputs[1]["selection"]["oe_document_id"]
    )
    return {
        "simulation": SIMULATED,
        "shared_oe_sha256": oe["sha256"],
        "vendors": outputs,
        "boundary_110_not_timpang": True,
        "above_110_timpang": True,
        "valid_zero_bid_distinct_from_missing": True,
        "zero_oe_blocked": True,
    }


@contextmanager
def demo_session(client):
    """A throwaway synthetic Akun with a live session, removed afterwards."""
    app = client.app
    with app.state.database.transaction() as db:
        row = AccountRow(
            name="Demo sintetis",
            email=f"demo-{uuid.uuid4().hex[:12]}@contoh.test",
            role="MEMBER",
            password_hash="!",  # never signs in
            active=True,
        )
        db.add(row)
        db.flush()
        account_id = row.id
        token = app.state.account_service.open_session(db, account_id)
    client.cookies.set(app.state.settings.session_cookie_name, token)
    try:
        yield
    finally:
        with app.state.database.transaction() as db:
            db.execute(delete(AccountRow).where(AccountRow.id == account_id))


def run_demo():
    with tempfile.TemporaryDirectory(prefix="prism-synthetic-demo-") as runtime:
        app = create_app(Settings(_env_file=None, upload_root=Path(runtime).resolve()))
        with TestClient(app) as client, demo_session(client):
            p = request(
                client,
                "post",
                "/api/hea/procurements",
                201,
                json={"name": "Independent synthetic backend demo"},
            )["procurement_id"]
            vendors = [
                (
                    request(
                        client,
                        "post",
                        f"/api/hea/procurements/{p}/vendors",
                        201,
                        json={"name": name},
                    )["vendor_id"],
                    name,
                )
                for name in ("Synthetic Alpha", "Synthetic Beta")
            ]
            return {
                "method": (
                    "Synthetic documents -> actual local parsers -> HTTP review -> "
                    "SIMULATED confirmation -> deterministic saved results"
                ),
                "hea": demo_hea(client, p, vendors),
                "price_deviation": demo_pd(client, p, vendors),
                "limitations": [
                    "Temporary single-process state",
                    "No production evaluator approval",
                    "No external AI provider or internal reference data",
                    "Not frontend acceptance",
                ],
            }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, help="Optional synthetic JSON report path"
    )
    args = parser.parse_args()
    report = json.dumps(run_demo(), indent=2)
    if args.output:
        args.output.write_text(report + "\n")
    else:
        print(report)


if __name__ == "__main__":
    main()
