"""Explicit demo capacities, injectable for deterministic resource tests."""

from dataclasses import dataclass, field

from ...documents.infrastructure.validation import ValidationLimits


@dataclass(frozen=True, slots=True)
class ParserLimits:
    structural: ValidationLimits = field(default_factory=ValidationLimits)
    text_bytes: int = 16 * 1024 * 1024
    text_value_bytes: int = 16 * 1024
    shared_strings: int = 100_000
    shared_text_bytes: int = 8 * 1024 * 1024
    merged_ranges: int = 10_000
    header_depth: int = 8
    header_search_rows: int = 64
    header_comparisons: int = 1_000_000
    groups: int = 32
    components: int = 20_000
    evidence_bytes: int = 16 * 1024 * 1024
