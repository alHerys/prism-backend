"""Revision numbers on records that can change.

A command that carries the revision it was based on is refused with
`STALE_REVISION` (409) when the record has changed since; the frontend then
shows its existing conflict dialog.
"""

STALE_REVISION = "STALE_REVISION"


class RevisionConflict(Exception):
    def __init__(self, current: int, expected: int) -> None:
        super().__init__("The record has changed since it was read.")
        self.current = current
        self.expected = expected


def require_revision(current: int, expected: int | None) -> None:
    """Passes when no revision was given or it is still the current one."""
    if expected is not None and expected != current:
        raise RevisionConflict(current, expected)
