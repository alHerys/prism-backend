"""The Novita service (a local model behind HTTP). Only its place and settings
exist so far: the translator of its output into the PRISM candidate comes with
its own ticket, after its accuracy on Form A5 is measured. Until then it reads
nothing and every call fails closed, without any network call."""

from ..contracts import ExtractionFailed, ProviderOutput


class NovitaProvider:
    name = "novita"

    def __init__(self, url: str, model: str):
        self.url = url
        self.model = model

    async def extract(self, content: bytes) -> ProviderOutput:
        if not self.url or not self.model:
            raise ExtractionFailed("PROVIDER_NOT_CONFIGURED")
        raise ExtractionFailed("PROVIDER_NOT_AVAILABLE")
