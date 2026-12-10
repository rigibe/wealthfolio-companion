"""Shared accumulation of named country and sector weights.

Each consumer selects its own names, weights and missing-data policy before accumulation.
"""

from collections.abc import Iterable
from decimal import Decimal


def grouped(items: Iterable[tuple[str, Decimal]]) -> dict[str, Decimal]:
    groups: dict[str, Decimal] = {}
    for name, weight in items:
        groups[name] = groups.get(name, Decimal(0)) + weight
    return groups
