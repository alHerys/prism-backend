"""Original immutable bytes in generated, privately owned session directories."""

import os
import stat
from pathlib import Path
from uuid import UUID, uuid4


class LocalSourceStorage:
    def __init__(self, root: Path):
        root = root.absolute()
        if any(path.is_symlink() for path in (root, *root.parents)):
            raise OSError("Symlink storage root")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.session = root / str(uuid4())
        self.session.mkdir(mode=0o700)
        self._owned: set[str] = set()

    def _directory(self, document_id: str) -> Path:
        if str(UUID(document_id)) != document_id:
            raise ValueError("Invalid generated identity")
        directory = self.session / document_id
        if any(
            path.is_symlink()
            for path in (directory, self.session, *self.session.parents)
        ):
            raise OSError("Symlink storage directory")
        return directory

    def _source(self, document_id: str, extension: str) -> Path:
        if extension not in ("pdf", "xlsx"):
            raise ValueError("Invalid source extension")
        source = self._directory(document_id) / f"source.{extension}"
        if source.is_symlink():
            raise OSError("Symlink source")
        return source

    def write(self, document_id: str, extension: str, content: bytes) -> None:
        directory = self._directory(document_id)
        directory.mkdir(mode=0o700)
        self._owned.add(document_id)
        source = self._source(document_id, extension)
        staging = directory / "source.part"
        descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, source)

    def read(self, document_id: str, extension: str, max_bytes: int) -> bytes:
        source = self._source(document_id, extension)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK
        with os.fdopen(os.open(source, flags), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError("Invalid source file")
            return stream.read(max_bytes + 1)

    def remove(self, document_id: str, extension: str) -> None:
        if document_id not in self._owned:
            return
        directory = self._directory(document_id)
        for file in (self._source(document_id, extension), directory / "source.part"):
            if file.is_symlink():
                raise OSError("Symlink source")
            file.unlink(missing_ok=True)
        if directory.exists():
            directory.rmdir()
        self._owned.discard(document_id)

    def close_session(self) -> None:
        self.session.rmdir()
