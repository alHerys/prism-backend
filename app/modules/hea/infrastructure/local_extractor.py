"""Per-app capacity, process timeout/RSS guard, and immutable typed results."""

import asyncio
import json
import os
import sys
from pathlib import Path
from threading import Lock

from app.modules.documents.contracts import DocumentError

from ..contracts.diagnostics import ExtractionOutcome


class LocalTextFormA5Extractor:
    def __init__(self):
        self._capacity = Lock()

    async def extract(self, *, document_id: str, pdf_content: bytes):
        return (
            await self.extract_with_diagnostics(
                document_id=document_id, pdf_content=pdf_content
            )
        ).payload

    async def extract_with_diagnostics(self, *, document_id: str, pdf_content: bytes):
        # Nonblocking thread-safe capacity gate: one app worker, zero wait queue.
        if not self._capacity.acquire(blocking=False):
            raise DocumentError("EXTRACTION_CAPACITY_BUSY", 503)
        process = None
        tasks = []
        try:
            if len(pdf_content) > 10 * 1024 * 1024:
                raise DocumentError("EXTRACTION_LIMIT_EXCEEDED")
            async with asyncio.timeout(7):
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "app.modules.hea.infrastructure.pdf_worker",
                    document_id,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    cwd=Path(__file__).resolve().parents[4],
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                )

                async def send():
                    process.stdin.write(pdf_content)
                    await process.stdin.drain()
                    process.stdin.close()

                async def receive():
                    result = bytearray()
                    while chunk := await process.stdout.read(8192):
                        if len(result) + len(chunk) > 128 * 1024:
                            raise DocumentError("EXTRACTION_LIMIT_EXCEEDED")
                        result.extend(chunk)
                    return bytes(result)

                async def monitor():
                    while process.returncode is None:
                        observer = await asyncio.create_subprocess_exec(
                            "/bin/ps",
                            "-o",
                            "rss=",
                            "-p",
                            str(process.pid),
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.DEVNULL,
                        )
                        try:
                            output, _ = await asyncio.wait_for(
                                observer.communicate(), 0.5
                            )
                        finally:
                            if observer.returncode is None:
                                observer.kill()
                                await observer.wait()
                        if process.returncode is None:
                            if observer.returncode != 0 or not output.strip().isdigit():
                                raise DocumentError("EXTRACTION_MONITOR_FAILED", 503)
                            if int(output) > 256 * 1024:
                                raise DocumentError("EXTRACTION_LIMIT_EXCEEDED")
                        await asyncio.sleep(0.05)

                sender = asyncio.create_task(send())
                receiver = asyncio.create_task(receive())
                watcher = asyncio.create_task(monitor())
                tasks = [sender, receiver, watcher]
                await asyncio.gather(*tasks)
                await process.wait()
                if process.returncode != 0:
                    raise DocumentError("EXTRACTION_WORKER_FAILED", 503)
                result = json.loads(receiver.result())
                if "error" in result:
                    code = result["error"]
                    if code not in ("EXTRACTION_LIMIT_EXCEEDED", "DOCUMENT_UNREADABLE"):
                        raise ValueError
                    raise DocumentError(code)
                return ExtractionOutcome.model_validate(result["outcome"])
        except TimeoutError as exc:
            raise DocumentError("EXTRACTION_TIMEOUT", 503) from exc
        except DocumentError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise DocumentError("EXTRACTION_WORKER_FAILED", 503) from exc
        finally:
            try:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if process is not None and process.returncode is None:
                    process.kill()
                    await process.wait()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                self._capacity.release()
