# PRISM Backend

PRISM API: one modular FastAPI application on Python 3.14 with PostgreSQL. The
same Docker image runs on a Mac (Docker Compose) and on hosting.

## Configure

Every setting comes from environment variables prefixed with `PRISM_` (the older
Gemini names are still read). A local `.env` file in the working directory is read
too; environment variables take precedence. Copy the example and fill in a local
PostgreSQL password; `.env` is never committed and the repository holds no
secrets.

```sh
cp .env.example .env
```

| Setting | Purpose |
| --- | --- |
| `PRISM_DATABASE_URL` | `postgresql+psycopg://user:password@host:port/db` |
| `PRISM_STORAGE_BACKEND` | `local` folder (`PRISM_UPLOAD_ROOT`) or `s3` bucket (`PRISM_S3_BUCKET`, `PRISM_S3_PREFIX`, `PRISM_S3_ENDPOINT_URL`, `PRISM_S3_REGION`; credentials from the standard `AWS_*` variables) |
| `PRISM_CORS_ORIGINS` | Explicit JSON array; wildcards are rejected |
| `PRISM_STORED_UPLOAD_UNUSED_HOURS` | 24: a file sent in parts that no step has named for this long is deleted, with the parts of one never finished |
| `PRISM_SESSION_COOKIE_*`, `PRISM_SESSION_TTL_HOURS` | Session cookie name, `Secure` flag (on by default), SameSite, lifetime (8 hours) |
| `PRISM_SIGN_IN_ATTEMPT_LIMIT`, `PRISM_SIGN_IN_LOCKOUT_MINUTES` | Failed sign ins on one identifier before it is locked (5), and for how long (15 minutes) |
| `PRISM_API_DOCS_ENABLED` | `true` serves `/api/docs` and `/api/openapi.json` without a session; development only, off by default |
| `PRISM_DRIVE_SERVICE_ACCOUNT_JSON`, `PRISM_DRIVE_SERVICE_ACCOUNT_FILE` | Folder Pengadaan: the Google service account key, as its JSON text (hosting) or the path of a key file outside the repo (local). Without one, every folder check fails at once and Drive is never called |
| `PRISM_LOG_LEVEL` | Application log level |
| `PRISM_TEST_DATABASE_URL` | Test database; its name must end in `_test` |

## Run with Docker

```sh
docker compose up --build
```

Compose starts PostgreSQL and the API. The API container applies database
migrations (`alembic upgrade head`) before it starts serving on
`http://127.0.0.1:8000`. PostgreSQL is published on `127.0.0.1:5433` for local
runs and tests. Database files and uploads live in named Docker volumes;
`docker compose down -v` deletes them.

Behind a proxy, set uvicorn's `FORWARDED_ALLOW_IPS` to the proxy address so
`X-Forwarded-*` headers are trusted.

## Run on the Mac without Docker for the API

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
docker compose up -d db
.venv/bin/alembic upgrade head
.venv/bin/python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

The dependency pins were validated on CPython 3.14 on macOS arm64 and on the
`python:3.14-slim` image.

## API surface

Every route is under `/api`. `GET /api/health` returns `200` with
`{"status":"ok","database":"ok"}` when PostgreSQL answers and `503` with
`{"status":"unavailable","database":"unavailable"}` otherwise. With
`PRISM_API_DOCS_ENABLED=true`, OpenAPI is at `/api/openapi.json` and its
documentation at `/api/docs`; both are off by default. Cross-origin requests
permit GET, POST and PUT with Content-Type and X-Document-Filename, without
credentials: the frontend reaches the API through a proxy on its own address.

## Akun and sessions

| Route | Answer |
| --- | --- |
| `POST /api/sign-in` `{"identifier","password"}` | `{"status":"SIGNED_IN","account":{...}}` and the session cookie, or `{"status":"FAILED","error_code":"INVALID_CREDENTIALS" \| "ACCOUNT_INACTIVE" \| "TOO_MANY_ATTEMPTS","retry_after_seconds"?}`; both with `200` |
| `GET /api/session` | `{"status":"SIGNED_IN","account":{...}}` or `{"status":"SIGNED_OUT"}` |
| `POST /api/sign-out` | `{"status":"SIGNED_OUT"}`; ends the session and clears the cookie |

Every other request needs a live session. Without one it is refused with `401`
`{"error_code":"SESSION_EXPIRED"}`; an Akun made inactive gets `403`
`{"error_code":"ACCOUNT_INACTIVE"}` and its session ends. Sessions live in
PostgreSQL for 8 hours; the cookie (`HttpOnly`, `Secure`, `SameSite=Lax`,
`Path=/api`) carries a random token whose SHA-256 is all the database keeps.
Passwords are hashed with Argon2. Five failed sign ins on one identifier, known
or not, lock it for 15 minutes; the count lives in the database. Commands
(anything but GET/HEAD/OPTIONS) from another site are refused with `403`
`CROSS_SITE_REQUEST`: `Sec-Fetch-Site` must be `same-origin`, or, without it,
`Origin` must be one of `PRISM_CORS_ORIGINS`.

Akun are made on the server. Each command that sets a password asks for it at
the terminal, twice; it is never an argument or a file. Passwords have at least
12 characters.

```sh
docker compose exec app python -m app.modules.accounts.cli create-member --name "Nama Lengkap" --email nama@contoh.test
docker compose exec app python -m app.modules.accounts.cli create-admin --name "Nama Lengkap" --username admin
docker compose exec app python -m app.modules.accounts.cli deactivate nama@contoh.test
docker compose exec app python -m app.modules.accounts.cli activate nama@contoh.test
docker compose exec app python -m app.modules.accounts.cli set-password nama@contoh.test
docker compose exec app python -m app.modules.accounts.cli list
```

Outside Docker, run the same module with `.venv/bin/python -m`. Deactivating an
Akun or setting its password ends its open sessions.

Tests of other modules get a session from the `session_for` fixture
(`tests/database.py`): `session_for(client)` adds a synthetic Akun and a live
session to the test database and puts the cookie on the test client.

## Pengadaan, Vendor and Aktivitas

Every Akun sees and works on every Pengadaan. Wire names are snake_case; times
are ISO 8601 in UTC.

| Route | Answer |
| --- | --- |
| `POST /api/procurements` `{"name","function_name","category"}` | `201` with the Pengadaan; the server numbers it `PRC-<year in WIB>-<running number of the year>`, such as `PRC-2026-001` |
| `GET /api/procurements` | `{"items":[...]}`, newest first, each with its `vendors` |
| `GET /api/procurements/{id}` | The Pengadaan with `vendors` and its `activities` |
| `POST /api/procurements/{id}/vendors` `{"name","expected_revision"?}` | `201` with the Vendor and `procurement_revision` |
| `GET /api/activities` | `{"items":[...]}`: the team's Aktivitas, newest first |

A Pengadaan is `{id, name, number, function_name, category, revision,
created_at, vendors}`; a Vendor `{id, procurement_id, name, created_at}`; an
Aktivitas `{id, created_at, procurement_id, module, type, summary, snapshot_id,
actor: {account_id, name}}`. `function_name` must be one of the fixed 15 Fungsi
(case and spacing are ignored; the list spelling is stored) and `category` one
of `Barang`, `Jasa`, `Barang/Jasa`. Fungsi and Kategori cannot change after
creation. Names and numbers are stored without surrounding spaces; a number is
used once, and a Vendor name once per Pengadaan, ignoring case.

Refusals: `422 FIELD_REQUIRED` (issues name the blank fields), `422
FUNGSI_UNKNOWN`, `422 CATEGORY_REQUIRED`, `409 DUPLICATE_NUMBER`, `409
DUPLICATE_VENDOR`, `404 PROCUREMENT_NOT_FOUND`, and `409 STALE_REVISION` when
`expected_revision` is older than the Pengadaan's `revision`, which rises with
every Vendor added. Each command writes its Aktivitas in the same transaction;
the actor comes from the session and its name is copied then, so it stays after
the Akun is renamed or made inactive. A request that sends an actor is refused.

New kinds of Aktivitas are added to `ActivityType` in
`app/modules/activity/application/models.py`; the table needs no migration.
Commands record through `app.modules.activity.application.service.record`.

The older `/api/hea/procurements` routes below keep their own in-memory
Pengadaan and are not used by the frontend.

## Documents and Form A5 extraction

Documents of real Pengadaan live in PostgreSQL (`documents`,
`extraction_candidates`) with the original file in permanent storage. Every
route needs a session.

| Route | Answer |
| --- | --- |
| `POST /api/procurements/{id}/documents?role=FORM_A5&vendor_id=…[&replaces=…]` `application/json` `{"stored_file": {id, sha256}}` (a raw PDF body: `415 STORED_FILE_REQUIRED`); `X-Document-Filename` (percent-encoded) | `201` with the document and its extraction |
| `GET /api/procurements/{id}/documents` | `{"items":[...]}`, oldest first, replaced and removed included |
| `GET /api/documents` | Every document of the team, same shape |
| `GET /api/procurements/{id}/documents/{document_id}/content` | The original bytes, `inline`, `no-store`, `nosniff` |
| `POST /api/form-a5/extractions` `{"stored_file": {id, sha256}}` as above | Candidate only, nothing stored (the drop area reads before the Vendor exists) |

A document is `{id, procurement_id, vendor_id, role, original_filename,
content_type, byte_size, sha256, uploaded_at, uploaded_by: {account_id, name},
superseded_by, removed_at, extraction}`; `extraction` is `{provider, status:
EXTRACTED|FAILED, candidate, warnings, failure_code, created_at}`. The candidate
follows data-contracts §5: `vendor_name`, `vendor_quote`, the five figures as
`{value, quote, page}` (decimal strings, TKDN as ratios 0–1, nulls where not
read) and `komponen_biaya` (null when not read). It is always a candidate; the
Evaluator reviews and confirms it.

The upload checks the file first (PDF type and signature, 10 MiB, not damaged,
not locked), then runs the extraction, then stores. A provider that is off or
fails never fails the upload: the document is kept with a `FAILED` extraction
and no candidate, and the Evaluator types the figures. A Vendor has one current
Form A5; another upload is refused `409 FORM_A5_EXISTS` unless it names the
current one in `replaces` (`409 STALE_REVISION` when that is no longer current).
The same PDF cannot be current twice in one Pengadaan (`409
DUPLICATE_DOCUMENT`). Owner checks use the Pengadaan and Vendor tables (`404
PROCUREMENT_NOT_FOUND`, `404 VENDOR_NOT_FOUND`). Each upload records an
Aktivitas `UPLOADED` with its actor. Only `FORM_A5` is accepted on this route;
OE and Rincian Penawaran have their own upload (below).

### Review, confirmation and removal of a Form A5

The Evaluator's figures live in `form_a5_reviews` (five `NUMERIC` figures,
revision, status, warnings, who confirmed) with the Komponen Biaya table in
`form_a5_cost_lines` and `form_a5_cost_totals`. The candidate stays as read.

| Route | Answer |
| --- | --- |
| `GET /api/procurements/{id}/documents/{document_id}` | The document with its `review` |
| `GET /api/procurements/{id}/documents/{document_id}/review` | The review alone |
| `PUT /api/procurements/{id}/documents/{document_id}/review` `{expected_revision, values: {hpb, hpj, knb, tkdn_barang, tkdn_jasa}, komponen_biaya?}` | The document; a change raises the revision and undoes a confirmation |
| `POST /api/procurements/{id}/documents/{document_id}/review/confirmation` `{expected_revision, verified_issue_ids}` | The document, confirmed |
| `DELETE /api/procurements/{id}/documents/{document_id}?expected_revision=…` | The document, marked removed; file and review kept |

Every document of role `FORM_A5` carries `review: {revision, status:
REVIEW_REQUIRED|CONFIRMED, values, komponen_biaya, warnings: [{id, message}],
verified_issue_ids, corrected_fields, updated_at, updated_by, confirmed_at,
confirmed_by}`. Figures are decimal text, TKDN a ratio 0–1, null while neither
read nor typed. A review starts at revision 1 from the candidate. The rules are
the frontend's: with a table, HPB and HPJ are its computed sub jumlah and only
Biaya Dalam Negeri and Biaya Luar Negeri can change (`422 PRINTED_TABLE`); a
printed total more than Rp5 off the computed one is a warning (DEC-023); a table
with an unread figure is not used and gives a warning. Confirming needs every
figure (`422 REVIEW_VALUES_REQUIRED`) and every warning id of that revision
(`422 REVIEW_VERIFICATION_REQUIRED`, `422 REVIEW_ACKNOWLEDGEMENT_INVALID`). A
command on an old revision answers `409 STALE_REVISION`; on a removed or replaced
document `409 DOCUMENT_REMOVED` / `409 DOCUMENT_REPLACED`. Each change records an
Aktivitas `CORRECTED`, `CONFIRMED` or `REMOVED` with its actor in the same
transaction.

### Discarding an upload never confirmed

| Route | Answer |
| --- | --- |
| `POST /api/procurements/{id}/documents/{document_id}/discard?expected_revision=…` | `204`; the Form A5, OE or Rincian Penawaran is gone |

Leaving a review screen while an upload is not confirmed asks the Evaluator to
keep it as a draft or discard it (Hery, 22 November 2026). Discarding deletes
the document, its candidate and its review rows, then its original file once the
transaction is committed (a failed file deletion is logged, the rows stay
deleted). A replacing upload gives the document it replaced back its place. A
document confirmed once, even if a correction sent it back to review, is refused
`409 DOCUMENT_CONFIRMED` and keeps its `DELETE` (marked removed, file kept); `409 STALE_REVISION`,
`DOCUMENT_REMOVED` and `DOCUMENT_REPLACED` as for every command. It records an
Aktivitas `REMOVED` "<file> dibuang" with `details.discarded`.

### Files sent in parts (stored uploads)

A large request body through the frontend's proxy can be cut mid-way, so a file
may be sent in small parts and kept once by the server, then named by later
steps (data-contracts §23).

| Route | Answer |
| --- | --- |
| `POST /api/stored-files` `{filename, byte_size, sha256, kind: SPREADSHEET\|PDF, part_size}` | The upload: new, still receiving with the parts held, or `COMPLETE` when this Akun holds the file already |
| `PUT /api/stored-files/{id}/parts/{number}` raw bytes, `application/octet-stream` | The upload with the parts held; `COMPLETE` once the file is joined, checked and kept |
| `GET /api/stored-files/{id}` | The upload as it stands |

An upload is `{id, kind, byte_size, sha256, part_size, part_count, status:
RECEIVING|COMPLETE, parts}`. Parts are numbered from 1; each is `part_size` bytes
(1 KiB to 8 MiB) but the last, at most 1024 parts. The name only says what kind
of file it is (`.xlsx`, `.xlsm`, `.xls` or `.pdf`) and is not kept. A part sent
again changes nothing. The part that makes the file whole joins it, checks its
size and SHA-256 (`422 UPLOAD_MISMATCH`) and runs the checks of its upload (the
same codes), then keeps it at `uploads/<id>/original.<ext>` and deletes the
parts; a refused file is not kept, and that part sent again answers the same
refusal. `413 DOCUMENT_TOO_LARGE` past `PRISM_MAX_SPREADSHEET_BYTES` or
`PRISM_MAX_UPLOAD_BYTES`, at the start and for a part longer than its share;
`422 INVALID_UPLOAD_PART` for a part beyond the size or shorter than its share;
`404 RESOURCE_NOT_FOUND` for another Akun's upload; `503
DOCUMENT_STORAGE_FAILED` when storage fails (the last part sent again tries
again). Upload state lives in `stored_uploads` and `stored_upload_parts`, parts in
the original-file storage, so any server process takes any part. A whole upload
holds the spreadsheet readings of its file. One no step has named for
`PRISM_STORED_UPLOAD_UNUSED_HOURS` (24) is deleted with its parts and file,
checked when the server starts and every hour (`STORED_UPLOADS_SWEPT count=…`);
the readings it held are then kept for `PRISM_SPREADSHEET_UNLINKED_READING_HOURS`
from that moment. Logs carry kind, sizes, part counts and codes, never content
or a file name.

Steps that take a file name a whole upload, with `stored_file: {id, sha256}`
(the SHA-256 of the bytes the browser holds), never the file itself: the
spreadsheet reading and its stream, the OE and Rincian Penawaran upload, the
OE Historis upload and Selesaikan OE (a body with base64 `content` is `422
STORED_FILE_REQUIRED`); the Form A5 upload and `POST /api/form-a5/extractions`
take `{"stored_file": {...}}` as an `application/json` body, with the same
`X-Document-Filename` (any other body, such as the raw PDF, is `415
STORED_FILE_REQUIRED`, unread). Each step locks the upload's row and sets its
`touched_at` before it reads the file. Refusals: `404 STORED_FILE_NOT_FOUND`
(none, another Akun's or swept: send the file again), `409
STORED_FILE_INCOMPLETE` (still receiving), `409 STORED_FILE_MISMATCH` (another
SHA-256), `415 UNSUPPORTED_DOCUMENT` (a PDF named for a workbook or the other
way), a refused upload's own code, `422 INVALID_STORED_FILE` (a PDF route's
JSON body out of shape).

### OE and Rincian Penawaran

Stage 1 of the spreadsheet reader: the browser reads the XLSX and sends the
original file together with the table it read (`SpreadsheetSheet`, its keys as
the browser names them). The server checks the file like any XLSX upload and the
table's shape only (types, bounds, cell addresses, decimal text, at most 20,000
rows, parents before children); it trusts the reading itself. In the server
runtime the table is the one `POST /api/spreadsheet-readings` gave the browser,
with its row `checks` and `derived` Harga Satuan; both are kept, also through
confirmation. The table is kept
as read in `extraction_candidates` (provider `browser`); the review in
`spreadsheet_reviews`; the confirmed rows, with their tree and `NUMERIC`
volume, Harga Satuan and Jumlah Harga, in `spreadsheet_rows`.

| Route | Answer |
| --- | --- |
| `POST /api/procurements/{id}/spreadsheets` `{role: OE\|VENDOR_BID, vendor_id?, replaces?: {document_id, expected_revision}, filename, drive_file: {id, sha256} or stored_file: {id, sha256} (.xlsx, .xlsm or .xls), sheet or (stored_file only) sheet_id}` | `201`, the document with `spreadsheet`. `content` (the file itself): `422 STORED_FILE_REQUIRED`. With `sheet_id` the table is taken from the reading of the stored file (the kept answer, figures taken again; read again when none is kept), `422 SHEET_NOT_IN_READING` when it has none of that `id` |
| `GET /api/procurements/{id}/documents/{document_id}/spreadsheet` | The review with `candidate` (as read), `reviewed` (null until confirmed) and `edits` |
| `POST /api/procurements/{id}/documents/{document_id}/spreadsheet/confirmation` `{expected_revision, edits: [{row_id, field, value}], acknowledged}` | The document, confirmed |
| `DELETE /api/procurements/{id}/documents/{document_id}?expected_revision=…` | The document, marked removed; file and table kept |

The body is one JSON value because the backend has no multipart parser; it is
bounded before it is decoded. An OE belongs to the Pengadaan, a Rincian
Penawaran to a Vendor of it (`404 VENDOR_NOT_FOUND`, `422
INVALID_DOCUMENT_ROLE`). A Pengadaan has one current OE: another upload is
refused `409 OWNER_ESTIMATE_EXISTS` unless `replaces` names the current OE and
the revision the page saw (`409 STALE_REVISION` otherwise). A newer Rincian
Penawaran replaces the Vendor's older one. A table of the wrong shape is refused
`422 INVALID_SHEET`, the file with the usual codes; nothing is stored then.

Documents of role `OE` and `VENDOR_BID` carry `spreadsheet: {revision, status,
acknowledged, sheet: {id, name, row_count}, warnings, updated_at, updated_by,
confirmed_at, confirmed_by}` and `extraction: null`; their rows come from the
`spreadsheet` route. The rules are the frontend's: saving confirms; the
Evaluator changes a row's Uraian, its Material and Jasa, or the combined Jumlah
of a total line (`422 INVALID_CELL`), figures as non-negative decimal text or
null (`422 INVALID_VALUE`); a cell not available yet holds the confirmation
(`422 OE_UNRESOLVED`, `422 SPREADSHEET_UNRESOLVED`), and so do unacknowledged
source warnings (`422 WARNING_REQUIRED`). Each confirmation raises the revision
and rewrites the confirmed rows; leaving a confirmed table unchanged changes
nothing. Edits name rows as read (`Sheet:r12`); the page's ids carry the document
id in front. Aktivitas (module `PRICE_DEVIATION`): `UPLOADED` (also for a
replacement), `CONFIRMED` with the corrected cells in its details, `REMOVED`.

#### Reading on the server

`POST /api/spreadsheet-readings` `{filename, drive_file: {id, sha256} or stored_file: {id, sha256}, role: OE|VENDOR_BID|null}` (at most 64 KiB; `content`: `422 STORED_FILE_REQUIRED`)
reads the detail tables of an OE or Rincian Penawaran without storing the file:
`200 {document_kind: OE|VENDOR_BID|NOT_INPUT, sheet_id, sheets}`, each sheet in the
upload's `sheet` shape. `POST /api/spreadsheet-readings/stream` takes the same
body and answers Server-Sent Events: `progress` `{step: OPEN|STORED|READ|CHECK, done,
parts, seconds}` news on the way, then one `result` (the same body) or `error`
`{status, code}` (data-contracts §22.9). The deterministic reader opens the workbook (OOXML, or
xlrd for .xls; macros are never run, chart and macro sheets are skipped); its rows
that hold something go to Gemini as addressed cells (text, numbers as Excel shows
them with at most 15 significant digits, number format kind, formula, hidden rows
and columns, merged ranges). Gemini answers with structure only: document kind,
detail sheets, column roles, and one short line per row with its kind and level in
the tree (`12 I1`), and the cell of a figure that is not in its column. A table
whose Keterangan and subtotals are written at their owner's level rather than one
below it is read one level deeper; the numbering, like the description, may span
several columns. A sheet with
more rows that hold something than `PRISM_SPREADSHEET_PART_ROWS` is read in even
parts: the first request shows its first part (and at most twice that many rows
from all sheets together), and the other parts go out together with the table's
headings and column roles; one the AI fails or answers unusably is sent once more.
The lines are joined into one tree. Every answer is checked; every figure is taken from
its cell with `Decimal`, number text in Indonesian or English writing, with or
without `Rp`/`IDR`; text that is not one clear number stays `UNAVAILABLE`.

Then code checks every table with `Decimal`, never changing a figure of the file.
A row that fails a check carries `checks: [{code, reason}]` (the review's "Perlu
dicek"): volume × harga satuan ≠ jumlah per side, a priced item without volume or
satuan, a Kelompok Pekerjaan or a priced parent whose figure is not the sum of its
items (not an item with its own volume: the priced rows under it are its parts,
summed with it), a number out of order, a hidden priced row, and a row where two columns
given the same role (read from the leftmost) say different things. Figures agree when they are
equal once each is rounded to a whole Rupiah. A harga satuan the file leaves out is
jumlah ÷ volume, marked `derived: true`. Sheet `warnings` name a file that looks
like the other document kind than its `role`, more than one Kelompok Harga, a total
or summary sheet (REKAP) that is not the sum of the Kelompok Pekerjaan, and priced
rows left out of the tree. Each sheet carries its kop as `heading`, the text cells
above its first header row, as the browser's OE reader keeps it.

When a check fails, Gemini is asked again before any label is shown: per table, the
rows that failed with why, the rows they hang under and the rows a failed sum sums (at
most `PRISM_SPREADSHEET_PART_ROWS`, never the whole sheet), and it answers their lines
and the table's column roles once more. The second answer is used only when more
checks pass and none newly fails; a check that no longer applies (an item answered
again as a Keterangan, or without its Harga Satuan column) counts as still failed. At
most two rounds; a table whose round kept no change is not asked again, and a file
that passes every check at once is asked once. What still fails is labelled, a file's
own arithmetic error included; the figures are always the file's. A repair that fails
or outlasts the deadline leaves the reading as it was. A hidden priced row is no
reason to ask again.

It needs `PRISM_EXTRACTION_EXTERNAL_ALLOWED=true` (otherwise `503
SPREADSHEET_READING_DISABLED`, nothing sent) and `PRISM_GEMINI_API_KEY`. A file that
cannot be opened gets the usual upload codes (`415 UNSUPPORTED_DOCUMENT`, `413
DOCUMENT_TOO_LARGE`, `422 DOCUMENT_UNREADABLE`, …); when Gemini fails after its
retries, its answer fails a check, or the reading outlasts its deadline, `503
SPREADSHEET_NOT_READ`. Each reading logs its provider, model, input, output and
thinking tokens of all its requests (repairs included) and seconds, never content;
after repair rounds `repairs=<rounds> failed_checks=<before>><after>`; and on failure
why: the AI's failure code, the check its answer failed (such as `code=INVALID_ANSWER
reason=UNKNOWN_SHEET`), or `code=DEADLINE`. A description column inside the sheet that
holds nothing there, as under a heading merged over the description columns, is left
out. Text (not a number) in a column given no role, from the first description column
up to the first column with a role after the last one, is description too: a
specification under an Item goes on there (`Type` `:` `Konvensional`).

Gemini's answer (structure and cell addresses, no figure) is kept in
`spreadsheet_readings` by the file's SHA-256, the spreadsheet model with its thinking
level (`gemini-3.8-flash/low`) and the reader version (`READER_VERSION` in
`app/modules/extraction/spreadsheet/request.py`; raise it when what is sent or what
the answer means changes). The answer kept is the one after repair. The same file is
never sent twice: the kept answer is checked again, never repaired again, the figures
are taken again from the file, and `role` still sets the warnings; the log says
`SPREADSHEET_READ_STORED`. A file read in parts keeps the answer joined from every
part. Readings of one file at the same time share one answer. When the store fails,
the file is read as if nothing were kept (`SPREADSHEET_READING_STORE_FAILED`). A kept
answer is document data: database triggers delete it with the last document, OE
Historis or downloaded Drive file that holds the same file, whatever deletes them, a
`TRUNCATE` included. One that no such file holds is deleted once older than
`PRISM_SPREADSHEET_UNLINKED_READING_HOURS`, checked when the server starts and every
hour.

| Setting | Purpose |
| --- | --- |
| `PRISM_SPREADSHEET_MODEL` | Default `gemini-3.8-flash`; blank means the default |
| `PRISM_SPREADSHEET_THINKING_LEVEL` | `low` (default), `medium`, `high`; blank leaves the model's default |
| `PRISM_SPREADSHEET_PART_ROWS` | 200: rows of one sheet in one request; a longer sheet is read in parts |
| `PRISM_SPREADSHEET_ATTEMPT_SECONDS`, `PRISM_SPREADSHEET_REQUEST_SECONDS`, `PRISM_SPREADSHEET_DEADLINE_SECONDS` | 60 per attempt, 90 per request (its retries and wait for a slot), 180 for the whole reading (every part and second try); Gemini writes about 165 tokens a second, so a part of 200 rows takes some 15 seconds. Retries and concurrency follow the Gemini settings below |
| `PRISM_SPREADSHEET_UNLINKED_READING_HOURS` | 24: a kept reading no document holds is deleted after this |

#### Accuracy run

`scripts/spreadsheet_accuracy` measures how well this reader reads: 27 synthetic
workbooks with answer keys (invented content in the shape of OE and Rincian
Penawaran files, neutral company names; most under 100 rows, three long ones) and a
tool that reads each through the real reader and compares document kind, detail
sheets, the kind, parent and written number of every row, and every figure.
Material and Jasa read for each other are counted apart. One OE and Rincian
Penawaran pair numbers deeper rows in the description column of shallow ones, as
Pertamina's files do, and is answered in the two ways the AI answered those: each of
its priced Items must pair with the other file as Harga Timpang pairs it, or both
files are wrong. Per file and in total it reports tokens (input,
output, thinking), cost in Rupiah and seconds. Real workbooks can be read too (`asli
PATH…`); their report and its JSON name each by the first 12 hex digits of its
SHA-256 (`shasum -a 256`) and hold no file name, sheet name, text or figure. It is
never part of the test suite: its tests use a fake AI.

Run it with the guided script, which asks for the Gemini key (hidden, kept out of
every repository), the budget and the exchange rate:

```sh
bash scripts/uji_akurasi_spreadsheet.sh
```

or by hand from this folder: `uji-alat` (no AI, Rp0), `percobaan` (3 files),
`lengkap` (27; `--berkas NAME…` for some of them), `asli PATH…`, and `tulis` to
write the synthetic files out. `uji-alat` also counts the output tokens per row of
the key's answers as Gemini would bill them.

```sh
.venv/bin/python -m scripts.spreadsheet_accuracy percobaan
```

Before anything is sent it shows the estimate, every part of a long sheet
included, and about the most repair rounds may add (`perbaikan sampai`: for a fresh
reading, two rounds as if every row of every sheet failed; after a kept reply that
leads to a repair, one more round like it), and asks. Each request is tried once by
the client, so every paid attempt is in the ledger (a part or repair the reader
sends once more is a request of its own); a file that failed is tried again on the
next run. Every reply is kept under the reader's
version, so a reply of an older answer format is never used again, and also one the
reader refuses, each try of a part sent once more apart, so a rerun costs nothing; `--tersimpan` reads only the files with a kept reply and sends nothing
(Rp0), to replay a failure after a change to the reader. A file not read is reported
with the reason the server logs. New requests stop when the ledger, with the requests in
flight, reaches the budget (`--anggaran`, `PRISM_ACCURACY_BUDGET`, default Rp10.000,
summed over every run), the next estimate raised by how far real costs have gone
past theirs; a file whose estimate no longer fits is not started. A model
dearer than `gemini-3.8-flash`, or any other model once that price is no longer
known, reads only the files `gemini-3.8-flash` got wrong; a model
without a known price needs `--harga-masuk` and `--harga-keluar` (US$ per million
tokens, decimal point). The exchange rate is `--kurs` or `PRISM_ACCURACY_KURS`
(Rp16.500 per US$). The key, replies, ledger and results live in
`~/prism-uji-akurasi` (`--folder`, `PRISM_ACCURACY_DIR`), which must lie outside
every repository.

Original files are written under a generated key
(`documents/<uuid>/original.pdf`, `.xlsx`, `.xlsm` or `.xls`), never under the user's filename, and are never
replaced or deleted by the application: a replaced or removed document is only
marked. `PRISM_STORAGE_BACKEND=local` keeps them in `PRISM_UPLOAD_ROOT/originals`
(the `uploads` volume in compose); `s3` puts them in `PRISM_S3_BUCKET` under
`PRISM_S3_PREFIX`, with credentials from the standard `AWS_*` variables. A
download is checked against the recorded size and SHA-256.

Extraction is one seam (`app.modules.extraction`) with three providers chosen by
`PRISM_EXTRACTION_PROVIDER`:

- `local` (default): the text-layer reader in a subprocess, no AI, nothing
  leaves the server. It reads the five figures with quote and page 1 and leaves
  Komponen Biaya empty. Uploads take turns on it.
- `novita` and `gemini`: send the document to a service outside PRISM, so they
  stay off (`PROVIDER_DISABLED`) unless `PRISM_EXTRACTION_EXTERNAL_ALLOWED=true`
  as well (DEC-021). Novita has its place and settings (`PRISM_NOVITA_URL`,
  `PRISM_NOVITA_MODEL`) but no translator yet, so it fails closed without a
  network call.

Gemini (`app/modules/extraction/providers/gemini.py`) reads the five figures,
the vendor name and the Komponen Biaya table. The model only copies each
printed cell as text with its page; code turns `1.026.000.000`,
`1,026,000,000`, `52.00%` or `34,50%` into decimal text with `Decimal` (a lone
`-` is zero, a percent becomes a ratio) and checks every part on its own. A
figure that is not one clear number keeps its quote without a value, with a
warning; a table that is not shaped like Form A5 (a cell unread, no lines) is
dropped with "Tabel Komponen Biaya belum dapat dibaca; periksa Form A5." and the
five figures stay. Each attempt has 25 seconds and the whole reading 40 (the
drop area of the frontend gives up after 60); `429`, `408`, `5xx` and network
errors are retried up to three attempts with a growing pause, honouring
`Retry-After`; other refusals are not retried. At most four readings go to
Gemini at once. When Gemini still fails or answers with nothing usable, the
local reader reads the same PDF, and the stored extraction names the provider
that produced the candidate (`gemini` or `local`). Only when both fail is the
extraction `FAILED`; the upload stands either way.

| Setting | Purpose |
| --- | --- |
| `PRISM_EXTRACTION_PROVIDER=gemini`, `PRISM_EXTRACTION_EXTERNAL_ALLOWED=true` | Both are needed before any PDF goes to Gemini |
| `PRISM_GEMINI_API_KEY` | Gemini API key (old name `GEMINI_API_KEY` still read); without it nothing is sent and the local reader reads |
| `PRISM_GEMINI_MODEL` | Default `gemini-3.8-flash` (stable; blank means the default; old name `DOCUMENT_AI_MODEL`) |
| `PRISM_GEMINI_THINKING_LEVEL` | `low` (default), `medium`, `high`; blank leaves the model's default |
| `PRISM_GEMINI_ATTEMPT_SECONDS`, `PRISM_GEMINI_DEADLINE_SECONDS`, `PRISM_GEMINI_MAX_ATTEMPTS`, `PRISM_GEMINI_CONCURRENCY` | 25, 40, 3, 4 |
| `PRISM_EXTRACTION_CACHE_ENTRIES`, `PRISM_EXTRACTION_CACHE_SECONDS` | 256 readings, 8 hours |

One reading per file: the extraction seam keeps each result in the process's
memory by the PDF's SHA-256 (bounded by the two cache settings), and a request
for a PDF already being read waits for that reading. The drop area
(`POST /api/form-a5/extractions`) and the upload that follows therefore get the
same candidate, and the review accepts the table the Evaluator saw. Failed
readings are kept too, so both paths agree; a restart clears the memory. The
image runs one uvicorn process; with more processes or replicas each reads once
on its own and the two paths may disagree again.

To read the synthetic Form A5 PDFs of the frontend through Gemini and compare
with their fixture values (needs `PRISM_GEMINI_API_KEY` in `.env`; sends only
those public synthetic files):

```sh
.venv/bin/python -m scripts.check_gemini_form_a5 ../../frontend/public/files
```

Logs carry only the provider name, a failure code and HTTP status, never the
key, document text or figures. The older `/api/documents/procurements/...` routes below keep their
in-memory documents for the older HEA and Harga Timpang routes and are not used
by the frontend.

## Bank Data OE

OE Historis, Referensi Historis and Bantuan Estimasi (Kalkulator OE). An OE
Historis belongs to no Pengadaan. Money is decimal text; an empty price is
`null`.

| Route | Answer |
| --- | --- |
| `POST /api/bank/historical-documents` `{"filename","stored_file","sheet" or "sheet_id"}` | `201` with the OE Historis as a Draft and its `items`. `stored_file` names the workbook (.xlsx, .xlsm or .xls, kept as it is under its own content type, as for an OE Pengadaan; `content`: `422 STORED_FILE_REQUIRED`); `sheet` the reading of the OE table (as for an OE Pengadaan, with its kop as `heading`): in the server runtime the table the spreadsheet reader answered, with its `checks`, `derived` and `warnings`; with `stored_file`, `sheet_id` alone takes that table from the reading (`role` `OE`), as for an OE Pengadaan. Contents already in Bank Data OE, as an OE Historis or a confirmed current OE Pengadaan, are refused `409 ALREADY_IN_BANK` ("Sudah ada") |
| `GET /api/bank/historical-documents` | `{"items":[...]}`, newest upload first |
| `GET /api/bank/historical-documents/{id}` | The OE Historis with `items`: each Item Pekerjaan with a Satuan (`description`, `unit`, `material`, `services`, `location`, `checks`: the reader's labels on its row, `[]` without) |
| `GET /api/bank/historical-documents/{id}/content` | The original workbook |
| `PUT /api/bank/historical-documents/{id}/metadata` `{"expected_revision","function_name","period"}` | One of the 15 Fungsi (`FUNGSI_UNKNOWN`) and a four-digit year (`INVALID_PERIOD`). A change makes it a Draft again and takes its references out until it is published again |
| `POST /api/bank/historical-documents/{id}/confirmation` `{"expected_revision","acknowledged"}` | Draft to Terkonfirmasi; source warnings need `acknowledged` (`WARNING_REQUIRED`) |
| `POST /api/bank/historical-documents/{id}/publication` `{"expected_revision"}` | Terkonfirmasi to Dipublikasikan: one Referensi Historis per Item Pekerjaan with a Satuan. Refused `METADATA_REQUIRED` without Fungsi and periode, `CONFIRMATION_REQUIRED` before confirmation, `409 ALREADY_PUBLISHED` |
| `GET /api/bank/summary` | `{"reference_count","units":[...],"documents":{"draft","confirmed","published"}}`; `units` the distinct Satuan Standar of the references |
| `POST /api/bank/estimate` `{"description","unit","quantity","use_similar"}` | Bantuan Estimasi; nothing is saved but the vectors of Acuan Mirip. `{"unit","references":[...],"similar_candidates":[...],"similar_unavailable","material_unit_price","services_unit_price","unit_price","material_total","services_total","total"}`, `unit` the Satuan Standar searched, figures from `references` alone and `null` without one; `use_similar` (default `false`) prices the Acuan Mirip, otherwise they wait in `similar_candidates`; `INVALID_QUANTITY` |

An OE Historis is `{id, filename, byte_size, sha256, sheet_name, warnings,
item_count, reference_count, function_name, period, status, revision,
acknowledged, uploaded_at, uploaded_by, updated_at, updated_by, confirmed_at,
confirmed_by, published_at, published_by}`; `status` is `DRAFT`, `CONFIRMED` or
`PUBLISHED`, and the Fungsi starts as the one the kop names exactly, if any. A
reference is `{id, source, document_id, document_name, procurement_id,
function_name, period, description, unit, volume, group, material, services,
total, location, similar}`, `source` `HISTORICAL_OE` or `PROCUREMENT_OE`,
`similar` true for an Acuan Mirip (below), `volume` the
Item's Volume in its own `unit` (decimal text or `null`), `group` its
Kelompok induk (the uraian of the row directly above it, `null` without one or
when blank; shown, never matched), `total` the Harga Satuan Material + Jasa.
An OE Historis copies Volume and Kelompok induk from its table as read when
published (migration 0018 filled those published before); an OE Pengadaan
reads them from its confirmed rows.

The confirmed OE of every Pengadaan is in Bank Data OE without a Draft: its
Item Pekerjaan with a Satuan, the Pengadaan's Fungsi, and the year (WIB) it was
confirmed as periode. They are read from the current OE's confirmed rows, so a
replaced OE leaves at once (its successor enters when confirmed) and a removed
one is gone.

Satuan are matched by their Satuan Standar: `m2`, `M2` and `m²` are `m²`;
`m3`, `M3` and `m³` are `m³`; `kg`, `Kg` and `KG` are `kg`; `ltr`, `liter`,
`l` and `L` are `l`; `ls`, `Ls` and `LS` are `ls`. Any other Satuan (`bh`,
`Ea`, `m'`, ...) is its own Satuan Standar and matches exactly. A reference
keeps the Satuan its document writes. A reference matches when its Satuan
Standar is that of the Satuan asked for and its uraian holds every typed word,
ignoring case; a number at either end of a typed word matches whole ("4" finds
`Pipa 4"` but not "Pipa 14", "Pipa 40", "Pipa 4,5" or "Tangki 4.000"), while a
letter may sit inside a longer word ("cat" finds "Pengecatan"). Harga Satuan acuan Material and
Jasa are each the middle value of the matching references (an empty price
counts as 0; two middle values are averaged), the Harga Satuan acuan is their
sum, and totals are Kuantitas × Harga Satuan, all `Decimal` with 50 significant
digits and half-even rounding, as the frontend's decimal.js. Uploading,
correcting, confirming and publishing record an Aktivitas of module `BANK`.

Acuan Mirip (DEC-031, provisional): when words find fewer than three
references, the other references of the same Satuan Standar are scored by the
meaning of their uraian (cosine of Gemini embeddings, worked out here; no
pgvector). Only scores of at least `PRISM_SIMILAR_MIN_SCORE` count, and every
size number searched (a number before `inci`, `inch`, `"`, `mm`, `cm`, or after
`dia.`, `diameter`, `Ø`, `DN`; a decimal comma as a point) must be in the uraian,
so "6 inci" never takes "8 inci"; other numbers need not match. Uraian are
taken from the best score, every reference of one uraian (ignoring case)
together, until there are three references. They come back in
`similar_candidates` until the request says `use_similar`; then they are found
again by the same rule and priced with the others, `similar` true. Only the
uraian and what is searched go to Google, never a price, Volume, Pengadaan or
Fungsi. Each text's vector is kept in `text_embeddings` (per model, task and
text) the first time an estimate needs it, so no text is sent twice, even by
estimates asked at once. The search is on only with
`PRISM_EXTRACTION_EXTERNAL_ALLOWED=true` (DEC-028) and a Gemini key; off, there
are no Acuan Mirip and no flag. When Gemini fails (after the retries and time
limits of the Gemini settings above), the figures stand on words alone,
`similar_unavailable` is true, and the log says `SIMILAR_SEARCH_FAILED
code=...` without any uraian; `TEXTS_EMBEDDED model=... task=... count=...`
counts what was sent.

| Setting | Purpose |
| --- | --- |
| `PRISM_EMBEDDING_MODEL` | Default `gemini-embedding-001` (768 numbers per text; blank means the default) |
| `PRISM_SIMILAR_MIN_SCORE` | Default `0.75`, provisional; change only with Hery's approval |

### OE Workspace

One Draft OE per Pengadaan, kept on the server (DEC-027). The tree is the
page's `OeNode[]`: `{id, kind: "group"|"item", description, quantity?, unit?,
typed?: {material, service}, similar_accepted?, children}`, Kelompok only at the
top and Item Pekerjaan only inside a Kelompok; numbers, prices and sums are not
kept. `similar_accepted` (Items only; on a Kelompok `422 INVALID_TREE`) is
"Pakai acuan mirip": sent `true`, `false`, `null` or left out (not used), and
kept as sent; the page turns it off when an Item's uraian or Satuan Standar
changes. Every Item read back carries a boolean, `false` for a Draft kept
before it existed.

| Route | Answer |
| --- | --- |
| `GET /api/bank/workspaces/{procurement_id}` | `{procurement_id, oe_status, draft}`; `draft` only while `oe_status` is `draft` or `done` |
| `PUT /api/bank/workspaces/{procurement_id}` `{"expected_revision","tree"}` | Keeps the tree. `expected_revision` is `null` while there is no Draft; an empty tree then keeps nothing. Refused `409 OE_UPLOADED`, `409 OE_DONE`, `409 STALE_REVISION`, `422 INVALID_TREE`/`INVALID_VALUE` |
| `DELETE /api/bank/workspaces/{procurement_id}?expected_revision=` | "Hapus draft": `oe_status` `none`. `404` without a Draft, `409 OE_DONE`, `409 OE_UPLOADED` |
| `POST /api/bank/workspaces/{procurement_id}/completion` `{"expected_revision","tree","prices","filename","stored_file","sheet"}` | Selesaikan OE in one transaction: keeps the tree, uploads the XLSX the page wrote (a `stored_file` of it, `content`: `422 STORED_FILE_REQUIRED`; `sheet` the browser's reading of it, always sent) as the OE Pengadaan, confirms it, and makes the Draft `DONE` with `prices` (`{item id: {material, service}}`). Refused `422 OE_UNPRICED` (no Item, or an Item without harga), `422 WARNING_REQUIRED` (the file reads with warnings), `422 OE_UNRESOLVED`, and as `PUT`; nothing changes then |

`draft` is `{status: "DRAFT"|"DONE", revision, tree, created_at, created_by,
updated_at, updated_by, document_id, prices, finished_at, finished_by}`.
`oe_status` is also on every Pengadaan (`GET /api/procurements`, `GET
/api/procurements/{id}`): `uploaded` when it has a current OE that is not the
one its Workspace finished, `done` when it is, otherwise `draft` with a Draft
and `none` without. So a finished OE replaced by an upload is `uploaded`, and a
removed one is `none` (a new Draft may start). While the status is `draft`, an
OE upload of that Pengadaan, manual or from its Drive folder, is refused `409
OE_WORKSPACE_DRAFT`. Deleting a Draft (`REMOVED`) and Selesaikan OE
(`COMPLETED`) record an Aktivitas of module `BANK`.

### OE Historis from a Drive folder

DEC-027. The folder is read as a Folder Pengadaan is (below): the same link
rules and codes, progress, Batal, time limit, Google Sheets export and file
checks, through the same service account. There is no Pengadaan and the pasted
link is not kept; only the folder's own files are read.

| Route | Answer |
| --- | --- |
| `POST /api/bank/drive/checks` `{"link"}` | `202`, the check: `{status: RUNNING, check_id, progress: {read, total}}` or `{status: FAILED, error_code}` |
| `GET /api/bank/drive/checks/{check_id}` | The check while it runs, then `{status: READY, check_id, folder: {id, name, url}, files}` or `{status: FAILED, error_code}`; `404 DRIVE_CHECK_NOT_FOUND` |
| `DELETE /api/bank/drive/checks/{check_id}` | `204`; Batal: the check stops, nothing of it can be taken |
| `POST /api/bank/drive/takes` `{"check_id","files":[{"id","sha256","sheet"}]}` | `201 {"items":[...]}`, one Draft OE Historis per OE, all or nothing |

`files` are FolderFile entries as for a Folder Pengadaan. Every workbook
(.xlsx, .xlsm, .xls) and Google Sheet is downloaded and read by the spreadsheet reader during the check,
as in a Folder Pengadaan, and `total` counts them: the reader's `document_kind`
gives the role (`OE`; `VENDOR_BID`, "Bukan OE"; `NOT_INPUT` is `OTHER`
`NOT_INPUT`), whatever the name. A workbook the reader could not read has
`not_read: true` and the role its name gives (`app/modules/drive/domain/guess.py`),
`NOT_READ` when that is none, and is read again by the next check. With
external AI off, only a workbook whose name makes it an OE is downloaded, with
role `OE`. Every other file is answered without being downloaded: a PDF or
workbook `NOT_INPUT` (with its role candidate), a subfolder `SUBFOLDER`, another
format `UNSUPPORTED_FORMAT`.
An OE whose contents are an OE Historis or a confirmed current OE Pengadaan
already is `already_present: true` ("Sudah ada"); a second copy of the same
contents is `DUPLICATE` ("Berkas kembar"). Readable OE keep their bytes at
`source_url` (`/api/drive/files/{id}/content`), and their reading with them.

Ambil berkas takes the OE the preview takes (role `OE`, no `problem`, not
`already_present`): `files` names exactly those, each with the SHA-256 of the
bytes the browser holds and the table it chose: in the server runtime from the
kept reading (`POST /api/spreadsheet-readings` with `drive_file`, no AI call
again), with its kop as `heading`. Each becomes a Draft from the kept bytes, named as on
Drive with the extension of those bytes (`.xlsx` for a Google Sheet), its Fungsi from the kop as for an upload, and records an
Aktivitas (`BANK`, `UPLOADED`, "… diambil dari Folder Drive"). Refusals:
`409 DRIVE_CHECK_NOT_READY` (running, failed or cancelled), `422
NOTHING_TO_TAKE`, `422 DRIVE_TAKE_MISMATCH` (`files` is not exactly the taken
OE), `409 DRIVE_FILE_MISMATCH` (another SHA-256), `422 INVALID_SHEET`, and `409
ALREADY_IN_BANK` when one of them entered Bank Data OE since the check: then
nothing is taken, and checking the folder again marks it "Sudah ada".

## Folder Pengadaan (Google Drive)

data-contracts §19 and DEC-025. PRISM reads one Drive folder with a Google
service account, scope `drive.readonly`: the folder is shared with the service
account's address, or as "Anyone with the link" (a `resourcekey` in the link is
used). Nothing on Drive is ever changed. `google-auth` only signs the token
request; Drive API v3 calls go through httpx (`app/modules/drive/`). Only the
folder's own files are read; a subfolder is listed as `SUBFOLDER` and never
opened.

| Route | Answer |
| --- | --- |
| `POST /api/procurements/{id}/drive/checks` `{link, since_take_id?}` | `202`, the check (below) |
| `GET /api/procurements/{id}/drive/checks/{check_id}` | `{status: RUNNING, check_id, progress: {read, total}}` while it runs, then the FolderCheck (`READY`) or `{status: FAILED, error_code}` |
| `DELETE /api/procurements/{id}/drive/checks/{check_id}` | `204`; Batal: the check stops, nothing of it can be taken |
| `POST /api/drive/takes` `{check_id, oe_file_id?}` | `201 {batch_id}`: Ambil berkas, all or nothing |
| `GET /api/drive` | `{links, batches}`: the folder linked to each Pengadaan and every review batch with the status of its files (`READY`, `DONE`, `SKIPPED`) |
| `POST /api/drive/batches/{batch_id}/items/{file_id}/skip` | `204`; Lewati dokumen, for a Form A5 |
| `DELETE /api/procurements/{id}/drive/link` | `204`; Ganti link |
| `GET /api/drive/files/{id}/content` | The bytes PRISM kept (`source_url`), checked against size and SHA-256 |

A check runs as a task of the server process that received it (no queue); its
progress and answer are written to PostgreSQL, so a check whose process stopped
reads as `CHECK_INTERRUPTED` after five minutes. Every Drive failure becomes a
contract code: no access → `FOLDER_NOT_ACCESSIBLE`, a file link →
`FILE_NOT_FOLDER`, trash → `FOLDER_TRASHED`, a folder that cannot be listed →
`CONTENT_NOT_LISTABLE`, a Workspace policy → `ADMIN_RESTRICTED`, no items →
`FOLDER_EMPTY`, 429/5xx/rate limits after three tries → `DRIVE_BUSY`, and no key,
a refused key, a lost connection or the 10-minute limit → `CHECK_INTERRUPTED`.
Per file: another format → `UNSUPPORTED_FORMAT`, a PDF over 10 MiB or a workbook
over 50 MiB (export included) → `TOO_LARGE`, a damaged or locked file → `UNREADABLE`, a download Drive
refuses → `NOT_DOWNLOADABLE`, a shortcut whose target is gone →
`BROKEN_SHORTCUT`, the same bytes as an earlier file → `DUPLICATE`, readable but
not an input → `NOT_INPUT`, a new version while reading → `CHANGED_WHILE_READING`,
a workbook the spreadsheet reader failed on whose name places it nowhere →
`NOT_READ`. .xlsx, .xlsm and .xls files are `XLSX` (an Excel workbook) and kept as
they are; Google Sheets are exported to XLSX.

Every workbook that opens is read by the spreadsheet reader during the check
(`POST /api/spreadsheet-readings` above, its answer kept); a file counts in the
progress once read. What the reader finds the file to be is its role (`OE`,
`VENDOR_BID`, `NOT_INPUT` → `OTHER`), whatever its name. The review opens it
with `drive_file` (`id` from `source_url`, the SHA-256 of the bytes it holds),
so the kept answer is used and nothing is sent again. A workbook the reader
fails on gets `not_read: true`; only that file is left unread, and its name
places it as below. With external AI off the reader is not asked.

Roles and Vendor names are candidates (`app/modules/drive/domain/guess.py`): a
PDF is a Form A5 when the Form A5 extraction seam reads one from it or its name
says "A5"; a workbook the reader did not read is a Rincian Penawaran when its
name says "penawaran" or "rincian", else an OE when it says "OE" or "owner
estimate". A Form A5's Vendor
is the name read from it; otherwise, and for a Rincian Penawaran, the file name
without those words, spelled as a known Vendor when it matches one apart from a
leading PT/CV. Every PDF of the folder goes through the extraction seam.

Ambil berkas takes exactly the files the preview shows as taken (the frontend's
`folderPreview`): one review batch per Pengadaan at a time (`409
DRIVE_BATCH_OPEN`), one pengambilan per check (`409 DRIVE_CHECK_TAKEN`). Its
documents are saved through the document routes: the Form A5 as an upload of
its bytes, the OE and Rincian Penawaran naming the stored file (`drive_file`,
whose SHA-256 must be the bytes the browser read, else `409
DRIVE_FILE_MISMATCH`). A new document of the same role and bytes marks its batch
file; the file is done once that document is confirmed.

The frontend's `npm run test:server` checks a folder against a pretend Drive
(`tests/drive_fake.py`) with this local stack only; the image never contains
`tests/`:

```sh
docker compose -f compose.yaml -f compose.drive-test.yaml up -d --build
```

To try real Drive: put the key's path in `.env` as
`PRISM_DRIVE_SERVICE_ACCOUNT_FILE=/path/outside/the/repo/key.json`, share a folder
of synthetic files with the service account's address, start the stack, and
check the folder's link from a Pengadaan.

## Preferensi and Hasil Evaluasi HEA

Preferensi live in `hea_preferences` (one pair per Pengadaan, `NUMERIC` ratios,
revision, who confirmed). A Hasil Evaluasi is a row in `hea_evaluations` plus one
`NUMERIC` row per ranked Vendor in `hea_evaluation_vendors`, and a frozen `JSONB`
copy (`snapshot`) of the Pengadaan, Preferensi, policy (`hea-sample-v1`,
provisional thresholds), every reviewed Form A5 used (review, revision,
filename, hash, candidate id), the Vendors left out, and the results. Nothing in
a saved result changes when a Form A5 or the Preferensi are corrected later.

| Route | Answer |
| --- | --- |
| `GET /api/hea/preferences` | `{items}`: every Pengadaan that has Preferensi |
| `GET /api/procurements/{id}/hea/preferences` | Revision 0 and null values while nothing was typed |
| `PUT /api/procurements/{id}/hea/preferences` `{expected_revision, preferensi_barang, preferensi_jasa}` | Other values raise the revision and undo the confirmation; the same values change nothing |
| `POST /api/procurements/{id}/hea/preferences/confirmation` `{expected_revision}` | Confirmed |
| `POST /api/procurements/{id}/hea/evaluations` `{expected_preferences_revision, documents: [{document_id, expected_revision}]}` | `201` a new Hasil Evaluasi; `200` the latest one when the inputs are the same |
| `GET /api/hea/evaluations`, `GET /api/procurements/{id}/hea/evaluations` | `{items}`, newest first |
| `GET /api/procurements/{id}/hea/evaluations/{evaluation_id}` | One Hasil Evaluasi |
| `POST /api/procurements/{id}/hea/evaluations/{evaluation_id}/exports`, optional `{kind}`, `EXCEL` or `BERITA_ACARA` | `204`; records Aktivitas `EXPORTED`, "Laporan Excel dibuat" (no body or `EXCEL`) or "Berita Acara dibuat" (the file is made in the browser) |

A Hasil Evaluasi is `{id, procurement_id, status: COMPLETE|PARTIAL, created_at,
created_by, results, snapshot}`; each result carries `vendor_id, vendor_name,
document_id, document_revision, rank, tied`, the five figures, `total`,
`tkdn_gabungan` (null when HPB + HPJ is zero), `kp_barang, kp_jasa, he_barang,
he_jasa, he_gabungan, hea` at full precision and `hea_display` in whole rupiah
(`ROUND_HALF_UP`). The behaviour follows the frontend: Preferensi have no
defaults and must be confirmed (`422 PREFERENCES_REQUIRED`); only current,
confirmed Form A5 are used, one per Vendor (`409 STALE_REVISION`,
`409 DOCUMENT_REMOVED`, `409 DOCUMENT_REPLACED`, `422 CONFIRMATION_REQUIRED`,
`422 DUPLICATE_VENDOR`, `422 DOCUMENTS_REQUIRED`); Vendors without a selected
Form A5, or found invalid by the domain, are listed in `snapshot.excluded` and
make the result `PARTIAL`. The figures come from `form_a5_reviews` and go
through `app.modules.hea.domain.evaluate_vendors`. "Dihitung oleh" and the
Aktivitas `EVALUATED` / `CORRECTED` / `CONFIRMED` take their actor from the
session. `tests/test_hea_equivalence.py` compares the server with the frontend's
browser calculator on its synthetic Pengadaan (`tests/fixtures/hea-equivalence.json`,
written by the frontend test `hea-equivalence.test.ts`).

Commands that may change HEA bring it up to date in their own transaction, as
`refreshHEA` does in the frontend: confirming new Preferensi, confirming or
removing a Form A5, and adding a Vendor recalculate from every confirmed current
Form A5 of the Pengadaan (`stored.recalculate`). The command and its result are
saved together or not at all. Nothing is calculated without confirmed Preferensi
or a confirmed Form A5, and the same inputs as the latest result record nothing
new. These commands lock the Pengadaan row first, as the calculation does.

## Database

`app.core.database` owns the engine. Modules declare tables on its `Base`,
register their table module in `app.core.models`, and receive one transaction per
request through `SessionDep`: it commits before the response is sent and rolls
back when the handler raises. Sessions run in UTC. Bound SQL parameters are
hidden from database errors, and exception text is never logged or returned.

Every schema change is an Alembic migration in `migrations/versions/`:

```sh
.venv/bin/alembic revision --autogenerate --rev-id 0003 -m "describe change"
.venv/bin/alembic upgrade head
```

## Verify

```sh
docker compose up -d db
.venv/bin/python -m pytest
.venv/bin/python -m pip check
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
```

Tests use a separate PostgreSQL database (`PRISM_TEST_DATABASE_URL`). The suite
creates it when missing, rebuilds it from the migrations once per run, and empties
every table around each database test. A migration test may take it back one
revision and up again, as a deploy runs the new migration over older data. Tests use synthetic data only and call no
external provider. Local environments, secrets, runtime files, and caches are
excluded from Git.

## HEA domain

`app.modules.hea.domain` exposes `calculate_vendor` and `evaluate_vendors`.
Inputs and results are frozen dataclasses; numeric input must be finite `Decimal`
values, with percentages normalized to ratios from 0 to 1. Form data and the
procurement-wide preference pair must explicitly have `CONFIRMED` status.
Constructing an input object does not itself validate or confirm it.

`SAMPLE_POLICY` is provisional and contains versioned thresholds, not preference
values. Calculations use an isolated 50-digit Decimal context and round only the
display amount to whole currency units using `ROUND_HALF_UP`. Rankings use the
unquantized result. Exact ties share a rank (1, 1, 3) without a tiebreaker.

`HEAValidationError.issues` provides field/error-code pairs. Group identity errors
or invalid shared preferences/policy reject the evaluation. Invalid vendors are
excluded with reasons; result status distinguishes `COMPLETE`, `PARTIAL`, and
`NO_VALID_VENDORS`. Negative amounts are provisionally blocked; confirmed zero
amounts are allowed. Decimal capacity failures are explicit validation errors.

The caller supplies the evaluation ID. Returned snapshots retain input, source
reference, preference and policy information. HTTP endpoints, evaluator review,
source parsing, storage, and export are not implemented by this domain package.

## HEA boundary contracts

`app.modules.hea.contracts.extraction` defines immutable Pydantic candidate
schemas. The independently synthetic `examples/form_a5_payload.json` demonstrates
extractor output only; its evidence is fictional and it is not a confirmed input.
All five field slots are required even when a field is missing. Normalized
numbers are finite decimal strings and percentages are ratios. Unreadable values
retain raw text, a null normalized value, and a review status, never an assumed zero.

`FormA5Extractor.extract(document_id=..., pdf_content=...)` is an async protocol
in `contracts.ports`. It returns `FormA5ExtractionPayload`; the application wraps
it in `FormA5ExtractionCandidate` with its own procurement/vendor/document IDs.
Document provenance must match the envelope. The real local PDF adapter is
implemented; external Novita/provider compatibility remains unverified.

`contracts.review` defines value-only `FormA5ReviewInput` and
`ProcurementPreferenceInput` request schemas. They reject caller-supplied identity
and confirmation fields. There are no default preference values.

`contracts.mapping` maps internal `FormA5ReviewSnapshot` and
`ProcurementPreferenceSnapshot` records to domain inputs only when their status
is the internal `ReviewStatus.CONFIRMED` enum. Neither a candidate nor a request
schema can be passed to those mappers. Mapping preserves values as `Decimal`;
financial validity is still enforced by domain calculation entrypoints.

Constructing an internal snapshot does not prove evaluator confirmation. The
application workflow below owns that state. Boundary contracts alone do not
implement confirmation, PDF extraction or persistence.

## HEA review workflow and API

Application-owned revisions, explicit document/preference confirmation and
immutable evaluations use **in-memory storage, per application instance**. Use one
backend process. Restart/reload loses all procurement, review and result records.
This is not persistent storage, a production audit trail or authenticated evaluator
identity. Authentication is not implemented for the local demo.

Internal application ingress allocates document references and binds extractor
payloads to them. Document upload now exists separately, as described below;
there is no public candidate injection endpoint. Local PDF and XLSX extraction
is implemented; external AI provider compatibility remains unverified. An allocated
reference with `candidate_available=false` may be an internal placeholder or an
uploaded source awaiting extraction. Check document metadata for stored bytes.
Fake extraction exists only in tests.

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/hea/procurements` | Create from `name` |
| POST | `/api/hea/procurements/{p}/vendors` | Create vendor from `name` |
| GET | `/api/hea/procurements/{p}` | Procurement overview |
| GET / PUT | `/api/hea/procurements/{p}/documents/{d}/review` | Read / save full review |
| POST | `/api/hea/procurements/{p}/documents/{d}/confirm` | Confirm document revision |
| PUT | `/api/hea/procurements/{p}/preferences` | Save both preferences |
| POST | `/api/hea/procurements/{p}/preferences/confirm` | Confirm preferences |
| POST | `/api/hea/procurements/{p}/evaluations` | Select documents and calculate |
| GET | `/api/hea/procurements/{p}/evaluations/{e}` | Read immutable evaluation |

IDs are application-generated UUIDs. Review responses wrap
`{"record": ..., "validation_issues": [...]}`. The record contains original
candidate, nullable draft values, revision/status, notices, corrections,
confirmation history and currently verified notice IDs. The overview includes
vendors/documents, preferences and evaluation summaries. Absent preferences have
revision 0, null values and REVIEW_REQUIRED status.

All five review values must be supplied together. Financial JSON values are finite
decimal strings; ratios are 0–1. No partial form-save or preference defaults are
provided. Requests reject extra fields, including caller identity/status. Missing
values remain null, never zero. Value validation uses domain rules without
calculating or declaring a record confirmed.

Saves and confirmation name `expected_revision`; evaluations also name expected
preference and selected document revisions. Changes advance revision and cancel
active confirmation/notice verification. Identical text is a no-op; `"1"` and
`"1.0"` are different representations. Repeat confirmation is idempotent. Known
ambiguity, vendor-name differences and supplied subtotal findings require explicit
notice verification; verification cannot waive invalid financial values. The local PDF parser reports subtotal discrepancies within its supported layout;
it is not a general detector for arbitrary PDF layouts.

Evaluations explicitly select document IDs, at most one per vendor; a newer
document is never chosen automatically. Confirmed preferences apply to all selected
vendors. Unconfirmed documents are excluded before mapping/calculation. Results
distinguish COMPLETE, PARTIAL and NO_VALID_VENDORS; numeric-capacity failures are
explicit exclusions. Snapshots retain selected revisions, review evidence and
domain input/preference/policy. Edits never mutate previous results. Calculation
leaves confirmed documents CONFIRMED.

Creates/evaluations return 201; reads, saves and confirmation return 200. Errors
use `{"error":{"code":"...","message":"...","issues":[]}}`: 404 for missing
resources in the procurement, 409 for revision/confirmation/duplicate-vendor
conflicts, and 422 for invalid commands/financial values. Errors omit raw rejected
input and Pydantic context. Document/financial payloads are not logged.

### Try and verify

Start the API (see Run above) with `PRISM_API_DOCS_ENABLED=true`, sign in, and
open `/api/docs`. Creating a procurement/vendor
and saving/confirming preferences is available. Upload a source and invoke its
local extraction route before reviewing the candidate. There is no runtime fake
or public candidate injection endpoint. [`examples/hea_review_requests.json`](examples/hea_review_requests.json)
contains fictional commands; replace its document UUID with a registered ID.

The complete review → confirmation → evaluation → correction → new evaluation
flow is reproducible using independent synthetic HTTP integration tests:

```sh
.venv/bin/python -m pytest tests/test_hea_api.py::test_full_http_flow_preserves_decimal_strings_source_and_old_results -v
.venv/bin/python -m pytest tests/test_hea_api.py -v
```

The fixture uses a test-only fake extractor and registers its payload internally.
It does not read a PDF, contact a provider, establish extraction accuracy, or prove
compatibility with Novita. Shared contracts remain at workspace
`docs/data-contracts.md`, outside this Git repository.


## Document foundation

PDF Form A5 and XLSX OE/vendor bids can be uploaded and traced without extraction.
The document module imports no HEA calculation objects. An injected owner directory
checks application procurement/vendor records; current demo composition bridges
the HEA in-memory directory. Later Price Deviation use cases can consume this
neutral document/ownership boundary. Form A5 uploads register the same generated
document ID in HEA, with the vendor name from the directory. They create no
candidate, review or financial values. OE and vendor bids have source references
only. Novita/provider compatibility remains unverified.

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/documents/procurements/{p}` | Upload raw binary source (legacy; the frontend does not call it) |
| GET | `/api/documents/procurements/{p}` | List source metadata |
| GET | `/api/documents/procurements/{p}/{d}` | Read source metadata |

POST requires query `role` and, for vendor documents, `vendor_id`. `FORM_A5`
requires PDF plus vendor; `OE` requires XLSX without vendor; `VENDOR_BID` requires
XLSX plus vendor. The body is raw binary, not multipart. Content-Type must be
`application/pdf` or
`application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`, matching
filename extension and validated content. `X-Document-Filename` is a required
ASCII header containing a percent-encoded UTF-8 filename: at most 2048 encoded
bytes and 255 decoded Unicode characters. Malformed percent escapes, invalid UTF-8,
blank names and control characters including NUL/CR/LF are rejected. The decoded
filename is metadata only; traversal strings never control storage paths.

With an independently created PDF and procurement/vendor UUIDs from the HEA API:

```sh
curl --request POST \
  'http://127.0.0.1:8000/api/documents/procurements/PROCUREMENT_UUID?role=FORM_A5&vendor_id=VENDOR_UUID' \
  --header 'Content-Type: application/pdf' \
  --header 'X-Document-Filename: Fictional%20Form%20A5.pdf' \
  --data-binary @/absolute/path/to/fictional-form-a5.pdf
```

Replace the UUID placeholders. Responses return generated document ID, ownership,
role, original filename, canonical MIME, actual byte size, SHA-256, UTC upload
timestamp, storage state and optional cleanup timestamp. They expose no path,
parser object or document content. Identical uploads receive distinct IDs; there
is no automatic replacement, deduplication or newest-source selection.

`PRISM_MAX_UPLOAD_BYTES` (a PDF) defaults to 10485760 (10 MiB) and
`PRISM_MAX_SPREADSHEET_BYTES` (.xlsx, .xlsm, .xls) to 52428800 (50 MiB); both
must be positive. Actual
streamed bytes are capped before parsing, including chunked requests and false
Content-Length values. Filename-extension/MIME/signature mismatch returns 415;
size returns 413; corrupt, empty, encrypted or over-budget sources return 422. Unknown/foreign ownership returns 404; storage/publication failure
returns 503. Errors use the existing safe envelope and omit source bytes, filenames,
parser diagnostics and local paths. No header/document logging is added.

Validation is structural, not extraction, malware scanning or a guarantee of all
PDF content-stream readability. PDFs use a strict parser, require a catalog/page
tree with 1–500 pages and reject encryption, including an empty password. Text,
content streams, JavaScript and attachments are not executed or extracted. XLSX
validation counts ZIP entries before the archive is opened (at most 40,000) and
opens only the parts PRISM reads (content types, package and workbook
relationships, workbook, worksheets, styles, shared strings): each one's declared
size is checked before it is opened, within 50 MiB expanded total and 10 MiB per
part, and its bounded read checks CRC/expanded size. External-link caches,
pictures, macros and other parts are kept and never opened or counted. Duplicate/unsafe ZIP paths, symlinks, encrypted ZIP/OLE containers and
unsupported compression are rejected. OPC/workbook/worksheet relationships and
content types are validated. A spreadsheet (.xlsx, .xlsm or .xls) is told by its
first bytes, not its name: a ZIP is OOXML, an OLE file Excel 97-2003. A VBA
project, XLM macro sheets, chart and dialog sheets are kept and never read or run.
XML DTD/entity and external entity expansion are forbidden. A workbook has at most
32 worksheets and 500000 cells that hold something; formatted empty cells, rows and
columns are not counted, and coordinates stay within Excel's grid (1048576 rows,
16384 columns). XML depth is limited to 128 and nodes to 1000000 per part. These
are technical demo limits, not procurement rules.

An .xls is opened with xlrd 2.0.2 (`open_xls`), which reads only the BIFF records
of the workbook stream: the VBA project and other streams of the file are never
read, macro and chart sheets are skipped, formulas are never evaluated (a formula
cell holds its stored result), links to other workbooks are never opened, and its
log goes nowhere. Encryption → `ENCRYPTED_DOCUMENT`; an OLE file without a
workbook, such as an encrypted XLSX → `ENCRYPTED_OR_UNSUPPORTED_DOCUMENT`.

Well-formed external workbook/link relationships, including legacy link metadata,
are accepted as inert source data. Validation never fetches or dereferences their
targets, runs formula values or follows external links. Accepting a relationship
does not establish trust in its target. No AI provider or workbook extraction
library is required for this package.

Original bytes are written under
`backend/.runtime/uploads/<generated-session>/<generated-document-id>/source.pdf`
or `source.xlsx`, with a generated staging file and atomic publication. Runtime
files are ignored by Git and separate from project data. The root defaults to
this backend path independently of the working directory; `PRISM_UPLOAD_ROOT`
can configure a private absolute runtime location. Paths reject symlinks; source
reads require regular files, check immutable byte size/hash, and return a controlled
409 when missing, cleaned or altered. Filenames never determine filesystem paths.

Metadata/reference publication holds document then owner-directory locks; HEA never
calls back into the document service. Mutation failure rolls back the newly created
metadata and HEA reference, then removes source/staging files. Failed rollback
quarantines only that new ID from both public APIs and records internal repair
steps; no 201/success record is returned. `pending_repairs` and
`retry_cleanup_orphans()` expose safe internal operational repair state. They only
operate on this app/session's generated references, never earlier reviews/results.

`DocumentService.cleanup(procurement_id, document_id)` is internal and explicit.
It removes source bytes and retains a `CLEANED` metadata tombstone with ID/hash,
ownership and timestamps. Repeated cleanup is idempotent; unlink failure returns
503 and leaves AVAILABLE. HEA references, review history and evaluation snapshots
are retained. A cleaned source cannot be reread for extraction. No public source
download, delete or status-setting endpoint exists. Graceful application
shutdown attempts cleanup of its own sources/session only. Crash termination may
leave files behind: after confirming a process is stopped, an operator may remove
that exact generated session directory. Never bulk-delete arbitrary runtime paths.

State and repair tracking are per app, one process, and memory only; restart/reload
loses all records. Runtime files are not persistence and must not be relied upon
after restart. Production retention, auth, malware scanning and durable audits
remain deferred. Default tests build fictional PDF and OOXML ZIP fixtures without
reading internal project documents.


### Local Form A5 extraction

After uploading a `FORM_A5` PDF, call the generated UUID with an empty body:

```sh
curl --request POST \
  'http://127.0.0.1:8000/api/hea/procurements/PROCUREMENT_UUID/documents/DOCUMENT_UUID/extract'
```

This returns a review candidate (201), never evaluator confirmation. Financial
calculations still require explicit review and preference confirmation. Five
fields are read from a recognized one-page Form A5 table: I/II `Sub Jumlah`, cost
column c (`Total`), TKDN column d, and section B `Komponen Bukan Biaya`. Section C
quoted price is excluded from KNB. Actual table rules, coherent unique headings,
title and sections bind the cells; overlapping or independent numeric fragments
are not joined. Recognized comma-group/dot-decimal and dot-group/comma-decimal
layouts preserve raw evidence. No OCR, format guessing, formula execution, external
fetch, provider or macro execution occurs. Unknown layouts, scans and admitted
multipage documents create five missing fields plus a required review notice.
Invoked PDF Form XObjects are unsupported; logo Image XObjects remain inert.
Exact subtotal discrepancies become notices, including a difference of one unit.

The review record includes an immutable extraction run ID, source ID/hash, parser
version, UTC start/end, diagnostic notes and initial candidate revision. Corrections
preserve this run. Registered vendor identity remains application owned; a detected
name mismatch requires review. A second candidate returns 409. Foreign/missing
sources return 404; cleaned/changed sources and mismatched identities return 409;
wrong roles and nonempty streamed request bodies return 422. Technical parser caps
return `EXTRACTION_LIMIT_EXCEEDED` without publishing a candidate or run. Unexpected
adapter failures and malformed output use sanitized errors. Publication rereads
actual source bytes under the document lock before the HEA CAS. Candidate and run
are one immutable record; failure rolls back only the new review, quarantines it
if compensation fails, and preserves uploaded identity, metadata and old snapshots.
`repair_review_publication(document_id)` is an internal scoped repair operation.

Each app permits one active worker and zero waiting requests (503
`EXTRACTION_CAPACITY_BUSY`). A fresh child has a seven-second wall timeout including
spawn, CPU soft/hard limits of five/six seconds, and RSS checks every 50 ms using
`/bin/ps`; observed RSS above 256 MiB terminates it. Polling is not a hard memory cap.
Monitor failure is fail-closed. Cancellation/disconnect kills and reaps the child.
Decoded streams are limited to 1 MiB each, combined content/array output to 2 MiB,
and required text/font/form streams to an explicit 4 MiB aggregate. Recovery input
is 256 KiB; LZW/run-length/JBIG2/image buffers are 1 MiB; JBIG2 external decoding is
disabled. Page-tree entries/depth are 100/10, XForm invocations 50, operation count
20000 and traversal depth 20. Extraction admits at most ten structural pages;
only one-page recognized layouts are read. Text caps are 65536 characters, 500
lines, 4096 characters per line and 5000 fragments; numeric tokens are 64 characters,
source evidence 1024, child JSON output 128 KiB before parsing. Limits are technical
safety bounds, not procurement rules. The pinned pypdf positioned adapter remains
infrastructure only; the existing async PDF-byte extractor port stays unchanged.

### Price Deviation domain

`app.modules.price_deviation.domain.calculation.evaluate_components` accepts
immutable `MatchedComponent` pairs with stable item identities, material/service
category, document source locators, Decimal unit prices and explicit evaluator
confirmation. It returns an immutable input/policy/result snapshot and separate
category counts. Unresolved components never count as not timpang.

For example, confirmed OE `Decimal("100")` and bid `Decimal("110")` are not
timpang; bid `Decimal("110.01")` is timpang. Classification compares exact
`10 * bid > 11 * OE`, independently of the 50-digit rounded reporting ratio and
percentage against OE. Caller Decimal context does not affect either operation.
The provisional `pd-demo-v1` policy excludes zero OE and blocks negative prices;
confirmed zero bid with positive OE is valid. Numeric capacity failures are
structured exclusions, with no financial values embedded in issues.

This domain does not parse documents, match items, convert units, set quantity
tolerances, rank vendors, or decide vendor-wide classification. Missing identities,
identity mismatches and reused pairs/components reject the evaluation. All other
invalid/unconfirmed components are excluded for review. Ratios remain Decimal
values; future API boundaries should use safe scientific string representation
rather than expanding arbitrary exponents into fixed-format strings.

### Deterministic XLSX candidate parser (Package 8A)

`DeterministicWorkbookParser.parse(document_id, xlsx_bytes)` returns frozen,
provider-independent `WorkbookCandidates`. The caller supplies document identity;
procurement/vendor ownership is not inferred from workbook titles or cells.
The parser performs the same bounded structural validation as uploads, including
required officeDocument/worksheet relationship types. External relationship
metadata stays inert; no links are fetched and no formulas are recalculated.

Every stored cell retains document ID, sheet ID/name, coordinate, XML type,
raw `<v>` lexeme, text and formula where present. Numeric XML values become
`Decimal` directly from that lexeme. Formula caches are always `UNVERIFIED`;
only finite numeric caches have a numeric candidate. Missing/empty caches,
text, errors, booleans and nonfinite values have distinct statuses. Formula
text caches can supply unverified description/unit evidence but never numeric
prices. Text prices accept plain integers or explicit `Rp` Indonesian grouping;
other punctuation is ambiguous. Blank prices remain missing, distinct from zero.

Supported layouts use semantic code/description/quantity/unit headers and
multi-level unit-price/material/service headers. A merged two-column `VOLUME`
header represents quantity plus unit in the supported BOQ layout. Parent price
sets produce separate groups; totals and comparison output columns are not
unit prices. Column letters, filenames, sheet names and item counts are not
layout selectors. Merged inheritance is confined to headers; merged body cells
are not populated. Nested description/code positions within the header's
span retain their own cells. Section evidence, titles, subtotals, support and
unclear rows remain distinct. Amount-only recap sheets are marked `RECAP`;
unknown/conflicting layouts produce `UNSUPPORTED_LAYOUT`, not invented values.
Each item can produce both material/service candidates, including missing prices.
Source item/component IDs describe provenance and are not cross-document keys.
All candidate review statuses are fixed `UNCONFIRMED`; this package adds no
review workflow, confirmation, HTTP endpoints or calculation handoff.

Injectable `ParserLimits` impose explicit demo capacity: 40,000 ZIP entries,
50 MiB expanded and 10 MiB/entry over the parts read, 32 sheets, 100,000 rows, 256 columns, 500,000
cells, XML depth 128 and 1,000,000 nodes/part; 16 MiB aggregate extracted text,
16 KiB/text value, 100,000 shared strings with 8 MiB shared text; 10,000 merged
intervals/document without grid expansion; header search in the first 64 rows,
header depth 8, and 1,000,000 cumulative merged containment/span comparisons;
32 price groups, 20,000 item components and 16 MiB aggregate materialized
text evidence. Repeated shared strings, metadata and section/header evidence
are charged on every materialization, conservatively including retained cells
and their sheet snapshots. Checks precede append/join/group construction.
Capacity failures raise `TECHNICAL_CAPACITY_EXCEEDED` and return no partial
workbook. Headers outside the search window are unsupported layout, not silently
claimed as supported. These are demo technical capacities, not procurement rules.

The shareable suite uses independent ZIP/XML fixtures. Original registered
workbooks are verified only by a local harness outside Git, including every
raw cell lexeme, cache status, source coordinate and retained price group.
The observed row counts in that verification are evidence for those sources,
not runtime parsing rules. Local reference verification is candidate extraction;
it does not constitute evaluator confirmation or financial evaluation.

`PARSER_VERSION = "pd-xlsx-xml-v1"` identifies this local parser's semantic
layout rules and source-reading behavior for later source-run provenance.
It is a technical version, separate from domain calculation policy.

### Explicit-group structural matching (Package 8A)

`ConservativeComponentMatcher.suggest(oe, bid, *, oe_group_id, bid_group_id)`
requires both group IDs even for single-group sources. Foreign/missing selections
fail. Unselected groups remain in the immutable sources and their IDs are retained
in `MatchingCandidates`. Category-separated code and description indexes generate
potential IDs; exact description, optional code, unit and section consistency can
narrow suggestions. IDs and row numbers never serve as cross-document match keys.
No synonyms, quantity tolerance, unit conversion or score winner is inferred.

Suggestions contain candidate ID tuples and `MATCHED` (one consistent suggestion),
`AMBIGUOUS` or `UNMATCHED`, with fixed `UNCONFIRMED` review status. Reused bid
candidates across multiple OE components remain ambiguous. Quantity differences
and unresolved quantities remain notices even on a unique structural suggestion;
unit/code/description/section conflicts remain visible and require review.
Bid-only components remain explicit unmatched suggestions. Missing prices do not
turn a structural suggestion into financial input.

Injectable `MatchingLimits` allow at most 1,000,000 pair comparisons and 100,000
stored candidate references per invocation, including indexes and intermediate
candidate sets; 20,000 source components and 32 groups per input are also checked.
Index candidates are traversed incrementally, with capacity checked before each
comparison/reference insertion. Capacity errors raise `TECHNICAL_CAPACITY_EXCEEDED`
without partial suggestions, truncation or replacement with `UNMATCHED`. This
package intentionally provides no automatic confirmation or domain-input mapper.

## Price Deviation review API (Package 8B)

The parser and matching suggestions remain unconfirmed candidates. The API now
provides an explicit reviewed workflow using temporary per-application state.
Create procurement/vendor identities through the existing HEA resource routes,
then upload an `OE` XLSX without a vendor and a `VENDOR_BID` XLSX with its vendor.
Both sources must belong to the selected procurement; the bid must belong to the
session's vendor. Source roles and ownership are resolved from stored metadata.

The prefix is `/api/price-deviation/procurements/{p}/sessions`:

| Method and suffix | Command / behavior |
| --- | --- |
| `POST` | `vendor_id`, `oe_document_id`, `bid_document_id`; parse both sources and create revision 1 with no group selected |
| `GET /{s}` | Session record, source availability, selected unpaired component IDs/counts and price validation issues |
| `PUT /{s}/selection` | `expected_revision` and exact OE/bid document/group IDs; selection is required even for a single group |
| `PUT /{s}/review` | `expected_revision`, complete `pairs` array; omitted active pairs are removed |
| `POST /{s}/confirm` | `expected_revision`, exact active `selection`, `pair_ids`, `verified_issue_ids` |
| `POST /{s}/evaluations` | `expected_revision`; save an immutable result snapshot |
| `GET /{s}/evaluations/{e}` | Retrieve the saved snapshot |

Create/evaluate return 201; review, selection, confirmation and reads return 200.
Session responses wrap state in `record`; use its returned revisions and IDs.
[Synthetic command examples](examples/price_deviation_requests.json) show the
wire shapes. Replace every placeholder with IDs returned by this application.
Examples are independent synthetic numbers, not internal reference data.

Each reviewed pair supplies `oe_component_id`, `bid_component_id`, `category`
(`MATERIAL` or `SERVICE`) and `values` containing `oe_unit_price` and
`bid_unit_price` as finite decimal strings or null. For new pairs omit `pair_id`;
for retained pairs include their returned active ID. Historical, foreign or
invented pair IDs are rejected. Components must belong to the active groups and
category, and an endpoint cannot be reused. Null prices remain reviewable but
cannot be confirmed. Confirmation uses the public pure value validator, without
fabricating a confirmed domain object. Zero OE and negative prices retain the
existing provisional domain treatment; valid zero bid is distinct from missing.

Revisions use compare-and-swap. Exact no-ops retain revision/history, including
idempotent reconfirmation. Changing decimal representation (`110` to `110.0`),
values or pair identity increments that pair's revision and invalidates its
confirmation. Other unchanged pairs retain confirmation. Source/group selection
changes increment session and selection revisions, clear active pairs and
invalidate all active confirmations. Removed/re-added pairs receive new IDs.
Previous sources, raw candidates, reviewed strings, corrections, notices,
acknowledgements and results remain in immutable history. Session/run/pair/notice/
evaluation UUIDs are application generated; there is no authenticated evaluator
identity in this local demo.

Pair notices identify source cells and require explicit acknowledgements for
quantity/unit mismatches, ambiguous suggestions and unverified formula caches
used in identity, context or prices. This approves comparability; it performs no
unit conversion and establishes no cache freshness. Structure/unclear-row source
notices bind their exact originating run and locations. Source acknowledgement
resolves the review requirement while retaining the diagnostic. Historical or
duplicate notice IDs cannot acknowledge a new revision.

Evaluation maps only confirmed active pairs into the unchanged `pd-demo-v1`
Decimal calculation. Pair exclusions, unpaired OE endpoints and unpaired bid
endpoints are recorded separately. Category `component_unresolved_count` is the
sum of those three counts; paired endpoints are not counted again as unpaired.
`pending_source_review_count` counts mandatory noncomponent source notices
separately. The application status is `COMPLETE` when at least one component was
calculated with no unresolved component or pending source review; `PARTIAL` when
some were calculated with remaining work; otherwise `NO_VALID_COMPONENTS`.
The pure domain result remains separately available in `result`. Unselected
groups stay traceable but do not contribute to these counts or calculations.
There is no vendor-wide deviation classification or HEA ranking in this module.

Every response Decimal, including raw XML evidence and quantities, is explicitly
encoded recursively as a JSON string. Financial strings are never encoded as
JSON floats. Source bytes/hash/role/ownership are rechecked immediately before
publishing new runs; parsing occurs outside session locks. Verified stored runs
remain usable for review/calculation after source cleanup, with `CLEANED`
availability shown. A new parse/replacement requires available source bytes.
Cleanup and subsequent corrections never alter saved results.

Each command publishes one frozen session record. If writing or compensation
fails, the exact previous valid session remains readable through a recovery
overlay; writes return 503 until targeted internal repair restores that record.
A failed newly created session remains absent. This is single-process temporary
storage, not database durability or a production audit service.

### Bounded commands and repeatable synthetic verification

The explicitly identified HEA and PD JSON command routes use the reusable ingress
guard. It
counts actual streamed bytes before JSON decoding: at most 8 MiB, lexical depth
32, and 250,000 structural/primitive/string tokens, with escaped strings handled
as strings. A JSON numeric literal has at most 4,300 characters including signs,
decimal points and exponents; a lower active Python integer-decoder capacity is
also respected. The framework performs full JSON syntax decoding once after
these checks. Upload and empty extraction routes retain their existing ingress.

Before decimal conversion, financial strings are bounded to 1,024 characters;
IDs to 128 characters; pair and pair-ID arrays to 20,000; acknowledgement arrays
to 100,000. Oversize arrays fail before item validation/tuple materialization.
Budgets are technical demo constraints, not business price limits, and never
truncate candidates or requests. Errors use the shared safe envelope: 404 for
missing/foreign resources, 409 for stale revisions or source/group/confirmation
conflicts, 413 for oversized bodies, 422 for invalid schema/values/mapping/
acknowledgements or lexical budgets, and 503 for parser/repository capacity or
publication failures. No raw document values, internal paths or exception text
are reflected in these errors or added to application logs. CORS is unchanged.

```sh
.venv/bin/python -m pytest -q tests/test_pd_api.py tests/test_pd_workflow.py tests/test_json_ingress.py tests/test_pd_state.py
```

These tests upload independently constructed XLSX bytes, invoke the real parser,
explicitly choose groups, review/correct values, perform **SIMULATED** evaluator
confirmation and verify immutable financial results. They also exercise exact
110% classification, exclusions, provenance, CAS, recovery and ingress controls.
They contact no provider and require no internal documents. Test confirmation
does not constitute evaluator approval. Original-source/reference verification
remains outside Git; frontend acceptance is separate. Novita compatibility, enterprise authentication, persistence,
negotiation processing and Excel export remain unimplemented/unverified here.


### Run the synthetic backend demo

```sh
.venv/bin/python scripts/backend_demo.py --output /tmp/prism-synthetic-demo.json
```

The demo needs the migrated database (see Database above). It signs in with a
throwaway synthetic Akun that it removes afterwards.
The CLI creates independent fictional PDF/XLSX documents in temporary storage,
uses `create_app` and its actual local parsers, and drives upload, extraction,
review, correction, explicit **SIMULATED** confirmation, calculation and saved
result retrieval through HTTP. It requires no provider or internal source files.
It verifies HEA vendor association/rank, manual preferences, stale revisions and
immutable results; PD checks explicit groups, reordered rows, ambiguous candidates,
separate material/service prices, 110% boundaries, zero/missing values, unresolved
components and reuse of one OE for two vendors. Simulation is not evaluator approval.

Run the server as one process without reload for a review session. HEA, document
and Price Deviation state is still held in memory and is lost on restart; later
work moves it into PostgreSQL.
Before demonstrating another source, verify its upload hash, parser provenance,
selected document/group, every reviewed correction and required notice, then
confirm explicitly and inspect exclusions alongside the saved result. Formula
caches remain unverified for freshness.

Unexpected failures return a static 500 error envelope before response start.
After a response starts, an unexpected failure aborts the transport with a fresh
constant exception; no second response is sent. Expected errors retain their
existing handlers and CORS headers. A response failure after successful publication
does not undo committed state. This is a backend demo boundary, not production
authentication, durable storage or a production security certification.

HEA command names are bounded to 256 characters, financial strings to 1,024,
document arrays to 20,000 and acknowledgements to 100,000 before nested conversion.
Shared extraction and financial domain contracts retain their existing limits.
Strict UTF-8 validation precedes JSON decoding; raw uploads and empty extraction
commands retain their separate handling.

## Experimental Form A5 vendor intake

`POST /api/form-a5/extractions` takes one PDF named as a stored upload
(`application/json` `{"stored_file": {id, sha256}}`, see Stored uploads) with an
`X-Document-Filename` header containing its percent-encoded UTF-8 filename.
The response contains the SHA-256 of the original bytes, a nullable vendor name,
quoted evidence, five nullable aggregate decimal strings and review warnings.
TKDN values are ratios between zero and one. Missing values remain missing.
This stateless endpoint neither creates a vendor nor approves financial values.
The frontend orchestrates multi-file intake and evaluator identity review.

The endpoint now runs through the extraction seam described under "Documents
and Form A5 extraction": the local reader by default, Gemini only when selected
and external providers are allowed. A failed reading answers `200` with blank
figures and a warning, so the Evaluator can fill them in. Credentials must never
be placed in frontend variables. There is no automatic retry of billable
requests.

PDF ingress uses the existing structural validator and the configured streamed
upload-byte limit. This is not a complete hostile-PDF sandbox. External provider
use with original internal documents requires authorization. Tests inject a fake
provider or mocked HTTP transport; they do not verify live extraction accuracy.
