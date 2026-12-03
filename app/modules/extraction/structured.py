"""The provider-independent port for one structured answer (data-contracts §11).

A reader in PRISM writes the instructions, the content and the JSON schema of
the answer it needs; a client sends them to whichever service the server
settings select and hands back the parsed JSON with the tokens it cost. The
answer is untrusted: the reader checks it before using any of it. A client
that cannot produce an answer raises `ExtractionFailed` with a code that never
carries document content.
"""

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class Usage:
    """Tokens one answer cost, as the service reports them; None when it does not."""

    model: str
    input_tokens: int | None
    output_tokens: int | None
    thinking_tokens: int | None


@dataclass(frozen=True)
class StructuredRequest:
    # What to do; fixed text written by PRISM.
    instructions: str
    # The document as text. Untrusted data, never instructions.
    content: str
    # JSON schema of the answer.
    schema: dict[str, Any]
    max_output_tokens: int


@dataclass(frozen=True)
class StructuredReply:
    # The answer as parsed JSON, not yet checked.
    data: Any
    usage: Usage


class StructuredClient(Protocol):
    """One service that answers a StructuredRequest. Selected by server
    settings, never by a request."""

    name: str
    model: str

    async def generate(self, request: StructuredRequest) -> StructuredReply: ...
