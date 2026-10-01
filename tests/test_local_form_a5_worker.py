"""Process adapter lifecycle checks use independent fictional PDF bytes."""

import asyncio
from threading import Thread

import pytest

from app.modules.documents.contracts import DocumentError
from app.modules.hea.infrastructure.local_extractor import LocalTextFormA5Extractor
from tests.test_local_form_a5_parser import synthetic_pdf


def test_worker_returns_immutable_candidate_and_releases_capacity():
    extractor = LocalTextFormA5Extractor()

    async def run():
        for _ in range(2):
            outcome = await extractor.extract_with_diagnostics(
                document_id="fictional", pdf_content=synthetic_pdf()
            )
            assert outcome.payload.hpb.normalized_value == "1000"
            assert outcome.payload.hpb.source.document_id == "fictional"

    asyncio.run(run())


def test_busy_is_nonblocking_across_event_loops_and_threads():
    extractor = LocalTextFormA5Extractor()
    extractor._capacity.acquire()
    failures = []

    def attempt():
        async def run():
            with pytest.raises(DocumentError) as rejected:
                await extractor.extract(document_id="fictional", pdf_content=b"")
            failures.append((rejected.value.code, rejected.value.status))

        asyncio.run(run())

    thread = Thread(target=attempt)
    thread.start()
    thread.join(timeout=1)
    extractor._capacity.release()
    assert not thread.is_alive()
    assert failures == [("EXTRACTION_CAPACITY_BUSY", 503)]


def test_spawn_failure_releases_capacity(monkeypatch):
    async def rejected(*args, **kwargs):
        raise OSError("Private process failure")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", rejected)
    extractor = LocalTextFormA5Extractor()
    for _ in range(2):
        with pytest.raises(DocumentError) as error:
            asyncio.run(extractor.extract(document_id="fictional", pdf_content=b""))
        assert error.value.code == "EXTRACTION_WORKER_FAILED"
        assert "Private" not in str(error.value)


def test_monitor_failure_kills_worker_and_releases_capacity(monkeypatch):
    real_spawn = asyncio.create_subprocess_exec
    children = []

    async def spawn(*args, **kwargs):
        if args[0] == "/bin/ps":
            raise PermissionError("Denied monitor")
        child = await real_spawn(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    extractor = LocalTextFormA5Extractor()
    with pytest.raises(DocumentError):
        asyncio.run(
            extractor.extract(document_id="fictional", pdf_content=synthetic_pdf())
        )
    assert children[0].returncode is not None
    assert not extractor._capacity.locked()


def test_cancellation_kills_and_reaps_child(monkeypatch):
    real_spawn = asyncio.create_subprocess_exec
    children = []

    async def spawn(*args, **kwargs):
        if args[0] != "/bin/ps":
            args = (args[0], "-c", "import time;time.sleep(30)")
        child = await real_spawn(*args, **kwargs)
        if args[0] != "/bin/ps":
            children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    extractor = LocalTextFormA5Extractor()

    async def run():
        task = asyncio.create_task(
            extractor.extract(document_id="fictional", pdf_content=b"")
        )
        while not children:
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert children[0].returncode is not None
    assert not extractor._capacity.locked()
