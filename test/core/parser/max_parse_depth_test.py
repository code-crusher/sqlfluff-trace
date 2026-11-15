"""Tests for max_parse_depth limit (DoS mitigation)."""

import pytest

from sqlfluff.core import FluffConfig
from sqlfluff.core.errors import SQLParseError
from sqlfluff.core.linter.linter import Linter

# Limit low enough that very deep nesting triggers it, but above normal parse depth.
# Normal "SELECT 1" uses many grammar levels; we use 100 so simple SQL still parses.
MAX_DEPTH_LIMIT = 100
# Deep nesting to exceed the limit (each bracket adds depth).
NESTING_OVER_LIMIT = 120

MESSAGE_PREFIX = "Maximum parse depth exceeded"


def _linter_with_depth_limit(limit: int):
    """Linter with max_parse_depth set."""
    return Linter(
        config=FluffConfig(overrides={"dialect": "ansi", "max_parse_depth": limit})
    )


def test_max_parse_depth_exceeded_nested_brackets():
    """Deeply nested brackets exceed limit and raise SQLParseError."""
    linter = _linter_with_depth_limit(MAX_DEPTH_LIMIT)
    sql = "SELECT " + "(" * NESTING_OVER_LIMIT + "1" + ")" * NESTING_OVER_LIMIT
    parsed = linter.parse_string(sql)
    assert len(parsed.violations) >= 1
    err = parsed.violations[0]
    assert isinstance(err, SQLParseError)
    assert MESSAGE_PREFIX in err.desc()
    assert str(MAX_DEPTH_LIMIT) in err.desc()
    assert err.segment is not None
    assert err.line_no > 0
    assert err.line_pos > 0


def test_max_parse_depth_simple_sql_parses():
    """Simple SQL parses with default limit."""
    linter = Linter(config=FluffConfig(overrides={"dialect": "ansi"}))
    parsed = linter.parse_string("SELECT 1")
    assert not parsed.violations


def test_max_parse_depth_default_allows_nested_function_calls():
    """Modestly nested function calls parse under the default limit (issue #7805).

    Uses the shipped default, since dialect fixtures parse at a depth of 1024 and
    wouldn't catch the default being too low.
    """
    sql = """CREATE FUNCTION [dbo].[fn_StringWithoutSpace]
(
    @string NVARCHAR(MAX)
)
RETURNS NVARCHAR(MAX)
WITH INLINE = OFF
AS
BEGIN
    RETURN (
        SELECT LTRIM(RTRIM(REPLACE(REPLACE(REPLACE(REPLACE(
            @string,
            CHAR(160), CHAR(32)),
            CHAR(32),  '()'),
            ')(',      ''),
            '()',      CHAR(32))))
    )
END
"""
    linter = Linter(config=FluffConfig(overrides={"dialect": "tsql"}))
    parsed = linter.parse_string(sql)
    assert not any(
        isinstance(v, SQLParseError) and MESSAGE_PREFIX in v.desc()
        for v in parsed.violations
    )


def test_max_parse_depth_default_allows_simple_sql():
    """With default limit (600), simple SQL parses."""
    linter = Linter(config=FluffConfig(overrides={"dialect": "ansi"}))
    parsed = linter.parse_string("SELECT 1 FROM t")
    assert not parsed.violations


def test_default_max_parse_depth_matches_config_default():
    """FluffConfig exposes the shipped default config value."""
    config = FluffConfig(overrides={"dialect": "ansi"})
    assert config.get("max_parse_depth") == 600


def test_max_parse_depth_rust_parser_exceeds_limit():
    """Rust parser respects max_parse_depth and raises same error (when available)."""
    try:
        from sqlfluff.core.parser.rust_parser import _HAS_RUST_PARSER, RustParser
    except ImportError:
        _HAS_RUST_PARSER = False

    if not _HAS_RUST_PARSER:
        pytest.skip("Rust parser not available")

    from sqlfluff.core.parser import Lexer

    config = FluffConfig(
        overrides={"dialect": "ansi", "max_parse_depth": MAX_DEPTH_LIMIT}
    )
    parser = RustParser(config=config)
    lexer = Lexer(config=config)
    sql = "SELECT " + "(" * NESTING_OVER_LIMIT + "1" + ")" * NESTING_OVER_LIMIT
    segments, _ = lexer.lex(sql)

    with pytest.raises(SQLParseError) as exc_info:
        parser.parse(segments, fname="test.sql")
    assert MESSAGE_PREFIX in exc_info.value.desc()
    assert str(MAX_DEPTH_LIMIT) in exc_info.value.desc()
    assert exc_info.value.segment is not None
    assert exc_info.value.line_no > 0
    assert exc_info.value.line_pos > 0


def test_parse_context_max_parse_depth_zero_disables_limit():
    """ParseContext.from_config with max_parse_depth=0 disables the depth limit.

    A value of 0 is treated as "no limit",
    so from_config should set max_parse_depth to 0 on the context.
    """
    from sqlfluff.core.parser.context import ParseContext

    config = FluffConfig(overrides={"dialect": "ansi", "max_parse_depth": 0})
    ctx = ParseContext.from_config(config)
    assert ctx.max_parse_depth == 0


# ---------------------------------------------------------------------------
# Depth accounting (issue #8570)
# ---------------------------------------------------------------------------
#
# `max_parse_depth` is meant to measure grammar-node nesting, and both engines
# are expected to agree on where the limit trips. The Python parser used to
# charge depth for a handful of incidental wrappers which have no counterpart
# frame in the Rust parser - most importantly one per *segment* match on top of
# the grammar reference, plus the `Bracketed-Content` terminator scope. That
# made each nesting level cost more in Python than in Rust, so a given limit
# rejected a shallower query under pure Python than under the default engine.

# A shape matrix: each callable takes a nesting depth and returns SQL nested
# that many levels deep.
_DEPTH_SHAPES = {
    "brackets": lambda d: "SELECT " + "(" * d + "1" + ")" * d,
    "functions": lambda d: "SELECT " + "f(" * d + "1" + ")" * d,
    "subqueries": lambda d: "SELECT " + "SELECT " * d + "1",
    "arith": lambda d: "SELECT " + "(" * d + "1+1" + ")" * d,
    "case": lambda d: "SELECT " + "CASE WHEN 1 THEN " * d + "1" + " END" * d,
    "cast": lambda d: "SELECT " + "CAST(" * d + "1" + " AS INT)" * d,
}


def _depth_exceeded(sql: str, use_rust: bool, limit: int) -> bool:
    """Whether ``sql`` trips the depth guard under the chosen engine."""
    config = FluffConfig(
        overrides={
            "dialect": "ansi",
            "use_rust_parser": use_rust,
            "max_parse_nodes": 0,
            "max_parse_depth": limit,
        }
    )
    return any(
        v.rule_code() == "PRS" and MESSAGE_PREFIX in v.desc()
        for v in Linter(config=config).parse_string(sql).violations
    )


def _max_nesting_accepted(shape, use_rust: bool, limit: int, ceiling: int = 60) -> int:
    """Largest nesting depth the engine accepts under ``limit``."""
    accepted = 0
    for depth in range(1, ceiling + 1):
        if _depth_exceeded(shape(depth), use_rust, limit):
            break
        accepted = depth
    return accepted


def test_parse_context_count_depth_does_not_increment():
    """A `deeper_match(..., count_depth=False)` wrapper leaves depth unchanged."""
    from sqlfluff.core.parser.context import ParseContext

    config = FluffConfig(overrides={"dialect": "ansi", "max_parse_depth": 1})
    ctx = ParseContext.from_config(config)

    with ctx.deeper_match(name="Outer") as inner:
        assert inner.match_depth == 1
        # A non-counting wrapper scopes names/terminators but not depth.
        with inner.deeper_match(name="Incidental", count_depth=False) as scoped:
            assert scoped.match_depth == 1
            assert scoped.match_segment == "Incidental"
        assert inner.match_depth == 1

    assert ctx.match_depth == 0


def test_parse_context_count_depth_false_still_tracks_segment_name():
    """Non-counting wrappers still restore the previous match segment name."""
    from sqlfluff.core.parser.context import ParseContext

    config = FluffConfig(overrides={"dialect": "ansi", "max_parse_depth": 0})
    ctx = ParseContext.from_config(config)

    with ctx.deeper_match(name="Incidental", count_depth=False) as inner:
        assert inner.match_segment == "Incidental"
    assert ctx.match_segment == "File"


def test_python_depth_accounting_does_not_double_count_segments():
    """Python charges one depth level per grammar descent, not two.

    `BaseSegment.match()` is incidental to traversal: the grammar match inside
    it descends in its own right. Counting the wrapper as well made each
    segment reference cost two depth levels, which the Rust parser does not do
    (a `Ref` frame descends into the referenced grammar with no frame for the
    segment itself). See issue #8570.
    """
    from sqlfluff.core.parser.context import ParseContext
    from sqlfluff.core.parser.match_result import MatchResult
    from sqlfluff.core.parser.segments.base import BaseSegment

    config = FluffConfig(overrides={"dialect": "ansi", "max_parse_depth": 0})
    ctx = ParseContext.from_config(config)

    observed: list[int] = []

    class _RecordingGrammar:
        """A grammar which records the depth it is matched at."""

        def match(self, segments, idx, parse_context):
            observed.append(parse_context.match_depth)
            return MatchResult.empty_at(idx)

    class _NeverMatchedSegment(BaseSegment):
        """A segment which never matches a pre-existing segment."""

        type = "never_matched"
        match_grammar = _RecordingGrammar()

    # Start one level deep so the assertion distinguishes "counts the wrapper"
    # (which would observe 2) from "counts only the descent" (which observes 1).
    with ctx.deeper_match(name="Outer"):
        _NeverMatchedSegment.match((object(),), 0, ctx)

    assert observed == [1]
    assert ctx.match_depth == 0


def _max_nesting_accepted_binary(shape, use_rust: bool, limit: int, hi: int = 60) -> int:
    """Largest nesting depth accepted, by binary search (acceptance is monotone)."""
    lo, best = 1, 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if _depth_exceeded(shape(mid), use_rust, limit):
            hi = mid - 1
        else:
            best = mid
            lo = mid + 1
    return best


@pytest.mark.parametrize("shape_name", sorted(_DEPTH_SHAPES))
def test_python_and_rust_depth_boundaries_agree_at_default(shape_name):
    """The two engines accept the same nesting depth at the default limit.

    This pins the *boundary*, not just the fact that each engine eventually
    rejects. Before the fix, Python charged each segment reference and the
    `Bracketed-Content` scope as extra depth, so it accepted ~5 fewer nesting
    levels than Rust at the default limit for every shape here.
    """
    try:
        from sqlfluff.core.parser.rust_parser import _HAS_RUST_PARSER
    except ImportError:  # pragma: no cover
        _HAS_RUST_PARSER = False

    if not _HAS_RUST_PARSER:
        pytest.skip("Rust parser not available")

    limit = FluffConfig(overrides={"dialect": "ansi"}).get("max_parse_depth")
    shape = _DEPTH_SHAPES[shape_name]
    python_boundary = _max_nesting_accepted_binary(shape, use_rust=False, limit=limit)
    rust_boundary = _max_nesting_accepted_binary(shape, use_rust=True, limit=limit)
    assert python_boundary == rust_boundary, (
        f"{shape_name} at max_parse_depth={limit}: Python accepts "
        f"{python_boundary} levels but Rust accepts {rust_boundary}."
    )


@pytest.mark.parametrize("shape_name", sorted(_DEPTH_SHAPES))
def test_depth_gap_between_engines_does_not_scale_with_nesting(shape_name):
    """The Python/Rust depth gap is constant as nesting deepens.

    This is the root cause from issue #8570: Python charged *per nesting level*
    more than Rust, so the gap grew with depth (brackets diverged ~2 levels per
    level of nesting). Once both engines measure grammar-node nesting, any
    residual difference is a constant (Python additionally counts a `Ref` that
    resolves straight to a terminal parser), so it does not compound.
    """
    try:
        from sqlfluff.core.parser.rust_parser import _HAS_RUST_PARSER
    except ImportError:  # pragma: no cover
        _HAS_RUST_PARSER = False

    if not _HAS_RUST_PARSER:
        pytest.skip("Rust parser not available")

    shape = _DEPTH_SHAPES[shape_name]
    shallow_gap = _peak_depth(shape(6), use_rust=False) - _peak_depth(
        shape(6), use_rust=True
    )
    deep_gap = _peak_depth(shape(18), use_rust=False) - _peak_depth(
        shape(18), use_rust=True
    )
    assert deep_gap == shallow_gap, (
        f"{shape_name}: gap grew from {shallow_gap} (depth 6) to {deep_gap} "
        "(depth 18); depth is being charged per level differently."
    )
    # Rust must never be the stricter engine, or the default engine would
    # reject input that pure Python accepts.
    assert deep_gap >= 0


def _peak_depth(sql: str, use_rust: bool) -> int:
    """Smallest ``max_parse_depth`` at which ``sql`` is accepted."""
    lo, hi = 1, 4000
    while lo < hi:
        mid = (lo + hi) // 2
        if _depth_exceeded(sql, use_rust, mid):
            lo = mid + 1
        else:
            hi = mid
    return lo
