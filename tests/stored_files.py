"""Names a file as the frontend does: sent in parts as a stored upload
(data-contracts §23), then named by `{"id", "sha256"}`. No step takes a
file in its body any more.

A stored upload runs the checks of the upload it is for on the whole file,
with the same codes (§23.2), so a helper that sends a file the checks refuse
answers that refusal in place of the step's.
"""

import hashlib
import json

PART = 64 * 1024
# At most this many parts: a 50 MiB workbook goes in larger ones.
PARTS = 32


def send_stored(
    client, content: bytes, *, filename: str = "OE Fiktif.xlsx", kind: str | None = None
):
    """Starts an upload and sends its parts; the last answer, `COMPLETE` or
    the refusal of a file its checks refuse."""
    kind = kind or ("PDF" if filename.lower().endswith(".pdf") else "SPREADSHEET")
    part = max(PART, -(-len(content) // PARTS))
    started = client.post(
        "/api/stored-files",
        json={
            "filename": filename,
            "byte_size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "kind": kind,
            "part_size": part,
        },
    )
    if started.status_code != 200:
        return started
    upload = started.json()
    answer = started
    for number in range(1, upload["part_count"] + 1):
        if number not in upload["parts"]:
            answer = client.put(
                f"/api/stored-files/{upload['id']}/parts/{number}",
                content=content[(number - 1) * part : number * part],
                headers={"Content-Type": "application/octet-stream"},
            )
    return answer


def name_file(
    client, content: bytes, *, filename: str = "OE Fiktif.xlsx", kind: str | None = None
):
    """The reference naming `content` once stored, or the response refusing it."""
    answer = send_stored(client, content, filename=filename, kind=kind)
    if answer.status_code != 200 or answer.json()["status"] != "COMPLETE":
        return answer
    return {"id": answer.json()["id"], "sha256": hashlib.sha256(content).hexdigest()}


def stored_file(
    client, content: bytes, *, filename: str = "OE Fiktif.xlsx", kind: str | None = None
) -> dict:
    """The reference naming `content`; fails the test when it is refused."""
    named = name_file(client, content, filename=filename, kind=kind)
    assert isinstance(named, dict), named.text
    return named


def post_workbook(client, path: str, body: dict, *, content: bytes, **options):
    """Posts `body` naming the workbook `content` as a stored upload, sent
    first under the body's filename; or the refusal of the stored upload."""
    named = name_file(
        client, content, filename=options.get("filename", body["filename"])
    )
    if not isinstance(named, dict):
        return named
    return client.post(path, json={**body, "stored_file": named})


def post_pdf(
    client,
    path: str,
    content: bytes,
    *,
    filename: str = "Form A5.pdf",
    params: dict | None = None,
    headers: dict | None = None,
):
    """Posts a PDF route naming `content` as a stored upload, as the frontend
    does; or the refusal of the stored upload. `filename` goes, as sent, in
    `X-Document-Filename`."""
    named = name_file(client, content, filename="Form A5.pdf", kind="PDF")
    if not isinstance(named, dict):
        return named
    return client.post(
        path,
        params=params,
        content=json.dumps({"stored_file": named}),
        headers={
            "Content-Type": "application/json",
            "X-Document-Filename": filename,
            **(headers or {}),
        },
    )
