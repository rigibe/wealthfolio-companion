"""Internal interpretation of named country and sector exposure weights."""

from collections.abc import Callable, Iterable
from decimal import Decimal


def _category_name(name: str) -> str:
    return " ".join(name.replace(",", " ").lower().split())


def _mapped_name(name: str, categories: dict[str, str], aliases: dict[str, str],
                 excluded: frozenset[str], unmatched: set[str]) -> str | None:
    normalized = _category_name(name)
    if not normalized:
        return None
    category = None if normalized in excluded else categories.get(aliases.get(normalized, normalized))
    if category is None:
        unmatched.add(name)
    return category


def _display_name(name: str, excluded: frozenset[str]) -> str | None:
    return None if _category_name(name) in excluded else name


def _known_countries(funds: dict, plain: Callable[[str], str]) -> dict[str, str]:
    return {plain(line[1]): line[3] for fund in funds.values() for line in fund["constituents"] if line[3]}


def _fund_lines(constituents: list[list[str]], status: dict, known: dict[str, str],
                plain: Callable[[str], str]) -> list[list[str]]:
    if breakdown := status.get("regions"):
        return [[*line[:3], "", *line[4:]] for line in constituents] + [["", "", w, code, "", ""]
                                                                         for code, w in breakdown]
    return [[*line[:3], line[3] or known.get(plain(line[1]), ""), *line[4:]] for line in constituents]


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
