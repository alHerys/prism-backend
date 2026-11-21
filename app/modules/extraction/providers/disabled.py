"""Stands in for an external provider the server has not been allowed to use."""

from ..contracts import ExtractionFailed, ProviderOutput


class DisabledProvider:
    def __init__(self, name: str):
        self.name = name

    async def extract(self, content: bytes) -> ProviderOutput:
        raise ExtractionFailed("PROVIDER_DISABLED")
