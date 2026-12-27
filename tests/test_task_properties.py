"""Property-based tests for pure parsing and rendering helpers in ``acp_factory.task``."""

from __future__ import annotations

import math

from hypothesis import given
from hypothesis import strategies as st

from acp_factory.task import (
    budget_usage_from_meta,
    format_seen_trees,
    parse_factory_meta,
    parse_seen_trees,
    render_factory_meta,
    set_factory_meta,
    strip_factory_meta,
)

_META_KEY = st.from_regex(r"[a-z][a-z0-9_]{0,15}", fullmatch=True)
_META_VALUE = st.from_regex(r"[A-Za-z0-9_.,:/-]{1,32}", fullmatch=True).filter(
    lambda s: "-->" not in s and "=" not in s
)
_TREE_HASH = st.from_regex(r"[0-9a-f]{7,40}", fullmatch=True)


@given(fields=st.dictionaries(_META_KEY, _META_VALUE, min_size=1, max_size=8))
def test_factory_meta_roundtrip(fields: dict[str, str]) -> None:
    """Rendering and parsing factory metadata is a lossless round-trip."""
    rendered = render_factory_meta(**fields)
    assert parse_factory_meta(rendered) == fields


@given(
    initial=st.dictionaries(_META_KEY, _META_VALUE, max_size=5),
    updates=st.dictionaries(_META_KEY, _META_VALUE, min_size=1, max_size=5),
)
def test_set_and_strip_factory_meta_invariants(
    initial: dict[str, str],
    updates: dict[str, str],
) -> None:
    """Merging metadata preserves unaffected keys, overwrites updates, and strips cleanly."""
    body = "Issue specification body."
    block = f"{render_factory_meta(**initial)}\n{body}" if initial else body

    updated = set_factory_meta(block, **updates)
    expected = {**initial, **updates}

    assert parse_factory_meta(updated) == expected
    assert strip_factory_meta(updated) == body
    assert strip_factory_meta(strip_factory_meta(updated)) == body


@given(trees=st.lists(_TREE_HASH, max_size=10))
def test_seen_trees_roundtrip(trees: list[str]) -> None:
    """Formatting and parsing seen Git tree hashes preserves order and entries."""
    formatted = format_seen_trees(trees)
    assert list(parse_seen_trees({"seen_trees": formatted})) == trees


@given(arbitrary=st.text(max_size=200))
def test_budget_usage_from_meta_never_crashes_and_stays_non_negative(
    arbitrary: str,
) -> None:
    """Arbitrary issue text never crashes meta budget parsing or yields negative/NaN totals."""
    usage = budget_usage_from_meta(arbitrary)
    assert usage.tokens >= 0
    assert usage.turns >= 0
    assert usage.cost_usd >= 0.0
    assert math.isfinite(usage.cost_usd)
