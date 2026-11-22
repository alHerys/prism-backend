"""The folder a pasted link names. Links are untrusted text: only the shapes
below are accepted, short links are never followed, and nothing is fetched."""

import re
from urllib.parse import parse_qs, urlsplit

from ..contracts import CheckError, FolderTarget

FOLDER_PATH = re.compile(r"/drive/(?:u/\d+/)?folders/([^/]+)/?")
# Drive IDs and resource keys are URL-safe base64-like text.
DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
MAX_LINK = 2000


def parse_link(link: str) -> FolderTarget | CheckError:
    link = link.strip()
    if not link or len(link) > MAX_LINK:
        return "NOT_A_DRIVE_LINK"
    try:
        url = urlsplit(link)
        host = (url.hostname or "").lower()
    except ValueError:
        return "NOT_A_DRIVE_LINK"
    if url.scheme.lower() not in ("http", "https"):
        return "NOT_A_DRIVE_LINK"
    # Docs, Sheets and Slides links always point to one file.
    if host == "docs.google.com":
        return "FILE_NOT_FOLDER"
    if host != "drive.google.com":
        return "NOT_A_DRIVE_LINK"
    path = url.path
    if path.startswith("/file/d/") or path == "/uc":
        return "FILE_NOT_FOLDER"
    query = parse_qs(url.query)
    match = FOLDER_PATH.fullmatch(path)
    folder_id = match.group(1) if match else None
    if folder_id is None and path == "/open":
        folder_id = (query.get("id") or [None])[0]
    if not folder_id:
        # My Drive, Terbaru and other personal views name no folder.
        return "NO_FOLDER_IN_LINK"
    if not DRIVE_ID.fullmatch(folder_id):
        # No Drive item has such an ID; Drive is not asked.
        return "FOLDER_NOT_ACCESSIBLE"
    key = (query.get("resourcekey") or [None])[0]
    if key is not None and not DRIVE_ID.fullmatch(key):
        key = None
    return FolderTarget(folder_id, key)


def folder_url(folder_id: str) -> str:
    return f"https://drive.google.com/drive/folders/{folder_id}"
