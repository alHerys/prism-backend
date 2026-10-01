"""Ephemeral bounded PDF worker. No files, providers, or payload diagnostics."""

import io
import json
import logging
import math
import resource
import sys

from pypdf import PdfReader, apply_configuration
from pypdf._text_extraction._layout_mode._fixed_width_page import recurse_to_target_op
from pypdf._text_extraction._layout_mode._text_state_manager import TextStateManager
from pypdf.generic import ArrayObject, ContentStream, DictionaryObject, StreamObject

from .local_parser import Fragment, missing_outcome, parse_fragments
from .parser_limits import BudgetExceeded

MIB = 1024 * 1024
CONFIGURATION = {
    "maximum_declared_stream_length": MIB,
    "array_based_stream_maximum_output_length": 2 * MIB,
    "zlib_maximum_output_length": MIB,
    "zlib_maximum_recovery_input_length": 256 * 1024,
    "lzw_maximum_output_length": MIB,
    "run_length_maximum_output_length": MIB,
    "jbig2_maximum_output_length": MIB,
    "image_maximum_buffer_size": MIB,
    "page_tree_maximum_entries": 100,
    "page_tree_maximum_depth": 10,
    "xform_maximum_invocations_per_extraction": 50,
    "jbig2dec_binary": None,
}


class UnsupportedForm(ValueError):
    pass


class BoundedTextStateManager(TextStateManager):
    """Charge decoded fragments before the pinned helper retains them."""

    def __init__(self, identities=None):
        super().__init__()
        self.identities = identities if identities is not None else {}
        self.groups = {}
        self.characters = 0
        self.fragments = 0

    def text_state_params(self, value=b""):
        result = super().text_state_params(value)
        self.groups[id(result)] = self.identities.get("_current")
        self.characters += len(result.text)
        self.fragments += 1
        if self.characters > 64 * 1024 or self.fragments > 5000:
            raise BudgetExceeded
        return result


def bounded_operations(operations, resources, identities, rules):
    count = 0
    depth = 0
    transformed = False
    states = []
    for operands, operator in operations:
        count += 1
        if count > 20000:
            raise BudgetExceeded
        if operator == b"q":
            states.append(transformed)
        elif operator == b"Q":
            if not states:
                raise BudgetExceeded
            transformed = states.pop()
        elif operator == b"cm":
            transformed = transformed or tuple(map(float, operands)) != (
                1,
                0,
                0,
                1,
                0,
                0,
            )
        if operator in (b"q", b"BT"):
            depth += 1
            if depth > 20:
                raise BudgetExceeded
        elif operator in (b"Q", b"ET"):
            depth -= 1
            if depth < 0:
                raise BudgetExceeded
        if operator == b"re" and not transformed:
            x, y, width, height = map(float, operands)
            if abs(width) <= 2 and abs(height) >= 8:
                rules.append((x + width / 2, min(y, y + height), max(y, y + height)))
        identities["_current"] = count
        strings = []
        if operator == b"Tj":
            strings = [operands[0]]
        elif operator == b"TJ":
            strings = [item for item in operands[0] if isinstance(item, (bytes, str))]
        elif operator in (b'"', b"'"):
            strings = [operands[-1]]
        for value in strings:
            identities[id(value)] = count
        if operator == b"Do":
            objects = resources.get("/XObject", {})
            if operands[0] not in objects:
                raise ValueError("Unknown XObject")
            if objects[operands[0]].get_object().get("/Subtype") == "/Form":
                raise UnsupportedForm
        yield operands, operator
    if depth:
        raise BudgetExceeded


class RequiredStreams:
    """Count actual required text/font/form bytes once, before text consumption."""

    def __init__(self):
        self.seen = {}
        self.streams = set()
        self.total = 0

    def visit(self, obj, depth=0):
        obj = obj.get_object()
        if id(obj) in self.seen:
            return
        self.seen[id(obj)] = obj
        if len(self.seen) > 1000 or depth > 20:
            raise BudgetExceeded
        if isinstance(obj, StreamObject):
            data = obj.get_data()
            if len(data) > MIB:
                raise BudgetExceeded
            self.streams.add(id(obj))
            self.total += len(data)
            if self.total > 4 * MIB:
                raise BudgetExceeded
        if isinstance(obj, ArrayObject):
            for item in obj:
                self.visit(item, depth + 1)
        elif isinstance(obj, DictionaryObject):
            for key in (
                "/Contents",
                "/ToUnicode",
                "/Encoding",
                "/FontDescriptor",
                "/DescendantFonts",
                "/FontFile",
                "/FontFile2",
                "/FontFile3",
            ):
                if key in obj:
                    self.visit(obj[key], depth + 1)
            if "/Resources" in obj:
                self.resources(obj["/Resources"], depth + 1)

    def resources(self, res, depth):
        res = res.get_object()
        if "/Font" in res:
            for font in res["/Font"].values():
                self.visit(font, depth + 1)
        if "/XObject" in res:
            for ref in res["/XObject"].values():
                obj = ref.get_object()
                if obj.get("/Subtype") == "/Form":
                    self.visit(obj, depth + 1)


def extract_pdf(document_id: str, content: bytes):
    if len(content) > 10 * MIB:
        raise BudgetExceeded
    with apply_configuration(**CONFIGURATION):
        reader = PdfReader(io.BytesIO(content), strict=True)
        if reader.is_encrypted:
            raise ValueError("Encrypted")
        count = len(reader.pages)
        if count > 10:
            raise BudgetExceeded
        if count != 1:
            return missing_outcome(document_id, "UNSUPPORTED_LAYOUT")
        page = reader.pages[0]
        budget = RequiredStreams()
        budget.visit(page)
        # Inherited resources are part of text decoding too.
        parent = page
        seen = set()
        while parent is not None:
            if id(parent) in seen:
                raise BudgetExceeded
            seen.add(id(parent))
            if len(seen) > 10:
                raise BudgetExceeded
            if "/Resources" in parent:
                budget.resources(parent["/Resources"], 0)
            parent = parent.get("/Parent")
            parent = parent.get_object() if parent is not None else None
        if "/Contents" not in page:
            return missing_outcome(document_id, "TEXT_NOT_AVAILABLE")
        if len(page.get_contents().get_data()) > 2 * MIB:
            raise BudgetExceeded
        fonts = page._layout_mode_fonts()
        identities = {}
        rules = []
        operations = iter(
            bounded_operations(
                ContentStream(
                    page["/Contents"].get_object(), reader, "bytes"
                ).operations,
                page.get("/Resources", {}),
                identities,
                rules,
            )
        )
        manager = BoundedTextStateManager(identities)
        fragments = []
        characters = 0
        for operands, operator in operations:
            if operator in (b"BT", b"q"):
                _, text_ops = recurse_to_target_op(
                    operations,
                    manager,
                    b"ET" if operator == b"BT" else b"Q",
                    fonts,
                    True,
                )
                for text in text_ops:
                    if not all(
                        math.isfinite(value)
                        for value in (text.tx, text.ty, text.displaced_tx)
                    ):
                        raise BudgetExceeded
                    if text.text.strip() and not text.rotated:
                        if (
                            len(fragments) >= 5000
                            or characters + len(text.text) > 64 * 1024
                        ):
                            raise BudgetExceeded
                        characters += len(text.text)
                        fragments.append(
                            Fragment(
                                text.tx,
                                text.ty,
                                text.text,
                                text.displaced_tx,
                                manager.groups.get(id(text)),
                            )
                        )
            elif operator == b"Tf":
                manager.set_font(fonts[operands[0]], operands[1])
            else:
                manager.set_state_param(operator, operands)
        from .local_parser import rows_from_fragments

        rows = rows_from_fragments(tuple(fragments))
        if len(rows) > 500 or any(len(row.text) > 4096 for row in rows):
            raise BudgetExceeded
        return parse_fragments(document_id, tuple(fragments), tuple(rules))


def main():
    logging.disable(logging.CRITICAL)
    resource.setrlimit(resource.RLIMIT_CPU, (5, 6))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        content = sys.stdin.buffer.read(10 * MIB + 1)
        outcome = extract_pdf(sys.argv[1], content)
        result = {"outcome": outcome.model_dump(mode="json")}
    except BudgetExceeded:
        result = {"error": "EXTRACTION_LIMIT_EXCEEDED"}
    except UnsupportedForm:
        result = {
            "outcome": missing_outcome(
                sys.argv[1], "UNSUPPORTED_FORM_USAGE"
            ).model_dump(mode="json")
        }
    except Exception:
        result = {"error": "DOCUMENT_UNREADABLE"}
    encoded = json.dumps(result, ensure_ascii=True).encode("utf-8")
    if len(encoded) > 128 * 1024:
        encoded = b'{"error":"EXTRACTION_LIMIT_EXCEEDED"}'
    sys.stdout.buffer.write(encoded)


if __name__ == "__main__":
    main()
