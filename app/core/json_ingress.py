"""Bound selected JSON commands before decoding or Pydantic materialization."""

import codecs
import re
import sys

from starlette.responses import JSONResponse

PD_COMMAND = re.compile(
    r"^/api/price-deviation/procurements/[^/]+/sessions"
    r"(?:/[^/]+/(?P<command>selection|review|confirm|evaluations))?$"
)


def is_pd_json_command(scope):
    match = PD_COMMAND.fullmatch(scope["path"])
    if match is None:
        return False
    expected = "PUT" if match["command"] in ("selection", "review") else "POST"
    return scope["method"] == expected


PROCUREMENT_COMMANDS = (
    ("POST", re.compile(r"^/api/procurements$")),
    ("POST", re.compile(r"^/api/procurements/[^/]+/vendors$")),
    ("PUT", re.compile(r"^/api/procurements/[^/]+/documents/[^/]+/review$")),
    (
        "POST",
        re.compile(r"^/api/procurements/[^/]+/documents/[^/]+/review/confirmation$"),
    ),
    (
        "POST",
        re.compile(
            r"^/api/procurements/[^/]+/documents/[^/]+/spreadsheet/confirmation$"
        ),
    ),
    ("PUT", re.compile(r"^/api/procurements/[^/]+/hea/preferences$")),
    ("POST", re.compile(r"^/api/procurements/[^/]+/hea/preferences/confirmation$")),
    ("POST", re.compile(r"^/api/procurements/[^/]+/hea/evaluations$")),
)

# Bank Data OE; the OE Historis upload bounds its own, larger body.
BANK_COMMANDS = (
    ("PUT", re.compile(r"^/api/bank/historical-documents/[^/]+/metadata$")),
    ("POST", re.compile(r"^/api/bank/historical-documents/[^/]+/confirmation$")),
    ("POST", re.compile(r"^/api/bank/historical-documents/[^/]+/publication$")),
    ("POST", re.compile(r"^/api/bank/estimate$")),
)

HEA_COMMANDS = (
    ("POST", re.compile(r"^/api/hea/procurements$")),
    ("POST", re.compile(r"^/api/hea/procurements/[^/]+/vendors$")),
    ("PUT", re.compile(r"^/api/hea/procurements/[^/]+/documents/[^/]+/review$")),
    ("POST", re.compile(r"^/api/hea/procurements/[^/]+/documents/[^/]+/confirm$")),
    ("PUT", re.compile(r"^/api/hea/procurements/[^/]+/preferences$")),
    ("POST", re.compile(r"^/api/hea/procurements/[^/]+/preferences/confirm$")),
    ("POST", re.compile(r"^/api/hea/procurements/[^/]+/evaluations$")),
)


def is_json_command(scope):
    return is_pd_json_command(scope) or any(
        scope["method"] == method and pattern.fullmatch(scope["path"]) is not None
        for method, pattern in (*HEA_COMMANDS, *PROCUREMENT_COMMANDS, *BANK_COMMANDS)
    )


class JSONLimitError(ValueError):
    def __init__(self, code, status):
        self.code, self.status = code, status


def inspect_json(content, *, max_depth=32, max_tokens=250_000):
    """Lexical budgets count punctuation and complete primitive/string tokens.

    Escapes are recognized without decoding strings. This is a budget check;
    the HTTP framework subsequently performs full JSON syntax validation.
    """
    stack, tokens, index = [], 0, 0
    size = len(content)
    while index < size:
        value = content[index]
        if value in b" \t\r\n":
            index += 1
            continue
        tokens += 1
        if tokens > max_tokens:
            raise JSONLimitError("JSON_TOKEN_LIMIT_EXCEEDED", 422)
        if value == 34:
            index += 1
            while index < size:
                char = content[index]
                if char == 34:
                    index += 1
                    break
                if char < 32:
                    raise JSONLimitError("JSON_INVALID", 422)
                if char == 92:
                    index += 1
                    if index >= size or content[index] not in b'"\\/bfnrtu':
                        raise JSONLimitError("JSON_INVALID", 422)
                    if content[index] == 117:
                        if index + 4 >= size or any(
                            c not in b"0123456789abcdefABCDEF"
                            for c in content[index + 1 : index + 5]
                        ):
                            raise JSONLimitError("JSON_INVALID", 422)
                        index += 4
                index += 1
            else:
                raise JSONLimitError("JSON_INVALID", 422)
        elif value in b"[{":
            stack.append(value)
            if len(stack) > max_depth:
                raise JSONLimitError("JSON_DEPTH_LIMIT_EXCEEDED", 422)
            index += 1
        elif value in b"]}":
            if not stack or (stack.pop(), value) not in ((91, 93), (123, 125)):
                raise JSONLimitError("JSON_INVALID", 422)
            index += 1
        elif value in b",:":
            index += 1
        else:
            start = index
            while index < size and content[index] not in b' \t\r\n[]{}:,"':
                index += 1
            token = content[start:index]
            if token[:1] in b"-0123456789" and token:
                if len(token) > 4300:
                    raise JSONLimitError("JSON_NUMBER_CAPACITY_EXCEEDED", 422)
                runtime_limit = sys.get_int_max_str_digits()
                integer = token.lstrip(b"-")
                if runtime_limit and integer.isdigit() and len(integer) > runtime_limit:
                    raise JSONLimitError("JSON_NUMBER_CAPACITY_EXCEEDED", 422)
            if not token or not (
                token in (b"true", b"false", b"null")
                or re.fullmatch(
                    rb"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", token
                )
            ):
                raise JSONLimitError("JSON_INVALID", 422)
    if stack or not tokens:
        raise JSONLimitError("JSON_INVALID", 422)


class BoundedJSONCommands:
    def __init__(
        self,
        app,
        *,
        max_bytes=8 * 1024 * 1024,
        max_depth=32,
        max_tokens=250_000,
        predicate=None,
    ):
        self.app = app
        self.max_bytes, self.max_depth, self.max_tokens = (
            max_bytes,
            max_depth,
            max_tokens,
        )
        self.predicate = predicate or is_json_command

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.predicate(scope):
            return await self.app(scope, receive, send)
        body = bytearray()
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        try:
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > self.max_bytes:
                    raise JSONLimitError("JSON_BODY_TOO_LARGE", 413)
                for offset in range(0, len(chunk), 4096):
                    decoder.decode(chunk[offset : offset + 4096], final=False)
                body.extend(chunk)
                if not message.get("more_body", False):
                    break
            decoder.decode(b"", final=True)
            inspect_json(body, max_depth=self.max_depth, max_tokens=self.max_tokens)
        except UnicodeDecodeError:
            response = JSONResponse(
                status_code=422,
                content={
                    "error": {
                        "code": "JSON_INVALID",
                        "message": "The JSON command was rejected.",
                        "issues": [],
                    }
                },
            )
            return await response(scope, receive, send)
        except JSONLimitError as exc:
            response = JSONResponse(
                status_code=exc.status,
                content={
                    "error": {
                        "code": exc.code,
                        "message": "The JSON command was rejected.",
                        "issues": [],
                    }
                },
            )
            return await response(scope, receive, send)
        content = bytes(body)
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": content, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
