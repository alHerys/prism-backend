"""Gemini, an external AI service. Off unless the server enables external
providers (DEC-021); its HTTP adapter lives in `app.modules.a5_intake.gemini`."""

from starlette.concurrency import run_in_threadpool

from app.modules.a5_intake.contracts import A5Intelligence, IntakeError

from ..contracts import ExtractionFailed, FormA5Candidate, ProviderOutput


class GeminiProvider:
    name = "gemini"

    def __init__(self, intelligence: A5Intelligence):
        self.intelligence = intelligence

    async def extract(self, content: bytes) -> ProviderOutput:
        try:
            read = await run_in_threadpool(self.intelligence.extract, content)
        except IntakeError as error:
            raise ExtractionFailed(error.code) from error
        return ProviderOutput(
            candidate=FormA5Candidate.model_validate(read.model_dump())
        )
