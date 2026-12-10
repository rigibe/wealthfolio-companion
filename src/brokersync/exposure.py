"""Internal interpretation of named country and sector exposure weights."""

from collections.abc import Callable, Iterable
from decimal import Decimal


def _interpret(items: Iterable[tuple[str, Decimal]], resolve: Callable[[str], str | None],
               *, positive: bool = False, strip: bool = True) -> dict[str, Decimal]:
    """Resolve names and accumulate weights; each consumer supplies its own naming policy."""
    weights: dict[str, Decimal] = {}
    for name, weight in items:
        name = name.strip() if strip else name
        if not name or (positive and weight <= 0):
            continue
        key = resolve(name)
        if key is not None:
            weights[key] = weights.get(key, Decimal(0)) + weight
    return weights


def _select(primary: dict[str, Decimal], fallback: dict[str, Decimal], threshold: Decimal
            ) -> tuple[dict[str, Decimal], bool]:
    coverage, alternative = sum(primary.values(), Decimal(0)), sum(fallback.values(), Decimal(0))
    use_fallback = coverage < threshold and alternative > coverage
    return (fallback if use_fallback else primary), use_fallback


def _scale(weights: dict[str, Decimal]) -> Decimal:
    """Scale overweight coverage down, never incomplete coverage up."""
    return max(Decimal(1), sum(weights.values(), Decimal(0)))
