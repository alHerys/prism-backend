"""Publication tests use synthetic immutable state, never internal sources."""

from dataclasses import replace
from decimal import Decimal

import pytest

from app.modules.price_deviation.application.models import PDError, SessionRecord
from app.modules.price_deviation.domain.calculation import validate_component_values
from app.modules.price_deviation.infrastructure.memory import InMemoryPDRepository


@pytest.mark.parametrize("after_write", [False, True])
@pytest.mark.parametrize("restore_fails", [False, True])
def test_previous_valid_record_survives_publication_fault(
    monkeypatch, after_write, restore_fails
):
    repo = InMemoryPDRepository()
    previous = SessionRecord("s", "p", "v", ())
    repo.publish(previous)
    real_put, real_restore = repo.put, repo._restore

    def failed_put(record):
        if after_write:
            real_put(record)
        raise RuntimeError("Synthetic private fault")

    def failed_restore(*args):
        raise RuntimeError("Synthetic restore fault")

    monkeypatch.setattr(repo, "put", failed_put)
    if restore_fails:
        monkeypatch.setattr(repo, "_restore", failed_restore)
    with pytest.raises(PDError, match="SESSION_PUBLICATION_FAILED"):
        repo.publish(replace(previous, revision=2))
    assert repo.get("s") is previous
    if restore_fails:
        with pytest.raises(PDError, match="SESSION_REPAIR_REQUIRED"):
            repo.publish(previous)
        monkeypatch.setattr(repo, "_restore", real_restore)
        repo.repair("s")
    monkeypatch.setattr(repo, "put", real_put)
    repo.publish(replace(previous, revision=2))
    assert repo.get("s").revision == 2


def test_failed_new_record_stays_absent_when_restore_fails(monkeypatch):
    repo = InMemoryPDRepository()

    def fail(record):
        repo._records[record.session_id] = record
        raise RuntimeError

    def restore(*args):
        raise RuntimeError

    monkeypatch.setattr(repo, "put", fail)
    monkeypatch.setattr(repo, "_restore", restore)
    with pytest.raises(PDError):
        repo.publish(SessionRecord("s", "p", "v", ()))
    assert repo.get("s") is None


def test_value_validation_does_not_require_or_establish_confirmation():
    assert validate_component_values(Decimal("100"), Decimal("0")) == ()
    assert validate_component_values(Decimal("0"), Decimal("1"))[0].code == (
        "ZERO_OE_PROVISIONAL"
    )
    assert validate_component_values(None, Decimal("NaN"))[1].code == "NONFINITE_VALUE"


def test_concurrent_reader_sees_previous_valid_overlay_during_fault(monkeypatch):
    from threading import Event, Thread

    repo = InMemoryPDRepository()
    previous = SessionRecord("s", "p", "v", ())
    repo.publish(previous)
    wrote, release = Event(), Event()
    failures = []

    def failed_put(record):
        repo._records["s"] = record
        wrote.set()
        assert release.wait(2)
        raise RuntimeError("Fault after write")

    def failed_restore(*args):
        raise RuntimeError("Fault during restore")

    def writer():
        try:
            repo.publish(replace(previous, revision=2))
        except PDError as error:
            failures.append(error.code)

    monkeypatch.setattr(repo, "put", failed_put)
    monkeypatch.setattr(repo, "_restore", failed_restore)
    thread = Thread(target=writer)
    thread.start()
    try:
        assert wrote.wait(2)
        assert repo.get("s") is previous
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive()
    assert failures == ["SESSION_PUBLICATION_FAILED"]
    assert repo.get("s") is previous
