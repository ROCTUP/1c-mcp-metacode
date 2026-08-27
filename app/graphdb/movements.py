"""Document → register movement refs (Движения).

Shared by the metadata loader and incremental hashing so the four register
kinds stay in lockstep. Prefixes are the singular 1C names stored in XML;
categories are the plural graph names.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

MOVEMENT_PREFIX_TO_CATEGORY: Dict[str, str] = {
    "РегистрНакопления": "РегистрыНакопления",
    "РегистрСведений": "РегистрыСведений",
    "РегистрБухгалтерии": "РегистрыБухгалтерии",
    "РегистрРасчета": "РегистрыРасчета",
}

REGISTER_CATEGORIES: Tuple[str, ...] = (
    "РегистрыСведений",
    "РегистрыНакопления",
    "РегистрыБухгалтерии",
    "РегистрыРасчета",
)
REGISTER_CATEGORY_SET = frozenset(REGISTER_CATEGORIES)


def iter_movement_tokens(moves: Any) -> List[str]:
    """Flatten Движения (list, string, or pipe/newline-separated) to tokens."""
    tokens: List[str] = []
    if moves is None:
        return tokens
    raw: Iterable[Any]
    if isinstance(moves, str):
        raw = [moves]
    elif isinstance(moves, (list, tuple)):
        raw = list(moves)
    else:
        raw = [moves]
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        for part in text.replace("\n", "|").split("|"):
            part = part.strip()
            if part:
                tokens.append(part)
    return tokens


def iter_movement_refs(moves: Any) -> List[Tuple[str, str, str]]:
    """Yield unique (prefix, reg_category, reg_name) for known register prefixes."""
    out: List[Tuple[str, str, str]] = []
    seen = set()
    for token in iter_movement_tokens(moves):
        parts = token.split(".", 1)
        if len(parts) != 2:
            continue
        prefix, reg_name = parts[0].strip(), parts[1].strip()
        reg_category = MOVEMENT_PREFIX_TO_CATEGORY.get(prefix)
        if not reg_category or not reg_name:
            continue
        key = (reg_category, reg_name)
        if key in seen:
            continue
        seen.add(key)
        out.append((prefix, reg_category, reg_name))
    return out


def register_seek_categories(
    raw_category: Optional[str],
    expanded: Optional[Sequence[str]] = None,
) -> List[str]:
    """Categories to seek for register_movements.

    Empty / generic «Регистры» → all four kinds. An explicit non-register
    category (ПланыСчетов) is kept so the caller can still pin it.
    """
    if not raw_category or not str(raw_category).strip():
        return list(REGISTER_CATEGORIES)
    cats = [c for c in (expanded or []) if c]
    if any(c in REGISTER_CATEGORY_SET for c in cats):
        return [c for c in cats if c in REGISTER_CATEGORY_SET]
    key = str(raw_category).strip().lower().replace("ё", "е")
    if key in ("регистры", "registers"):
        return list(REGISTER_CATEGORIES)
    return cats or [str(raw_category).strip()]


def prefer_register_rows(
    rows: Sequence[Dict[str, Any]],
    raw_category: Optional[str],
    register_categories: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Drop chart-of-accounts homonyms unless the caller asked for that category.

    raw_category is the user/parsed category before expansion. When it is empty
    or expands to register kinds, keep only register rows.
    """
    allowed = set(register_categories or REGISTER_CATEGORIES)
    if not raw_category or raw_category in allowed:
        return [r for r in rows if r.get("category_name") in allowed]
    return list(rows)
