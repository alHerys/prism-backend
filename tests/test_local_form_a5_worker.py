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


class FakePipe:
    def __init__(self, chunks=(), block=False):
        self.chunks = list(chunks)
        self.block = block

    def write(self, content):
        pass

    async def drain(self):
        pass

    def close(self):
        pass

    async def read(self, size):
        if self.chunks:
            return self.chunks.pop(0)
        if self.block:
            await asyncio.Event().wait()
        return b""


class FakeProcess:
    pid = 123456

    def __init__(self, chunks=(), *, observer=False, output=b"1024", returncode=None):
        self.returncode = returncode
        self.stdin = FakePipe()
        self.stdout = FakePipe(chunks, block=not observer and returncode is None)
        self.output = output
        self.killed = False
        self.reaped = False

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        self.reaped = True
        return self.returncode

    async def communicate(self):
        if self.output is None:
            await asyncio.Event().wait()
        self.returncode = 0
        return self.output, None


@pytest.mark.parametrize(
    "case,code",
    [
        ("rss", "EXTRACTION_LIMIT_EXCEEDED"),
        ("output", "EXTRACTION_LIMIT_EXCEEDED"),
        ("monitor_invalid", "EXTRACTION_MONITOR_FAILED"),
        ("monitor_timeout", "EXTRACTION_TIMEOUT"),
        ("wall", "EXTRACTION_TIMEOUT"),
        ("cpu_signal", "EXTRACTION_WORKER_FAILED"),
    ],
)
def test_fake_controlled_process_resource_branches(monkeypatch, case, code):
    chunks = [b"x" * 8192] * 17 if case == "output" else []
    child = FakeProcess(chunks, returncode=-24 if case == "cpu_signal" else None)
    observers = []

    async def spawn(*args, **kwargs):
        if args[0] != "/bin/ps":
            return child
        output = {
            "rss": str(256 * 1024 + 1).encode(),
            "monitor_invalid": b"private invalid",
            "monitor_timeout": None,
        }.get(case, b"1024")
        observer = FakeProcess(observer=True, output=output)
        observers.append(observer)
        return observer

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    real_timeout = asyncio.timeout
    real_wait_for = asyncio.wait_for
    configured = []

    def timeout(seconds):
        configured.append(seconds)
        return real_timeout(0.01 if case == "wall" else seconds)

    monkeypatch.setattr(asyncio, "timeout", timeout)
    if case == "monitor_timeout":

        async def wait_for(awaitable, timeout):
            assert timeout == 0.5
            return await real_wait_for(awaitable, 0.001)

        monkeypatch.setattr(asyncio, "wait_for", wait_for)
    extractor = LocalTextFormA5Extractor()
    with pytest.raises(DocumentError) as error:
        asyncio.run(extractor.extract(document_id="fictional", pdf_content=b""))
    assert error.value.code == code
    assert configured == [7]
    assert child.returncode is not None
    assert child.reaped if child.killed else child.returncode == -24
    assert not extractor._capacity.locked()
    if case == "monitor_timeout":
        assert observers[0].killed and observers[0].reaped


def test_child_cpu_limits_are_configured(monkeypatch):
    import io
    import resource
    from types import SimpleNamespace

    from app.modules.hea.infrastructure import pdf_worker
    from app.modules.hea.infrastructure.local_parser import missing_outcome

    limits = []
    monkeypatch.setattr(
        resource, "setrlimit", lambda kind, pair: limits.append((kind, pair))
    )
    monkeypatch.setattr(
        pdf_worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b""))
    )
    monkeypatch.setattr(pdf_worker.sys, "stdout", SimpleNamespace(buffer=io.BytesIO()))
    monkeypatch.setattr(pdf_worker.sys, "argv", ["worker", "fictional"])
    monkeypatch.setattr(
        pdf_worker,
        "extract_pdf",
        lambda *args: missing_outcome("fictional", "TEXT_NOT_AVAILABLE"),
    )
    pdf_worker.main()
    assert (resource.RLIMIT_CPU, (5, 6)) in limits
    assert (resource.RLIMIT_CORE, (0, 0)) in limits
