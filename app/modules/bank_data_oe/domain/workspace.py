"""OE Workspace (DEC-027): the rules of one Draft OE of a Pengadaan.

The tree is the page's `OeNode[]`: Kelompok Pekerjaan and Item Pekerjaan,
with the harga satuan the Evaluator typed and whether "Pakai acuan mirip"
(DEC-031) is used for the Item's Bantuan Estimasi. Numbers, prices and sums
are worked out from the tree and never kept. The rules are the frontend's
(`domain/oe-workspace.ts`, `oe-workspace-prices.ts`).
"""

import re
from dataclasses import dataclass
from typing import Any, Literal

from app.modules.documents.domain.spreadsheet import normalize

OeStatus = Literal["none", "draft", "done", "uploaded"]

# Bounds of what one Draft holds, far above any OE Pertamina.
MAX_NODES = 10_000
MAX_DEPTH = 12
MAX_ID = 200
MAX_TEXT = 5000
MAX_UNIT = 1000

_DECIMAL = re.compile(r"(?:\d+(?:\.\d+)?|\.\d+)")


class WorkspaceRuleError(Exception):
    def __init__(self, code: str, status: int = 422):
        super().__init__(code)
        self.code = code
        self.status = status


def oe_status(
    draft_status: str | None,
    draft_document_id: object | None,
    current_oe_id: object | None,
) -> OeStatus:
    """Diunggah when the Pengadaan has a current OE file, Selesai when that
    file is the OE its Workspace finished. Otherwise a Draft is Draft; a
    finished OE that was removed leaves Belum ada."""
    if current_oe_id is not None:
        return (
            "done"
            if draft_status == "DONE" and draft_document_id == current_oe_id
            else "uploaded"
        )
    return "draft" if draft_status == "DRAFT" else "none"


def _decimal(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 80
        or _DECIMAL.fullmatch(value.strip()) is None
    ):
        raise WorkspaceRuleError("INVALID_VALUE")
    return normalize(value)


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise WorkspaceRuleError("INVALID_TREE")
    return value.strip()


def _price(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"material", "service"}:
        raise WorkspaceRuleError("INVALID_TREE")
    return {
        "material": _decimal(value["material"]),
        "service": _decimal(value["service"]),
    }


_GROUP_KEYS = {"id", "kind", "description", "children"}
_ITEM_KEYS = _GROUP_KEYS | {"quantity", "unit", "typed", "similar_accepted"}


def checked_tree(tree: Any) -> list[dict[str, Any]]:
    """A whole tree as kept: Kelompok only at the top, rows only under a
    Kelompok, unique ids, an Item with its kuantitas and satuan and whether
    Pakai acuan mirip is used (`similar_accepted`, false when left out; the
    page turns it off when the uraian or Satuan Standar changes). Text is
    trimmed and decimals written as the page writes them."""
    if not isinstance(tree, list):
        raise WorkspaceRuleError("INVALID_TREE")
    ids: set[str] = set()

    def walk(nodes: Any, depth: int) -> list[dict[str, Any]]:
        if not isinstance(nodes, list) or depth > MAX_DEPTH:
            raise WorkspaceRuleError("INVALID_TREE")
        kept = []
        for node in nodes:
            if not isinstance(node, dict):
                raise WorkspaceRuleError("INVALID_TREE")
            kind = node.get("kind")
            node_id = node.get("id")
            if (
                kind not in ("group", "item")
                or (depth == 0 and kind != "group")
                or not isinstance(node_id, str)
                or not node_id
                or len(node_id) > MAX_ID
                or node_id in ids
                or not set(node) <= (_GROUP_KEYS if kind == "group" else _ITEM_KEYS)
            ):
                raise WorkspaceRuleError("INVALID_TREE")
            ids.add(node_id)
            if len(ids) > MAX_NODES:
                raise WorkspaceRuleError("INVALID_TREE")
            row: dict[str, Any] = {
                "id": node_id,
                "kind": kind,
                "description": _text(node.get("description"), MAX_TEXT),
            }
            if kind == "item":
                if node.get("children", []) != []:
                    raise WorkspaceRuleError("INVALID_TREE")
                row["quantity"] = _decimal(node.get("quantity"))
                row["unit"] = _text(node.get("unit"), MAX_UNIT)
                if node.get("typed") is not None:
                    row["typed"] = _price(node["typed"])
                accepted = node.get("similar_accepted")
                if accepted is not None and not isinstance(accepted, bool):
                    raise WorkspaceRuleError("INVALID_TREE")
                row["similar_accepted"] = accepted is True
                row["children"] = []
            else:
                row["children"] = walk(node.get("children", []), depth + 1)
            kept.append(row)
        return kept

    return walk(tree, 0)


def read_tree(tree: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A kept tree as it is read: an Item kept before Items carried Pakai acuan
    mirip has not used it."""
    return [
        {"similar_accepted": False, **node}
        if node["kind"] == "item"
        else {**node, "children": read_tree(node["children"])}
        for node in tree
    ]


def items_of(tree: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every Item Pekerjaan of a checked tree, in reading order."""
    found = []
    for node in tree:
        if node["kind"] == "item":
            found.append(node)
        else:
            found.extend(items_of(node["children"]))
    return found


@dataclass(frozen=True)
class FinishedOe:
    tree: list[dict[str, Any]]
    # The harga satuan of each Item, by id, as it was finished.
    prices: dict[str, dict[str, str]]


def finished_oe(tree: Any, prices: Any) -> FinishedOe:
    """The OE as Selesaikan OE takes it. Refused `OE_UNPRICED` without any
    Item Pekerjaan or while an Item has no harga."""
    checked = checked_tree(tree)
    if not isinstance(prices, dict):
        raise WorkspaceRuleError("INVALID_TREE")
    items = items_of(checked)
    if not items:
        raise WorkspaceRuleError("OE_UNPRICED")
    kept = {}
    for item in items:
        price = prices.get(item["id"])
        if price is None:
            raise WorkspaceRuleError("OE_UNPRICED")
        kept[item["id"]] = _price(price)
    return FinishedOe(checked, kept)
