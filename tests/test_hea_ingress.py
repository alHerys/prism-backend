"""Command-only limits leave shared extraction/domain contracts unchanged."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.json_ingress import BoundedJSONCommands, is_json_command
from app.main import create_app
from app.modules.hea.contracts import extraction
from app.modules.hea.contracts.commands import (
    ConfirmReviewCommand,
    CreateNamedResource,
    EvaluateCommand,
    SavePreferencesCommand,
    SaveReviewCommand,
)
from app.modules.hea.contracts.review import FormA5ReviewInput


@pytest.mark.parametrize("field", ["hpb", "hpj", "tkdn_barang", "tkdn_jasa", "knb"])
def test_command_money_precheck_precedes_nested_shared_decimal(field, monkeypatch):
    values = dict(hpb="1", hpj="1", tkdn_barang="0", tkdn_jasa="0", knb="0")
    values[field] = "9" * 1025
    assert getattr(FormA5ReviewInput(**values), field) == values[field]

    def forbidden(*args):
        pytest.fail("Decimal conversion happened before command length rejection")

    # Put the large field first so no legitimate field requires conversion first.
    values = {field: values[field]}
    with pytest.raises(ValidationError):
        monkeypatch.setattr(extraction, "Decimal", forbidden)
        SaveReviewCommand.model_validate({"expected_revision": 1, "values": values})


def test_preference_limit_name_boundary_and_openapi_caps(monkeypatch):
    assert CreateNamedResource(name="a" * 256).name == "a" * 256
    with pytest.raises(ValidationError):
        CreateNamedResource(name="a" * 257)
    assert SavePreferencesCommand(
        expected_revision=0,
        values={"preferensi_barang": "0" * 1023 + "1", "preferensi_jasa": "0"},
    ).values.preferensi_barang.endswith("1")

    def forbidden(*args):
        pytest.fail("Decimal conversion happened for oversized preference")

    monkeypatch.setattr(extraction, "Decimal", forbidden)
    with pytest.raises(ValidationError):
        SavePreferencesCommand.model_validate(
            {"expected_revision": 0, "values": {"preferensi_barang": "9" * 1025}}
        )


@pytest.mark.parametrize(
    "model,field,size,base",
    [
        (EvaluateCommand, "documents", 20_001, {"expected_preferences_revision": 1}),
        (ConfirmReviewCommand, "verified_issue_ids", 100_001, {"expected_revision": 1}),
    ],
)
def test_command_arrays_reject_before_examining_items(model, field, size, base):
    class Poison:
        def __getattribute__(self, name):
            pytest.fail("Oversize array item was examined")

    with pytest.raises(ValidationError):
        model.model_validate({**base, field: [Poison()] * size})


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/api/hea/procurements"),
        ("POST", "/api/hea/procurements/p/vendors"),
        ("PUT", "/api/hea/procurements/p/documents/d/review"),
        ("POST", "/api/hea/procurements/p/documents/d/confirm"),
        ("PUT", "/api/hea/procurements/p/preferences"),
        ("POST", "/api/hea/procurements/p/preferences/confirm"),
        ("POST", "/api/hea/procurements/p/evaluations"),
    ],
)
def test_guard_identifies_each_actual_hea_json_command(method, path):
    assert is_json_command({"method": method, "path": path})
    assert not is_json_command({"method": "GET", "path": path})


@pytest.mark.parametrize(
    "content,status",
    [
        (b" " * (8 * 1024 * 1024 + 1), 413),
        (b"[" * 33 + b"0" + b"]" * 33, 422),
        (b'{"name":"\xff"}', 422),
        (b'{"name":"private-sentinel", "x":' + b"1" * 4301 + b"}", 422),
        (b"[" + b"0," * 125_000 + b"0]", 422),
    ],
)
def test_hea_body_failures_are_safe_and_publish_no_state(
    tmp_path, caplog, content, status, session_for
):
    app = create_app(Settings(_env_file=None, upload_root=tmp_path))
    with TestClient(app) as client:
        session_for(client)
        response = client.post(
            "/api/hea/procurements", content=content, headers={"Content-Length": "1"}
        )
        assert response.status_code == status
        assert "private-sentinel" not in response.text + caplog.text
        assert not app.state.hea_service.repository._procurements


@pytest.mark.parametrize("declared", [None, "1"])
def test_hea_stream_byte_bound_exact_and_missing_header(declared):
    calls, sent = [], []

    async def downstream(scope, receive, send):
        calls.append((await receive())["body"])

    messages = [
        {"type": "http.request", "body": b"{", "more_body": True},
        {"type": "http.request", "body": b"}  ", "more_body": False},
    ]

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/hea/procurements",
        "headers": [(b"content-length", declared.encode())] if declared else [],
    }
    asyncio.run(BoundedJSONCommands(downstream, max_bytes=4)(scope, receive, send))
    assert calls == [b"{}  "] and not sent
