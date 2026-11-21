"""Atomic immutable replacement with a previous-valid read overlay on repair failure."""

from contextlib import contextmanager
from threading import RLock

from ..application.models import PDError


class InMemoryPDRepository:
    def __init__(self):
        self._lock = RLock()
        self._records = {}
        self._pending = {}

    @contextmanager
    def transaction(self):
        with self._lock:
            yield

    def get(self, session_id):
        return self._pending.get(session_id, self._records.get(session_id))

    def put(self, record):
        self._records[record.session_id] = record

    def _restore(self, session_id, previous):
        if previous is None:
            self._records.pop(session_id, None)
        else:
            self._records[session_id] = previous

    def writable(self, session_id):
        if session_id in self._pending:
            raise PDError("SESSION_REPAIR_REQUIRED", 503)

    def publish(self, record):
        # Called under transaction; overlay is installed before any injected put.
        with self._lock:
            self.writable(record.session_id)
            previous = self.get(record.session_id)
            self._pending[record.session_id] = previous
            try:
                self.put(record)
            except BaseException as exc:
                try:
                    self._restore(record.session_id, previous)
                except BaseException:
                    # Keep exact previous record visible, failed new IDs invisible.
                    pass
                else:
                    self._pending.pop(record.session_id, None)
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                raise PDError("SESSION_PUBLICATION_FAILED", 503) from exc
            else:
                self._pending.pop(record.session_id, None)

    def repair(self, session_id):
        with self._lock:
            if session_id in self._pending:
                try:
                    self._restore(session_id, self._pending[session_id])
                except Exception as exc:
                    raise PDError("SESSION_REPAIR_REQUIRED", 503) from exc
                self._pending.pop(session_id)
