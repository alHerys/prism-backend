"""Publication, failure isolation and cleanup with independent synthetic bytes."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from test_document_validation import make_pdf, make_xlsx

from app.core.document_owners import HEAOwnerDirectory
from app.modules.documents.application.service import DocumentService
from app.modules.documents.contracts import DocumentError, DocumentRole, StorageState
from app.modules.documents.infrastructure.memory import InMemoryDocumentRepository
from app.modules.documents.infrastructure.storage import LocalSourceStorage
from app.modules.documents.infrastructure.validation import StructuralContentValidator
from app.modules.hea.application.service import HEAService
from app.modules.hea.infrastructure.memory import InMemoryHEARepository


@pytest.fixture
def doc_setup(tmp_path):
    hea = HEAService(InMemoryHEARepository())
    p = hea.create_procurement("Independent procurement")
    v = hea.create_vendor(p.procurement_id, "Independent vendor")
    repository = InMemoryDocumentRepository()
    storage = LocalSourceStorage(tmp_path / "uploads")
    documents = DocumentService(
        HEAOwnerDirectory(hea), repository, storage, StructuralContentValidator()
    )
    yield documents, hea, p, v
    documents.close()


def upload(doc_setup, **changes):
    documents, _, p, v = doc_setup
    args = dict(
        procurement_id=p.procurement_id,
        vendor_id=v.vendor_id,
        role=DocumentRole.FORM_A5,
        filename="../../metadata.PDF",
        content_type="application/pdf",
        content=make_pdf(),
    )
    args.update(changes)
    return documents.upload(**args)


def test_upload_original_identity_and_metadata_only_filename(doc_setup):
    documents, hea, p, v = doc_setup
    content = make_pdf()
    record = upload(doc_setup, content=content)
    assert record.sha256 == hashlib.sha256(content).hexdigest()
    assert record.byte_size == len(content)
    assert record.vendor_id == v.vendor_id
    assert documents.read_content(p.procurement_id, record.document_id) == content
    identity = hea.repository.get_document(record.document_id)
    assert identity.source_document_id == record.document_id
    assert identity.vendor_name == v.name
    assert not hea.repository.get_review(record.document_id)
    assert "source_document_id" not in record.model_dump()
    assert record.original_filename == "../../metadata.PDF"
    assert list(documents.storage.session.iterdir())[0].name == record.document_id
    assert not documents.pending_repairs
    again = upload(doc_setup, content=content)
    assert again.document_id != record.document_id and again.sha256 == record.sha256


@pytest.mark.parametrize(
    "role,vendor", [(DocumentRole.OE, False), (DocumentRole.VENDOR_BID, True)]
)
def test_workbooks_do_not_register_hea_reference(doc_setup, role, vendor):
    documents, hea, p, v = doc_setup
    record = upload(
        doc_setup,
        role=role,
        vendor_id=v.vendor_id if vendor else None,
        filename="source.xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        content=make_xlsx(),
    )
    assert documents.get(p.procurement_id, record.document_id) == record
    assert hea.repository.get_document(record.document_id) is None


@pytest.mark.parametrize(
    "changes",
    [
        dict(vendor_id=None),
        dict(role=DocumentRole.OE),
        dict(role=DocumentRole.VENDOR_BID),
        dict(role=DocumentRole.OE, vendor_id=None),
    ],
)
def test_role_ownership_shape(doc_setup, changes):
    with pytest.raises(DocumentError, match="INVALID_DOCUMENT_ROLE"):
        upload(doc_setup, **changes)


def test_unknown_and_foreign_owner_no_files(doc_setup):
    documents, hea, p, v = doc_setup
    other = hea.create_procurement("Other")
    for changes in (
        dict(procurement_id="missing"),
        dict(procurement_id=other.procurement_id),
        dict(vendor_id="missing"),
    ):
        with pytest.raises(DocumentError) as error:
            upload(doc_setup, **changes)
        assert error.value.status == 404
    assert list(documents.storage.session.iterdir()) == []


@pytest.mark.parametrize(
    "target",
    (
        "write_before",
        "write_after",
        "metadata_before",
        "metadata_after",
        "hea_before",
        "hea_after",
    ),
)
def test_every_publication_failure_compensated(doc_setup, monkeypatch, target):
    documents, hea, p, _ = doc_setup
    if target.startswith("write"):
        obj, method = documents.storage, "write"
    elif target.startswith("metadata"):
        obj, method = documents.repository, "put"
    else:
        obj, method = hea.repository, "put_document"
    original = getattr(obj, method)

    def fail(*args, **kwargs):
        if target.endswith("after"):
            original(*args, **kwargs)
        raise OSError("sensitive synthetic failure")

    monkeypatch.setattr(obj, method, fail)
    with pytest.raises(DocumentError) as error:
        upload(doc_setup)
    assert error.value.status == 503
    assert documents.list(p.procurement_id) == ()
    assert hea.repository.documents(p.procurement_id) == ()
    assert list(documents.storage.session.iterdir()) == []
    assert documents.pending_repairs == ()


def test_failed_rename_removes_staging(doc_setup, monkeypatch):
    import os

    documents, hea, p, _ = doc_setup
    monkeypatch.setattr(
        os, "replace", lambda *a: (_ for _ in ()).throw(OSError("rename failed"))
    )
    with pytest.raises(DocumentError) as error:
        upload(doc_setup)
    assert error.value.status == 503
    assert not list(documents.storage.session.iterdir())
    assert not documents.list(p.procurement_id)
    assert not hea.repository.documents(p.procurement_id)


@pytest.mark.parametrize("rollback", ("metadata", "hea", "bytes"))
def test_compensation_failure_quarantined_tracked_and_repaired(
    doc_setup, monkeypatch, rollback
):
    documents, hea, p, _ = doc_setup
    original_put = documents.repository.put

    def bad_put(record):
        original_put(record)
        raise OSError("after publication")

    monkeypatch.setattr(documents.repository, "put", bad_put)
    targets = {
        "metadata": (documents.repository, "_rollback"),
        "hea": (hea.repository, "_rollback_document_publication"),
        "bytes": (documents.storage, "remove"),
    }
    obj, name = targets[rollback]
    original = getattr(obj, name)
    monkeypatch.setattr(
        obj, name, lambda *a: (_ for _ in ()).throw(OSError("repair blocked"))
    )
    with pytest.raises(DocumentError) as error:
        upload(doc_setup)
    assert error.value.status == 503
    (pending,) = documents.pending_repairs
    assert (
        pending.steps
        == (
            {"metadata": ("METADATA",), "hea": ("OWNER",), "bytes": ("BYTES",)}[
                rollback
            ]
        )
    )
    assert not documents.list(p.procurement_id)
    assert not hea.repository.documents(p.procurement_id)
    assert hea.repository.get_document(pending.document_id) is None
    with pytest.raises(DocumentError):
        documents.get(p.procurement_id, pending.document_id)
    monkeypatch.setattr(obj, name, original)
    assert documents.retry_cleanup_orphans() == ()
    assert not list(documents.storage.session.iterdir())


def test_partial_publication_not_visible_to_concurrent_reads(doc_setup, monkeypatch):
    documents, hea, p, _ = doc_setup
    entered, finish, read_started = Event(), Event(), Event()
    original = documents.repository.put

    def pause(record):
        original(record)
        entered.set()
        assert finish.wait(5)
        raise OSError("failed after metadata")

    monkeypatch.setattr(documents.repository, "put", pause)

    def do_upload():
        with pytest.raises(DocumentError):
            upload(doc_setup)

    def read():
        read_started.set()
        return documents.list(p.procurement_id), hea.get_procurement(
            p.procurement_id
        ).documents

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(do_upload)
        assert entered.wait(5)
        reader = pool.submit(read)
        assert read_started.wait(5)
        assert not reader.done()
        finish.set()
        writer.result(5)
        assert reader.result(5) == ((), ())


def test_cleanup_preserves_review_and_idempotent_tombstone(doc_setup, payload_factory):
    documents, hea, p, _ = doc_setup
    record = upload(doc_setup)
    review = hea.register_candidate(
        p.procurement_id, record.document_id, payload_factory(record.document_id)
    )
    cleaned = documents.cleanup(p.procurement_id, record.document_id)
    assert cleaned.storage_state == StorageState.CLEANED
    assert cleaned.sha256 == record.sha256 and cleaned.cleaned_at is not None
    assert hea.get_review(p.procurement_id, record.document_id) == review
    assert hea.repository.get_document(record.document_id) is not None
    assert documents.cleanup(p.procurement_id, record.document_id) == cleaned
    with pytest.raises(DocumentError, match="DOCUMENT_CONTENT_UNAVAILABLE"):
        documents.read_content(p.procurement_id, record.document_id)


def test_cleanup_unlink_failure_keeps_available(doc_setup, monkeypatch):
    documents, _, p, _ = doc_setup
    record = upload(doc_setup)
    monkeypatch.setattr(
        documents.storage,
        "remove",
        lambda *a: (_ for _ in ()).throw(OSError("unlink failed")),
    )
    with pytest.raises(DocumentError) as error:
        documents.cleanup(p.procurement_id, record.document_id)
    assert error.value.status == 503
    assert (
        documents.get(p.procurement_id, record.document_id).storage_state
        == StorageState.AVAILABLE
    )


@pytest.mark.parametrize(
    "mutation", ("missing", "changed_same_size", "changed_size", "symlink")
)
def test_original_source_integrity_checks(doc_setup, mutation, tmp_path):
    documents, _, p, _ = doc_setup
    record = upload(doc_setup)
    source = documents.storage.session / record.document_id / "source.pdf"
    if mutation == "missing":
        source.unlink()
    elif mutation == "symlink":
        source.unlink()
        target = tmp_path / "unrelated.pdf"
        target.write_bytes(make_pdf())
        source.symlink_to(target)
    else:
        source.write_bytes(
            b"x"
            * (
                record.byte_size
                if mutation == "changed_same_size"
                else record.byte_size + 1
            )
        )
    with pytest.raises(DocumentError) as error:
        documents.read_content(p.procurement_id, record.document_id)
    assert error.value.status == 409
    assert documents.get(p.procurement_id, record.document_id) == record


def test_cleanup_missing_bytes_still_marks_tombstone(doc_setup):
    documents, _, p, _ = doc_setup
    record = upload(doc_setup)
    documents.storage.remove(record.document_id, "pdf")
    assert (
        documents.cleanup(p.procurement_id, record.document_id).storage_state
        == StorageState.CLEANED
    )


def test_close_only_own_session_and_preserves_metadata(doc_setup, tmp_path):
    documents, _, p, _ = doc_setup
    record = upload(doc_setup)
    unrelated = documents.storage.session.parent / "unrelated-session"
    unrelated.mkdir()
    marker = unrelated / "keep.pdf"
    marker.write_bytes(b"untouched")
    documents.close()
    assert marker.read_bytes() == b"untouched"
    assert not documents.storage.session.exists()
    assert (
        documents.get(p.procurement_id, record.document_id).storage_state
        == StorageState.CLEANED
    )


def test_existing_identity_not_quarantined_or_deleted(doc_setup, payload_factory):
    documents, hea, p, v = doc_setup
    old = hea.allocate_document(p.procurement_id, v.vendor_id)
    review = hea.register_candidate(
        p.procurement_id,
        old.source_document_id,
        payload_factory(old.source_document_id),
    )
    with pytest.raises(ValueError):
        with hea.repository.document_publication(old.source_document_id):
            pytest.fail("Existing reference must not enter rollback context")
    assert hea.get_review(p.procurement_id, old.source_document_id) == review
    assert not hea.repository._quarantined_documents


@pytest.mark.parametrize("action", ("cleanup", "failed_publication"))
def test_cleanup_and_failed_ingress_preserve_old_evaluation(
    doc_setup, payload_factory, monkeypatch, action
):
    from app.modules.hea.contracts.commands import EvaluateCommand
    from app.modules.hea.contracts.review import ProcurementPreferenceInput

    documents, hea, p, _ = doc_setup
    record = upload(doc_setup)
    hea.register_candidate(
        p.procurement_id, record.document_id, payload_factory(record.document_id)
    )
    confirmed = hea.confirm_review(p.procurement_id, record.document_id, 1, ())
    hea.save_preferences(
        p.procurement_id,
        0,
        ProcurementPreferenceInput(preferensi_barang="0.1", preferensi_jasa="0.1"),
    )
    hea.confirm_preferences(p.procurement_id, 1)
    result = hea.evaluate(
        p.procurement_id,
        EvaluateCommand(
            expected_preferences_revision=1,
            documents=[{"document_id": record.document_id, "expected_revision": 1}],
        ),
    )
    if action == "cleanup":
        documents.cleanup(p.procurement_id, record.document_id)
    else:
        original = documents.repository.put

        def bad_put(value):
            original(value)
            raise OSError("fail new source only")

        monkeypatch.setattr(documents.repository, "put", bad_put)
        monkeypatch.setattr(
            hea.repository,
            "_rollback_document_publication",
            lambda *a: (_ for _ in ()).throw(OSError("repair pending")),
        )
        with pytest.raises(DocumentError):
            upload(doc_setup)
        assert documents.pending_repairs
    assert hea.get_review(p.procurement_id, record.document_id) is confirmed
    assert hea.get_evaluation(p.procurement_id, result.result.evaluation_id) is result
    assert result.reviews[0] is confirmed
    assert hea.repository.get_document(record.document_id) is not None


def test_storage_rejects_symlink_root_and_parent(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError):
        LocalSourceStorage(link / "uploads")


def test_read_rejects_nonregular_source(doc_setup):
    import os

    documents, _, p, _ = doc_setup
    record = upload(doc_setup)
    source = documents.storage.session / record.document_id / "source.pdf"
    source.unlink()
    os.mkfifo(source)
    with pytest.raises(DocumentError, match="DOCUMENT_CONTENT_UNAVAILABLE"):
        documents.read_content(p.procurement_id, record.document_id)


def test_generated_identity_collision_never_removes_existing_source(
    doc_setup, monkeypatch
):
    from uuid import UUID

    import app.modules.documents.application.service as module

    documents, hea, p, _ = doc_setup
    record = upload(doc_setup)
    original = documents.read_content(p.procurement_id, record.document_id)
    monkeypatch.setattr(module, "uuid4", lambda: UUID(record.document_id))
    with pytest.raises(DocumentError) as error:
        upload(doc_setup)
    assert error.value.status == 503
    assert documents.get(p.procurement_id, record.document_id) == record
    assert documents.read_content(p.procurement_id, record.document_id) == original
    assert hea.repository.get_document(record.document_id) is not None
    assert documents.pending_repairs == ()


def test_unowned_session_path_collision_never_deleted(doc_setup, monkeypatch):
    from uuid import uuid4

    import app.modules.documents.application.service as module

    documents, _, _, _ = doc_setup
    d = uuid4()
    unrelated = documents.storage.session / str(d)
    unrelated.mkdir()
    marker = unrelated / "source.pdf"
    marker.write_bytes(b"keep unknown original")
    monkeypatch.setattr(module, "uuid4", lambda: d)
    with pytest.raises(DocumentError) as error:
        upload(doc_setup)
    assert error.value.status == 503
    assert marker.read_bytes() == b"keep unknown original"
